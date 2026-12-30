# fuel_tracking/services/stock_import_pipeline.py
"""
Pipeline des fichiers du registre stock — répertoire partagé monté FUEL_IMPORT_ROOT
(prod : /mnt/Suivi_carburant_prod) :

    incoming/loliforce/   incoming/scss/   incoming/closing/   incoming/target_fuel/   incoming/terrain_mensuel/   incoming/modeles_cuves/   ← dépôt des fichiers
      (modeles_cuves : calculateur de cuves de Steve → bibliothèque fuel_tank_model)
    processing/                                                 ← en cours de traitement
    accepted/  rejected/                                        ← fichier original + rapport CSV
    archive/AAAA-MM/                                            ← copie d'archive immuable (empreinte en préfixe)

Étapes : empreinte SHA-256 → doublon technique (même empreinte déjà traitée) refusé sans réimport →
copie d'archive → lignes brutes chargées → contrôles ligne à ligne → statut du lot → déplacement vers
accepted/ ou rejected/ avec le rapport d'erreurs. Le fichier original n'est jamais modifié.
Relance explicite et tracée : relaunch(batch, motif) retraite le fichier archivé (nouveau lot lié).
L'historique refueling (one-shot) passe par la commande import_fuel_stock_file ou l'upload.
"""
from __future__ import annotations

import csv
import hashlib
import logging
import shutil
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from fuel_tracking.services import stock_import_files as F

logger = logging.getLogger(__name__)

# Ordre de traitement : modèles de cuves, puis affectations (Closing, puis Base cuves qui fait foi), puis relevés (conversion possible dès l'import).
INCOMING = {"modeles_cuves": "TANK_MODELS", "closing": "CLOSING", "base_cuves": "BASE_CUVES", "target_fuel": "TARGET_FUEL", "terrain_mensuel": "TERRAIN_MENSUEL", "loliforce": "LOLIFORCE", "scss": "SCSS", "base_ge": "BASE_GE", "fiabilite_capteurs": "FIABILITE_CAPTEURS"}
ACCEPTED_EXT = (".xlsx", ".xlsm", ".xlsb")


def root() -> Path:
    return Path(getattr(settings, "FUEL_IMPORT_ROOT", "/mnt/Suivi_carburant_prod"))


def ensure_dirs() -> Path:
    r = root()
    for sub in [f"incoming/{d}" for d in INCOMING] + ["processing", "accepted", "rejected", "archive"]:
        (r / sub).mkdir(parents=True, exist_ok=True)
    return r


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _unique(dest: Path) -> Path:
    if not dest.exists():
        return dest
    i = 2
    while True:
        cand = dest.with_name(f"{dest.stem}__{i}{dest.suffix}")
        if not cand.exists():
            return cand
        i += 1


def find_duplicate(file_hash: str, source_type: str | None = None):
    from fuel_tracking.models import FuelImportBatch as B

    # Un lot retiré depuis la rubrique Configuration (summary["annulation"]) ne bloque plus la réimportation du même fichier.
    # Ne bloque pas non plus : un lot en échec ou rejeté (aucune donnée importée), ni un lot d'un AUTRE type de source
    # (ex. Base GE envoyée par erreur comme Closing, puis renvoyée par la bonne carte).
    qs = (B.objects.filter(file_hash=file_hash, duplicate_of__isnull=True).exclude(summary__has_key="annulation")
          .exclude(status__in=(B.Status.FAILED, B.Status.REJECTED)))
    if source_type:
        qs = qs.filter(source_type=source_type)
    return qs.order_by("received_at").first()


def stale_rule(file_hash: str, source_type: str, dup) -> str | None:
    """Règle de calcul du lot ``dup`` quand ce même fichier n'a encore AUCUN lot accepté calculé avec la règle en vigueur
    (fichier Fuel & Grid Targets importé avant un changement de règle) ; None sinon. Le réimport du même fichier est alors
    recalculé au lieu d'être rejeté comme doublon (même effet que la relance tracée, sans passer par l'historique)."""
    from fuel_tracking.models import FuelImportBatch as B
    from fuel_tracking.services import fuel_targets_calc as TC

    if source_type != "TARGET_FUEL" or (dup.summary or {}).get("format") != TC.FORMAT:
        return None
    lots = (B.objects.filter(file_hash=file_hash, source_type=source_type, status=B.Status.ACCEPTED, summary__format=TC.FORMAT)
            .exclude(summary__has_key="annulation"))
    if any((b.summary or {}).get("regle") == TC.RULE for b in lots.only("summary")):
        return None
    return (dup.summary or {}).get("regle") or "règle antérieure"


def write_report(batch, folder: Path) -> Path | None:
    rows = batch.rows.exclude(validation_status="ACCEPTED").order_by("sheet_name", "row_number")
    path = folder / f"{batch.file_name}.rapport_lot_{batch.pk}.csv"
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["lot", "feuille", "ligne", "site_brut", "site", "statut", "codes", "messages"])
        for r in rows.iterator():
            w.writerow([batch.pk, r.sheet_name, r.row_number, r.site_id_raw, r.site_id_resolved, r.validation_status,
                        ",".join(m.get("code", "") for m in r.messages or []),
                        " | ".join(m.get("message", "") for m in r.messages or [])])
    return path


def _finalize_counts(batch):
    from django.db.models import Count

    counts = dict(batch.rows.values_list("validation_status").annotate(n=Count("id")))
    batch.rows_total = sum(counts.values())
    batch.rows_accepted = counts.get("ACCEPTED", 0)
    batch.rows_warning = counts.get("WARNING", 0)
    batch.rows_rejected = counts.get("REJECTED", 0)
    batch.rows_pending = counts.get("PENDING", 0)
    batch.rows_duplicate = sum(
        1 for msgs in batch.rows.filter(validation_status="WARNING").values_list("messages", flat=True).iterator()
        if any(m.get("code") == "DUPLICATE_ALREADY_IMPORTED" for m in msgs or [])
    )


MAPPING_VERSIONS = {"LOLIFORCE": "gardiennage-v1", "SCSS": "gardiennage-v1", "CLOSING": "closing-v1",
                    "HISTORICAL_REFUELING": "refueling-v1", "TANK_MODELS": "tank-models-v1", "TARGET_FUEL": "target-fuel-v1", "TERRAIN_MENSUEL": "terrain-mensuel-v1",
                    "BASE_GE": "base-ge-v1", "BASE_CUVES": "base-cuves-v1", "FIABILITE_CAPTEURS": "fiabilite-capteurs-v1"}


def _declare_period(batch):
    """Période déclarée du lot (première / dernière date d'événement des lignes gardées) et version du mapping appliqué. Une ligne refusée
    n'en fait pas partie : une seule date mal saisie (14/06/2027) étirait la période de tout le fichier. Tout refusé : dates telles quelles."""
    from django.db.models import Max, Min

    datees = batch.rows.exclude(event_datetime__isnull=True)
    agg = datees.exclude(validation_status="REJECTED").aggregate(a=Min("event_datetime"), b=Max("event_datetime"))
    if agg["a"] is None:
        agg = datees.aggregate(a=Min("event_datetime"), b=Max("event_datetime"))
    batch.declared_period_start = agg["a"].date() if agg["a"] else None
    batch.declared_period_end = agg["b"].date() if agg["b"] else None
    batch.mapping_version = MAPPING_VERSIONS.get(batch.source_type)


def report_csv(batch) -> str:
    """Rapport complet du lot (toutes les lignes, avec statut et motifs de rejet) — téléchargeable depuis l'interface."""
    import io

    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["lot", "source", "fichier", "empreinte", "mapping", "periode_declaree", "importe_par", "importe_le", "statut_lot"])
    w.writerow([batch.pk, batch.source_type, batch.file_name, batch.file_hash, batch.mapping_version or "",
                f"{batch.declared_period_start or ''} → {batch.declared_period_end or ''}",
                getattr(batch.received_by, "username", "") or batch.origin, batch.received_at.isoformat(), batch.status])
    w.writerow([])
    w.writerow(["feuille", "ligne", "site_brut", "site", "statut", "codes", "messages"])
    for r in batch.rows.order_by("sheet_name", "row_number").iterator():
        w.writerow([r.sheet_name, r.row_number, r.site_id_raw, r.site_id_resolved, r.validation_status,
                    ",".join(m.get("code", "") for m in r.messages or []), " | ".join(m.get("message", "") for m in r.messages or [])])
    return buf.getvalue()


def _decide_status(batch) -> tuple[str, str]:
    from fuel_tracking.models import FuelImportBatch as B

    useful = batch.rows_total - batch.rows_duplicate
    if batch.rows_total == 0:
        return B.Status.REJECTED, "Aucune ligne exploitable trouvée (format non reconnu ?)."
    if useful == 0:
        return B.Status.ACCEPTED, f"Toutes les lignes ({batch.rows_duplicate}) étaient déjà importées : aucune nouvelle donnée."
    if batch.rows_pending:
        return B.Status.VALIDATION_REQUIRED, (f"{batch.rows_pending} ligne(s) à valider, {batch.rows_rejected} rejetée(s), "
                                              f"{batch.rows_accepted + batch.rows_warning - batch.rows_duplicate} acceptée(s).")
    if batch.rows_rejected == useful:
        return B.Status.REJECTED, f"Toutes les lignes ({batch.rows_rejected}) sont rejetées."
    return B.Status.ACCEPTED, f"{batch.rows_accepted + batch.rows_warning - batch.rows_duplicate} ligne(s) acceptée(s), {batch.rows_rejected} rejetée(s)."


def _remettre_archive(batch, file_name: str, data: bytes, r: Path) -> bool:
    """Même fichier renvoyé alors que la copie d'archive de ses lots n'est plus sur le serveur : la copie est réécrite. Aucune donnée n'est
    recalculée ; la relance, le référentiel et la lecture des factures Aktivco retrouvent leur fichier."""
    from fuel_tracking.models import FuelImportBatch as B

    file_hash = batch.file_hash
    lots = B.objects.filter(file_hash=file_hash, source_type=batch.source_type, duplicate_of__isnull=True).exclude(pk=batch.pk)
    absents = [b for b in lots.only("pk", "archive_path")
               if not b.archive_path or not Path(b.archive_path).is_file()]
    if not absents:
        return False
    dossier = r / "archive" / f"{timezone.now():%Y-%m}"
    dossier.mkdir(parents=True, exist_ok=True)
    archive = dossier / f"{file_hash[:16]}_{Path(file_name).name}"
    if not archive.exists():
        archive.write_bytes(data)
    B.objects.filter(pk__in=[b.pk for b in absents]).update(archive_path=str(archive))
    return True


def process_bytes(data: bytes, file_name: str, source_type: str, *, origin: str = "FOLDER", user=None,
                  relaunch_of=None, relaunch_reason: str | None = None, src_path: Path | None = None,
                  move_files: bool = True):
    """Traite un fichier. Retourne le lot (FuelImportBatch)."""
    from fuel_tracking.models import FuelImportBatch as B

    if source_type not in F.PROCESSORS:
        raise ValueError(f"Type de source inconnu : {source_type}")
    file_hash = sha256(data)
    batch = B.objects.create(source_type=source_type, file_name=Path(file_name).name[:255], file_hash=file_hash,
                             file_size=len(data), origin=origin, received_by=user if (user and user.is_authenticated) else None,
                             relaunch_of=relaunch_of, relaunch_reason=relaunch_reason)
    r = ensure_dirs() if move_files else None

    dup = None if relaunch_of else find_duplicate(file_hash, source_type)
    regle = stale_rule(file_hash, source_type, dup) if dup is not None and dup.pk != batch.pk else None
    if regle is not None:
        from fuel_tracking.services import fuel_targets_calc as TC
        from fuel_tracking.services.stock_registry import log_correction

        batch.relaunch_of = dup
        batch.relaunch_reason = (f"Réimport du même fichier : lot #{dup.pk} calculé avec la règle « {regle} », "
                                 f"recalculé avec la règle en vigueur « {TC.RULE} ».")
        log_correction("BATCH", dup.pk, "RELAUNCH", batch.relaunch_reason, user=user if (user and user.is_authenticated) else None,
                       author_label=None if (user and user.is_authenticated) else "système")
        dup = None
    if dup is not None and dup.pk != batch.pk:
        batch.duplicate_of = dup
        batch.status = B.Status.REJECTED
        batch.status_message = (f"Doublon technique : fichier identique (empreinte) déjà reçu le "
                                f"{timezone.localtime(dup.received_at):%d/%m/%Y %H:%M} (lot #{dup.pk}, {dup.get_status_display()}). "
                                "Aucune donnée réimportée — utiliser la relance tracée si un retraitement est nécessaire.")
        if r is not None and _remettre_archive(batch, file_name, data, r):
            batch.status_message = (f"Fichier déjà importé le {timezone.localtime(dup.received_at):%d/%m/%Y %H:%M} (lot #{dup.pk}) : ses données ne "
                                    "changent pas. Sa copie, absente du serveur, a été remise en place.")
            batch.summary = {"archive_remise": True}
            demander_factures_aktivco(source_type)
        batch.processed_at = timezone.now()
        if r is not None and src_path is not None and src_path.exists():
            dest = _unique(r / "rejected" / f"{timezone.now():%Y%m%d_%H%M%S}_{file_hash[:8]}_{src_path.name}")
            shutil.move(str(src_path), dest)
            batch.stored_path = str(dest)
        batch.save()
        return batch

    processing_path = None
    if r is not None:
        archive_dir = r / "archive" / f"{timezone.now():%Y-%m}"
        archive_dir.mkdir(parents=True, exist_ok=True)
        archive = archive_dir / f"{file_hash[:16]}_{Path(file_name).name}"
        if not archive.exists():
            archive.write_bytes(data)
        batch.archive_path = str(archive)
        if src_path is not None and src_path.exists():
            processing_path = _unique(r / "processing" / src_path.name)
            shutil.move(str(src_path), processing_path)
    batch.status = B.Status.PROCESSING
    batch.save()

    try:
        with transaction.atomic():
            stats = F.PROCESSORS[source_type](batch, data, file_name)
            _finalize_counts(batch)
            _declare_period(batch)
            batch.status, batch.status_message = _decide_status(batch)
            # Fichier de clôture sans ligne « cuve » (ex. Output App Fuel) : le résultat utile est le nombre de stocks importés,
            # pas les lignes du registre — sinon un import réussi s'afficherait « Aucune ligne exploitable trouvée ».
            cl = (stats or {}).get("stocks_closing") or {}
            if batch.rows_total == 0 and cl.get("stocks_importes"):
                batch.status = B.Status.ACCEPTED
                batch.status_message = (f"{cl['stocks_importes']} stock(s) importé(s) ({cl.get('format') or 'Closing'})"
                                        + (f", {cl['sites_inconnus']} site(s) inconnu(s) de Gestion des sites" if cl.get("sites_inconnus") else "")
                                        + (f", {cl['stock_final_estime_energy_desk']} stock(s) final(s) estimé(s) Energy Desk"
                                           if cl.get("stock_final_estime_energy_desk") else "") + ".")
            batch.summary = stats
    except Exception as exc:  # échec technique : le lot reste tracé, le fichier va dans rejected/
        logger.exception("[stock_registry] échec du traitement de %s", file_name)
        batch.status = B.Status.FAILED
        batch.status_message = f"Échec technique : {exc}"
    batch.processed_at = timezone.now()

    if r is not None:
        folder = r / ("accepted" if batch.status in (B.Status.ACCEPTED, B.Status.VALIDATION_REQUIRED) else "rejected")
        if processing_path is not None and processing_path.exists():
            dest = _unique(folder / f"{timezone.now():%Y%m%d_%H%M%S}_{file_hash[:8]}_{processing_path.name}")
            shutil.move(str(processing_path), dest)
            batch.stored_path = str(dest)
        else:
            batch.stored_path = batch.archive_path
        try:
            batch.report_path = str(write_report(batch, folder))
        except OSError:
            logger.exception("[stock_registry] rapport non écrit pour le lot %s", batch.pk)
    batch.save()
    if batch.status in (B.Status.ACCEPTED, B.Status.VALIDATION_REQUIRED):
        demander_factures_aktivco(source_type)
        if source_type in REFERENTIEL_SOURCES:
            demander_referentiel_ge()
    return batch


# Lot R2 (17/12/2026) : les données GE et cuves viennent des fichiers de Configuration → référentiel recalculé après leur import
REFERENTIEL_SOURCES = ("BASE_GE", "CLOSING", "FIABILITE_CAPTEURS", "BASE_CUVES")


def demander_factures_aktivco(source_type: str) -> None:
    """Redevances facturées par Aktivco (onglet « Akt Inv. Senegal » des targets et closings), lues en tâche de fond dès l'import : la
    copie d'archive peut disparaître du partage ensuite. Jamais bloquant pour l'import."""
    if source_type not in ("TARGET_FUEL", "CLOSING"):
        return

    def _go():
        try:
            from financial.tasks import lire_factures_aktivco

            lire_factures_aktivco.delay()
        except Exception:  # noqa: BLE001 — broker indisponible : la tâche de nuit (esco.pilotage_nuit) rattrapera
            logger.exception("[factures aktivco] lecture non demandée après import")

    transaction.on_commit(_go)


def demander_referentiel_ge() -> None:
    """Recalcul du référentiel GE en tâche de fond, une fois l'import enregistré ; jamais bloquant pour l'import."""
    def _go():
        try:
            from fuel_tracking.tasks import referentiel_ge

            referentiel_ge.delay()
        except Exception:  # noqa: BLE001 — broker indisponible : la tâche quotidienne de 06h23 rattrapera
            logger.exception("[referentiel_ge] recalcul non demandé après import")

    transaction.on_commit(_go)


def demander_chaine_comptable(batches) -> None:
    """Relevés de gardiennage ajoutés (Loliforce, SCSS) : la conso du mois ouvert est recalculée en tâche de fond, une seule fois pour
    tous les fichiers reçus ensemble. Jamais bloquant pour l'import ; l'avancement est écrit sur chaque lot."""
    from fuel_tracking.models import FuelImportBatch as B, FuelStockObservation as Obs
    from fuel_tracking.services import chaine_comptable as CC
    from fuel_tracking.services.closing_upload import CHAINE_KEY, _set_progress
    from fuel_tracking.services.stock_period_balance import GUARD_SOURCES

    lots = [b for b in batches if b.source_type in GUARD_SOURCES and b.status in (B.Status.ACCEPTED, B.Status.VALIDATION_REQUIRED)]
    avec_releves = set(Obs.objects.filter(batch_id__in=[b.pk for b in lots]).values_list("batch_id", flat=True)) if lots else set()
    lots = [b for b in lots if b.pk in avec_releves]       # fichier déjà importé : aucun relevé nouveau, rien à recalculer
    if not lots:
        return
    try:
        mois = CC.mois_ouvert()
        if mois is None:
            return
        _set_progress(lots, {"statut": "EN_ATTENTE", "mois": mois, "demande_le": timezone.now().isoformat()}, CHAINE_KEY)
    except Exception:  # noqa: BLE001 — l'import est fait ; le calcul de la nuit prendra les relevés
        logger.exception("[stock_registry] calcul de la chaîne comptable non demandé après import")
        return

    def _go():
        try:
            from fuel_tracking.tasks import chaine_comptable_apres_import

            chaine_comptable_apres_import.delay([b.pk for b in lots])
        except Exception:  # noqa: BLE001 — file de tâches indisponible
            logger.exception("[stock_registry] calcul de la chaîne comptable non lancé après import")
            _set_progress(lots, {"statut": "NON_LANCE", "mois": mois, "motif": "file de calcul indisponible, relevés repris au calcul de la nuit"},
                          CHAINE_KEY)

    transaction.on_commit(_go)


PROCESSING_MAX_S = 2 * 3600   # un lot « En traitement » depuis plus longtemps a été interrompu (worker tué, limite de temps)


def recover_stale_processing(r: Path | None = None) -> list:
    """14/12/2026 — lots restés PROCESSING (worker tué pendant le traitement) : passés FAILED (« Échec technique », ce qui
    ne bloque plus le retrait ni un réimport du même fichier) et fichier remis dans incoming/<dossier> pour être retraité."""
    from datetime import timedelta

    from fuel_tracking.models import FuelImportBatch as B

    r = r or ensure_dirs()
    folder_of = {v: k for k, v in INCOMING.items()}
    recovered = []
    stale = B.objects.filter(status=B.Status.PROCESSING, received_at__lt=timezone.now() - timedelta(seconds=PROCESSING_MAX_S))
    for batch in stale:
        n = B.objects.filter(pk=batch.pk, status=B.Status.PROCESSING).update(
            status=B.Status.FAILED, processed_at=timezone.now(),
            status_message="Échec technique : traitement interrompu (worker arrêté) — fichier remis dans le dossier d'entrée.")
        if not n:
            continue
        name = Path(batch.file_name or "")
        folder = folder_of.get(batch.source_type)
        if folder and name.name:
            for cand in sorted((r / "processing").iterdir()):   # pas de glob : noms de fichiers avec [ ] ou *
                if cand.is_file() and cand.suffix == name.suffix and (cand.name == name.name or cand.stem.startswith(f"{name.stem}__")):
                    shutil.move(str(cand), _unique(r / "incoming" / folder / name.name))
                    break
        logger.warning("[stock_registry] lot #%s (%s) interrompu : passé en échec technique", batch.pk, batch.file_name)
        recovered.append(batch.pk)
    return recovered


def scan_incoming(user=None) -> list:
    """Traite tous les fichiers déposés dans incoming/* (ordre alphabétique)."""
    r = ensure_dirs()
    recover_stale_processing(r)
    batches = []
    try:
        for folder, source_type in INCOMING.items():
            for path in sorted((r / "incoming" / folder).iterdir()):
                if not path.is_file() or path.name.startswith((".", "~$")):
                    continue
                if path.suffix.lower() not in ACCEPTED_EXT:
                    logger.warning("[stock_registry] fichier ignoré (extension) : %s", path)
                    continue
                batches.append(process_bytes(path.read_bytes(), path.name, source_type, origin="FOLDER", user=user, src_path=path))
    finally:       # un fichier illisible n'empêche pas de compter les relevés déjà importés
        demander_chaine_comptable(batches)
    return batches


def relaunch(batch, reason: str, user=None):
    """Relance explicite et tracée d'un lot à partir de sa copie d'archive."""
    from fuel_tracking.services.stock_registry import log_correction

    if not reason or not reason.strip():
        raise ValueError("Motif de relance obligatoire.")
    src = Path(batch.archive_path or batch.stored_path or "")
    if not src.is_file():
        raise ValueError("Fichier archivé introuvable : relance impossible.")
    data = src.read_bytes()
    log_correction("BATCH", batch.pk, "RELAUNCH", reason, user=user, author_label=None if user else "système")
    nouveau = process_bytes(data, batch.file_name, batch.source_type, origin=batch.origin, user=user, relaunch_of=batch,
                            relaunch_reason=reason, src_path=None)
    demander_chaine_comptable([nouveau])
    return nouveau


def guard_months_to_recompute(batch) -> list[str]:
    """Mois (AAAA-MM) dont le bilan peut changer après l'import d'un fichier des sociétés de gardiennage : mois de chaque relevé
    ET mois précédent (un relevé du début de mois peut être la Date de Relevé Finale du bilan précédent), seulement à partir de
    FUEL_APP_STOCK_START (mois sans fichier de clôture) et avant le mois en cours."""
    from datetime import date

    from django.utils import timezone

    from fuel_tracking.models import FuelStockObservation as Obs
    from fuel_tracking.services import stock_period_balance as SB

    start = SB.cfg().get("app_stock_start")
    if batch is None or batch.source_type not in SB.GUARD_SOURCES or not start:
        return []
    today = timezone.localdate()
    cur = date(today.year, today.month, 1)
    first = date(start.year, start.month, 1)
    out = set()
    for d in Obs.objects.filter(batch=batch).dates("observation_datetime", "month"):
        m = date(d.year, d.month, 1)
        prev = date(m.year - 1, 12, 1) if m.month == 1 else date(m.year, m.month - 1, 1)
        out |= {x for x in (m, prev) if first <= x < cur}
    return sorted(x.strftime("%Y-%m") for x in out)

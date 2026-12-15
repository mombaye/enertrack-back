# fuel_tracking/services/stock_import_files.py
"""
Lecture et traitement des fichiers du registre stock (les lignes brutes sont chargées AVANT toute
interprétation — fuel_import_row.raw_payload — puis contrôlées une à une).

  LOLIFORCE / SCSS  : relevés des sociétés de gardiennage (une feuille par zone, blocs « SEMAINE n »
                      répétant l'en-tête). Colonnes : Site ID, Site Name, Catégorie, Zone, Ville, MARQUE GE,
                      TYPE DE GE, PUISSANCE GE, [CONTACT AGENT], Relevé en CM, Relevé en litres,
                      Compteur horaire (h), Date de relevé, Commentaires, Site gardé par.
                      → fuel_stock_observation (source LOLIFORCE / SCSS).
  CLOSING (.xlsb)   : feuille « Synthese conso fuel » — (1) affectation site → cuve (fuel_site_tank : forme, cotes,
                      capacité ; GE et capteurs conservés en brut) ; (2) stocks INITIAL et FINAL du mois (lecture par blocs,
                      en-têtes répétés) → fuel_stock_observation (source CLOSING, litres, total du site). Les mouvements du
                      Closing sont des totaux sans date : non importés (ils viennent d'ENOC).
  TANK_MODELS       : calculateur de Steve (onglet « Tank DB ») → bibliothèque fuel_tank_model.
  HISTORICAL_REFUELING : feuille « Suivi refueling … » → fuel_movement (historique) ; feuille « Coef cuve »
                      → propositions de cuves (À VALIDER) pour les sites sans cuve référencée.

Cellules de niveau : « 11 cm », « 16,5CM », « 100 L », « Cuve 1=7 Cuve 2=11 », « C1: 8cm / C2: 24cm »
(cuves explicitement numérotées) ; « 7 et 11 », « 50/19 » (plusieurs valeurs SANS numéro de cuve →
jamais attribuées automatiquement) ; « Pas de jauge », « illisible », « cadran »… → niveau absent ;
« 3 Bidons 20L » → unité non gérée. Une donnée absente reste NULL, jamais 0.
"""
from __future__ import annotations

import hashlib
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone

from django.utils import timezone

from fuel_tracking.services import stock_registry as R
from fuel_tracking.services import tank_conversion as TC

# ── Lecture générique xlsx / xlsb ─────────────────────────────────────────────


def iter_sheets(file_bytes: bytes, file_name: str, only: set[str] | None = None):
    """Itère (nom_feuille, lignes) — lignes = listes de valeurs ; xlsb via pyxlsb, sinon openpyxl."""
    if file_name.lower().endswith(".xlsb"):
        from pyxlsb import open_workbook

        with open_workbook(io.BytesIO(file_bytes)) as wb:
            for name in wb.sheets:
                if only and name.strip() not in only:
                    continue
                with wb.get_sheet(name) as sh:
                    yield name, ([c.v for c in row] for row in sh.rows())
        return
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    try:
        for ws in wb.worksheets:
            if only and ws.title.strip() not in only:
                continue
            yield ws.title, (list(r) for r in ws.iter_rows(values_only=True))
    finally:
        wb.close()


def _norm(h) -> str:
    return re.sub(r"\s+", " ", str(h or "")).strip().lower()


def _jsonable(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, float) and v != v:
        return None
    return v


def excel_serial_to_date(v) -> date | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not 30000 < f < 60000:
        return None
    return (datetime(1899, 12, 30) + timedelta(days=f)).date()


def parse_date(v) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, (int, float)):
        return excel_serial_to_date(v)
    s = str(v).strip()
    for fmt in ("%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%Y-%m-%d", "%d.%m.%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def as_utc_datetime(d: date) -> datetime:
    """Date métier (Africa/Dakar = UTC) → datetime aware à 00:00."""
    return datetime(d.year, d.month, d.day, tzinfo=dt_timezone.utc)


NUM_RE = re.compile(r"-?\d+(?:[.,]\d+)?")


def parse_number(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return None if v != v else float(v)
    s = str(v).strip().replace(" ", "").replace(" ", "")
    if not s:
        return None
    if re.fullmatch(r"-?\d+(?:[.,]\d+)?", s):
        return float(s.replace(",", "."))
    return None


def fingerprint(*parts) -> str:
    return hashlib.sha1("|".join("" if p is None else str(p) for p in parts).encode()).hexdigest()


# ── Cellules de niveau ────────────────────────────────────────────────────────

MISSING_WORDS = ("illisible", "cadran", "jauge", "panne", "inconnu", "vide", "enlev", "solaire", "pas de ge",
                 "non affich", "parvenu", "reservoir", "réservoir", "manom", "il ne peut", "affichage", "panel",
                 "ge hs", "hs")
TANK_LABEL_RE = re.compile(r"c(?:uve)?\s*\(?\s*(\d)\s*\)?\s*[:=]?\s*(-?\d+(?:[.,]\d+)?)\s*(cm|l)?", re.I)


@dataclass
class Reading:
    value: float | None
    unit: str | None
    tank_id: str | None
    raw: str
    position: int = 1


@dataclass
class CellParse:
    readings: list[Reading] = field(default_factory=list)
    messages: list[dict] = field(default_factory=list)
    error: dict | None = None


def parse_level_cell(v, default_unit: str) -> CellParse:
    """Interprète une cellule « Relevé en CM » (default_unit=CM) ou « Relevé en litres » (default_unit=L)."""
    out = CellParse()
    if v is None or (isinstance(v, str) and not v.strip()):
        return out
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        out.readings.append(Reading(float(v), default_unit, None, str(v)))
        return out
    if isinstance(v, (datetime, date)):
        out.error = {"code": "COLUMN_SHIFT", "message": f"Date trouvée dans la colonne de niveau ({v}) : colonnes décalées."}
        return out
    raw = str(v).strip()
    low = raw.lower()
    if "bidon" in low:
        out.error = {"code": "UNKNOWN_UNIT", "message": f"Relevé en bidons ({raw}) : unité non gérée pour un niveau de cuve."}
        return out
    labelled = TANK_LABEL_RE.findall(raw)
    if labelled:
        for tank, num, unit in labelled:
            u = {"cm": "CM", "l": "L"}.get(unit.lower(), default_unit) if unit else default_unit
            out.readings.append(Reading(float(num.replace(",", ".")), u, tank, raw))
        return out
    nums = NUM_RE.findall(raw)
    unit = default_unit
    if re.search(r"\d\s*(cm)\b", low):
        unit = "CM"
    elif re.search(r"\d\s*l(itres?)?\b", low):
        unit = "L"
    if not nums:
        if any(w in low for w in MISSING_WORDS) or re.fullmatch(r"[\W_]*", raw):
            out.error = {"code": "MISSING_LEVEL", "message": f"Niveau non relevé : « {raw} »."}
        else:
            out.error = {"code": "UNKNOWN_UNIT", "message": f"Valeur de niveau non interprétable : « {raw} »."}
        return out
    rest = NUM_RE.sub("", low)
    rest = re.sub(r"\b(cm|l|litres?)\b|[\s.…/:=et]+", "", rest)
    if rest:
        out.error = {"code": "UNKNOWN_UNIT", "message": f"Valeur de niveau non interprétable : « {raw} »."}
        return out
    if len(nums) > 1:
        for i, n in enumerate(nums, start=1):
            out.readings.append(Reading(float(n.replace(",", ".")), unit, None, raw, position=i))
        out.messages.append({"code": "MULTI_TANK_WITHOUT_ID",
                             "message": f"{len(nums)} valeurs sans numéro de cuve (« {raw} ») : aucune attribution automatique."})
        return out
    out.readings.append(Reading(float(nums[0].replace(",", ".")), unit, None, raw))
    return out


# ── Lots : résultat de ligne ──────────────────────────────────────────────────

@dataclass
class RowOutcome:
    status: str  # ACCEPTED / WARNING / REJECTED / PENDING
    messages: list[dict]
    duplicate: bool = False


def _row_status(messages, created_statuses, duplicate_only: bool) -> str:
    if duplicate_only:
        return "WARNING"
    if not created_statuses:
        return "REJECTED"
    if any(s == "PENDING" for s in created_statuses):
        return "PENDING"
    if all(s == "REJECTED" for s in created_statuses):
        return "REJECTED"
    if messages or any(s == "REJECTED" for s in created_statuses):
        return "WARNING"
    return "ACCEPTED"


GUARD_ALIASES = {"LOLIFORCE": "LOLIFORCE", "LOLI FORCE": "LOLIFORCE", "SCSS": "SCSS"}


# ── Loliforce / SCSS ─────────────────────────────────────────────────────────

GUARD_COLS = {
    "site id": "site_id", "site name": "site_name", "relevé en cm": "cm", "relevé en litres": "l",
    "compteur horaire (h)": "hour_meter", "date de relevé": "date", "commentaires": "comment",
    "site gardé par": "guard", "contact agent": "contact",
}


SKIPPED_GUARD_SHEETS = {
    "compile": "Feuille de compilation (valeurs recopiées des feuilles de zone, litres calculés hors référentiel cuves) : "
               "non importée pour éviter doublons et conversions non tracées.",
}


def iter_guard_rows(file_bytes: bytes, file_name: str, skipped: dict | None = None):
    """
    (feuille, n° ligne, dict brut, dict normalisé) pour chaque ligne de données. Chaque bloc « SEMAINE n »
    répète son en-tête, parfois SANS la colonne Site ID (seul Site Name est présent) : l'en-tête est relu
    à chaque bloc et les colonnes sont toujours lues par leur nom, jamais par leur position.
    """
    for sheet, rows in iter_sheets(file_bytes, file_name):
        key = sheet.strip().lower()
        if key in SKIPPED_GUARD_SHEETS:
            if skipped is not None:
                skipped[sheet] = SKIPPED_GUARD_SHEETS[key]
            continue
        header = None
        for n, row in enumerate(rows, start=1):
            normed = [_norm(v) for v in (row or [])]
            if "relevé en cm" in normed or "site id" in normed:
                header = normed
                continue
            if header is None or not row:
                continue
            first = row[0] if row else None
            if first is None or (isinstance(first, str) and (not first.strip() or first.strip().upper().startswith("SEMAINE"))):
                continue
            raw = {}
            for i, h in enumerate(header):
                if h and i < len(row) and h not in raw:
                    raw[h] = row[i]
            rec = {GUARD_COLS[h]: v for h, v in raw.items() if h in GUARD_COLS}
            if not rec.get("site_id") and not rec.get("site_name"):
                continue
            yield sheet, n, {k: _jsonable(v) for k, v in raw.items()}, rec


MONTHS_FR = {"janvier": 1, "février": 2, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6, "juillet": 7, "août": 8, "aout": 8,
             "septembre": 9, "octobre": 10, "novembre": 11, "décembre": 12, "decembre": 12}


def sheet_name_month(name: str) -> int | None:
    """Mois cité dans le nom d'une feuille (« Remonte carburant 20 septembre » → 9), None s'il n'y en a pas."""
    low = (name or "").lower()
    for word, num in MONTHS_FR.items():
        if re.search(rf"\b{word}\b", low):
            return num
    return None


def suspicious_sheets(dates_by_sheet: dict) -> list[dict]:
    """Feuilles dont le nom cite un mois différent du mois dominant des dates de relevé qu'elles contiennent."""
    from collections import Counter

    out = []
    for sheet, dates in dates_by_sheet.items():
        named = sheet_name_month(sheet)
        if named is None or not dates:
            continue
        month, n = Counter(d.month for d in dates).most_common(1)[0]
        if month != named:
            out.append({"feuille": sheet.strip(), "mois_dans_le_nom": named, "mois_des_dates": month, "lignes": len(dates),
                        "dates": [min(dates).isoformat(), max(dates).isoformat()],
                        "message": f"Le nom de la feuille cite le mois {named:02d} mais ses {len(dates)} relevés sont datés du mois {month:02d} "
                                   f"({min(dates):%d/%m/%Y} → {max(dates):%d/%m/%Y}) : nom de feuille ou dates à vérifier avec le prestataire."})
    return out


def process_guard_file(batch, file_bytes: bytes, file_name: str) -> dict:
    from fuel_tracking.models import FuelImportRow, FuelStockObservation

    provider = batch.source_type
    resolver = R.SiteResolver()
    today = timezone.now().date()
    skipped: dict = {}
    rows = list(iter_guard_rows(file_bytes, file_name, skipped))
    site_ids = {resolver.resolve(r[3].get("site_id")) or resolver.resolve_by_name(r[3].get("site_name")) for r in rows} - {None}
    tanks_by_site = R.site_tanks(site_ids)
    scopes = R.guard_scopes_by_site(site_ids)
    existing_ids = set(FuelStockObservation.objects.filter(source_type=provider, site_id__in=site_ids)
                       .values_list("source_event_id", flat=True))
    seen_in_file: set[str] = set()
    stats = {"observations_creees": 0, "doublons": 0, "codes": {}, "feuilles_ignorees": skipped, "dates_impossibles": []}
    dates_by_sheet: dict = {}
    touched_sites = set()

    for sheet, n, raw, rec in rows:
        if rec.get("cm") in (None, "") and rec.get("l") in (None, "") and rec.get("date") in (None, ""):
            stats["lignes_modele_vides_ignorees"] = stats.get("lignes_modele_vides_ignorees", 0) + 1  # modèle pré-rempli : ni date ni niveau
            continue
        messages: list[dict] = []
        if rec.get("site_id"):
            site_raw = str(rec.get("site_id")).strip()
            site_id = resolver.resolve(site_raw)
        else:
            site_raw = str(rec.get("site_name")).strip()
            site_id = resolver.resolve_by_name(site_raw)
            if site_id:
                messages.append({"code": "SITE_RESOLVED_BY_NAME",
                                 "message": f"Colonne Site ID absente de ce bloc : site retrouvé par son nom « {site_raw} » → {site_id}."})
        d = parse_date(rec.get("date"))
        row = FuelImportRow(batch=batch, sheet_name=sheet[:128], row_number=n, raw_payload=raw, site_id_raw=site_raw[:128],
                            site_id_resolved=site_id, event_datetime=as_utc_datetime(d) if d else None)

        def reject(code, message):
            messages.append({"code": code, "message": message})
            row.validation_status = "REJECTED"
            if code in ("FUTURE_DATE", "IMPLAUSIBLE_DATE"):
                stats["dates_impossibles"].append({"feuille": sheet, "ligne": n, "site": site_raw, "date": f"{d:%d/%m/%Y}", "code": code})

        if site_id is None:
            reject("UNKNOWN_SITE", f"Site « {site_raw} » absent de Gestion des sites"
                   + ("." if rec.get("site_id") else " (Site ID absent, nom introuvable ou ambigu)."))
        elif resolver.empty:
            messages.append({"code": "REFERENTIAL_EMPTY", "message": "Référentiel des sites vide : site non contrôlé."})
        if d is None:
            reject("MISSING_DATE", f"Date de relevé absente ou illisible ({rec.get('date')!r}).")
        elif d > today + timedelta(days=1):
            reject("FUTURE_DATE", f"Date de relevé dans le futur ({d:%d/%m/%Y}).")
        elif d.year < 2020:
            reject("IMPLAUSIBLE_DATE", f"Date de relevé invraisemblable ({d:%d/%m/%Y}).")

        if d is not None and row.validation_status != "REJECTED":
            dates_by_sheet.setdefault(sheet, []).append(d)
        cm = parse_level_cell(rec.get("cm"), "CM")
        lt = parse_level_cell(rec.get("l"), "L")
        hour_meter = parse_number(rec.get("hour_meter"))
        if isinstance(rec.get("hour_meter"), (datetime, date)):
            reject("COLUMN_SHIFT", "Date trouvée dans la colonne compteur horaire : colonnes décalées.")
        readings = lt.readings or cm.readings
        cm_with_l = None
        if lt.readings and cm.readings:
            if len(lt.readings) == 1 and len(cm.readings) == 1 and cm.readings[0].unit == "CM":
                cm_with_l = cm.readings[0].value
            messages.append({"code": "CM_AND_L", "message": f"Deux relevés saisis (cm : {rec.get('cm')} ; L : {rec.get('l')}) : "
                             "les deux valeurs sont conservées, les litres déclarés restent la valeur brute et l'écart avec "
                             "la conversion du niveau cm est calculé."})
        if d is not None and d < batch.received_at.date() - timedelta(days=7):
            messages.append({"code": "OLD_READING", "message": f"Relevé du {d:%d/%m/%Y}, plus de 7 jours avant la réception du fichier : conservé, signalé."})
        for p in (cm, lt):
            messages.extend(p.messages)
        if not readings:
            errors = [p.error for p in (cm, lt) if p.error]
            if errors:
                for e in errors:
                    reject(e["code"], e["message"])
            else:
                reject("MISSING_LEVEL", "Aucun niveau relevé (cm et litres vides).")

        guard_decl = GUARD_ALIASES.get(re.sub(r"\s+", " ", str(rec.get("guard") or "")).strip().upper())
        if rec.get("guard") and guard_decl and guard_decl != provider:
            messages.append({"code": "GUARD_DECLARED_MISMATCH", "message": f"Ligne déclarée « gardée par {rec.get('guard')} » dans un fichier {provider}."})

        created_statuses = []
        duplicate_only = False
        if row.validation_status != "REJECTED":
            row.validation_status = "PENDING"
            row.messages = messages
            row.row_fingerprint = fingerprint(provider, site_id, d, rec.get("cm"), rec.get("l"))
            row.save()
            dup_count = 0
            guard = R.guard_scope_status(site_id, provider, d, scopes)
            for rd in readings:
                event_id = "F:" + fingerprint(provider, site_id, d, rd.tank_id or f"#{rd.position}", rd.unit, rd.value)
                if event_id in existing_ids or event_id in seen_in_file:
                    dup_count += 1
                    continue
                seen_in_file.add(event_id)
                comment_parts = [str(rec.get("comment")).strip()] if rec.get("comment") and str(rec.get("comment")).strip() else []
                if lt.readings and cm.readings:
                    comment_parts.append(f"Relevé cm aussi saisi : {rec.get('cm')}")
                inp = R.ObservationInput(
                    source_type=provider, source_event_id=event_id, site_id=site_id, observation_datetime=as_utc_datetime(d),
                    level_raw=rd.raw, level_value=rd.value, level_unit=rd.unit, tank_id=rd.tank_id, hour_meter=hour_meter,
                    source_user=rec.get("contact"), source_reference=f"{file_name} · {sheet} · ligne {n}",
                    comment=" — ".join(comment_parts) or None, cm_value=cm_with_l if rd.unit == "L" else None,
                )
                obs, obs_msgs = R.build_observation(inp, tanks_by_site.get(site_id, []), guard)
                conflict = R.same_source_conflict(obs)
                if conflict:
                    inp.review_flags = [conflict]
                    obs, obs_msgs = R.build_observation(inp, tanks_by_site.get(site_id, []), guard)
                    obs_msgs.append(conflict)
                obs.batch = batch
                obs.import_row = row
                obs.save()
                touched_sites.add(site_id)
                stats["observations_creees"] += 1
                created_statuses.append(obs.validation_status)
                for m in obs_msgs:
                    if m not in messages:
                        messages.append(m)
            if dup_count and not created_statuses:
                duplicate_only = True
                messages.append({"code": "DUPLICATE_ALREADY_IMPORTED", "message": "Relevé déjà importé (doublon technique) : ignoré."})
                stats["doublons"] += 1
            row.validation_status = _row_status([m for m in messages if m["code"] not in ("REFERENTIAL_EMPTY",)],
                                                created_statuses, duplicate_only)
            row.messages = messages
            row.save(update_fields=["validation_status", "messages"])
        else:
            row.messages = messages
            row.row_fingerprint = fingerprint(provider, site_id or site_raw, d, rec.get("cm"), rec.get("l"))
            row.save()
        _count(stats, messages)

    stats["conflits_gardiennage_repasses_a_valider"] = R.apply_guard_conflicts(touched_sites)
    stats["feuilles_suspectes"] = suspicious_sheets(dates_by_sheet)
    return stats


# ── Historique refueling ─────────────────────────────────────────────────────

REFUEL_COLS = {
    "n° ticket fms": "ticket", "site id": "site_id", "retrait": "direction", "source": "source",
    "date de la demande": "date", "responsable": "responsable", "source site id/dépôt- id destination": "counterpart",
    "qtt initiale mesurée sur site (l)": "init_l", "qtt initiale mesurée sur site (cm)": "init_cm",
    "quantité demandée (l)": "requested", "qtt finale mesurée sur sites (l)": "final_l",
    "qtt finale mesurée sur sites (cm)": "final_cm", "compteur horaire derniére refueling (h)": "hm_before",
    "compteur horaire actuel (h)": "hm_after", "cuve": "cuve", "motif transfert": "motif", "validé par": "validator",
    "statut": "status", "commentaire": "comment",
}


def movement_type_for(source: str | None, direction: str | None) -> str | None:
    src = (source or "").strip().upper()
    add = (direction or "").strip().lower().startswith("ajout")
    withdraw = (direction or "").strip().lower().startswith("retrait")
    if src == "EYDON" and add:
        return "DELIVERY_EYDON"
    if src == "TOTAL" and add:
        return "DELIVERY_TOTAL_CARD"
    if src == "PONCTION":
        return "TRANSFER_IN" if add else "TRANSFER_OUT" if withdraw else None
    if withdraw:
        return "WITHDRAWAL"
    return None


REFUEL_RULE = "Fichier refueling : source × sens × statut (v1)"


def category_for(mtype: str | None, src_status: str | None) -> str:
    """Classification d'une ligne d'historique refueling (mêmes catégories que ENOC)."""
    if mtype is None:
        return "INCONNU"
    if mtype == "DELIVERY_TOTAL_CARD":
        return "CARTE_TOTAL"
    if mtype == "DELIVERY_EYDON":
        return "LIVRAISON_CONFIRMEE" if (src_status or "").lower() == "soldé" else "DEMANDE_LIVRAISON"
    return {"TRANSFER_IN": "TRANSFERT_ENTRANT", "TRANSFER_OUT": "TRANSFERT_SORTANT", "WITHDRAWAL": "RETRAIT"}.get(mtype, "INCONNU")


def _level_raw(l_val, cm_val) -> str | None:
    parts = []
    if l_val not in (None, ""):
        parts.append(f"{l_val} L")
    if cm_val not in (None, ""):
        parts.append(f"{cm_val} cm")
    return " / ".join(parts) or None


def process_refueling_file(batch, file_bytes: bytes, file_name: str) -> dict:
    from fuel_tracking.models import FuelMovement
    from fuel_tracking.services.stock_tanks import apply_plate_evidence

    resolver = R.SiteResolver()
    existing = set(FuelMovement.objects.filter(source_type="HISTORICAL_REFUELING").values_list("source_event_id", flat=True))
    stats = {"mouvements_crees": 0, "doublons": 0, "cuves_proposees": 0, "codes": {}}
    plate_evidence: dict[str, list] = {}
    for sheet, rows in iter_sheets(file_bytes, file_name):
        title = sheet.strip().lower()
        if title.startswith("suivi refueling"):
            _process_refuel_sheet(batch, sheet, rows, resolver, existing, stats, file_name, plate_evidence)
        elif title == "coef cuve":
            stats["cuves_proposees"] += _process_tank_sheet(batch, sheet, rows, resolver, stats, only_new_sites=True)
    apply_plate_evidence(batch, plate_evidence, stats)
    return stats


def _process_refuel_sheet(batch, sheet, rows, resolver, existing, stats, file_name, plate_evidence):
    from fuel_tracking.models import FuelImportRow, FuelMovement
    from fuel_tracking.services.stock_tanks import plate_from_cuve_cell

    header = None
    for n, row in enumerate(rows, start=1):
        if header is None:
            if row and any(_norm(v) == "n° ticket fms" for v in row):
                header = [_norm(v) for v in row]
            continue
        if not row or len(row) < 2 or not row[1]:
            continue
        raw = {}
        for i, h in enumerate(header):
            if h and i < len(row) and h not in raw:
                raw[h] = row[i]
        rec = {REFUEL_COLS[h]: v for h, v in raw.items() if h in REFUEL_COLS}
        messages = []
        site_raw = str(rec.get("site_id")).strip()
        site_id = resolver.resolve(site_raw)
        d = parse_date(rec.get("date"))
        ir = FuelImportRow(batch=batch, sheet_name=sheet[:128], row_number=n, raw_payload={k: _jsonable(v) for k, v in raw.items()},
                           site_id_raw=site_raw[:128], site_id_resolved=site_id, event_datetime=as_utc_datetime(d) if d else None)
        rejected = False
        if site_id is None:
            messages.append({"code": "UNKNOWN_SITE", "message": f"Site « {site_raw} » absent de Gestion des sites."})
            rejected = True
        if d is None:
            messages.append({"code": "MISSING_DATE", "message": "Date de la demande absente."})
            rejected = True
        mtype = movement_type_for(rec.get("source"), rec.get("direction"))
        if mtype is None:
            messages.append({"code": "MISSING_MOVEMENT_TYPE", "message": f"Type de mouvement indéterminé (source {rec.get('source')!r}, sens {rec.get('direction')!r})."})
        requested = parse_number(rec.get("requested"))
        ticket = rec.get("ticket")
        ticket = str(int(ticket)) if isinstance(ticket, float) and ticket.is_integer() else (str(ticket).strip() if ticket else None)
        if site_id:
            plate = plate_from_cuve_cell(rec.get("cuve"))
            if plate:
                plate_evidence.setdefault(site_id, []).append((plate, f"{file_name} · {sheet} · ligne {n}"))
        if rejected:
            ir.validation_status = "REJECTED"
            ir.messages = messages
            ir.save()
            _count(stats, messages)
            continue
        event_id = (f"T:{ticket}:{site_id}:{mtype}" if ticket
                    else "F:" + fingerprint(site_id, d, rec.get("source"), rec.get("direction"), requested, rec.get("responsable")))
        ir.row_fingerprint = fingerprint(event_id)
        if event_id in existing:
            messages.append({"code": "DUPLICATE_ALREADY_IMPORTED", "message": "Mouvement déjà importé (doublon technique) : ignoré."})
            ir.validation_status = "WARNING"
            ir.messages = messages
            ir.save()
            stats["doublons"] += 1
            _count(stats, messages)
            continue
        existing.add(event_id)
        alerts = list(messages)
        src_status = (str(rec.get("status")).strip() if rec.get("status") else None)
        category = category_for(mtype, src_status)
        if mtype in ("DELIVERY_EYDON", "DELIVERY_TOTAL_CARD", "ADD"):
            if not ticket:
                alerts.append({"code": "DELIVERY_WITHOUT_TICKET", "message": "Livraison sans ticket FMS."})
            alerts.append({"code": "DELIVERY_WITHOUT_PROOF", "message": "Aucune preuve (photo / bon) dans le fichier historique."})
        if category == "CARTE_TOTAL":
            alerts.append({"code": "TOTAL_CARD", "message": "Carte Total : information de contrôle, jamais une livraison automatique."})
        if (src_status or "").lower() != "soldé":
            alerts.append({"code": "DELIVERY_REQUESTED_ONLY", "message": f"Demande non soldée (statut {src_status or 'vide'}) : quantité demandée seulement."})
        alerts.append({"code": "QUANTITY_NOT_DECLARED", "message": "Seule la quantité demandée est connue : quantité réalisée non déclarée (laissée vide)."})
        if requested is None:
            alerts.append({"code": "MOVEMENT_WITHOUT_QUANTITY", "message": "Mouvement sans quantité."})
        comment = " — ".join(str(x).strip() for x in (rec.get("motif"), rec.get("comment"),
                                                      f"Validé par {rec.get('validator')}" if rec.get("validator") else None,
                                                      f"Cuve : {rec.get('cuve')}" if rec.get("cuve") not in (None, "") else None) if x)
        ir.validation_status = "WARNING"
        ir.messages = alerts
        ir.save()
        FuelMovement.objects.create(
            source_type="HISTORICAL_REFUELING", source_event_id=event_id[:128], batch=batch, import_row=ir, site_id=site_id,
            counterpart_site_id=(str(rec.get("counterpart")).strip()[:64] if rec.get("counterpart") else None),
            movement_type=mtype, movement_datetime=as_utc_datetime(d), requested_quantity_l=TC.to_decimal(requested),
            quantity_l=None, level_before_raw=_level_raw(rec.get("init_l"), rec.get("init_cm")),
            level_after_raw=_level_raw(rec.get("final_l"), rec.get("final_cm")),
            hour_meter_before=TC.to_decimal(parse_number(rec.get("hm_before"))),
            hour_meter_after=TC.to_decimal(parse_number(rec.get("hm_after"))),
            supplier=("EYDON" if mtype == "DELIVERY_EYDON" else "TOTAL" if mtype == "DELIVERY_TOTAL_CARD" else None),
            ticket_reference=ticket, source_user=(str(rec.get("responsable"))[:255] if rec.get("responsable") else None),
            source_status=src_status, status="CLOSED" if (src_status or "").lower() == "soldé" else "DECLARED",
            alerts=alerts, comment=comment or None, raw_operation_type=f"{rec.get('source') or '—'} / {rec.get('direction') or '—'}"[:128],
            source_category=category, mapping_rule=REFUEL_RULE, retained_in_stock=False,
        )
        stats["mouvements_crees"] += 1
        _count(stats, alerts)


def _count(stats, messages):
    for m in messages:
        stats["codes"][m["code"]] = stats["codes"].get(m["code"], 0) + 1


# ── Affectation site → cuve (Closing, Coef cuve) ─────────────────────────────
# Le Closing donne forme + cotes (m) + capacité RECALCULÉE depuis les cotes (fonds plats) : la cuve est
# reprise en famille du calculateur (cotes en cm, profil de fond « plat », celui du calcul Closing) ;
# la capacité recalculée n'est jamais prise pour une capacité de plaque.

SHAPES = {
    "cuve cylindrique horizontale": TC.HORIZONTAL_CYLINDER,
    "cuve cylindrique verticale": TC.VERTICAL_CYLINDER,
    "cuve parallélépipédique": TC.RECTANGULAR,
    "cuve cylindrique ellyptique horizontale": TC.HORIZONTAL_ELLIPTICAL,
    "cuve cylindrique elliptique horizontale": TC.HORIZONTAL_ELLIPTICAL,
}
TANK_COLS = {
    "id du site": "site_id", "forme géométrique cuve": "shape", "longueur [m]": "length", "largeur [m]": "width",
    "hauteur [m]": "height", "diamètre [m]": "diameter", "capacité cuve (l)": "capacity",
}
CLOSING_EXTRA = ("nom du site", "site name", "nombre de ge installé [ex: 1,2,3 …]", "marque ge installé #1", "type de ge #1",
                 "puissance prp (kva) #1", "fuel sensor fonctionnel et visible sur gfms [oui/non]")


def process_closing_file(batch, file_bytes: bytes, file_name: str) -> dict:
    """
    Import Closing complet :
    1. Feuille « Synthese conso fuel »  → cuves + stocks initial/final (FuelStockObservation, source CLOSING).
    2. Feuille « NR analyse variation conso fuel » → targets mensuels (FuelSiteTarget), si présente.
       Un import Closing peut donc remplacer un import TARGET_FUEL séparé.
    """
    resolver = R.SiteResolver()
    stats = {"cuves_creees": 0, "cuves_mises_a_jour": 0, "statuts": {}, "codes": {}}
    found = False
    for sheet, rows in iter_sheets(file_bytes, file_name, only={"Synthese conso fuel"}):
        found = True
        _process_tank_sheet(batch, sheet, rows, resolver, stats, only_new_sites=False)
    if not found:
        # Fichier « Output App Fuel » (feuille « Output ») : clôture consolidée après la campagne terrain — même rôle que le Closing.
        from fuel_tracking.services import output_app_fuel as OAF

        for _sheet, rows in iter_sheets(file_bytes, file_name, only={OAF.SHEET}):
            rows = list(rows)  # lu deux fois (détection de l'en-tête puis lecture)
            if OAF.find_header(rows)[0] is not None:
                stats["stocks_closing"] = OAF.process_output_file(batch, rows, file_name, resolver, R.site_tanks)
                return stats
        raise ValueError("Feuille « Synthese conso fuel » (Closing) ou « Output » (Output App Fuel) introuvable : fichier de clôture non reconnu.")
    stats["stocks_closing"] = _process_closing_stocks(batch, file_bytes, file_name, resolver)

    # Import du target depuis l'onglet dédié du même fichier Closing, si présent.
    # Pas d'erreur si l'onglet est absent : certains Closings anciens ne l'ont pas.
    try:
        from fuel_tracking.services import fuel_target as FT
        stats["targets_closing"] = FT.process_target_file(batch, file_bytes, file_name)
    except ValueError as exc:
        # Onglet absent → information seulement, pas un échec de l'import Closing
        stats["targets_closing"] = {"skipped": True, "reason": str(exc)}

    # Abaque CPH depuis l'onglet « GENSET DB » du même Closing (courbes par modèle de GE + correspondance avec
    # l'inventaire des sites). Onglet absent → information seulement, jamais un échec de l'import Closing.
    try:
        from fuel_tracking.services import genset_db_import as GDB
        stats["abaque_genset_db"] = GDB.import_from_closing(file_bytes, file_name)
    except ValueError as exc:
        stats["abaque_genset_db"] = {"skipped": True, "reason": str(exc)}

    return stats


SITE_TOTAL = "SITE"  # tank_id d'un stock Closing : total du site (toutes cuves), jamais attribué à une cuve


def _process_closing_stocks(batch, file_bytes: bytes, file_name: str, resolver) -> dict:
    """
    Stocks INITIAL et FINAL du Closing mensuel (feuille de synthèse, lecture par blocs) → fuel_stock_observation (source CLOSING, litres).
    Règles : site reconnu, date plausible, stock lu ; un stock 0 n'est importé que si le site a au moins un GE ou un stock > 0 à l'autre borne (sinon : site sans
    carburant, pas un 0 L mesuré) ; les sites dont la formule du Closing est incohérente sont importés À VALIDER (jamais certifiables seuls).
    Les mouvements du Closing sont des totaux sans date : ils ne sont pas importés (les mouvements viennent d'ENOC).
    """
    from fuel_tracking.models import FuelStockObservation as Obs
    from fuel_tracking.services.stock_file_analysis import CLOSING_SHEET, closing_formula, closing_stock_rows, plausible

    stats = {"stocks_importes": 0, "doublons": 0, "sites_inconnus": 0, "sans_carburant_ignores": 0, "dates_invraisemblables": 0,
             "formule_incoherente_a_valider": 0, "capacite_depassee_a_valider": 0}
    from fuel_tracking.services.closing_kpis import parse_kpis

    data = []
    for _name, rows in iter_sheets(file_bytes, file_name, only={CLOSING_SHEET}):
        rows = list(rows)
        data, _diag = closing_stock_rows(rows)
        stats["kpis_closing"] = parse_kpis(rows)   # bloc de KPI de l'en-tête, tel quel (mois de référence)
    site_ids = {resolver.resolve(r["site"]) for r in data} - {None}
    # target fuel mensuel du site (onglet « Akt Inv. Senegal ») : contexte de la ligne, 2ᵉ source du bloc « Vs TARGET »
    from fuel_tracking.services import closing_targets as CT

    targets = CT.closing_file_targets(file_bytes, file_name)
    stats["targets_akt"] = sum(1 for v in targets.values() if v is not None)
    tanks = R.site_tanks(site_ids)
    existing = dict(Obs.objects.filter(source_type="CLOSING", site_id__in=site_ids).values_list("source_event_id", "pk"))
    for r in data:
        site_id = resolver.resolve(r["site"])
        if site_id is None:
            stats["sites_inconnus"] += 1
            continue
        _calc, _ref, coherent = closing_formula(r)
        for kind, value, d in (("initial", r["stock_initial_l"], r["date_initiale"]), ("final", r["stock_final_l"], r["date_finale"])):
            if value is None or d is None:
                continue
            if not plausible(d):
                stats["dates_invraisemblables"] += 1
                continue
            # un mouvement ou une conso non nuls au Closing = site avec carburant (ligne du fichier à reprendre telle quelle)
            has_fuel = (r["nb_ge"] or 0) >= 1 or (r["stock_initial_l"] or 0) > 0 or (r["stock_final_l"] or 0) > 0 \
                or any(r[k] for k in ("livre_l", "rajout_retrait_l", "vole_l", "vidange_l", "conso_closing_l"))
            if value <= 0 and not has_fuel:
                stats["sans_carburant_ignores"] += 1  # site sans GE ni stock sur toute la période : pas de carburant, pas un 0 L mesuré
                continue
            event_id = "CL:" + fingerprint("CLOSING", site_id, d, kind, value)
            context = {"type": "closing_periode", "periode": [r["date_initiale"].isoformat(), r["date_finale"].isoformat()],
                       "livre_l": r["livre_l"], "rajout_retrait_l": r["rajout_retrait_l"], "vole_l": r["vole_l"], "vidange_l": r["vidange_l"],
                       "conso_closing_l": _ref, "formule_coherente": coherent,
                       "compteur_terrain_initial_h": r.get("compteur_terrain_initial_h"),
                       "stock_terrain_final_l": r.get("stock_terrain_final_l"), "compteur_terrain_final_h": r.get("compteur_terrain_final_h"),
                       "stock_initial_l": r["stock_initial_l"], "stock_final_l": r["stock_final_l"], "ligne": r["ligne"],
                       "fabricant_ge": r.get("fabricant_ge"), "type_ge": r.get("type_ge"),
                       "batterie_ah": r.get("batterie_ah"), "load_ac_closing_w": r.get("load_ac_closing_w"),
                       "load_dc_closing_w": r.get("load_dc_closing_w"),
                       **CT.target_context(targets, r["site"], site_id)}
            if event_id in existing:
                Obs.objects.filter(pk=existing[event_id]).update(source_context=context)  # complète le contexte d'un stock déjà importé
                stats["doublons"] += 1
                continue
            existing[event_id] = None
            flags = []
            if coherent is False:
                flags.append(R.flag("CLOSING_FORMULE_INCOHERENTE", f"Formule du Closing incohérente pour ce site (calcul {_calc:.0f} L ≠ consommation "
                                                                    f"du Closing {_ref:.0f} L) : stock à valider."))
                stats["formule_incoherente_a_valider"] += 1
            inp = R.ObservationInput(
                source_type="CLOSING", source_event_id=event_id, site_id=site_id, observation_datetime=as_utc_datetime(d),
                level_raw=f"{value:g} L (Closing, stock {kind})", level_value=value, level_unit="L", tank_id=None, source_user="Closing mensuel",
                source_reference=f"{file_name} · {CLOSING_SHEET} · ligne {r['ligne']}",
                comment=f"Stock {kind} du Closing mensuel (qtité laissée à la date du relevé).", review_flags=flags)
            obs, _msgs = R.build_observation(inp, [], None)  # litres natifs : pas de conversion de cuve
            obs.tank_id = SITE_TOTAL
            obs.source_context = context
            blocking = {"CAPACITY_NOT_VALIDATED", "NO_VALIDATED_TANK", "MULTI_TANK_WITHOUT_ID"}
            if obs.validation_status == Obs.ValidationStatus.PENDING and not flags and set(obs.issue_codes or []) <= blocking:
                obs.validation_status = Obs.ValidationStatus.VALIDATED
                obs.issue_codes = []
                obs.validation_reason = "Stock du Closing mensuel (document de clôture) : litres natifs, capacité contrôlée sur le total du site si connue."
            caps = [t.check_capacity_l() for t in tanks.get(site_id, []) if t.validated]
            total_cap = sum(c for c in caps if c) if caps and all(caps) else None
            if total_cap and value > total_cap * 1.05:
                obs.validation_status = Obs.ValidationStatus.PENDING
                obs.issue_codes = list(dict.fromkeys((obs.issue_codes or []) + ["OVER_CAPACITY"]))
                obs.validation_reason = f"{value:.0f} L > capacité totale des cuves validées ({total_cap:.0f} L) : à vérifier."
                stats["capacite_depassee_a_valider"] += 1
            obs.batch = batch
            obs.save()
            stats["stocks_importes"] += 1
    return stats


def _dim(v):
    n = parse_number(v)
    return n if n is not None and n > 0 else None


def _cm(v):
    return None if v is None else round(v * 100, 3)


def tank_fields_from_meters(shape, length, width, height, diameter) -> dict:
    fam = TC.SHAPE_TO_FAMILY.get(shape)
    d = {"shape": shape, "shape_family": fam, "length_m": length, "width_m": width, "height_m": height, "diameter_m": diameter,
         "bottom_profile": "plat", "top_profile": "plat", "dimension_1_cm": None, "dimension_2_cm": None, "dimension_3_cm": None}
    if fam == "h-circ":
        d["dimension_1_cm"], d["dimension_3_cm"] = _cm(diameter), _cm(length)
    elif fam == "v-cyl":
        d["dimension_1_cm"], d["dimension_2_cm"] = _cm(diameter), _cm(height)
    elif fam:
        d["dimension_1_cm"], d["dimension_2_cm"], d["dimension_3_cm"] = _cm(width), _cm(height), _cm(length)
    return d


def _process_tank_sheet(batch, sheet, rows, resolver, stats, only_new_sites: bool) -> int:
    from fuel_tracking.models import FuelImportRow, FuelTankMaster
    from fuel_tracking.services.stock_tanks import assess_closing_tank, is_derived_capacity, library_models, propose_model

    header = None
    per_site_count: dict[str, int] = {}
    pending_rows = []
    for n, row in enumerate(rows, start=1):
        if header is None:
            if n > 40:
                break
            normed = [_norm(v) for v in (row or [])]
            if "id du site" in normed and "forme géométrique cuve" in normed:
                header = normed
            continue
        if not row:
            continue
        raw = {}
        for i, h in enumerate(header):
            if h and i < len(row) and h not in raw:
                raw[h] = row[i]
        rec = {TANK_COLS[h]: v for h, v in raw.items() if h in TANK_COLS}
        if not rec.get("site_id") or not isinstance(rec.get("site_id"), str) or "_" not in rec["site_id"]:
            continue
        pending_rows.append((n, raw, rec))
        sid = rec["site_id"].strip().upper()
        if rec.get("shape"):
            per_site_count[sid] = per_site_count.get(sid, 0) + 1

    models = library_models()
    created = 0
    order: dict[str, int] = {}
    existing_sites = set(FuelTankMaster.objects.values_list("site_id", flat=True))
    for n, raw, rec in pending_rows:
        keep = {k: _jsonable(v) for k, v in raw.items() if k in TANK_COLS or k in CLOSING_EXTRA}
        site_raw = rec["site_id"].strip()
        site_id = resolver.resolve(site_raw)
        messages = []
        ir = FuelImportRow(batch=batch, sheet_name=sheet[:128], row_number=n, raw_payload=keep, site_id_raw=site_raw[:128],
                           site_id_resolved=site_id)
        shape_label = _norm(rec.get("shape"))
        if site_id is None:
            messages.append({"code": "UNKNOWN_SITE", "message": f"Site « {site_raw} » absent de Gestion des sites."})
            ir.validation_status = "REJECTED"
        elif not shape_label:
            messages.append({"code": "NO_TANK_INFO", "message": "Aucune forme / dimension de cuve sur cette ligne."})
            ir.validation_status = "ACCEPTED"
        elif shape_label not in SHAPES:
            messages.append({"code": "UNKNOWN_SHAPE", "message": f"Forme de cuve inconnue : « {rec.get('shape')} »."})
            ir.validation_status = "REJECTED"
        else:
            order[site_id] = order.get(site_id, 0) + 1
            tank_id = str(order[site_id])
            n_tanks = per_site_count.get(site_raw.upper(), 0)
            multi = n_tanks > 1
            fields = tank_fields_from_meters(SHAPES[shape_label], _dim(rec.get("length")), _dim(rec.get("width")),
                                             _dim(rec.get("height")), _dim(rec.get("diameter")))
            declared = _dim(rec.get("capacity"))
            spec = TC.TankSpec(site_id, tank_id, family=fields["shape_family"], d1=fields["dimension_1_cm"],
                               d2=fields["dimension_2_cm"], d3=fields["dimension_3_cm"], declared_capacity_l=declared)
            geo = spec.geometric_capacity_l()
            if geo is None:
                messages.append({"code": "MISSING_DIMENSIONS", "message": "Cotes incomplètes pour la forme : calcul géométrique impossible."})
            if declared is None:
                messages.append({"code": "MISSING_CAPACITY", "message": "Capacité absente du fichier" + (f" (géométrie : {geo:.0f} L)." if geo else ".")})
            elif geo and is_derived_capacity(declared, geo):
                messages.append({"code": "CAPACITY_DERIVED", "message": f"Capacité {declared:.0f} L recalculée depuis les cotes (fonds plats) : ce n'est pas une capacité de plaque."})
            elif geo and abs(geo - declared) > 0.05 * declared:
                messages.append({"code": "CAPACITY_GEOMETRY_MISMATCH", "message": f"Capacité {declared:.0f} L ≠ géométrie {geo:.0f} L."})
            if multi:
                messages.append({"code": "TANK_ORDER_TO_CONFIRM", "message": f"{n_tanks} cuves pour ce site sans identifiant : numérotation provisoire {tank_id} selon l'ordre du fichier."})
            if batch.source_type == "CLOSING":
                status, why = assess_closing_tank(spec, declared, multi)
            else:
                status, why = R.tank_status_for(spec, n_tanks)
                if status == "PROPOSEE" and not multi:
                    why = "Cotes du fichier refueling (Coef cuve) : à confirmer."
                if multi:
                    status, why = "PLUSIEURS_CUVES_A_IDENTIFIER", "Plusieurs cuves mentionnées pour ce site sans identifiant."
            model, mwhy = propose_model(spec, models)
            values = {**fields, "capacity_l": declared, "number_of_tanks_on_site": n_tanks or None, "source_file": batch.file_name[:255],
                      "source_sheet": sheet[:128], "source_row": n, "validation_status": status, "validation_reason": why}
            if declared and geo and not is_derived_capacity(declared, geo):
                values["capacity_plate_l"] = declared
                values["capacity_plate_source"] = f"{batch.source_type} {batch.file_name} · {sheet} · ligne {n}"
            if model is not None:
                values["tank_model"], values["model_match_status"] = model, "PROPOSED"
                messages.append({"code": "MODEL_PROPOSED", "message": mwhy})
            messages.append({"code": f"TANK_{status}", "message": why})
            if only_new_sites and site_id in existing_sites:
                messages.append({"code": "TANK_ALREADY_REFERENCED", "message": "Cuve(s) déjà référencée(s) pour ce site : proposition non appliquée."})
                ir.validation_status = "WARNING"
            else:
                ir.validation_status = "ACCEPTED" if status == "VALIDEE" else "PENDING"
                ir.save()
                outcome = _upsert_tank(batch, site_id, tank_id, values, messages)
                stats["statuts"] = stats.get("statuts", {})
                stats["statuts"][status] = stats["statuts"].get(status, 0) + 1
                if outcome == "created":
                    created += 1
                    stats["cuves_creees"] = stats.get("cuves_creees", 0) + 1
                elif outcome == "updated":
                    stats["cuves_mises_a_jour"] = stats.get("cuves_mises_a_jour", 0) + 1
                if outcome == "differs_validated":
                    ir.validation_status = "WARNING"
        ir.messages = messages
        ir.save()
        _count(stats, messages)
    return created


GEOMETRY_FIELDS = ("shape", "shape_family", "dimension_1_cm", "dimension_2_cm", "dimension_3_cm", "length_m", "width_m",
                   "height_m", "diameter_m", "capacity_l", "capacity_plate_l")
BASE_CUVES_EXTRA = ("bottom_z_cm", "top_z_cm", "capacity_plate_source")


def _same(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    try:
        return abs(float(a) - float(b)) < 1e-6
    except (TypeError, ValueError):
        return str(a) == str(b)


def _upsert_tank(batch, site_id, tank_id, values, messages) -> str:
    from fuel_tracking.models import FuelTankMaster

    tank = FuelTankMaster.objects.filter(site_id=site_id, tank_id=tank_id).first()
    label = f"import #{batch.pk} ({batch.source_type})"
    if tank is None:
        tank = FuelTankMaster.objects.create(site_id=site_id, tank_id=tank_id, source_type=batch.source_type, source_batch=batch,
                                             comment=f"Cuve issue de {batch.source_type}.", **values)
        R.log_correction("TANK", tank.pk, "CREATE", f"Création depuis {label} — {values['validation_reason']}", site_id=site_id,
                         new=values["validation_status"], author_label=label)
        return "created"
    ref = batch.source_type == "BASE_CUVES"   # dernier fichier Base cuves : fait foi, valeurs vides comprises (décision 15/12/2026)
    if ref:
        changes = {k: v for k, v in values.items() if k in GEOMETRY_FIELDS + BASE_CUVES_EXTRA
                   and not _same(getattr(tank, k), v)}
    else:
        changes = {k: v for k, v in values.items() if k in GEOMETRY_FIELDS and v is not None and not _same(getattr(tank, k), v)}
    human = tank.validated_by_id is not None
    if human or (not ref and (tank.source_type == "BASE_CUVES"
                              or (tank.validation_status in ("VALIDEE", "REJETEE") and tank.source_type != batch.source_type))):
        if changes:
            why = ("cuve du fichier Base cuves conservée" if tank.source_type == "BASE_CUVES" and not human
                   else "Valeurs différentes de la cuve validée : cuve inchangée")
            messages.append({"code": "TANK_DIFFERS_FROM_VALIDATED",
                             "message": why[0].upper() + why[1:] + " ("
                                        + ", ".join(f"{k} {getattr(tank, k)} → {v}" for k, v in changes.items()) + ")."})
            return "differs_validated"
        return "unchanged"
    status_change = values["validation_status"] != tank.validation_status
    # Le Closing (puis le fichier Base cuves, au-dessus) est le référentiel des cuves : il reprend une cuve venue d'une autre
    # source ; sinon la réévaluation lui réappliquerait la règle de l'ancienne source.
    takeover = batch.source_type in ("CLOSING", "BASE_CUVES") and tank.source_type != batch.source_type
    reactivate = ref and not tank.active
    model_change = ref and values.get("tank_model") is not None and tank.tank_model_id != values["tank_model"].pk
    if not changes and not status_change and not takeover and not reactivate and not model_change:
        return "unchanged"
    if takeover:
        R.log_correction("TANK", tank.pk, "SYSTEM", f"Cuve reprise par le référentiel {batch.source_type} ({label})", site_id=site_id,
                         field="source_type", old=tank.source_type, new=batch.source_type, author_label=label)
        tank.source_type = batch.source_type
    if reactivate:
        R.log_correction("TANK", tank.pk, "SYSTEM", f"Cuve de nouveau décrite ({label}) : réactivée", site_id=site_id,
                         field="active", old=False, new=True, author_label=label)
        tank.active = True
    if model_change:
        R.log_correction("TANK", tank.pk, "CORRECT", f"Réf. modèle du fichier ({label})", site_id=site_id, field="tank_model",
                         old=tank.tank_model.tank_model_id if tank.tank_model_id else None, new=values["tank_model"].tank_model_id,
                         author_label=label)
        tank.tank_model, tank.model_match_status = values["tank_model"], "PROPOSED"
    for k, v in changes.items():
        R.log_correction("TANK", tank.pk, "CORRECT", f"Mise à jour depuis {label}", site_id=site_id, field=k,
                         old=getattr(tank, k), new=v, author_label=label)
        setattr(tank, k, v)
    if status_change:
        R.log_correction("TANK", tank.pk, "SYSTEM", values["validation_reason"], site_id=site_id, field="validation_status",
                         old=tank.validation_status, new=values["validation_status"], author_label=label)
    for k in ("validation_status", "validation_reason", "source_file", "source_sheet", "source_row", "number_of_tanks_on_site",
              "bottom_profile", "top_profile"):
        setattr(tank, k, values.get(k))
    if values.get("tank_model") is not None and tank.tank_model_id is None:
        tank.tank_model, tank.model_match_status = values["tank_model"], "PROPOSED"
    tank.source_batch = batch
    tank.save()
    return "updated"


def _process_tank_models(batch, file_bytes: bytes, file_name: str) -> dict:
    from fuel_tracking.services.stock_tanks import process_tank_models_file

    return process_tank_models_file(batch, file_bytes, file_name)


def _process_target(batch, file_bytes: bytes, file_name: str) -> dict:
    from fuel_tracking.services import fuel_target

    return fuel_target.process_target_file(batch, file_bytes, file_name)


def _process_terrain(batch, file_bytes: bytes, file_name: str) -> dict:
    from fuel_tracking.services import terrain_monthly

    return terrain_monthly.process_terrain_file(batch, file_bytes, file_name)


PROCESSORS = {
    "TERRAIN_MENSUEL": _process_terrain,
    "TARGET_FUEL": _process_target,
    "LOLIFORCE": process_guard_file,
    "SCSS": process_guard_file,
    "CLOSING": process_closing_file,
    "HISTORICAL_REFUELING": process_refueling_file,
    "TANK_MODELS": _process_tank_models,
    "FIABILITE_CAPTEURS": lambda batch, data, name: __import__("fuel_tracking.services.fiabilite_capteurs", fromlist=["x"]).process_file(batch, data, name),
    "BASE_GE": lambda batch, data, name: __import__("fuel_tracking.services.base_ge", fromlist=["x"]).process_base_ge_file(batch, data, name),
    "BASE_CUVES": lambda batch, data, name: __import__("fuel_tracking.services.base_cuves", fromlist=["x"]).process_base_cuves_file(batch, data, name),
}

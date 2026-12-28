"""Vols, pertes et écarts de stock DÉCLARÉS dans ENOC (Fuel & GE › Nouvelle demande, codes VOL-… et PER-AAAAMMJJ-NNNN).

ENOC les range dans la collection MongoDB `fuel_declarations` (types « vol » et « perte_ecart »), avec les relevés de terrain
(services/releves_terrain_enoc). Ils sont copiés, en LECTURE SEULE côté ENOC (find seulement), dans le registre des mouvements
(FuelMovement, source ENOC, identifiant « DECL:<code> ») : une ligne par code, mise à jour si la déclaration change, rejetée si elle
est annulée dans ENOC.

Mois d'une déclaration :
  - vol : jour probable de détection saisi ; MAIS un vol importé d'un fichier de clôture (« … clôture de Nov 2026 ») appartient au
    mois de cette clôture, quelle que soit sa date de détection (P1-8, P1-15, 28/12/2026) : daté au plus tard du dernier jour de
    ce mois, la date de détection reste visible ;
  - perte / écart : ENOC ne donne PAS sa date (seulement celle de la saisie). Mois = champ « mois_concerne » d'ENOC s'il existe,
    sinon mois écrit dans le nom du fichier importé (« … clôture de Nov 2026.xlsx » → novembre). Rien de lisible : « mois à
    préciser », la déclaration n'est comptée dans aucun mois (jamais le mois de la saisie).
Une perte / écart appartient à son MOIS entier (datée du dernier jour), quelles que soient les dates de relevé du site.

Doublons : même site, même mois, même quantité (± 1 L) qu'un vol / une vidange déjà présent dans les opérations ENOC, ou qu'une
autre déclaration de même nature → comptée une seule fois.

Calcul : FUEL_ENOC_DECLARATIONS_PERTES (ACTIVÉ le 28/12/2026, décision du Fuel Manager). À 0 : déclarations copiées et montrées,
sans effet sur les chiffres. À 1 : déduites de la variation de stock (« Qté volée », « Qté vidangée / Fuite / Écart de stock ») ;
dans la chaîne comptable, seulement une fois validées, comme toute perte.
"""
from __future__ import annotations

import calendar
import logging
import re
import unicodedata
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal

from django.db import transaction

from fuel_tracking.services.releves_terrain_enoc import ANNULE, _jour, _num

logger = logging.getLogger(__name__)

PREFIXE = "DECL:"
TYPES = {"vol": "THEFT", "perte_ecart": "DRAIN"}
NATURES = {"vol": "Vol", "perte_vidange": "Perte (vidange cuve)", "ecart_stock": "Écart de stock"}
SRC_DETECTION, SRC_CHAMP, SRC_FICHIER, SRC_AUCUNE = "DATE_DETECTION", "MOIS_CONCERNE", "MOIS_FICHIER", "AUCUNE_DATE"
DOUBLON, SANS_MOIS = "DOUBLON_DECLARATION", "MOIS_A_PRECISER"
TOL_DOUBLON_L = 1.0

_MOIS = {"janvier": 1, "janv": 1, "jan": 1, "january": 1, "fevrier": 2, "fevr": 2, "fev": 2, "feb": 2, "february": 2, "mars": 3, "mar": 3,
         "march": 3, "avril": 4, "avr": 4, "apr": 4, "april": 4, "mai": 5, "may": 5, "juin": 6, "jun": 6, "june": 6, "juillet": 7, "juil": 7,
         "jul": 7, "july": 7, "aout": 8, "aug": 8, "august": 8, "septembre": 9, "sept": 9, "sep": 9, "september": 9, "octobre": 10, "oct": 10,
         "october": 10, "novembre": 11, "nov": 11, "november": 11, "decembre": 12, "dec": 12, "december": 12}
_RE_LETTRES = re.compile(r"(?<![a-z])(" + "|".join(sorted(_MOIS, key=len, reverse=True)) + r")(?![a-z])[ ._'-]*(20\d\d|\d\d)(?!\d)")
_RE_CHIFFRES = re.compile(r"(?<!\d)(0?[1-9]|1[0-2])[-_/.](20\d\d)(?!\d)")
_RE_ISO = re.compile(r"(?<!\d)(20\d\d)[-_/.](0[1-9]|1[0-2])(?!\d)")


def active() -> bool:
    from django.conf import settings
    return bool(getattr(settings, "FUEL_ENOC_DECLARATIONS_PERTES", True))


def filtrer(qs):
    """Mouvements lus par un calcul : sans les déclarations tant que la règle est désactivée."""
    return qs if active() else qs.exclude(source_event_id__startswith=PREFIXE)


def mois_du_texte(texte) -> tuple[int, int] | None:
    """(année, mois) écrit dans un nom de fichier ou un champ ; None si absent ou si plusieurs mois différents y sont écrits."""
    t = "".join(c for c in unicodedata.normalize("NFD", str(texte or "").lower()) if unicodedata.category(c) != "Mn")
    vus = {(int(a) + (2000 if len(a) == 2 else 0), _MOIS[m]) for m, a in _RE_LETTRES.findall(t)}
    if not vus:
        vus = {(int(a), int(m)) for a, m in _RE_ISO.findall(t)} or {(int(a), int(m)) for m, a in _RE_CHIFFRES.findall(t)}
    return vus.pop() if len(vus) == 1 else None


def dernier_jour(am: tuple[int, int]) -> date:
    return date(am[0], am[1], calendar.monthrange(*am)[1])


def _date_declaration(doc: dict) -> tuple[date | None, str]:
    if doc.get("type") == "vol":
        j = _jour(doc.get("detection_date"))
        am = mois_du_texte(doc.get("mois_concerne")) or mois_du_texte(doc.get("import_file"))
        if am is not None:
            fin = dernier_jour(am)
            if j is None or (j.year, j.month) != am:
                return (fin if j is None or j > fin else fin.replace(day=1)), SRC_FICHIER
        return (j, SRC_DETECTION) if j else (None, SRC_AUCUNE)
    saisie = _jour(doc.get("submitted_at"))
    for champ, src in (("mois_concerne", SRC_CHAMP), ("import_file", SRC_FICHIER)):
        am = mois_du_texte(doc.get(champ))
        if am and (saisie is None or am <= (saisie.year, saisie.month)):    # un mois à venir n'est pas crédible
            return dernier_jour(am), src
    return None, SRC_AUCUNE


CHAMPS = ("site_id", "movement_type", "movement_datetime", "quantity_l", "source_user", "source_status", "ticket_reference", "comment",
          "raw_operation_type", "source_category", "date_source_used", "movement_direction", "alerts", "retained_in_stock", "mapping_rule")


def _champs(doc: dict, sid: str) -> dict | None:
    q = _num(doc.get("quantity_liters"))
    if q is None or q <= 0:
        return None
    typ = doc["type"]
    j, src = _date_declaration(doc)
    alertes = [] if j else [{"code": SANS_MOIS, "message": "Mois de la perte non indiqué dans ENOC (ni champ, ni nom du fichier) : "
                                                         "non comptée tant qu'il n'est pas précisé."}]
    return {"site_id": sid, "movement_type": TYPES[typ],
            "movement_datetime": datetime(j.year, j.month, j.day, 12, tzinfo=dt_timezone.utc) if j else None,
            "quantity_l": Decimal(str(q)).quantize(Decimal("0.001")), "source_user": str(doc.get("submitted_by_name") or doc.get("submitted_by") or "")[:255] or None,
            "source_status": str(doc.get("status") or "")[:64] or None, "ticket_reference": str(doc["code"])[:128],
            "comment": str(doc.get("comment") or "").strip() or None,
            "raw_operation_type": "vol" if typ == "vol" else str(doc.get("nature") or "ecart_stock")[:128],
            "source_category": "VOL" if typ == "vol" else "VIDANGE", "date_source_used": src, "movement_direction": "OUT",
            "alerts": alertes, "retained_in_stock": j is not None, "mapping_rule": "Déclaration ENOC (fuel_declarations)"}


def importer(docs) -> dict:
    """Copie des déclarations dans le registre. Retourne les compteurs. Une décision prise dans EnerTrack (validée / rejetée) est
    gardée tant que la quantité, le site, la nature et la date ne changent pas dans ENOC."""
    from fuel_tracking.models import FuelImportBatch, FuelImportRow, FuelMovement as MV
    from fuel_tracking.services import stock_import_files as FA
    from fuel_tracking.services import stock_registry as R

    from django.utils import timezone

    docs = [d for d in docs if d.get("type") in TYPES and d.get("code")]
    stats = {"lus": len(docs), "crees": 0, "mis_a_jour": 0, "inchanges": 0, "annules": 0, "site_inconnu": 0, "invalides": 0,
             "sans_mois": 0, "doublons": 0}
    if not docs:
        return stats
    resolver = R.SiteResolver()
    cle = lambda d: f"{PREFIXE}{d['code']}"[:128]  # noqa: E731
    existants = {m.source_event_id: m for m in MV.objects.filter(source_type="ENOC", source_event_id__in=[cle(d) for d in docs])}
    lot = None
    with transaction.atomic():
        for n, d in enumerate(sorted(docs, key=lambda x: str(x["code"])), 1):
            sid = resolver.resolve(str(d.get("site_id") or ""))
            if sid is None:
                stats["site_inconnu"] += 1
                logger.warning("[fuel_tracking] déclaration ENOC %s : site « %s » absent de Gestion des sites", d["code"], d.get("site_id"))
                continue
            ch = _champs(d, sid)
            if ch is None:
                stats["invalides"] += 1
                continue
            annule = str(d.get("status") or "").strip().lower() in ANNULE
            stats["annules"] += annule
            stats["sans_mois"] += (ch["movement_datetime"] is None and not annule)
            brut = {k: (v.isoformat() if isinstance(v, (date, datetime)) else v) for k, v in d.items()
                    if k != "_id" and isinstance(v, (str, int, float, bool, date, datetime, type(None)))}
            old = existants.get(cle(d))
            if old is None:
                if lot is None:
                    lot = FuelImportBatch.objects.create(source_type="ENOC", file_name="fuel_declarations (vols, pertes, écarts ENOC)",
                                                         file_hash=f"decl-{timezone.now():%Y%m%d%H%M%S%f}", origin="ENOC", status="ACCEPTED")
                row = FuelImportRow.objects.create(batch=lot, sheet_name="fuel_declarations", row_number=n, raw_payload=brut,
                                                   site_id_raw=str(d.get("site_id") or "")[:128], site_id_resolved=sid,
                                                   event_datetime=ch["movement_datetime"], messages=ch["alerts"],
                                                   validation_status="WARNING" if ch["alerts"] else "ACCEPTED",
                                                   row_fingerprint=FA.fingerprint("enoc-decl", d["code"]))
                MV.objects.create(source_type="ENOC", source_event_id=cle(d), batch=lot, import_row=row,
                                  status="REJECTED" if annule else "DECLARED", **ch)
                stats["crees"] += 1
                continue
            # le marquage doublon est posé plus bas : il ne compte pas comme un changement venu d'ENOC
            if (old.quality_status or "") == DOUBLON and ch["movement_datetime"] is not None:
                ch["retained_in_stock"], ch["alerts"] = old.retained_in_stock, old.alerts
            diff = [f for f in CHAMPS if getattr(old, f) != ch[f]]
            statut = old.status
            if annule:
                statut = "REJECTED"
            elif {"site_id", "movement_type", "movement_datetime", "quantity_l"} & set(diff) or (
                    old.status == "REJECTED" and str(old.source_status or "").strip().lower() in ANNULE):
                statut = "DECLARED"      # la déclaration a changé (ou n'est plus annulée) : la décision d'avant ne vaut plus
            if not diff and statut == old.status:
                stats["inchanges"] += 1
                continue
            for f in diff:
                setattr(old, f, ch[f])
            old.status = statut
            old.save(update_fields=[*diff, "status", "updated_at"])
            if old.import_row_id:
                FuelImportRow.objects.filter(pk=old.import_row_id).update(raw_payload=brut, event_datetime=ch["movement_datetime"])
            stats["mis_a_jour"] += 1
        stats["doublons"] = _marquer_doublons()
    return stats


def _marquer_doublons() -> int:
    """Pose ou retire la marque « doublon » (non comptée) ; les opérations ENOC priment, puis la déclaration au code le plus ancien."""
    from fuel_tracking.models import FuelMovement as MV

    decl = list(MV.objects.filter(source_type="ENOC", source_event_id__startswith=PREFIXE, movement_datetime__isnull=False)
                .exclude(status="REJECTED").order_by("source_event_id"))
    if not decl:
        return 0
    mois = lambda m: (m.site_id, m.movement_datetime.year, m.movement_datetime.month)  # noqa: E731
    vus: dict = {}
    for m in (MV.objects.filter(source_type="ENOC", movement_type__in=list(TYPES.values()), site_id__in={d.site_id for d in decl},
                                retained_in_stock=True, movement_datetime__isnull=False, quantity_l__isnull=False)
              .exclude(status="REJECTED").exclude(source_event_id__startswith=PREFIXE)):
        vus.setdefault(mois(m), []).append((abs(float(m.quantity_l)), None, m.ticket_reference or m.source_event_id))
    n = 0
    for d in decl:
        q = float(d.quantity_l)
        double = next((ref for litres, nature, ref in vus.get(mois(d), [])
                       if abs(litres - q) <= TOL_DOUBLON_L and nature in (None, d.raw_operation_type)), None)
        if double is None:
            vus.setdefault(mois(d), []).append((q, d.raw_operation_type, d.ticket_reference))
        n += double is not None
        garde = double is None
        alertes = [] if garde else [{"code": DOUBLON, "message": f"Même site, même mois, même quantité que {double} : comptée une seule fois."}]
        qualite = None if garde else DOUBLON
        if (d.retained_in_stock, d.quality_status, d.alerts) != (garde, qualite, alertes):
            d.retained_in_stock, d.quality_status, d.alerts = garde, qualite, alertes
            d.save(update_fields=["retained_in_stock", "quality_status", "alerts", "updated_at"])
    return n


def synchroniser() -> dict:
    """Lit ENOC (find seulement) et met à jour le registre. Lève EnocMongoConnectionError si ENOC est injoignable."""
    from django.conf import settings

    from fuel_tracking.services.enoc_mongo_service import _connect

    client = _connect()
    try:
        docs = list(client[settings.ENOC_MONGO_DB_NAME].fuel_declarations.find({"type": {"$in": list(TYPES)}}))
    finally:
        client.close()
    stats = importer(docs)
    logger.info("[fuel_tracking] vols et pertes déclarés ENOC : %s", stats)
    return stats


# ── Lecture pour le Suivi Conso ──────────────────────────────────────────────────────────────────────────────────────────

def _periode(r: dict) -> tuple[date | None, date | None]:
    p = r.get("periode") or {}
    return _jour(p.get("debut")), _jour(p.get("fin"))


def du_tableau(rows: list[dict], bornes: dict) -> dict:
    """site → déclarations de la période de la ligne : [{code, nature, litres, cle, compte, motif, …}]. `bornes` : site → (jour du
    relevé initial, jour du relevé final). Vol : jour de détection dans ]initial ; final]. Perte / écart : son mois est dans la
    période affichée. `compte` ne dit pas si la règle est active (voir active())."""
    from fuel_tracking.models import FuelMovement as MV

    sites = {r["site_id"] for r in rows}
    qs = (MV.objects.filter(source_type="ENOC", source_event_id__startswith=PREFIXE, site_id__in=sites).exclude(status="REJECTED")
          .select_related("import_row", "validated_by").order_by("source_event_id"))
    par_site: dict = {}
    for m in qs:
        par_site.setdefault(m.site_id, []).append(m)
    out: dict = {}
    for r in rows if par_site else []:
        d0, d1 = _periode(r)
        b0, b1 = bornes.get(r["site_id"]) or (None, None)
        for m in par_site.get(r["site_id"], []):
            j = m.movement_datetime.date() if m.movement_datetime else None
            brut = (m.import_row.raw_payload if m.import_row_id else None) or {}
            saisie = _jour(brut.get("submitted_at"))
            motif = (m.alerts or [{}])[0].get("message") if not m.retained_in_stock else None
            if j is None:       # mois à préciser : montrée sur la période où elle a été saisie (ou la clôture qui précède)
                dans = bool(saisie and d0 and d1 and d0 <= saisie <= d1 + timedelta(days=31))
            elif m.movement_type == "THEFT" and m.date_source_used != SRC_FICHIER:
                dans = bool(b0 and b1 and b0 < j <= b1)
            else:
                dans = bool(d0 and d1 and d0 <= j <= d1)
            if dans:
                out.setdefault(r["site_id"], []).append({
                    "code": m.ticket_reference, "nature": NATURES.get(m.raw_operation_type, m.raw_operation_type), "litres": float(m.quantity_l),
                    "cle": "vole_l" if m.movement_type == "THEFT" else "fuite_l", "compte": bool(m.retained_in_stock), "motif": motif,
                    "mois": f"{j:%Y-%m}" if j else None, "jour": (_jour(brut.get("detection_date")) or j).isoformat() if j and m.movement_type == "THEFT" else None, "auteur": m.source_user,
                    "id": m.pk, "saisi_par": m.source_user, "statut": m.status,
                    "valide_par": (m.validated_by.get_full_name() or m.validated_by.username) if m.status == "VALIDATED" and m.validated_by_id else None, "saisie_le": saisie.isoformat() if saisie else None,
                    "commentaire": m.comment, "fichier": brut.get("import_file")})
    return out

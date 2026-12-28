"""Relevés de terrain ENOC (Fuel & GE › Nouvelle demande › Relevé de terrain, codes REL-AAAAMMJJ-NNNN).

ENOC les range dans la collection MongoDB `fuel_declarations` (type « releve_terrain »). Ils sont copiés, en LECTURE SEULE côté
ENOC (find seulement), dans le registre des relevés de stock d'eGrid (FuelStockObservation, source ENOC_TERRAIN) : une ligne par
code REL, mise à jour si le relevé change dans ENOC, rejetée s'il y est annulé. La conversion cm → litres est celle des fichiers
des sociétés de gardiennage (stock_registry.build_observation : cuve validée → litres ; sinon estimation avec réserve).

Règle validée par l'utilisateur le 21/12/2026 (FUEL_TERRAIN_ENOC_PRIORITE, défaut 1) : pour les mois sans fichier de clôture
(novembre et après), le relevé de terrain ENOC est la PREMIÈRE source du stock final, s'il est fait à ± FUEL_TERRAIN_ENOC_FENETRE_J
jours du dernier jour du mois (le plus proche ; à écart égal, celui du mois) ; il fixe alors la Date de Relevé Finale. Relevé en cm
seulement : litres du barème de la cuve, estimés avec réserve. Relevé à 0 L : gardé à 0 L (cuve vide, pas une donnée absente),
sauf si une hauteur en cm supérieure à 0 le contredit : la hauteur est alors convertie, avec réserve (28/12/2026).
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal

logger = logging.getLogger(__name__)

SOURCE = "ENOC_TERRAIN"
TYPE_MONGO = "releve_terrain"
MENTION_0L = " (0 L saisi dans ENOC)"
ANNULE = {"cancelled", "canceled", "annule", "annulé", "rejected", "rejete", "rejeté"}
# Modes d'estimation admis (cm sans cuve validée) : mêmes que les fichiers des sociétés de gardiennage
ESTIMATE_MODES = ("CM_CONVERTI_CUVE_GEOMETRIQUE_RESERVE", "CM_CONVERTI_CUVE_PROPOSEE_RESERVE")


def priorite_active() -> bool:
    from django.conf import settings
    return bool(getattr(settings, "FUEL_TERRAIN_ENOC_PRIORITE", True))


def fenetre_j() -> int:
    from django.conf import settings
    return int(getattr(settings, "FUEL_TERRAIN_ENOC_FENETRE_J", 3))


def _num(v):
    if v is None or v == "":
        return None
    try:
        return float(Decimal(str(v)))
    except Exception:
        return None


def _jour(v) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v).strip()[:10])
    except ValueError:
        return None


def _entree(doc: dict):
    """(ObservationInput, annulé) d'un document ENOC ; None si inexploitable (site ou date manquant, ni niveau ni compteur)."""
    from fuel_tracking.services import stock_registry as R

    code = str(doc.get("code") or doc.get("_id") or "").strip()
    sid = str(doc.get("site_id") or "").strip().upper()
    d = _jour(doc.get("date_releve"))
    if not code or not sid or d is None:
        return None
    lit, cm, h = _num(doc.get("level_liters")), _num(doc.get("level_cm")), _num(doc.get("hour_meter"))
    if lit == 0 and cm is not None and cm > 0:
        # A10 (28/12/2026, DIABAL : 45 cm et 0 L) : saisie contradictoire. La hauteur fait foi, convertie par le barème de la cuve ;
        # sans cuve exploitable, le relevé ne donne aucun litre (jamais 0 L).
        val, unit, raw, cm_en_plus = cm, "CM", f"{cm:g} cm{MENTION_0L}", None
    elif lit is not None:
        val, unit, raw, cm_en_plus = lit, "L", f"{lit:g} L", cm
    elif cm is not None:
        val, unit, raw, cm_en_plus = cm, "CM", f"{cm:g} cm", None
    elif h is not None:
        val, unit, raw, cm_en_plus = None, None, None, None   # compteur seul : relevé gardé pour le compteur horaire
    else:
        return None
    ref = f"ENOC {code}" + (f" · {doc.get('import_file')}" if doc.get("import_file") else "")
    inp = R.ObservationInput(
        source_type=SOURCE, source_event_id=f"REL:{code}", site_id=sid,
        observation_datetime=datetime(d.year, d.month, d.day, tzinfo=dt_timezone.utc), level_raw=raw, level_value=val,
        level_unit=unit, hour_meter=h, source_user=doc.get("submitted_by_name") or doc.get("submitted_by"),
        source_reference=ref, comment=(str(doc.get("comment")).strip() or None) if doc.get("comment") else None,
        cm_value=cm_en_plus)
    return inp, str(doc.get("status") or "").strip().lower() in ANNULE


CHAMPS = ("site_id", "tank_id", "observation_datetime", "level_raw", "level_value", "level_unit", "level_liters", "conversion_method",
          "conversion_status", "conversion_message", "capacity_l", "hour_meter", "volume_geometric_l", "volume_calibrated_l",
          "declared_liters", "level_cm", "cm_liters_gap_l", "fill_pct", "conversion_rule", "tank_model_ref", "source_user",
          "source_reference", "comment", "validation_status", "review_flags", "issue_codes", "validation_reason",
          "reading_quality_status", "confidence", "estimated_liters", "estimation_mode", "estimation_detail")


def importer(docs) -> dict:
    """Copie des documents ENOC (relevés de terrain) dans le registre : création, mise à jour si la valeur a changé, rejet si
    annulé dans ENOC. Retourne les compteurs."""
    from fuel_tracking.models import FuelStockObservation as Obs
    from fuel_tracking.services import stock_registry as R

    entrees = [e for e in (_entree(d) for d in docs if str(d.get("type") or "") == TYPE_MONGO) if e]
    stats = {"lus": len(entrees), "crees": 0, "mis_a_jour": 0, "inchanges": 0, "annules": 0}
    if not entrees:
        return stats
    tanks = R.site_tanks({i.site_id for i, _ in entrees})
    existants = {o.source_event_id: o for o in Obs.objects.filter(source_type=SOURCE, source_event_id__in=[i.source_event_id for i, _ in entrees])}
    for inp, annule in entrees:
        obs, _msgs = R.build_observation(inp, tanks.get(inp.site_id, []), None)
        if annule:
            obs.validation_status = Obs.ValidationStatus.REJECTED
            obs.validation_reason = "Relevé annulé dans ENOC."
            stats["annules"] += 1
        old = existants.get(obs.source_event_id)
        if old is None:
            obs.save()
            stats["crees"] += 1
            continue
        if all(getattr(old, f) == getattr(obs, f) for f in CHAMPS):
            stats["inchanges"] += 1
            continue
        for f in CHAMPS:
            setattr(old, f, getattr(obs, f))
        old.save(update_fields=list(CHAMPS))
        stats["mis_a_jour"] += 1
    return stats


def synchroniser() -> dict:
    """Lit ENOC (find seulement) et met à jour le registre. Lève EnocMongoConnectionError si ENOC est injoignable."""
    from django.conf import settings

    from fuel_tracking.services.enoc_mongo_service import _connect

    client = _connect()
    try:
        docs = list(client[settings.ENOC_MONGO_DB_NAME].fuel_declarations.find({"type": TYPE_MONGO}))
    finally:
        client.close()
    stats = importer(docs)
    logger.info("[fuel_tracking] relevés de terrain ENOC : %s", stats)
    return stats


# ── Lecture pour le Suivi Conso ──────────────────────────────────────────────────────────────────────────────────────────

def est_estimation(*textes) -> bool:
    """Relevé saisi comme « Estimation Energy Desk » (P1-10) : valeur estimée au bureau, jamais un relevé mesuré."""
    return any("estimation energy desk" in " ".join(str(t or "").lower().split()) for t in textes)


def releves(sites, d0: date, d1: date) -> dict:
    """(site, jour) → relevé de terrain ENOC du jour {litres, compteur, estime, ref, cm} pour des jours dans [d0, d1].
    Litres : valeur convertie / déclarée ; sinon estimation avec réserve (cm + cuve proposée ou géométrique) ; 0 L reste 0 L.
    Plusieurs relevés le même jour : le dernier saisi."""
    from django.utils import timezone

    from fuel_tracking.models import FuelStockObservation as Obs

    sites = {str(s).upper() for s in sites if s}
    if not sites or d0 is None or d1 is None:
        return {}
    out: dict = {}
    qs = (Obs.objects.filter(source_type=SOURCE, site_id__in=sites, observation_datetime__date__gte=d0, observation_datetime__date__lte=d1)
          .exclude(validation_status="REJECTED").order_by("created_at", "pk")
          .values("site_id", "observation_datetime", "level_liters", "declared_liters", "estimated_liters", "estimation_mode",
                  "level_cm", "hour_meter", "source_reference", "level_unit", "comment", "source_user", "estimation_detail"))
    for o in qs:
        j = timezone.localtime(o["observation_datetime"]).date()
        if o["level_liters"] is not None:
            litres, estime = float(o["level_liters"]), False
        elif o["declared_liters"] is not None:
            litres, estime = float(o["declared_liters"]), False   # litres déclarés sur le terrain : valeur telle que saisie
        elif o["estimated_liters"] is not None and o["estimation_mode"] in ESTIMATE_MODES:
            litres, estime = float(o["estimated_liters"]), True
        else:
            litres, estime = None, False
        cpt = float(o["hour_meter"]) if o["hour_meter"] is not None else None
        if litres is None and cpt is None:
            continue
        out[(o["site_id"].upper(), j)] = {"litres": litres, "compteur": cpt, "estime": estime, "ref": o["source_reference"],
                                          "estimation": est_estimation(o["comment"], o["source_user"], o["source_reference"],
                                                                       (o["estimation_detail"] or {}).get("source")),
                                          "cm": float(o["level_cm"]) if o["level_cm"] is not None else None}
    return out


def jour_final(site: str, cible: date, lus: dict, apres: date | None = None, admis=None) -> date | None:
    """Jour du relevé de terrain ENOC retenu pour le stock final : le plus proche de `cible` à ± fenetre_j() jours (à écart
    égal, celui du mois), avec des litres, strictement après `apres` et accepté par `admis(litres)` (plafond de cuve)."""
    n = fenetre_j()
    for k in sorted(range(-n, n + 1), key=lambda k: (abs(k), k > 0)):
        j = cible + timedelta(days=k)
        x = lus.get((site, j))
        if x and x.get("litres") is not None and (apres is None or j > apres) and (admis is None or admis(x["litres"])):
            return j
    return None

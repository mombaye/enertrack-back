# fuel_tracking/services/stock_initial_sources.py
"""
Tableau de Suivi Conso au format du fichier Output App Fuel : blocs « INVENTAIRE » et « DONNÉES DE STOCK INITIAL ».

Règle de date : toutes les valeurs sont prises à la DATE EXACTE du relevé initial du fichier de clôture (« Date de Relevé
Initiale »), jamais sur une autre période. Exemple : relevé initial le 30/09/2026 → on ne lit que les données du 30/09/2026.

Sources (lecture seule ; ENOC et Snowflake ne sont jamais modifiés) :
  INVENTAIRE           Gestion des sites (core.Site) + inventaire Snowflake SITE_ESCO_CURRENT (GRID_SUPPLY_MODIFIED) ;
  Date / Qtité (relevé de terrain)          fichier de clôture (Closing / Output App Fuel) ;
  Qtité (Société de gardiennage)            ENOC, partie « Relevé de gardien » (collection fuel_level_readings), même site et même
                                            jour, valeur telle qu'enregistrée ; aucun relevé ce jour-là → vide (jamais d'estimation,
                                            jamais un fichier Loliforce/SCSS, jamais un autre jour) ;
  Qtité (Fuel Sensor FMS)                   VW_FUEL_REPORT.LAST_VALID_LEVEL du même jour, copié chaque heure dans les faits
                                            journaliers (FuelSiteDailyFacts.fms_level_l) — jamais lu en direct pendant l'affichage ;
  Qtité retenue                             Fuel Sensor FMS si sa fiabilité au jour du relevé est ≥ FMS_FIABILITE_SEUIL_PCT,
                                            sinon relevé ENOC (gardien / refueling), sinon relevé de terrain (règle du Fuel
                                            Manager du 02/12/2026 : fiabilité absente ou sous le seuil → FMS écarté) ;
  Compteur genset (Société de gardiennage)  compteur horaire porté par ce même relevé de gardien ENOC, s'il existe ;
  Compteur genset (Index Compteur FMS)      GENSET_REPORT.TOTAL_DG_RUNNING_HOUR du jour, copié dans les faits journaliers
                                            (FuelSiteDailyFacts.dg_total_running_h) ;
  Compteur genset (relevé de terrain)       fichier de clôture (Closing « Relevé Visuel Compteur genset à la date de relevé »,
                                            Output App Fuel « … (relevé de terrain) »), ligne du site, date initiale ;
  Compteur retenu                           Index Compteur FMS du panel GE (sans condition sur le Fuel Sensor, décision du
                                            05/12/2026 ; jamais un index figé), sinon Société de gardiennage, sinon relevé de terrain.

Bloc « DONNÉES DE STOCK FINAL » : mêmes sources à la « Date de Relevé Finale » de la ligne du fichier. Quantité de terrain et
compteur de terrain : fichier de clôture (sept., oct.) ; gardiennage : ENOC du jour exact ; FMS : faits journaliers Snowflake.
Quantité retenue : FMS si statut de fiabilité déclaré « Oui » (fichier « Fiabilité capteurs »), sinon Société de gardiennage /
refueling ENOC, sinon relevé de terrain. Compteur retenu : Index FMS du panel GE (sans condition Fuel Sensor), sinon ENOC,
sinon relevé de terrain (source affichée).
Snowflake indisponible : les colonnes FMS restent vides (« n.d. »), jamais 0 ; l'écran ne casse pas.

Bloc « DONNÉES DE RAVITAILLEMENT » (6 colonnes) : TOUT vient d'ENOC (lecture seule), sur la plage de dates de la ligne du
fichier de chaque site : « Date de Relevé Initiale » → « Date de Relevé Finale » (même règle de bornes que le bilan :
après le jour du relevé initial à 00:00, jusqu'au jour du relevé final à 00:00 inclus).
  Total Livraison Fuel EYDON                    livraisons ENOC intégrées, hors Carte Total ;
  Total Livraison Fuel CARTE TOTAL              livraisons ENOC Carte Total intégrées ;
  Total Ajout                                   ponctions entrantes ENOC (rajouts d'un site à l'autre) ;
  Total Retrait                                 ponctions sortantes ENOC ;
  Total QTE volée déclarée                      vols déclarés dans ENOC ;
  Total QTE vidangée / Fuite / Écart de Stock   vidanges déclarées dans ENOC.
Les colonnes affichées « Total QTE volée déclarée » et « Total QTE vidangée / Fuite / Écart de Stock » lisent la ligne du
fichier de clôture de la période (« Qté volée » / « Qté vidangée ») : vole_closing_l / vidange_closing_l. Case vide du fichier
ou aucune ligne de fichier : vide, jamais 0. Ce sont aussi ces valeurs du fichier qui entrent dans la variation de stock et la
synthèse (RAV_PERTES_CALCUL). Les vols / vidanges ENOC (vole_l / fuite_l) restent calculés mais sont mis de côté (non affichés,
non utilisés) : pour revenir à ENOC, remettre RAV_PERTES_CALCUL = RAV_PERTES_ENOC.
Mouvement rejeté, non intégré, ponction déséquilibrée : non compté. Aucune ligne de fichier (pas de dates) : vide, jamais 0.

Période personnalisée (période choisie sans aucun bilan enregistré, ex. 01/10 → 13/10 ; règles validées par le Fuel Manager le
27/11/2026) : voir mark_custom_period. Relevé initial = veille de la date de début, relevé final = date de fin ; stock retenu =
Fuel Sensor FMS si statut de fiabilité déclaré « Oui », sinon relevé ENOC du jour, sinon n.d. (aucun relevé de terrain : le fichier de clôture n'en a qu'aux
dates de clôture) ; mouvements ENOC entre ces dates (même règle que le mois) ; volé / vidangé = déclarations ENOC de la période
(le fichier de clôture n'a que des totaux mensuels) ; temps de marche, puissances, CPH, conso théorique, alerte : mêmes règles.
Une période qui a des bilans (mois de clôture) est calculée exactement comme avant.
"""
from __future__ import annotations

from decimal import Decimal

import logging
import re
from datetime import date, datetime, timedelta

from django.core.cache import cache

logger = logging.getLogger(__name__)
SRC_TERRAIN, SRC_FMS, SRC_GUARD = "Relevé de terrain (fichier de clôture)", "Fuel Sensor FMS (Snowflake)", "Relevé de gardien (ENOC)"
SRC_INDEX_FMS = "Index Compteur FMS (Snowflake)"
# Règle du Fuel Manager (02/12/2026, réponse écrite) : le niveau Fuel Sensor n'est retenu que si son STATUT DE
# FIABILITÉ DÉCLARÉ est « Oui » (fichier « Fiabilité capteurs », Configuration) ; sinon relevé ENOC, sinon relevé de terrain.
# Le taux de fiabilité calculé (VW_FUEL_REPORT) reste affiché ; il n'est exigé EN PLUS que si settings.FUEL_FMS_EXIGER_TAUX = True
# (seuil FMS_FIABILITE_SEUIL_PCT, surchargeable par settings.FUEL_FMS_FIABILITE_SEUIL_PCT).
# L'Index Compteur FMS vient de la carte panel GE, pas du Fuel Sensor : aucune condition Fuel Sensor (décision du 05/12/2026).
FMS_FIABILITE_SEUIL_PCT = 80.0
# Stock final automatique, novembre et après (aucun fichier de clôture ni donnée Ops, décision du 10/12/2026) :
#   1. Fuel Sensor du jour si sa fiabilité CALCULÉE (30 j, VW_FUEL_REPORT) ≥ FMS_SEUIL_AUTO_PCT (remplace le fichier « Fiabilité
#      capteurs » pour le stock final de ces mois) ;
#   2. sinon relevé ENOC (gardien, refueling, sociétés de gardiennage) ; jour du relevé choisi par R-08 (ci-dessous) ;
#   3. sinon n.d., avec la raison.
FMS_SEUIL_AUTO_PCT = 90.0
# Spec Fuel Manager v1.2 (09/12/2026), appliquée le 10/12/2026 — remplace la date calculée ± 3 j :
#   R-08 relevé de fin = relevé admis le plus proche du dernier jour du mois, de 15 j avant à 1 j après (à distance égale : dans le mois) ;
#   R-10 intervalle relevé de début → relevé de fin entre 10 et 45 jours, sinon variation non validable (SE-02).
PARAM_END_WINDOW = (-15, 1)
PARAM_INTERVAL_MIN_D, PARAM_INTERVAL_MAX_D = 10, 45
SRC_GUARD_FILE = "Sociétés de gardiennage"   # fichiers Loliforce / SCSS importés dans Configuration (novembre et après, 09/12/2026)
# Relevé de gardiennage saisi en cm sur un site dont la cuve n'est que PROPOSÉE : litres ESTIMÉS à l'import (estimated_liters,
# « avec réserve »). Le moteur de bilan (stock_period_balance._candidate) les retenait déjà ; le tableau les ignorait, d'où
# ~105 sites de novembre sans stock de fin (décision de l'utilisateur du 14/12/2026, réglage FUEL_GUARD_CM_ESTIME).
SRC_GUARD_FILE_EST = "Sociétés de gardiennage (cm converti, estimé avec réserve)"
GUARD_ESTIMATE_MODES = ("CM_CONVERTI_CUVE_GEOMETRIQUE_RESERVE", "CM_CONVERTI_CUVE_PROPOSEE_RESERVE")
SOURCE_BASE_GE = "Fichier Base GE"   # bloc INVENTAIRE : valeur lue dans le dernier fichier Base GE importé
# Relevés de terrain saisis dans ENOC (Fuel & GE › Relevé de terrain, codes REL-…), première source du stock des mois sans fichier
# de clôture (décision de l'utilisateur du 21/12/2026, FUEL_TERRAIN_ENOC_PRIORITE) ; cm seuls : barème de la cuve, avec réserve
SRC_TERRAIN_ENOC = "Relevé de terrain (ENOC)"
SRC_TERRAIN_ENOC_EST = "Relevé de terrain ENOC (cm converti, estimé avec réserve)"
SRC_REFUEL = "Refueling ENOC"   # niveau / compteur avant ou après un refueling (Carte Total, Truck)


def _f(v):
    return None if v is None else round(float(v), 3)


def _day(v) -> date | None:
    if not v:
        return None
    return v if isinstance(v, date) and not isinstance(v, datetime) else date.fromisoformat(str(v)[:10])


# Champs « compteur horaire » possibles sur un relevé de gardien ENOC (lus seulement s'ils sont présents).
_HOUR_FIELDS = ("hour_meter", "compteur_horaire", "compteur", "genset_hours", "running_hours")


def _enoc_day(v) -> date | None:
    """Jour du relevé ENOC (date_releve : texte ISO ou datetime). Fuseau métier Africa/Dakar = UTC+0."""
    if not v:
        return None
    try:
        return v.date() if isinstance(v, datetime) else date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _enoc_dt(v) -> datetime | None:
    """Date-heure ENOC (datetime ou texte ISO) sans fuseau ; illisible : None."""
    if isinstance(v, datetime):
        return v.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(v)[:26].replace("Z", "")) if v else None
    except ValueError:
        return None


def _num(v):
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def _parse_guard_doc(doc) -> dict:
    """Valeurs d'un relevé de gardien ENOC, telles qu'enregistrées. Rien n'est estimé ni converti.
    « 0 L » avec une hauteur en cm supérieure à 0 est contradictoire (A10, 28/12/2026) : aucun litre retenu pour ce relevé."""
    litres, contredit = [], None
    for t in doc.get("tanks") or []:
        lit = _num(t.get("level_liters"))
        # 0 L sans hauteur en cm : valeur par défaut de l'import ENOC, pas une mesure → ignorée
        cm = _num(t.get("level_cm"))
        if lit == 0 and cm is not None and cm > 0:
            contredit = cm
        elif lit is not None and not (lit == 0 and t.get("level_cm") is None):
            litres.append(lit)
    hours = next((_num(doc.get(k)) for k in _HOUR_FIELDS if _num(doc.get(k)) is not None), None)
    # heure du relevé : date_releve si elle porte une heure, sinon heure de saisie (submitted_at) si saisi le même jour
    day = _enoc_day(doc.get("date_releve"))
    heure = None
    for k in ("date_releve", "submitted_at"):
        t = _enoc_dt(doc.get(k))
        if t and t.date() == day and (k == "submitted_at" or t.time() != datetime.min.time()):
            heure = t.isoformat(timespec="minutes")
            break
    from fuel_tracking.services.releves_terrain_enoc import est_estimation

    return {"litres": _f(sum(litres)) if litres and contredit is None else None, "compteur": _f(hours), "heure": heure,
            "cm_sans_litres": _f(contredit), "estimation": est_estimation(*(v for v in doc.values() if isinstance(v, str)))}


ENOC_INJOIGNABLE = "ENOC injoignable : relevés de gardien non lus."
# même panne, mais reconnaissable : poste local et tests n'ont pas d'adresse ENOC
ENOC_NON_REGLE = "ENOC injoignable (adresse non réglée sur ce serveur) : relevés de gardien non lus."


def _fetch_guard(pairs: set[tuple[str, date]]) -> tuple[dict[tuple[str, date], dict], str | None]:
    """ENOC « Relevé de gardien » : pour chaque (site, jour) demandé, le relevé de CE site fait CE jour-là, sinon rien.

    Lecture seule de la collection ENOC fuel_level_readings. Plusieurs relevés le même jour : le plus tardif.
    ENOC injoignable : colonnes vides et message, jamais de valeur reprise d'une autre source.
    """
    if not pairs:
        return {}, None
    from django.conf import settings

    from fuel_tracking.services.enoc_mongo_service import _connect

    sites = sorted({s for s, _ in pairs})
    days = sorted({d for _, d in pairs})
    lo, hi = days[0], days[-1] + timedelta(days=1)
    try:
        client = _connect()
    except Exception as e:  # noqa: BLE001 — ENOC injoignable : colonne vide, jamais bloquant
        logger.warning("ENOC injoignable pour les relevés de gardien : %s", e)
        return {}, ENOC_INJOIGNABLE if settings.ENOC_MONGO_HOST else ENOC_NON_REGLE
    out: dict[tuple[str, date], dict] = {}
    try:
        db = client[settings.ENOC_MONGO_DB_NAME]
        crit = {"site_id": {"$in": sites}, "$or": [
            {"date_releve": {"$gte": lo.isoformat(), "$lt": hi.isoformat()}},                                    # texte ISO
            {"date_releve": {"$gte": datetime.combine(lo, datetime.min.time()), "$lt": datetime.combine(hi, datetime.min.time())}},
        ]}
        best: dict[tuple[str, date], tuple[str, dict]] = {}
        for doc in db.fuel_level_readings.find(crit):
            k = (doc.get("site_id"), _enoc_day(doc.get("date_releve")))
            if k not in pairs:
                continue
            stamp = str(doc.get("date_releve"))
            if k not in best or stamp >= best[k][0]:
                best[k] = (stamp, doc)
        for k, (_, doc) in best.items():
            v = _parse_guard_doc(doc)
            if v["litres"] is not None or v["compteur"] is not None:
                out[k] = v
        result = (out, None)
    except Exception as e:  # noqa: BLE001
        logger.warning("Lecture ENOC fuel_level_readings impossible : %s", e)
        result = ({}, "ENOC : relevés de gardien non lus (erreur de lecture).")
    finally:
        client.close()
    return result


def _snapshot_levels(pairs) -> dict:
    """(site, jour) → niveau FMS archivé (FuelStockSnapshot, issu de VW_FUEL_REPORT) dont la date est exactement ce jour."""
    from fuel_tracking.models import FuelStockSnapshot as SNAP

    out = {}
    for sid, d, lvl in (SNAP.objects.filter(site_id__in={s for s, _ in pairs}, stock_snowflake_date__in={d for _, d in pairs},
                                             stock_snowflake_l__isnull=False)
                        .values_list("site_id", "stock_snowflake_date", "stock_snowflake_l")):
        if (sid, d) in pairs:
            out.setdefault((sid, d), set()).add(float(lvl))
    return {k: _f(next(iter(v))) for k, v in out.items() if len(v) == 1}   # valeurs contradictoires : aucune


# Index compteur panel GE figé (décision du 04/12/2026) : une carte panel en perte de communication garde la même valeur
# d'index ; GENSET_REPORT recopie alors ce dernier index les jours suivants. L'index du jour du relevé n'est retenu que si
# le panel a envoyé au moins une mesure CE jour-là (dernier horodatage GFMS_DATA_TRACKER_NC du jour du relevé).
PANEL_LOOKBACK_JOURS = 90


def panel_freshness(pairs) -> dict:
    """(site, jour) → {"index_dernier_ts": ISO | None, "index_fige": bool | None, "index_fige_motif": str | None}.
    - une mesure panel ce jour-là → index_fige False ;
    - dernière mesure AVANT le jour du relevé → index_fige True + motif (date et heure de la dernière mesure) ;
    - aucune mesure panel du site sur les PANEL_LOOKBACK_JOURS jours → index_fige None (contrôle impossible, index gardé)."""
    from fuel_tracking.models import FuelSiteDailyFacts as F

    if not pairs:
        return {}
    days = [d for _, d in pairs]
    last: dict[str, list] = {}
    for sid, ts in (F.objects.filter(site_id__in={s for s, _ in pairs}, tracker_last_ts__isnull=False,
                                     date__gte=min(days) - timedelta(days=PANEL_LOOKBACK_JOURS), date__lte=max(days))
                    .values_list("site_id", "tracker_last_ts")):
        last.setdefault(sid, []).append(ts)
    out = {}
    for sid, d in pairs:
        tss = [t for t in last.get(sid, []) if t.date() <= d]
        if not tss:
            out[(sid, d)] = {"index_dernier_ts": None, "index_fige": None,
                             "index_fige_motif": f"aucune mesure du panel GE sur les {PANEL_LOOKBACK_JOURS} jours précédents : "
                                                 "perte de communication non vérifiable"}
            continue
        t = max(tss)
        fige = t.date() < d
        out[(sid, d)] = {"index_dernier_ts": t.isoformat(), "index_fige": fige,
                         "index_fige_motif": (f"index compteur panel GE figé : dernière mesure reçue le {t:%d/%m/%Y à %H:%M}, relevé du "
                                              f"{d:%d/%m/%Y} (carte panel en perte de communication)") if fige else None}
    return out


def derniers_index(fenetres: dict) -> dict:
    """{SITE: (d0, d1)} → {SITE: {"index_h", "jour", "index_dernier_ts"} ou {"motif"}} (C9.1) : dernier index compteur du panel GE reçu dans
    ]d0 ; d1], pour un mois en cours ou un jour de fin sans mesure. Valeurs contradictoires le même jour : jour ignoré. Index recopié par une
    carte muette : ramené au jour de sa dernière vraie mesure ; antérieure à d0, il ne dit rien de la période."""
    from fuel_tracking.models import FuelSiteDailyFacts as F

    if not fenetres:
        return {}
    lus: dict[str, dict] = {}
    for sid, d, h in (F.objects.filter(site_id__in=list(fenetres), date__gt=min(a for a, _ in fenetres.values()),
                                       date__lte=max(b for _, b in fenetres.values()), dg_total_running_h__isnull=False)
                      .values_list("site_id", "date", "dg_total_running_h")):
        a, b = fenetres[sid.upper()]
        if a < d <= b:
            lus.setdefault(sid.upper(), {}).setdefault(d, set()).add(round(float(h), 2))
    der = {}
    for s, js in lus.items():
        surs = [d for d, v in js.items() if len(v) == 1]
        if surs:
            d = max(surs)
            der[s] = (d, next(iter(js[d])))
    frais = panel_freshness({(s, d) for s, (d, _) in der.items()})
    out = {s: {"motif": f"aucun index du panel GE reçu après le {a:%d/%m/%Y}"} for s, (a, _b) in fenetres.items()}
    for s, (d, h) in der.items():
        x = frais.get((s, d)) or {}
        jour = date.fromisoformat(x["index_dernier_ts"][:10]) if x.get("index_fige") else d
        if jour > fenetres[s][0]:
            out[s] = {"index_h": h, "jour": jour, "index_dernier_ts": x.get("index_dernier_ts")}
    return out


def _fetch_snowflake(pairs) -> tuple[dict, str | None]:
    """(site, jour) → {"niveau_l", "index_h"} lus dans NOTRE base : faits journaliers copiés depuis Snowflake par la synchro
    horaire (VW_FUEL_REPORT, GENSET_REPORT). Aucun appel Snowflake ici : réponse en quelques millisecondes.

    Faits du jour présents mais valeur NULL → le capteur n'a pas de mesure ce jour-là (n.d., jamais 0). Plusieurs DATA_ID
    pour un même site avec des valeurs différentes → aucune valeur. Niveau absent des faits : niveau archivé par la synchro de
    stock s'il date exactement de ce jour. Jour pas encore synchronisé du tout : message.
    """
    from fuel_tracking.models import FuelSiteDailyFacts as F

    if not pairs:
        return {}, None
    found: dict = {}
    synced_days = set()
    for sid, d, lvl, hours in (F.objects.filter(site_id__in={s for s, _ in pairs}, date__in={d for _, d in pairs})
                               .values_list("site_id", "date", "fms_level_l", "dg_total_running_h")):
        synced_days.add(d)
        if (sid, d) in pairs:
            cur = found.setdefault((sid, d), {"niveau_l": set(), "index_h": set()})
            if lvl is not None:
                cur["niveau_l"].add(_f(lvl))
            if hours is not None:
                cur["index_h"].add(round(float(hours), 2))
    out = {}
    for k, v in found.items():
        vals = {name: next(iter(x)) for name, x in v.items() if len(x) == 1}   # contradictoire → aucune valeur
        if vals:
            out[k] = vals
    for k, lvl in _snapshot_levels(pairs).items():
        if "niveau_l" not in out.get(k, {}):
            out.setdefault(k, {})["niveau_l"] = lvl
    for k, v in panel_freshness({k for k, x in out.items() if x.get("index_h") is not None}).items():
        out[k].update(v)
    # Jour « pas encore synchronisé » = AUCUN site n'a de faits ce jour-là (et non : le site affiché n'en a pas — un site
    # sans GE dans l'inventaire Snowflake n'a jamais de faits, ce n'est pas un retard de synchro). La synchro de ces jours
    # est lancée automatiquement en tâche de fond (voir missing_fact_days / warm_cache).
    missing_days = missing_fact_days({d for _, d in pairs})
    err = None
    if missing_days:
        err = ("Snowflake : faits du " + ", ".join(d.strftime("%d/%m/%Y") for d in missing_days[:5])
               + (" …" if len(missing_days) > 5 else "") + " en cours de synchronisation (valeurs FMS n.d. en attendant).")
        request_fact_days(missing_days)
    return out, err


# ── Cache par (site, jour) ────────────────────────────────────────────────────────────────────────────────────────────────
# Chaque valeur lue (Snowflake FMS, ENOC gardien) est gardée par site et par jour de relevé : changer de page, passer à 200
# par page ou à « Tous les sites » réutilise ce qui a déjà été lu. Les dates de relevé sont passées : valeurs stables (24 h).
# Échec de lecture : gardé 10 min seulement, avec son message, pour réessayer ensuite sans bloquer chaque affichage.
PAIR_TTL_OK, PAIR_TTL_ERR, FETCH_CHUNK = 24 * 3600, 600, 2000
PREFIX_GUARD = "fuel-si:guard:v4"   # relevés de gardien ENOC (MongoDB) : seule source encore lue hors de notre base


def _pkey(prefix: str, site: str, day: date) -> str:
    return f"{prefix}:{site}:{day.isoformat()}"


def _cached(prefix: str, pairs) -> tuple[dict, set]:
    keys = {_pkey(prefix, s, d): (s, d) for s, d in pairs}
    try:
        got = cache.get_many(list(keys)) if keys else {}
    except Exception:  # noqa: BLE001 — cache indisponible : on relit les sources
        got = {}
    found = {keys[k]: v for k, v in got.items() if isinstance(v, dict)}
    return found, set(pairs) - set(found)


def _points(prefix: str, fetch_fn, pairs, fetch: bool = True):
    """(valeurs par (site, jour), message d'erreur, paires encore non lues). Ne relit la source que pour les paires absentes du cache."""
    found, missing = _cached(prefix, pairs)
    if missing and fetch:
        todo, coupe = sorted(missing), None
        for i in range(0, len(todo), FETCH_CHUNK):
            chunk = set(todo[i:i + FETCH_CHUNK])
            out, err = ({}, coupe) if coupe else fetch_fn(chunk)
            coupe = err if err in (ENOC_INJOIGNABLE, ENOC_NON_REGLE) else None      # serveur coupé : pas 8 s d'attente de plus par lot
            vals = {pr: ({**out.get(pr, {}), "_err": err} if err else out.get(pr, {})) for pr in chunk}
            try:
                cache.set_many({_pkey(prefix, *pr): v for pr, v in vals.items()}, PAIR_TTL_ERR if err else PAIR_TTL_OK)
            except Exception:  # noqa: BLE001
                pass
            found.update(vals)
        missing = set()
    errs = sorted({v["_err"] for v in found.values() if v.get("_err")})
    return {k: {x: y for x, y in v.items() if x != "_err"} for k, v in found.items()}, (" ".join(errs) or None), missing


def missing_fact_days(days) -> list:
    """Jours sans AUCUN fait journalier Snowflake en base (tous sites confondus)."""
    from fuel_tracking.models import FuelSiteDailyFacts as F

    from django.utils import timezone

    today = timezone.localdate()
    days = {d for d in days if d and d < today}   # jour futur ou en cours : aucun fait possible, jamais redemandé (09/12/2026)
    if not days:
        return []
    have = set(F.objects.filter(date__in=days).values_list("date", flat=True).distinct())
    return sorted(days - have)


def request_fact_days(days) -> None:
    """Lance en tâche de fond la synchro Snowflake (lecture seule) des jours manquants ; une seule à la fois par jeu de jours."""
    try:
        key = "fuel-facts-days:lock:" + ",".join(d.isoformat() for d in sorted(days))[:180]
        if cache.add(key, 1, 3 * 3600):   # ne pas relancer à chaque affichage : la synchro d'un jour prend quelques minutes
            from fuel_tracking.tasks import sync_fact_days

            sync_fact_days.delay([d.isoformat() for d in sorted(days)])
    except Exception as e:  # noqa: BLE001 — pas de file Celery : la synchro nocturne / horaire reste en place
        logger.warning("Synchro des jours manquants non lancée : %s", e)


def _snowflake_points(pairs, fetch: bool = True):
    """(site, jour) → {"niveau_l", "index_h"} : lecture directe des faits journaliers en base (rapide, toujours à jour de la
    dernière synchro horaire ; pas de cache nécessaire). `fetch` est sans effet (conservé pour la compatibilité)."""
    return _fetch_snowflake(pairs)


# ── Fiabilité Fuel Sensor (affichage seulement, décision du 30/11/2026) ─────────────────────────────────────────────────────
# Taux calculé UNIQUEMENT avec les données FMS (Snowflake VW_FUEL_REPORT, lecture seule) sur les 30 jours qui finissent à la date
# du relevé : % de jours « fiables ». N'entre dans aucun calcul (le stock retenu ne change pas).
PREFIX_FIAB = "fuel-si:fiab-fms:v2"   # v2 (16/12/2026) : + statut de fiabilité (contrôles cuve)
FIAB_JOURS, FIAB_POINTS_JOUR, FIAB_COUVERTURE_MIN, FIAB_SAUT_MAX_L = 30, 288, 0.90, 50.0
FIAB_CRITERES = ("statut qualité FMS « OK »",
                 f"au moins {FIAB_COUVERTURE_MIN * 100:g} % des {FIAB_POINTS_JOUR} mesures du jour valides",
                 "aucun pic isolé, point négatif ni point au-dessus de la capacité de la cuve",
                 f"pas de saut de niveau de plus de {FIAB_SAUT_MAX_L:g} L entre la fin de la veille et le début du jour (hors remplissage)")
FIAB_MOTIFS = {"absent": "pas de données FMS", "statut": "statut qualité non OK", "couverture": "moins de 90 % de mesures valides",
               "aberrant": "pic isolé / point négatif / hors capacité", "saut": "saut de niveau sans remplissage"}


def fms_reliability(days: dict, d: date) -> dict:
    """Taux de fiabilité Fuel Sensor au jour `d` à partir des lignes journalières VW_FUEL_REPORT du site :
    days = {jour: {"statut", "valides", "aberrants", "premier_l", "dernier_l", "remplissage"}}.
    Jour fiable = tous les FIAB_CRITERES ; jour sans ligne = non fiable. Aucune ligne sur les 30 jours : None (site sans
    capteur remonté, jamais 0 %)."""
    debut = d - timedelta(days=FIAB_JOURS - 1)
    win = [debut + timedelta(days=i) for i in range(FIAB_JOURS)]
    if not any(x in days for x in win):
        return {"fiabilite_pct": None, "fiabilite_motif": f"aucune donnée FMS du {debut:%d/%m/%Y} au {d:%d/%m/%Y}"}
    ecarts = dict.fromkeys(FIAB_MOTIFS, 0)
    ok = 0
    for x in win:
        j = days.get(x)
        if j is None:
            ecarts["absent"] += 1
            continue
        veille = days.get(x - timedelta(days=1))
        if j.get("statut") != "OK":
            ecarts["statut"] += 1
        elif (j.get("valides") or 0) < FIAB_COUVERTURE_MIN * FIAB_POINTS_JOUR:
            ecarts["couverture"] += 1
        elif j.get("aberrants"):
            ecarts["aberrant"] += 1
        elif (veille and not j.get("remplissage") and veille.get("dernier_l") is not None and j.get("premier_l") is not None
              and abs(j["premier_l"] - veille["dernier_l"]) > FIAB_SAUT_MAX_L):
            ecarts["saut"] += 1
        else:
            ok += 1
    return {"fiabilite_pct": round(100 * ok / FIAB_JOURS, 1), "fiabilite_jours_fiables": ok, "fiabilite_jours": FIAB_JOURS,
            "fiabilite_debut": debut.isoformat(), "fiabilite_fin": d.isoformat(), "fiabilite_criteres": list(FIAB_CRITERES),
            "fiabilite_ecarts": {FIAB_MOTIFS[k]: n for k, n in ecarts.items() if n}}


# ── Statut de fiabilité Fuel Sensor (16/12/2026) : 3 contrôles avec les données de cuve, sur les 60 jours avant le relevé ────────
CERT_JOURS = 60
CERT_CAP_MARGE = 0.02          # contrôle 1 : niveau ≤ capacité de la cuve (Base cuves) + 2 %
CERT_RATIO = (0.85, 1.15)      # contrôle 2 : hausse vue par le capteur ÷ quantité livrée
CERT_LIV_ECART_L = 30.0        #   … ou écart ≤ 30 L (petites livraisons)
CERT_LIV_MIN_L = 20.0          #   livraison < 20 L : trop petite pour juger
CERT_JAUGE_PCT, CERT_JAUGE_MIN_L = 0.05, 50.0   # contrôle 3 : écart capteur − jauge ≤ max(5 % de la capacité, 50 L)
CERT_LIBELLES = {"CERTIFIE": "Certifié", "PROBABLE": "Probable", "DECALE": "Décalé", "NON_CERTIFIE": "Non fiable",      # F8 : à ne pas confondre avec la certification du site
                 "SANS_PREUVE": "Sans preuve"}
CERT_REGLE = ("Statut calculé avec les données de cuve sur les 60 jours avant le relevé : "
              "1) niveau du capteur ≤ capacité de la cuve (fichier Base cuves) + 2 % ; "
              "2) à chaque livraison ENOC clôturée, hausse vue par le capteur = quantité livrée à ±15 % (ou ±30 L) ; "
              "3) niveau du capteur = jauge manuelle du même jour (sociétés de gardiennage, niveau après ENOC) à ±max(5 % de la capacité, 50 L). "
              "Certifié : fiabilité ≥ seuil, aucun contrôle en échec, au moins 2 livraisons confirmées. Probable : une seule preuve. "
              "Décalé : livraisons justes mais écart constant avec la jauge. Non fiable : fiabilité < seuil ou un contrôle en échec. "
              "Sans preuve : ni livraison ni jauge sur 60 jours.")


def _fr(d: date) -> str:
    return d.strftime("%d/%m")


def fms_certification(days: dict, d: date, pct: float | None, cap: float | None, livraisons: list, jauges: list,
                      seuil: float = 90.0) -> dict | None:
    """Statut de fiabilité du Fuel Sensor au jour `d` (règle CERT_REGLE). days = lignes journalières VW_FUEL_REPORT du site
    ({jour: {"premier_l", "dernier_l", "refill_l"}}) ; livraisons = [{"jour", "qte", "ref"}] (ENOC clôturées) ;
    jauges = [{"jour", "litres", "source", "fin_de_jour"}]. Pas de fiabilité calculée (aucune donnée FMS) : None."""
    if pct is None:
        return None
    debut = d - timedelta(days=CERT_JOURS - 1)
    dans = lambda j: debut <= j <= d  # noqa: E731
    ctl = []
    # 1. la cuve contient le capteur
    lv = [v for j, x in days.items() if dans(j) for v in (x.get("premier_l"), x.get("dernier_l")) if v is not None]
    c1 = None
    if cap and lv:
        hi, lo = max(lv), min(lv)
        c1 = hi <= cap * (1 + CERT_CAP_MARGE) and lo >= 0
        ctl.append({"controle": "1. Capacité de la cuve", "resultat": "OK" if c1 else "ÉCHEC",
                    "detail": f"niveau du capteur entre {lo:.0f} et {hi:.0f} L pour une cuve de {cap:.0f} L"})
    else:
        ctl.append({"controle": "1. Capacité de la cuve", "resultat": "non vérifiable",
                    "detail": "capacité absente du fichier Base cuves" if not cap else "aucun niveau du capteur"})
    # 2. livraisons
    ok2, ko2, det2 = 0, 0, []
    for lvr in sorted((x for x in livraisons if dans(x["jour"])), key=lambda x: x["jour"]):
        q = lvr["qte"]
        if q < CERT_LIV_MIN_L:
            continue
        j, j2 = days.get(lvr["jour"]), days.get(lvr["jour"] + timedelta(days=1))
        if j is None:
            det2.append(f"{lvr['ref']} {q:.0f} L le {_fr(lvr['jour'])} : pas de donnée du capteur ce jour-là")
            continue
        vu = (j.get("refill_l") or 0) or ((j2 or {}).get("refill_l") or 0)
        bon = vu > 0 and (CERT_RATIO[0] <= vu / q <= CERT_RATIO[1] or abs(vu - q) <= CERT_LIV_ECART_L)
        ok2, ko2 = ok2 + bon, ko2 + (not bon)
        det2.append(f"{lvr['ref']} {q:.0f} L livrés le {_fr(lvr['jour'])} → capteur "
                    + (f"+{vu:.0f} L ({100 * vu / q:.0f} %)" if vu > 0 else "aucune hausse") + (" ✓" if bon else " ✗"))
    c2 = None if ok2 == ko2 else ok2 > ko2
    ctl.append({"controle": "2. Livraisons ENOC", "resultat": "non vérifiable" if c2 is None and not (ok2 or ko2)
                else ("indécis" if c2 is None else ("OK" if c2 else "ÉCHEC")),
                "detail": "; ".join(det2) or "aucune livraison clôturée sur 60 jours"})
    # 3. jauge manuelle du même jour
    tol = max(CERT_JAUGE_PCT * cap, CERT_JAUGE_MIN_L) if cap else CERT_JAUGE_MIN_L
    ecarts, det3 = [], []
    for g in sorted((x for x in jauges if dans(x["jour"])), key=lambda x: x["jour"]):
        j = days.get(g["jour"]) or {}
        vals = [v for v in (j.get("premier_l"), j.get("dernier_l")) if v is not None]
        if not vals:
            continue
        L = g["litres"]
        if g.get("fin_de_jour") and j.get("dernier_l") is not None:
            e = j["dernier_l"] - L
        else:   # heure du relevé inconnue : écart au niveau du capteur le plus proche dans la journée
            e = 0.0 if min(vals) <= L <= max(vals) else (min(vals) - L if L < min(vals) else max(vals) - L)
        ecarts.append(e)
        det3.append(f"{g['source']} {L:.0f} L le {_fr(g['jour'])} : écart capteur {e:+.0f} L" + (" ✓" if abs(e) <= tol else " ✗"))
    ok3 = sum(1 for e in ecarts if abs(e) <= tol)
    ko3 = len(ecarts) - ok3
    decalage = None
    if ko3 > ok3:
        same = all(e > 0 for e in ecarts) or all(e < 0 for e in ecarts)
        if same and max(ecarts) - min(ecarts) <= tol and c2 is not False:
            decalage = sorted(ecarts)[len(ecarts) // 2]
    c3 = None if not ecarts else ok3 >= ko3
    ctl.append({"controle": "3. Jauge manuelle", "resultat": "non vérifiable" if c3 is None else (
                "OK" if c3 else (f"décalé de {decalage:+.0f} L" if decalage is not None else "ÉCHEC")),
                "detail": ("; ".join(det3) + f" (toléré ±{tol:.0f} L)") if det3 else "aucune jauge manuelle sur 60 jours"})
    if pct < seuil:
        code, pourquoi = "NON_CERTIFIE", f"fiabilité du signal {pct:g} % < {seuil:g} %"
    elif c1 is False:
        code, pourquoi = "NON_CERTIFIE", "niveau au-dessus de la capacité de la cuve"
    elif c2 is False:
        code, pourquoi = "NON_CERTIFIE", "le capteur ne retrouve pas les livraisons ENOC"
    elif decalage is not None:
        code, pourquoi = "DECALE", f"livraisons justes mais lecture décalée de {decalage:+.0f} L par rapport à la jauge"
    elif c3 is False:
        code, pourquoi = "NON_CERTIFIE", "écart avec la jauge manuelle au-delà de la tolérance"
    elif ok2 >= 2:
        code, pourquoi = "CERTIFIE", f"{ok2} livraisons confirmées" + (f" et {ok3} jauge(s) concordante(s)" if ok3 else "")
    elif ok2 + ok3 >= 1:
        code, pourquoi = "PROBABLE", "une seule preuve (" + (f"{ok2} livraison" if ok2 else f"{ok3} jauge") + ")"
    else:
        code, pourquoi = "SANS_PREUVE", "ni livraison ni jauge vérifiable sur 60 jours"
    return {"code": code, "libelle": CERT_LIBELLES[code], "pourquoi": pourquoi, "decalage_l": decalage, "controles": ctl,
            "regle": CERT_REGLE, "periode": f"du {debut:%d/%m/%Y} au {d:%d/%m/%Y}"}


def cert_statuts_retenus() -> set | None:
    """Statuts de fiabilité qui laissent retenir le Fuel Sensor pour le stock (mois sans fichier de clôture). Défaut :
    Certifié, Probable, Sans preuve (Décalé et Non certifié écartés). Vide : contrôle désactivé (None)."""
    from django.conf import settings
    v = str(getattr(settings, "FUEL_FMS_CERTIFICATION_STATUTS", "CERTIFIE,PROBABLE,SANS_PREUVE"))
    s = {x.strip().upper() for x in v.split(",") if x.strip()}
    return s or None


def _cert_inputs(sites: list, lo: date, hi: date) -> tuple[dict, dict, dict]:
    """Capacités (Base cuves), livraisons ENOC clôturées et jauges manuelles des sites entre lo et hi (lecture en base)."""
    from django.utils import timezone

    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ

    caps = tank_capacities(sites)
    tz = timezone.get_current_timezone()
    a = timezone.make_aware(datetime.combine(lo, datetime.min.time()), tz)
    b = timezone.make_aware(datetime.combine(hi + timedelta(days=1), datetime.min.time()), tz)
    livs: dict = {}
    jauges: dict = {}
    for sid, ref, st, when, qa, qi, apres in (EQ.objects.filter(site_id_resolved__in=sites, type_family__in=REFUEL_FAMILIES,
                                                                 actual_operation_at__gte=a, actual_operation_at__lt=b)
                                              .values_list("site_id_resolved", "enoc_reference", "raw_status", "actual_operation_at",
                                                           "actual_quantity_l", "integrated_quantity_l", "tank_level_after_l")):
        if str(st or "").lower() not in PONCTION_FAITE:   # livraison clôturée seulement (quantité réellement versée)
            continue
        j = timezone.localtime(when, tz).date()
        q = _f(qa) if qa is not None else _f(qi)
        if q:
            livs.setdefault(sid.upper(), []).append({"jour": j, "qte": float(q), "ref": ref or "ticket"})
        ap = _f(apres)
        if ap and (q is None or abs(ap - q) >= 0.5):   # niveau après = quantité livrée : saisie erronée, pas une jauge
            jauges.setdefault(sid.upper(), []).append({"jour": j, "litres": ap, "source": f"niveau après ENOC {ref or ''}".strip(),
                                                       "fin_de_jour": True})
    days = [lo + timedelta(days=i) for i in range((hi - lo).days + 1)]
    for (sid, j), lst in guard_file_readings({(s, x) for s in sites for x in days}).items():
        for g in lst:
            if g.get("litres"):
                jauges.setdefault(sid.upper(), []).append({"jour": j, "litres": float(g["litres"]), "source": g.get("ref") or "gardiennage",
                                                           "fin_de_jour": False})
    return {k.upper(): v for k, v in caps.items()}, livs, jauges


def _fetch_fms_reliability(pairs) -> tuple[dict, str | None]:
    """(site, jour) → fiabilité Fuel Sensor, lue dans Snowflake VW_FUEL_REPORT (SELECT seulement). Plusieurs lignes pour un
    même site et un même jour (plusieurs DATA_ID) : la plus défavorable (moins de mesures, statut non OK, niveaux différents)."""
    from fuel_tracking.services import fuel_daily_facts_snowflake as M

    sites = sorted({s.upper() for s, _ in pairs})
    lo = min(d for _, d in pairs) - timedelta(days=max(FIAB_JOURS, CERT_JOURS))   # + la veille (saut) ; 60 j pour le statut
    hi = max(d for _, d in pairs)
    params = {f"s{i}": s for i, s in enumerate(sites)} | {"lo": lo, "hi": hi}
    try:
        conn = M._connect()
        try:
            cur = conn.cursor()
            cur.execute(f"""
                SELECT UPPER(SITE_ID), DATE,
                       IFF(MIN(QUALITY_STATUS) = MAX(QUALITY_STATUS), MAX(QUALITY_STATUS), 'CONTRADICTOIRE'),
                       MIN(VALID_POINT_COUNT),
                       SUM(COALESCE(ISOLATED_SPIKE_COUNT, 0) + COALESCE(NEGATIVE_POINT_COUNT, 0) + COALESCE(OVER_CAPACITY_POINT_COUNT, 0)),
                       IFF(MIN(FIRST_VALID_LEVEL) = MAX(FIRST_VALID_LEVEL), MAX(FIRST_VALID_LEVEL), NULL),
                       IFF(MIN(LAST_VALID_LEVEL) = MAX(LAST_VALID_LEVEL), MAX(LAST_VALID_LEVEL), NULL),
                       BOOLOR_AGG(COALESCE(REFILL_DETECTED, FALSE)),
                       MAX(COALESCE(ESTIMATED_REFILL_VOLUME_L, 0))   -- nom réel de la colonne (REFILL_VOLUME_L n'existe pas : erreur depuis le 16/12)
                FROM {M.FUEL_REPORT}.VW_FUEL_REPORT
                WHERE DATE BETWEEN %(lo)s AND %(hi)s AND UPPER(SITE_ID) IN ({", ".join(f"%({k})s" for k in params if k.startswith("s"))})
                GROUP BY 1, 2
            """, params)
            raw = cur.fetchall()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 — Snowflake indisponible : n.d. avec message, jamais 0
        logger.warning("Fiabilité Fuel Sensor non lue : %s — %s", type(e).__name__, str(e).splitlines()[0][:200] if str(e) else "")
        return {}, "Snowflake indisponible : fiabilité Fuel Sensor n.d. pour le moment."
    by_site: dict = {}
    for sid, d, statut, val, aberr, first, last, refill, refill_l in raw:
        d = d.date() if isinstance(d, datetime) else d
        by_site.setdefault(sid, {})[d] = {"statut": statut, "valides": val, "aberrants": int(aberr or 0), "premier_l": _f(first),
                                          "dernier_l": _f(last), "remplissage": bool(refill), "refill_l": _f(refill_l)}
    out = {(s, d): fms_reliability(by_site.get(s.upper(), {}), d) for s, d in pairs}
    try:   # statut de fiabilité (contrôles cuve) : données en base ; une erreur ne bloque jamais le taux
        caps, livs, jauges = _cert_inputs(sites, lo, hi)
        seuil = fms_seuil_auto_pct()
        for (s, d), v in out.items():
            c = fms_certification(by_site.get(s.upper(), {}), d, v.get("fiabilite_pct"), caps.get(s.upper()),
                                  livs.get(s.upper(), []), jauges.get(s.upper(), []), seuil)
            if c:
                v["certification"] = c
    except Exception as e:  # noqa: BLE001
        logger.warning("Statut de fiabilité Fuel Sensor non calculé : %s", type(e).__name__)
    return out, None


# ── Relevé ENOC retenu : le plus récent du jour entre le gardien et les refuelings (règle validée le 30/11/2026) ─────────────
REFUEL_FAMILIES = ("TOTAL_CARD", "TRUCK")
REFUEL_COHERENCE_L = 10.0   # niveau après ≠ niveau avant + quantité ajoutée au-delà de 10 L : niveau après écarté
REFUEL_REJECTED = {"rejected", "cancelled", "canceled", "annule", "annulé", "refused", "refuse", "refusé"}
REFUEL_APPROVED = {"validated", "approved", "approuve", "approuvé", "valide", "validé"}


def _level_ok(litres, cm) -> float | None:
    """Niveau en litres utilisable : 0 L sans hauteur en cm = valeur par défaut d'ENOC (pas une mesure) ; cm seuls : non convertis ;
    même nombre en litres et en cm (ex. 3 L / 3 cm) = hauteur recopiée dans le champ litres (règle du 03/12/2026) : écarté."""
    v = _f(litres)
    if v is None or (v == 0 and cm is None):
        return None
    if cm is not None and _f(cm) == v:
        return None
    return v


def ticket_importe(m: dict) -> bool:
    """Ticket ENOC saisi APRÈS coup par l'import du fichier Ops « Suivi refueling » (ex. SUIVI-2610-0095 : opération du 02/10,
    demande créée le 03/12, observation « Import suivi refueling Octobre 2026 ») : sa « clôture » n'est pas celle du
    technicien sur site (ENOC : « demande terminée avant la mise en place de la clôture détaillée »)."""
    if "import suivi refueling" in str(m.get("comment") or "").lower():
        return True
    req, op = m.get("requested_at"), m.get("actual_operation_at")
    return req is not None and op is not None and (req - op).total_seconds() > 86400


def _apres_mesure(m: dict, avant: float | None, qte: float | None) -> bool:
    """Le niveau APRÈS d'un ticket de refueling est-il une mesure du technicien à la clôture ? Non quand le ticket a été saisi
    après coup par l'import du fichier Ops (ticket_importe), quand il vient de la demande (champ lu hors de l'opération,
    cf. field_sources) ou quand, sans hauteur en cm, il vaut exactement niveau avant + quantité (valeur recopiée / calculée)."""
    if ticket_importe(m):
        return False
    src = str(((m.get("field_sources") or {}).get("level_after_l") or (m.get("field_sources") or {}).get("level_after") or "")).lower()
    if src.startswith("request"):
        return False
    a = _f(m.get("tank_level_after_l"))
    if m.get("tank_level_after_cm") is None and a is not None and avant is not None and qte is not None and abs(a - (avant + qte)) < 0.5:
        return False
    return True


def _approuve(m: dict) -> float | None:
    """Quantité approuvée d'une demande de refueling ; 0 ou moins = valeur par défaut d'ENOC tant que la demande n'est pas
    approuvée, pas une approbation (absent ≠ 0, règle du 10/12/2026)."""
    v = _f(m.get("approved_quantity_l"))
    return v if v is not None and v > 0 else None


# Plafond physique d'un relevé de stock quand la capacité de la cuve est inconnue (règle du 10/12/2026) ; capacité connue :
# STOCK_MARGE_CAPACITE × capacité. Au-delà : erreur de saisie (ex. 111 311 L sur ZIG_0568), relevé écarté.
STOCK_MAX_L = 20000.0
STOCK_MARGE_CAPACITE = 1.05


def stock_plausible(litres, cap) -> tuple[bool, str | None]:
    """(retenable, raison) : un stock au-delà de 105 % de la capacité de la cuve (ou de 20 000 L si elle est inconnue) n'est
    pas une mesure."""
    v = _f(litres)
    if v is None:
        return True, None
    lim = STOCK_MARGE_CAPACITE * float(cap) if cap else STOCK_MAX_L
    if v > lim:
        quoi = f"105 % de la capacité de la cuve ({float(cap):g} L)" if cap else f"{STOCK_MAX_L:g} L (capacité de la cuve inconnue)"
        return False, f"{v:g} L au-delà de {quoi} : erreur de saisie probable, relevé écarté (règle du 10/12/2026)"
    return True, None


def tank_capacities(site_ids) -> dict:
    """site → capacité totale des cuves actives non rejetées (L) ; aucune cuve renseignée : absent."""
    from fuel_tracking.models import FuelTankMaster as T

    out: dict = {}
    for sid, cap in (T.objects.filter(site_id__in=list(site_ids), active=True).exclude(validation_status="REJETEE")
                     .values_list("site_id", "capacity_l")):
        if cap is not None and float(cap) > 0:
            out[sid] = out.get(sid, 0.0) + float(cap)
    return out


def refuel_readings(movs, tanks: dict | None = None) -> dict:
    """Mouvements ENOC qualifiés (dicts) → (site, jour) → relevés de refueling :
      - niveau / compteur AVANT, à l'heure de création de la demande ;
      - niveau / compteur APRÈS de l'opération clôturée, à l'heure du refueling (écarté s'il contredit avant + quantité
        ajoutée de plus de REFUEL_COHERENCE_L) ;
      - demande validée non clôturée : niveau avant + quantité approuvée, à la date de refueling prévue (« estimé »).
    Le compteur est une mesure indépendante du niveau : gardé même si le niveau est absent, à 0 L sans cm ou incohérent.
    Demandes rejetées / annulées : ignorées. Compteur 0 h : valeur par défaut, ignorée."""
    from django.utils import timezone

    loc = lambda t: timezone.localtime(t).replace(tzinfo=None) if t is not None and timezone.is_aware(t) else t  # noqa: E731
    hm = lambda v: _f(v) if _f(v) else None  # noqa: E731
    out: dict = {}
    movs = list(movs)
    conv = enoc_cm_converti()
    p1 = enoc_avant_plus_livre()
    if conv and tanks is None:
        from fuel_tracking.services import stock_registry as R
        tanks = R.site_tanks({m.get("site_id_resolved") for m in movs if m.get("site_id_resolved")})

    def put(site, t, **kw):
        if site and t is not None:
            out.setdefault((site, t.date()), []).append({"heure": t.isoformat(timespec="minutes"), **kw})

    for m in movs:
        if str(m.get("raw_status") or "").lower() in REFUEL_REJECTED:
            continue
        site, ref, fam = m.get("site_id_resolved"), m.get("enoc_reference"), m.get("type_family")
        base = {"ref": ref, "mouvement": m.get("id"), "famille": fam}
        avant = _level_ok(m.get("tank_level_before_l"), m.get("tank_level_before_cm"))
        avant_cm = None
        if avant is None and conv:   # option C : hauteur avant convertie avec la cuve du site
            avant_cm = avant = _cm_litres((tanks or {}).get(site) or [], m.get("tank_level_before_cm"))
        cpt_avant = hm(m.get("generator_hourmeter_before_h"))
        if m.get("tank_level_before_l") is not None and avant is None:
            same = m.get("tank_level_before_cm") is not None and _f(m.get("tank_level_before_cm")) == _f(m.get("tank_level_before_l"))
            put(site, loc(m.get("requested_at")), type="ecarte", **base,
                motif=(f"niveau avant {_f(m.get('tank_level_before_l')):g} L = {_f(m.get('tank_level_before_cm')):g} cm : hauteur recopiée en litres, "
                       f"écarté ({ref})") if same else f"niveau avant 0 L sans hauteur ({ref})")
        # compteur = mesure indépendante du niveau : gardé même si le niveau est absent ou écarté
        t_op = loc(m.get("actual_operation_at"))   # ticket clôturé = opération enregistrée (statut « done »)
        # niveau avant = à la création de la demande ; ticket saisi après coup (import) : à l'heure de l'opération, jamais à la
        # date de l'import (sinon un relevé d'octobre apparaîtrait en décembre)
        t_avant = t_op if t_op is not None and ticket_importe(m) else loc(m.get("requested_at"))
        if avant is not None or cpt_avant is not None:
            # cloture / approuve_l : pour l'algo ENOC du 05/12/2026 (enoc_litres_retenables)
            put(site, t_avant, type="avant", litres=avant, compteur=cpt_avant, cloture=t_op is not None,
                approuve_l=_approuve(m), **base)
        qty = _f(m.get("actual_quantity_l"))
        if t_op is not None:
            apres = _level_ok(m.get("tank_level_after_l"), m.get("tank_level_after_cm"))
            apres_cm = None
            if conv and m.get("tank_level_after_cm") is not None and (apres is None or (qty is not None and abs(apres - qty) < 0.5)):
                # option C : litres inutilisables ou égaux à la quantité livrée → hauteur mesurée convertie avec la cuve
                apres_cm = _cm_litres((tanks or {}).get(site) or [], m.get("tank_level_after_cm"))
                if apres_cm is not None:
                    apres = apres_cm
            tol = max(REFUEL_COHERENCE_L, estime_tolerance_l()) if (apres_cm is not None or avant_cm is not None) else REFUEL_COHERENCE_L
            # P1 : niveau après = quantité livrée (quantité saisie à la place du niveau), sans hauteur convertie
            apres_eq_qte = apres is not None and apres_cm is None and qty is not None and abs(apres - qty) < 0.5
            if apres is not None and avant is not None and qty is not None and abs(apres - (avant + qty)) > tol:
                put(site, t_op, type="ecarte", motif=(f"niveau après {apres:g} L ≠ avant {avant:g} L + ajoutée {qty:g} L ({ref}) : "
                                                     "niveau après écarté"), **base)
                apres = None
            cpt_apres = hm(m.get("generator_hourmeter_after_h"))
            # Ticket clôturé SANS niveau après mesuré par le technicien (règle du 04/12/2026, ex. SUIVI-2610-0095 STL_0633 :
            # « demande terminée avant la mise en place de la clôture détaillée ») : niveau après absent, ou recopié de la
            # demande (avant + quantité, sans hauteur en cm) → seulement une estimation ; le relevé de terrain passe devant.
            # (un niveau après mesuré mais incohérent, écarté ci-dessus, ne donne pas d'estimation : on ne sait pas qui se trompe)
            q_est = qty if qty is not None else _f(m.get("approved_quantity_l"))
            sans_mesure = _level_ok(m.get("tank_level_after_l"), m.get("tank_level_after_cm")) is None
            importe = ticket_importe(m)
            if apres_cm is not None:
                sans_mesure = False   # hauteur mesurée par le technicien, convertie : c'est une mesure
            elif apres is not None and not _apres_mesure(m, avant, q_est):
                apres, sans_mesure = None, True
            if apres is not None or cpt_apres is not None:
                put(site, t_op, type="apres", litres=apres, compteur=cpt_apres, quantite_l=qty, **base,
                    **({"cm_converti": True} if apres_cm is not None else {}))
            if apres is None and sans_mesure and avant is not None and q_est is not None:
                put(site, t_op, type="apres_estime", litres=round(avant + q_est, 3), compteur=None, quantite_l=q_est, cloture=True,
                    importe=importe, **base, **({"avant_plus_livre": True} if p1 and qty else {}))
            elif p1 and apres is None and apres_eq_qte and avant is not None and qty:
                put(site, t_op, type="apres_estime", litres=round(avant + qty, 3), compteur=None, quantite_l=qty, cloture=True,
                    importe=importe, avant_plus_livre=True, **base)
        elif str(m.get("raw_status") or "").lower() in REFUEL_APPROVED and avant is not None and _approuve(m) is not None:
            appr = _approuve(m)
            put(site, loc(m.get("planned_at") or m.get("approved_at")), type="apres_estime", litres=round(avant + appr, 3), compteur=None,
                quantite_l=appr, **base)
    return out


def _refuel_readings(pairs) -> dict:
    """Relevés de refueling des (site, jour) demandés, lus dans NOTRE base (copie ENOC de la synchro automatique)."""
    from django.db.models import Q

    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ

    if not pairs:
        return {}
    sites = {s for s, _ in pairs}
    lo = datetime.combine(min(d for _, d in pairs), datetime.min.time()) - timedelta(days=1)
    hi = datetime.combine(max(d for _, d in pairs), datetime.min.time()) + timedelta(days=2)
    from django.utils import timezone

    lo, hi = timezone.make_aware(lo), timezone.make_aware(hi)
    win = Q()
    for f in ("requested_at", "actual_operation_at", "planned_at", "approved_at"):
        win |= Q(**{f"{f}__gte": lo, f"{f}__lt": hi})
    movs = (EQ.objects.filter(win, site_id_resolved__in=sites, type_family__in=REFUEL_FAMILIES)
            .values("id", "site_id_resolved", "enoc_reference", "type_family", "raw_status", "requested_at", "actual_operation_at",
                    "planned_at", "approved_at", "tank_level_before_l", "tank_level_before_cm", "tank_level_after_l",
                    "tank_level_after_cm", "actual_quantity_l", "approved_quantity_l", "generator_hourmeter_before_h",
                    "generator_hourmeter_after_h", "field_sources", "comment"))
    return {k: v for k, v in refuel_readings(movs).items() if k in pairs}


def enoc_cm_converti() -> bool:
    """Option C (proposition du Fuel Manager du 15/12/2026, à valider après simulation) : la hauteur en cm d'un ticket de
    refueling est convertie en litres avec la cuve du site quand les litres du ticket sont inutilisables (0 L par défaut,
    hauteur recopiée dans le champ litres) ou, pour le niveau APRÈS, égaux à la quantité livrée (quantité saisie à la place
    du niveau, ex. FUEL-261119-GV : 100 L / 13,5 cm). Mêmes règles de conversion que les fichiers de gardiennage. Défaut : non."""
    from django.conf import settings
    return bool(getattr(settings, "FUEL_ENOC_CM_CONVERTI", False)) or enoc_cm_geometrique()


def enoc_cm_geometrique() -> bool:
    """P3 (validée par le Fuel Manager le 15/12/2026) : comme l'option C, plus le volume géométrique de la cuve (avec réserve)
    quand la plaque est inconnue ou que l'écart plaque / géométrie ne dépasse pas FUEL_ENOC_CM_ECART_PLAQUE_MAX (15 % : écart
    normal des cuves à fond bombé, ex. HC-5000 à 9 %). Défaut : non."""
    from django.conf import settings
    return bool(getattr(settings, "FUEL_ENOC_CM_GEOMETRIQUE", False))


def enoc_avant_plus_livre() -> bool:
    """P1 (validée par le Fuel Manager le 15/12/2026) : ticket clôturé dont le niveau après est inutilisable (absent, 0 L, ou
    égal à la quantité livrée = quantité saisie à la place du niveau) mais dont le niveau avant est utilisable → stock après
    ravitaillement = niveau avant + quantité livrée, estimé avec réserve. Un relevé de terrain passe devant. Défaut : non."""
    from django.conf import settings
    return bool(getattr(settings, "FUEL_ENOC_AVANT_PLUS_LIVRE", False))


def enoc_plus_recent_valable() -> bool:
    """Option D (proposition du Fuel Manager du 15/12/2026) : relevé ENOC du jour = le plus récent qui donne une valeur
    UTILISABLE entre sociétés de gardiennage, gardien et refueling. Sans l'option, le plus récent est pris même si la règle
    des tickets l'écarte ensuite (ex. ticket clôturé sans niveau après), et le relevé de gardiennage du même jour est perdu.
    Défaut : non."""
    from django.conf import settings
    return bool(getattr(settings, "FUEL_ENOC_PLUS_RECENT_VALABLE", False))


def estime_tolerance_l() -> float:
    from django.conf import settings
    return float(getattr(settings, "FUEL_ESTIME_TOLERANCE_L", 50))


def _cm_litres(tanks: list, cm) -> float | None:
    """Litres d'une hauteur en cm de ticket ENOC (option C) : conversion certifiée (cuve validée avec plaque ou abaque), sinon
    estimation avec réserve si une seule cuve et guard_cm_estime() (mêmes règles que les fichiers de gardiennage). Rien sinon."""
    from fuel_tracking.services import stock_registry as R
    from fuel_tracking.services import tank_conversion as TC

    v = _f(cm)
    if v is None or v <= 0 or not tanks:
        return None
    res = TC.convert(v, "CM", tanks)
    if res.status == TC.VALID and res.level_liters is not None:
        return round(res.level_liters, 3)
    if len(tanks) == 1 and guard_cm_estime():
        est, _ = TC.estimate_cm(v, tanks[0], R.proposed_tank_min_score())
        if est is not None:
            return round(est.liters, 3)
    if len(tanks) == 1 and enoc_cm_geometrique() and res.status == TC.GEOMETRIC_ONLY:
        from django.conf import settings
        codes = {m.get("code") for m in (res.messages or [])}
        if "PLATE_MISSING" in codes and res.geometric_l is not None:
            return round(res.geometric_l, 3)
        ecart = float(getattr(settings, "FUEL_ENOC_CM_ECART_PLAQUE_MAX", 0.15))
        if "PLATE_INCOHERENT" in codes and res.k and abs(1 / res.k - 1) <= ecart and res.calibrated_l is not None:
            return round(res.calibrated_l, 3)
    return None


def guard_cm_estime() -> bool:
    """Litres estimés (cm + cuve proposée, avec réserve) des fichiers de gardiennage admis comme stock (défaut : oui)."""
    from django.conf import settings
    return bool(getattr(settings, "FUEL_GUARD_CM_ESTIME", True))


def guard_file_readings(pairs) -> dict:
    """(site, jour) → [relevé] des fichiers des sociétés de gardiennage (Loliforce / SCSS) importés, du jour exact. Litres
    connus (saisis, ou convertis depuis les cm avec une cuve validée) ; sinon, si toutes les cuves du jour ont une estimation
    « avec réserve » (cm + cuve proposée, cf. guard_cm_estime), relevé ESTIMÉ (type gardien_fichier_estime) ; plusieurs cuves
    le même jour : somme ; une cuve sans valeur : rien (jamais une somme partielle)."""
    from django.utils import timezone

    from fuel_tracking.models import FuelStockObservation as Obs

    pairs = {(s, d) for s, d in pairs if s and d}
    if not pairs:
        return {}
    grouped: dict = {}
    qs = (Obs.objects.filter(source_type__in=("LOLIFORCE", "SCSS"), site_id__in={s for s, _ in pairs},
                             observation_datetime__date__in={d for _, d in pairs})
          .exclude(validation_status="REJECTED")
          .values("site_id", "observation_datetime", "level_liters", "estimated_liters", "estimation_mode", "hour_meter",
                  "source_type", "source_reference"))
    for o in qs:
        k = (o["site_id"], timezone.localtime(o["observation_datetime"]).date())
        if k in pairs:
            grouped.setdefault((*k, o["source_type"]), []).append(o)
    out: dict = {}
    estime_ok = guard_cm_estime()
    for (site, day, src), obs in grouped.items():
        typ, litres = "gardien_fichier", None
        if all(o["level_liters"] is not None for o in obs):
            litres = round(sum(float(o["level_liters"]) for o in obs), 3)
        elif estime_ok and all(o["level_liters"] is not None or (o["estimated_liters"] is not None
                                                                 and o["estimation_mode"] in GUARD_ESTIMATE_MODES) for o in obs):
            typ = "gardien_fichier_estime"
            litres = round(sum(float(o["level_liters"] if o["level_liters"] is not None else o["estimated_liters"]) for o in obs), 3)
        cpt = next((float(o["hour_meter"]) for o in obs if o["hour_meter"] is not None), None)
        if litres is None and cpt is None:
            continue
        out.setdefault((site, day), []).append({"type": typ, "heure": day.isoformat(), "litres": litres, "compteur": cpt,
                                                "ref": f"{src.title()} — {obs[0]['source_reference'] or ''}".strip(" —")})
    return out


def enoc_reading(guard: dict | None, refuels: list | None, files: list | None = None) -> dict:
    """Relevé ENOC retenu pour un site et un jour : le PLUS RÉCENT entre le relevé de gardien (heure de saisie ; heure inconnue
    = début de journée) et les relevés de refueling (avant / après / estimé). Quantité et compteur : chacun le plus récent
    renseigné. Rien : litres et compteur None (jamais 0)."""
    cands = [x for x in (refuels or []) if x.get("type") != "ecarte"] + list(files or [])
    if enoc_plus_recent_valable():   # option D : seuls les relevés qui donnent une valeur utilisable concourent
        cands = [x for x in cands if _releve_valable(x)]
    if guard and (guard.get("litres") is not None or guard.get("compteur") is not None):
        cands.append({"type": "gardien", "heure": guard.get("heure"), "litres": guard.get("litres"), "compteur": guard.get("compteur")})
    # même heure : le niveau APRÈS le refueling (mesuré ou estimé) passe après le niveau AVANT de la même opération
    key = lambda x: (x.get("heure") or "", x.get("type") in ("apres", "apres_estime"))  # noqa: E731
    lit = max((x for x in cands if x.get("litres") is not None), key=key, default=None)
    cpt = max((x for x in cands if x.get("compteur") is not None), key=key, default=None)
    label = lambda x: ({"gardien": SRC_GUARD, "gardien_fichier": SRC_GUARD_FILE, "gardien_fichier_estime": SRC_GUARD_FILE_EST}  # noqa: E731
                       .get(x["type"], SRC_REFUEL)) if x else None
    return {"litres": lit["litres"] if lit else None, "compteur": cpt["compteur"] if cpt else None, "source": label(lit), "source_compteur": label(cpt),
            "releve": lit, "releve_compteur": cpt, "nb_releves": len(cands),
            "ecartes": [x["motif"] for x in (refuels or []) if x.get("type") == "ecarte"] or None}


def _releve_valable(x: dict) -> bool:
    """Relevé ENOC qui donnera une valeur retenable (enoc_litres_retenables) : gardien, sociétés de gardiennage, niveau après
    mesuré ; ticket non clôturé avec niveau avant + quantité approuvée ou estimation de la demande. Le compteur seul reste."""
    t = x.get("type")
    if x.get("litres") is None:
        return x.get("compteur") is not None
    if t in ("gardien", "gardien_fichier", "gardien_fichier_estime", "apres", "fm"):
        return True
    if x.get("cloture"):
        return t == "apres_estime" and bool(x.get("avant_plus_livre")) and enoc_avant_plus_livre()
    if t == "avant":
        return x.get("approuve_l") is not None
    return t == "apres_estime"


def _fm_double_count(rv: dict, x: dict, counted: dict) -> list:
    """Stock de fin = relevé « fm » (méthode du Fuel Manager) : les tickets de ce jour sont compris dans le stock de fin.
      - calculé « niveau avant + quantité approuvée » : la quantité approuvée de chaque ticket du jour pas encore comptée est
        ajoutée aux entrées (tous types et statuts, comme le calcul du stock : la variation repose alors sur le niveau avant) ;
      - « niveau après » mesuré : seules les livraisons Carte Total / Camion non rejetées pas encore comptées sont ajoutées
        (quantité réelle, sinon approuvée)."""
    corr = []
    avant_plus = x.get("calcul") != "niveau après"
    for m in x.get("mouvements") or []:
        if counted.get(m.get("id")) is not None:
            continue
        refuel = m.get("famille") in REFUEL_FAMILIES and str(m.get("statut") or "").lower() not in REFUEL_REJECTED
        if not avant_plus and not refuel:
            continue
        q = m.get("approuve_l") if avant_plus else m.get("quantite_l")
        if not q:
            continue
        key = "carte_total_l" if m.get("famille") == "TOTAL_CARD" else "eydon_l"
        if rv.get(key) is None:
            continue
        rv[key] = round(rv[key] + q, 3)
        corr.append({"colonne": key, "ref": m.get("ref"), "delta_l": q, "releve": "final",
                     "motif": f"{m.get('ref')} : {q:g} L compris dans le stock final (méthode du Fuel Manager, {x.get('calcul')}) : "
                              "ajouté aux entrées de la période"})
    return corr


def refuel_double_count(r: dict, counted: dict) -> None:
    """Le stock retenu est un niveau APRÈS refueling : ce refueling est aligné sur le relevé pour ne pas être compté deux fois.
      - relevé initial : refueling déjà dans le stock initial → retiré des entrées EYDON / CARTE TOTAL de la période ;
      - relevé final : refueling dans le stock final → ajouté aux entrées s'il n'y est pas (quantité intégrée / ajoutée,
        ou approuvée si non clôturé)."""
    rv = r.get("ravitaillement") or {}
    corr = []
    for bloc, quand in (("stock_initial_sources", "initial"), ("stock_final_sources", "final")):
        b = r.get(bloc) or {}
        x = dict((b.get("releve_enoc") or {}).get("releve") or {})
        if (x.get("type") == "avant" and not x.get("cloture") and x.get("approuve_l") is not None
                and b.get("retenue_l") is not None and x.get("litres") is not None and b.get("retenue_l") != x.get("litres")):
            # ticket non clôturé retenu comme niveau avant + quantité approuvée (règle du 05/12/2026) : comme une estimation
            x.update(type="apres_estime", quantite_l=x["approuve_l"])
        if quand == "final" and b.get("source") == SRC_REFUEL and x.get("type") == "fm":
            corr += _fm_double_count(rv, x, counted)
            continue
        if b.get("source") != SRC_REFUEL or x.get("type") not in ("apres", "apres_estime"):
            continue
        key = "carte_total_l" if x.get("famille") == "TOTAL_CARD" else "eydon_l"
        if rv.get(key) is None:
            continue
        deja = counted.get(x.get("mouvement"))
        if quand == "initial" and deja is not None:
            delta = -deja
        elif quand == "final" and deja is None and x.get("quantite_l") is not None:
            delta = x["quantite_l"]
        else:
            continue
        rv[key] = round(rv[key] + delta, 3)
        corr.append({"colonne": key, "ref": x.get("ref"), "delta_l": delta, "releve": quand,
                     "motif": (f"{x.get('ref')} : {abs(delta):g} L déjà compris dans le stock initial (niveau après refueling) : retiré "
                               "des entrées de la période") if delta < 0 else
                              (f"{x.get('ref')} : {delta:g} L compris dans le stock final (niveau après refueling"
                               f"{(', estimé clôturé sans niveau après' if x.get('cloture') else ', estimé non clôturé') if x.get('type') == 'apres_estime' else ''}) : ajouté aux entrées de la période")})
    rv["corrections_refueling"] = corr or None


def _fms_reliabilities(pairs, fetch: bool = True):
    vals, err, _ = _points(PREFIX_FIAB, _fetch_fms_reliability, pairs, fetch)
    return vals, err


def _guard_readings(pairs, fetch: bool = True):
    """(site, jour) → relevé de gardien ENOC du jour exact : cache par paire, ENOC relu seulement pour les paires manquantes."""
    vals, err, _ = _points(PREFIX_GUARD, _fetch_guard, pairs, fetch)
    return vals, err


GUARD_RELECTURE_J = 7   # jours récents : un gardien peut saisir son relevé après la première lecture


def relire_gardiens_vides(sites, au: date | None = None, jours: int = GUARD_RELECTURE_J, depuis: date | None = None) -> str | None:
    """Relit dans ENOC (find seulement) les relevés de gardien des derniers jours gardés en cache « aucun relevé » : lus trop tôt, ils
    resteraient vides 24 h et le calcul de la nuit ne verrait pas une saisie de l'après-midi. Appelée avant le calcul du mois et l'audit,
    pas par les écrans. ENOC muet : le cache est gardé et le message rendu. `depuis` : les jours marqués par une panne d'ENOC sont relus
    depuis cette date, sinon le calcul resterait refusé 10 minutes après le retour d'ENOC."""
    from django.utils import timezone

    au = au or timezone.localdate()
    recents = {(s, au - timedelta(days=i)) for s in sites for i in range(jours)}
    avant = {(s, depuis + timedelta(days=i)) for s in sites for i in range((au - depuis).days + 1)} if depuis else set()
    vus, _ = _cached(PREFIX_GUARD, recents | avant)
    vides = sorted(k for k, v in vus.items() if v.get("_err") or (not v and k in recents))     # marqués par une panne d'ENOC, ou vides
    for i in range(0, len(vides), FETCH_CHUNK):
        lot = set(vides[i:i + FETCH_CHUNK])
        out, err = _fetch_guard(lot)
        if err:
            return err
        try:
            cache.set_many({_pkey(PREFIX_GUARD, *pr): out.get(pr) or {} for pr in lot if out.get(pr) or vus[pr]}, PAIR_TTL_OK)
        except Exception:  # noqa: BLE001 — cache indisponible : la lecture suivante relira ENOC
            return None
    return None


def row_pairs(rows, lines: dict | None = None) -> set:
    """(site, jour) aux Date de Relevé Initiale ET Finale de la ligne du fichier de chaque site (valeurs gardien / FMS lues à ces
    deux dates) ; à défaut, dates du bilan. Mois sans fichier de clôture : + les jours de la fenêtre du stock final automatique."""
    lines = lines if lines is not None else _file_line_values(rows)
    return {(r["site_id"], d) for r in rows for d in (*file_dates(r, lines), *_final_window(r, lines)) if d}


def fms_seuil_auto_pct() -> float:
    from django.conf import settings
    return float(getattr(settings, "FUEL_FMS_SEUIL_AUTO_PCT", FMS_SEUIL_AUTO_PCT))


def end_window() -> tuple[int, int]:
    """PARAM_END_WINDOW (spec v1.2, R-08) : jours avant / après le dernier jour du mois où chercher le relevé de fin."""
    from django.conf import settings
    a, b = getattr(settings, "FUEL_PARAM_END_WINDOW", PARAM_END_WINDOW)
    return int(a), int(b)


def interval_bounds() -> tuple[int, int]:
    """PARAM_INTERVAL_MIN_D / PARAM_INTERVAL_MAX_D (spec v1.2, R-10)."""
    from django.conf import settings
    return (int(getattr(settings, "FUEL_PARAM_INTERVAL_MIN_D", PARAM_INTERVAL_MIN_D)),
            int(getattr(settings, "FUEL_PARAM_INTERVAL_MAX_D", PARAM_INTERVAL_MAX_D)))


def _final_auto(r: dict, lines: dict) -> bool:
    """Vrai si le relevé de fin suit R-08 (novembre et après, sans ligne de fichier de clôture)."""
    fin = (lines.get(r["site_id"]) or {}).get("fin") or {}
    return _app_month(r) and not _custom(r) and not fin.get("periode") and _day((r.get("periode") or {}).get("fin")) is not None


def _end_target(r: dict) -> date | None:
    """Dernier jour du mois de la ligne (cible du relevé de fin, R-08)."""
    return _day((r.get("periode") or {}).get("fin"))


def _final_window(r: dict, lines: dict) -> list:
    """Jours de la fenêtre R-08 autour du dernier jour du mois, du plus proche au plus éloigné (à distance égale : dans le
    mois d'abord) ; hors R-08 : []."""
    if not _final_auto(r, lines):
        return []
    d = _end_target(r)
    a, b = end_window()
    ks = sorted(range(a, b + 1), key=lambda k: (abs(k), k > 0))
    return [d + timedelta(days=k) for k in ks]


def _final_nd_motif(r: dict) -> str:
    """Raison du stock final n.d. (R-08) : aucun relevé admis dans la fenêtre."""
    d = _end_target(r)
    a, b = end_window()
    fms = ("Fuel Sensor déclaré fiable dans le fichier « Fiabilité capteurs »" if fms_final_regle() == "FICHIER"
           else f"Fuel Sensor fiable ≥ {fms_seuil_auto_pct():g} %")
    return (f"R-08 : aucun relevé admis (ENOC ou {fms}) du "
            f"{d + timedelta(days=a):%d/%m/%Y} au {d + timedelta(days=b):%d/%m/%Y}.") if d else "Date de Relevé Finale absente."


def fms_final_regle() -> str:
    """Règle du Fuel Sensor pour le stock FINAL des mois sans fichier de clôture (novembre et après) :
      - « CALCUL » (défaut, règle du 10/12/2026 confirmée par l'utilisateur le 14/12/2026) : fiabilité calculée ≥ FUEL_FMS_SEUIL_AUTO_PCT ;
      - « FICHIER » : statut de fiabilité DÉCLARÉ « Oui » dans le dernier fichier « Fiabilité capteurs » importé (le fichier du
        02/12/2026 n'a aucun « Oui » : aucun Fuel Sensor retenu avec cette règle)."""
    from django.conf import settings
    v = str(getattr(settings, "FUEL_FMS_FINAL_REGLE", "CALCUL")).strip().upper()
    return v if v in ("FICHIER", "CALCUL") else "CALCUL"


def fms_final_retenable(fiab: dict, site: str, d: date | None, has_fms: bool, statuts: dict | None) -> tuple[bool, str | None]:
    """Fuel Sensor retenable pour le stock final des mois sans fichier de clôture, selon fms_final_regle()."""
    if fms_final_regle() == "FICHIER":
        return fms_retenable(fiab, site, d, has_fms, statuts if statuts is not None else {})
    return fms_retenable_auto(fiab, site, d, has_fms)


def fms_retenable_auto(fiab: dict, site: str, d: date | None, has_fms: bool) -> tuple[bool, str | None]:
    """Mois sans fichier de clôture : niveau Fuel Sensor retenu si la fiabilité calculée du jour ≥ fms_seuil_auto_pct()
    (en attendant R-12)."""
    v = (fiab.get((site, d)) or {}) if d else {}
    pct = v.get("fiabilite_pct")
    seuil = fms_seuil_auto_pct()
    if pct is not None and pct >= seuil:
        cert, ok = v.get("certification"), cert_statuts_retenus()
        if cert and ok is not None and cert.get("code") not in ok:   # statut de fiabilité (contrôles cuve, 16/12/2026)
            return False, f"Fuel Sensor écarté : statut de fiabilité « {cert.get('libelle')} » ({cert.get('pourquoi')})"
        return True, None
    if not has_fms:
        return False, None
    raison = "fiabilité calculée non disponible" if pct is None else f"fiabilité calculée {pct:g} % < {seuil:g} %"
    return False, f"Fuel Sensor écarté : {raison} (règle automatique du 10/12/2026)"


def enoc_methode_fm() -> bool:
    """Méthode du Fuel Manager pour le stock de fin ENOC (16/12/2026, voir fm_final_readings). Défaut : oui."""
    from django.conf import settings
    return bool(getattr(settings, "FUEL_ENOC_METHODE_FM", True))


def fm_final_readings(rows: list[dict], lines: dict) -> dict:
    """Stock de fin ENOC selon l'algorithme demandé par le Fuel Manager (fichier « Export ENOC v16122026 v2 », onglet TCD) :
      - tickets ENOC créés dans la fenêtre FUEL_PARAM_END_WINDOW autour du dernier jour du mois, TOUS statuts (validée, terminée,
        rejetée) et TOUS types (Carte Total, Camion, Ponction) ;
      - par site, le DERNIER jour (date de création) qui a un ticket ; plusieurs tickets ce jour-là : niveaux et quantités additionnés ;
      - stock de fin = niveau après ; s'il vaut 0 (ou est vide) : niveau avant + quantité approuvée.
    Addendum v1.2.1 § 3.2 et § 15.2 E7 (23/12/2026), qui prévaut : un niveau avant vide n'est JAMAIS lu comme 0 (0 L sans
    hauteur en cm = non saisi, comme _level_ok). Le jour est refusé comme borne — et on passe à la donnée suivante de la
    fenêtre — si ni le niveau avant ni le niveau après n'est saisi, ou si le niveau après est égal à la quantité livrée alors
    que le niveau avant est vide. Les jours refusés sont rendus sous la clé « _refus » (site → motif).
    Seulement pour les lignes au relevé de fin automatique (R-08, mois sans fichier de clôture). Renvoie site → relevé « fm »."""
    from django.utils import timezone

    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ

    cibles = {r["site_id"]: _end_target(r) for r in rows if _final_auto(r, lines) and _end_target(r)}
    if not cibles:
        return {}
    a, b = end_window()
    tz = timezone.get_current_timezone()
    lo = timezone.make_aware(datetime.combine(min(cibles.values()) + timedelta(days=a), datetime.min.time()), tz)
    hi = timezone.make_aware(datetime.combine(max(cibles.values()) + timedelta(days=b + 1), datetime.min.time()), tz)
    jours: dict = {}
    for m in (EQ.objects.filter(site_id_resolved__in=list(cibles), requested_at__gte=lo, requested_at__lt=hi)
              .values("id", "site_id_resolved", "enoc_reference", "type_family", "raw_status", "requested_at", "actual_operation_at",
                      "approved_quantity_l", "actual_quantity_l", "tank_level_before_l", "tank_level_after_l",
                      "tank_level_before_cm")):
        sid, d = m["site_id_resolved"], timezone.localtime(m["requested_at"], tz).date()
        D = cibles[sid]
        if D + timedelta(days=a) <= d <= D + timedelta(days=b):
            jours.setdefault(sid, {}).setdefault(d, []).append(m)
    out: dict = {}
    refus: dict = {}

    def avant_saisi(m) -> bool:
        v, cm = m["tank_level_before_l"], m.get("tank_level_before_cm")
        return v is not None and (float(v) > 0 or (cm is not None and float(cm) > 0))

    for sid, par in jours.items():
        d = max(par)
        ms = sorted(par[d], key=lambda m: m["requested_at"])
        som = lambda k: sum(float(m[k] or 0) for m in ms)  # noqa: E731
        appr, apres = som("approved_quantity_l"), som("tank_level_after_l")
        avant_ok = any(avant_saisi(m) for m in ms)
        avant = sum(float(m["tank_level_before_l"]) for m in ms if avant_saisi(m)) if avant_ok else None
        if apres > 0 and not avant_ok and abs(apres - appr) < 0.5:
            refus[sid] = f"ticket du {d:%d/%m/%Y} refusé : niveau après égal à la quantité livrée, niveau avant vide"
            continue
        if apres <= 0 and not avant_ok:
            refus[sid] = f"ticket du {d:%d/%m/%Y} refusé : ni niveau avant ni niveau après saisi"
            continue
        out[sid] = {"type": "fm", "jour": d, "heure": timezone.localtime(ms[-1]["requested_at"], tz).isoformat(timespec="minutes"),
                    "litres": round(apres if apres > 0 else avant + appr, 3), "avant_l": avant, "approuve_l": appr, "apres_l": apres,
                    "calcul": "niveau après" if apres > 0 else "niveau avant + quantité approuvée",
                    "ref": ", ".join(m["enoc_reference"] or "?" for m in ms), "famille": ms[-1]["type_family"],
                    "mouvements": [{"id": m["id"], "ref": m["enoc_reference"], "famille": m["type_family"], "statut": m["raw_status"],
                                    "approuve_l": float(m["approved_quantity_l"] or 0),
                                    "quantite_l": float(m["actual_quantity_l"] if m["actual_quantity_l"] is not None
                                                        else m["approved_quantity_l"] or 0)} for m in ms]}
    if refus:
        out["_refus"] = refus
    return out


def app_final_dates(rows: list[dict], lines: dict, guards: dict, refuels: dict, gfiles: dict, sf: dict, fiab: dict,
                    caps: dict | None = None, statuts: dict | None = None, terrain: dict | None = None) -> None:
    """R-08 (spec v1.2) : relevé de fin = relevé admis (Fuel Sensor fiable, relevé ENOC : gardien, refueling, sociétés de
    gardiennage) le plus proche du dernier jour du mois dans PARAM_END_WINDOW ; à distance égale, celui du mois. Sa date devient
    la Date de Relevé Finale (toute la ligne est lue sur cette période). Aucun relevé : dernier jour du mois, stock final n.d.
    La date du bilan est gardée dans stock.date_final_bilan. Méthode du Fuel Manager (enoc_methode_fm, 16/12/2026) : le dernier jour
    de ticket ENOC de la fenêtre passe devant (fm_final_readings). Relevé de terrain ENOC (21/12/2026, `terrain`, voir
    releves_terrain_enoc) : le plus proche à ± FUEL_TERRAIN_ENOC_FENETRE_J jours passe devant tout le reste."""
    from fuel_tracking.services import releves_terrain_enoc as TE

    fm_all = fm_final_readings(rows, lines) if enoc_methode_fm() else {}
    fm_refus = fm_all.pop("_refus", {})
    for r in rows:
        if not _final_auto(r, lines):
            continue
        st, sid, D = r["stock"], r["site_id"], _end_target(r)
        if st.get("date_final_bilan") is None:
            st["date_final_bilan"] = str(st.get("date_final") or "")[:10] or None

        cap = (caps or {}).get(sid)

        def fms_ok(x):
            lvl = (sf.get((sid, x)) or {}).get("niveau_l")
            return lvl is not None and fms_final_retenable(fiab, sid, x, True, statuts)[0] and stock_plausible(lvl, cap)[0]

        def enoc_ok(x):
            # même admission que le stock retenu (demande non clôturée sans quantité approuvée, plafond de capacité : 10/12/2026)
            v = enoc_litres_retenables(enoc_reading(guards.get((sid, x)), refuels.get((sid, x)), gfiles.get((sid, x))), None)[0]
            return v is not None and stock_plausible(v, cap)[0]

        d0 = _day(st.get("date_initial"))
        fm = (fm_all or {}).get(sid)
        st.pop("date_final_fm", None)
        st.pop("ticket_fm_refuse", None)
        if sid in fm_refus:
            st["ticket_fm_refuse"] = fm_refus[sid]   # § 3.2 : on passe à la donnée suivante de la fenêtre
        st.pop("date_final_terrain_enoc", None)
        jt = (TE.jour_final(sid.upper(), D, terrain, d0, lambda v: stock_plausible(v, cap)[0])
              if terrain and TE.priorite_active() else None)
        if jt is not None:
            x = jt   # relevé de terrain ENOC : il fixe la Date de Relevé Finale (21/12/2026)
            st["date_final_terrain_enoc"] = True
        elif fm and (d0 is None or fm["jour"] > d0) and stock_plausible(fm["litres"], cap)[0]:
            # méthode du Fuel Manager : dernier jour de ticket ENOC de la fenêtre ; son relevé remplace les relevés ENOC du jour
            x = fm["jour"]
            refuels[(sid, x)] = [fm]
            guards.pop((sid, x), None)
            gfiles.pop((sid, x), None)
            st["date_final_fm"] = True
        else:
            x = next((x for x in _final_window(r, lines) if (d0 is None or x > d0) and (fms_ok(x) or enoc_ok(x))), None)
        st["date_final"] = (x or D).isoformat()
        st["date_final_sans_releve"] = x is None
        st.pop("date_final_decalee", None)
        if x is not None and x != D:
            st["date_final_decalee"] = {"date_cible": D.isoformat(), "jours": (x - D).days}


def _terrain_enoc(rows: list[dict]) -> dict:
    """Relevés de terrain ENOC des lignes des mois sans fichier de clôture, de (date initiale − fenêtre) à (fin du mois + fenêtre).
    Règle désactivée (FUEL_TERRAIN_ENOC_PRIORITE = 0) : {} (comportement d'avant le 21/12/2026)."""
    from fuel_tracking.services import releves_terrain_enoc as TE

    if not TE.priorite_active():
        return {}
    app = [r for r in rows if _app_month(r) and not _custom(r)]
    jours = [j for r in app for j in (_day(r["stock"].get("date_initial")), _end_target(r), _day(r["stock"].get("date_final"))) if j]
    if not jours:
        return {}
    n = TE.fenetre_j()
    return TE.releves({r["site_id"] for r in app}, min(jours) - timedelta(days=n), max(jours) + timedelta(days=n))


def _terrain_enoc_first(te: dict, cands: list) -> list:
    """Candidats du stock retenu : relevé de terrain ENOC du jour en premier (règle du 21/12/2026), puis l'ordre habituel. Le
    relevé de terrain générique (dernier candidat) ne le répète pas."""
    if not te or te.get("litres") is None:
        return cands
    src = SRC_TERRAIN_ENOC_EST if te.get("estime") else SRC_TERRAIN_ENOC
    return [(te["litres"], src)] + [c for c in cands if c[1] != SRC_TERRAIN]


def missing_pairs(pairs) -> set:
    """Paires (site, jour) dont le relevé de gardien ENOC ou la fiabilité Fuel Sensor n'est pas encore en cache."""
    return _cached(PREFIX_GUARD, pairs)[1] | _cached(PREFIX_FIAB, pairs)[1]


# Paires dont la lecture en tâche de fond est déjà lancée. Avant (02/12/2026) : verrou de 120 s calculé sur la liste des
# paires manquantes — une lecture de ~1 600 sites dure ~5 min, et la liste change au fil des valeurs reçues, donc chaque
# rafraîchissement de la page relançait une lecture Snowflake complète en double sur la file « interactive ».
INFLIGHT_KEY = "fuel-si:warm-inflight:v1"
# Durée d'une lecture en cours ET attente après un échec (11/12/2026) : une paire lue avec succès est libérée tout de suite ;
# une lecture tuée ou en erreur garde ses paires « en cours » 30 min — plus de relance en boucle à chaque rafraîchissement.
INFLIGHT_TTL = 30 * 60
WARM_CHUNK = 300     # paires par tâche de lecture : chaque tâche reste loin de sa limite de temps, un échec ne bloque qu'un paquet


def _pair_id(site: str, day: date) -> str:
    return f"{site}@{day.isoformat()}"


def claim_pairs(pairs) -> list:
    """Retourne les paires dont aucune lecture n'est en cours et les marque « en cours » (TTL INFLIGHT_TTL)."""
    import time

    now = time.time()
    try:
        cur = {k: v for k, v in (cache.get(INFLIGHT_KEY) or {}).items() if v > now}
    except Exception:  # noqa: BLE001 — cache indisponible : on lance la lecture (comportement d'avant)
        return sorted(pairs)
    new = sorted(p for p in pairs if _pair_id(*p) not in cur)
    if new:
        cur.update({_pair_id(*p): now + INFLIGHT_TTL for p in new})
        try:
            cache.set(INFLIGHT_KEY, cur, INFLIGHT_TTL)
        except Exception:  # noqa: BLE001
            pass
    return new


def release_pairs(pairs) -> None:
    """Fin de lecture réussie : les paires redeviennent relançables (une erreur de source reste en cache 10 min)."""
    try:
        cur = cache.get(INFLIGHT_KEY) or {}
        for p in pairs:
            cur.pop(_pair_id(*p), None)
        cache.set(INFLIGHT_KEY, cur, INFLIGHT_TTL)
    except Exception:  # noqa: BLE001
        pass


def warm_pairs(pairs) -> int:
    """Lit (et met en cache) les relevés de gardien ENOC des paires manquantes. Retourne le nombre de paires lues."""
    miss = missing_pairs(pairs)
    if miss:
        _guard_readings(miss)
        _fms_reliabilities(miss)
    return len(miss)


RAV_KEYS = ("eydon_l", "carte_total_l", "ajout_l", "retrait_l", "vole_l", "fuite_l")
ENOC_MOVE_KEY = {"TRANSFERT_INTERSITE_ENTRANT": "ajout_l", "TRANSFERT_INTERSITE_SORTANT": "retrait_l", "THEFT": "vole_l", "DRAIN": "fuite_l"}


def _file_line_context(ini: dict | None, fin: dict | None) -> dict | None:
    """Contexte de la ligne du fichier de clôture retenue par le bilan (stock final, sinon initial)."""
    for x in (fin, ini):
        if isinstance(x, dict) and x.get("source") == "CLOSING" and isinstance(x.get("contexte_source"), dict):
            return x["contexte_source"]
    return None


def mark_custom_period(rows: list[dict], d_from: date, d_to: date, debut: date | None = None) -> None:
    """Période sans aucun bilan : chaque ligne reçoit les dates de relevé de la période personnalisée (veille de la date de
    début → date de fin), utilisées par tout le tableau à la place de la ligne du fichier de clôture. `debut` (C9) : date du stock de
    départ d'une période d'analyse, pour que les heures de marche couvrent la même fenêtre ]D1 ; D2] que les stocks."""
    d0, d1 = debut or d_from - timedelta(days=1), d_to
    for r in rows:
        if r["stock"].get("bilan_id"):
            continue
        r["periode_personnalisee"] = {"releve_initial": d0.isoformat(), "releve_final": d1.isoformat()}
        r["stock"]["date_initial"], r["stock"]["date_final"] = d0.isoformat(), d1.isoformat()


def fenetre_des_chaines(rows: list[dict]) -> None:
    """C8, C9 : une seule fenêtre pour les stocks, les heures et les puissances d'une ligne. Mois entier : du 1er au dernier jour. Autre
    période : à partir du stock de départ, le soir de D1 (moteur unique) ; ses heures commencent donc le lendemain."""
    from fuel_tracking.services.periode_chaines import ANALYSE, type_periode

    for r in rows:
        p = r.get("periode") or {}
        a, b = _day(p.get("debut")), _day(p.get("fin"))
        if a is None or b is None or r.get("boost") or r.get("fenetre_exacte"):
            continue
        d0 = a if type_periode(a, b)[0] == ANALYSE and a < b else a - timedelta(days=1)
        r["periode_personnalisee"] = {"releve_initial": d0.isoformat(), "releve_final": b.isoformat()}
        r.setdefault("stock", {}).update(date_initial=d0.isoformat(), date_final=b.isoformat())


def _custom(r: dict) -> dict | None:
    return r.get("periode_personnalisee") or None


def _file_dates(r: dict, details: dict) -> tuple[date | None, date | None]:
    """Date de Relevé Initiale / Finale de la ligne du fichier du site (sinon dates des relevés retenus par le bilan)."""
    ctx = _file_line_context(*details.get(r["stock"].get("bilan_id"), (None, None)))
    per = (ctx or {}).get("periode") or [None, None]
    return _day(per[0] or r["stock"].get("date_initial")), _day(per[1] or r["stock"].get("date_final"))


def _file_final_date(r: dict, details: dict) -> str | None:
    """Date de Relevé Finale lue dans la ligne du fichier de clôture uniquement (jamais une date reprise d'ailleurs)."""
    ctx = _file_line_context(*details.get(r["stock"].get("bilan_id"), (None, None)))
    d = _day(((ctx or {}).get("periode") or [None, None])[1])
    return d.isoformat() if d else None


def _app_month(r: dict) -> bool:
    """Vrai si la période affichée commence à partir de FUEL_APP_STOCK_START (novembre 2026 et après : aucun fichier de clôture,
    dates et stocks du bilan calculé par EnerTrack)."""
    from fuel_tracking.services import stock_period_balance as SB

    debut = _day((r.get("periode") or {}).get("debut"))
    start = SB.cfg().get("app_stock_start")
    return bool(debut and start and debut >= start)


def _date_finale(r: dict, details: dict) -> dict:
    """{"date_finale_fichier", "date_finale_source"} de la colonne « Date de Relevé Finale » : FICHIER (ligne du fichier de
    clôture), RELEVE (relevé de stock retenu par le bilan) ou CALCULEE (aucun relevé ce jour-là : date initiale + même nombre de
    jours qu'au mois précédent, sinon fin de période) — ces deux dernières seulement à partir de FUEL_APP_STOCK_START."""
    d = _file_final_date(r, details)
    if d:
        return {"date_finale_fichier": d, "date_finale_source": "FICHIER"}
    st = r.get("stock") or {}
    if _app_month(r) and st.get("date_final"):
        return {"date_finale_fichier": str(st["date_final"])[:10],
                "date_finale_source": "DECALEE" if st.get("date_final_decalee") else "CALCULEE" if st.get("date_final_sans_releve") else "RELEVE",
                **({"date_finale_decalee": st["date_final_decalee"]} if st.get("date_final_decalee") else {})}
    return {"date_finale_fichier": None, "date_finale_source": None}


PONCTION_FAITE = {"done", "closed", "termine", "terminé", "terminee", "terminée"}


def ponctions_faites_seulement() -> bool:
    """Option A (simulation du 14/12/2026, à valider par le Fuel Manager) : une ponction n'est comptée (retrait au site source,
    ajout au destinataire) qu'une fois FAITE (statut ENOC « done »), pas dès sa validation. Défaut : non — ponction comptée dès sa validation (décision de l'utilisateur du 15/12/2026)."""
    from django.conf import settings
    return bool(getattr(settings, "FUEL_PONCTION_FAITES_SEULEMENT", False))


def estime_incoherent_ecarte() -> bool:
    """Option B (simulation du 14/12/2026, à valider par le Fuel Manager) : un relevé ESTIMÉ (cm converti avec une cuve proposée)
    est écarté quand il contredit les mouvements ENOC, c'est-à-dire quand le stock final dépasse le stock initial + entrées − sorties
    de plus de FUEL_ESTIME_TOLERANCE_L (le stock ne peut pas monter sans entrée). Défaut : oui (activée le 15/12/2026)."""
    from django.conf import settings
    return bool(getattr(settings, "FUEL_ESTIME_INCOHERENT_ECARTE", True))


def ecarter_estime_incoherent(r: dict, seuil: str | None = None) -> None:
    """Option B : variation négative au-delà de la tolérance et l'un des deux stocks retenus est un relevé estimé (cm converti
    avec réserve) → ce relevé est écarté (n.d. avec la raison), jamais remplacé par une valeur inventée ; la variation est recalculée
    (n.d. si un stock manque). Les deux estimés : les deux sont écartés (on ne sait pas lequel se trompe)."""
    from django.conf import settings

    v = (r.get("analyse_variation") or {}).get("variation_l")
    d = (r.get("ravitaillement") or {}).get("declarations_enoc") or {}
    if v is not None and d.get("comptees"):
        v += d["litres_comptes"]   # négatif à cause d'une perte déclarée : le relevé de stock n'est pas en cause
    tol = float(getattr(settings, "FUEL_ESTIME_TOLERANCE_L", 50))
    if v is None or v >= -tol:
        return
    touche = False
    for bloc in ("stock_initial_sources", "stock_final_sources"):
        b = r.get(bloc) or {}
        if b.get("source") in (SRC_GUARD_FILE_EST, SRC_TERRAIN_ENOC_EST) and b.get("retenue_l") is not None:
            b["estime_ecarte_l"] = b["retenue_l"]
            b["retenue_l"], b["source"] = None, None
            b["retenue_motif"] = (f"relevé estimé (cm converti avec réserve) écarté : il rend la variation négative de {abs(v):.0f} L, "
                                  "alors que le stock ne peut pas monter sans entrée enregistrée dans ENOC (option B)")
            touche = True
    if touche:
        r["analyse_variation"] = stock_vs_theoretical(r, seuil)


def enoc_validees_depuis():
    """Règle du 16/12/2026 (décision du user : « même principe que le fichier ENOC » pour novembre) : un ticket Carte Total / Camion
    VALIDÉ mais jamais clôturé dans ENOC (pas d'opération saisie) compte comme livraison, pour sa quantité APPROUVÉE, à sa date
    de validation — à partir de FUEL_APP_STOCK_START (novembre 2026 : premier mois sans fichier de clôture). Avant : jamais (les
    mois de clôture ne changent pas). 11/2026 : 348 tickets, 51 990 L approuvés. Renvoie la date de début, ou None si la règle
    est désactivée (FUEL_ENOC_VALIDEES_COMPTEES=0)."""
    from django.conf import settings
    if not getattr(settings, "FUEL_ENOC_VALIDEES_COMPTEES", True):
        return None
    debut = str(getattr(settings, "FUEL_APP_STOCK_START", None) or "")[:10]
    try:
        return date.fromisoformat(debut)
    except ValueError:
        return None   # pas de mois « application » configuré : règle sans objet


def enoc_validees_doublon_jours() -> int:
    """Option (16/12/2026, à valider après simulation) : un ticket validé non clôturé n'est PAS compté comme livraison s'il existe
    une livraison clôturée (intégrée) sur le même site à ±N jours de sa date de validation — probable doublon de la même
    opération (export ENOC du 16/12 : ~30 tickets, ~4 990 L). 0 = désactivée (défaut)."""
    from django.conf import settings
    try:
        return max(0, int(getattr(settings, "FUEL_ENOC_VALIDEES_DOUBLON_JOURS", 0) or 0))
    except (TypeError, ValueError):
        return 0


def fms_incoherent_ecarte() -> bool:
    """Option F (proposée le 15/12/2026 après la comparaison octobre / novembre, à valider par le Fuel Manager) : comme l'option B,
    mais pour un stock retenu du Fuel Sensor : écarté quand il rend la variation négative au-delà de FUEL_ESTIME_TOLERANCE_L
    (le stock ne peut pas monter sans entrée enregistrée dans ENOC : capteur qui lit trop haut, ou livraison absente d'ENOC).
    Défaut : non."""
    from django.conf import settings
    return bool(getattr(settings, "FUEL_FMS_INCOHERENT_ECARTE", False))


def ecarter_fms_incoherent(r: dict, seuil: str | None = None) -> None:
    """Option F : variation négative au-delà de la tolérance et un stock retenu vient du Fuel Sensor → ce stock est écarté (n.d.
    avec la raison), jamais remplacé par une valeur inventée ; la variation est recalculée (n.d.)."""
    from django.conf import settings

    v = (r.get("analyse_variation") or {}).get("variation_l")
    tol = float(getattr(settings, "FUEL_ESTIME_TOLERANCE_L", 50))
    if v is None or v >= -tol:
        return
    # Seul cas visé : le stock a MONTÉ plus que les entrées ENOC (fin > début + entrées). Une variation négative due à une
    # sortie (retrait, vol, vidange) ne met pas en cause le capteur.
    ini = _f((r.get("stock_initial_sources") or {}).get("retenue_l"))
    fin = _f((r.get("stock_final_sources") or {}).get("retenue_l"))
    rv = r.get("ravitaillement") or {}
    entrees = sum(_f(rv.get(k)) or 0 for k in ("eydon_l", "carte_total_l", "ajout_l"))
    if ini is None or fin is None or fin - ini - entrees <= tol:
        return
    touche = False
    for bloc in ("stock_initial_sources", "stock_final_sources"):
        b = r.get(bloc) or {}
        if b.get("source") == SRC_FMS and b.get("retenue_l") is not None:
            b["fms_incoherent_ecarte_l"] = b["retenue_l"]
            b["retenue_l"], b["source"] = None, None
            b["retenue_motif"] = (f"stock Fuel Sensor écarté : il rend la variation négative de {abs(v):.0f} L, alors que le stock "
                                  "ne peut pas monter sans entrée enregistrée dans ENOC (capteur qui lit trop haut ou livraison "
                                  "absente d'ENOC, option F)")
            touche = True
    if touche:
        r["analyse_variation"] = stock_vs_theoretical(r, seuil)


def ravitaillement(rows: list[dict]) -> None:
    """Ajoute à chaque ligne le bloc « ravitaillement » : 6 totaux lus dans ENOC sur la plage de dates du fichier du site."""
    from django.utils import timezone

    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ, FuelMovement as MV, FuelStockBalance as B
    from fuel_tracking.services import declarations_pertes_enoc as DP
    from fuel_tracking.services.stock_enoc import check_transfer_balance

    ids = [r["stock"].get("bilan_id") for r in rows if r["stock"].get("bilan_id")]
    details = {pk: (ini, fin) for pk, ini, fin in B.objects.filter(pk__in=ids).values_list("pk", "stock_initial_detail", "stock_final_detail")}
    tz = timezone.get_current_timezone()
    at = lambda d: timezone.make_aware(datetime.combine(d, datetime.min.time()), tz)  # noqa: E731
    bounds = {}
    for r in rows:
        d0, d1 = _file_dates(r, details)
        if d0 and d1 and d1 >= d0:
            bounds[r["site_id"]] = (at(d0), at(d1))
    tot = {sid: dict.fromkeys(RAV_KEYS, 0.0) | {"n": 0} for sid in bounds}
    counted: dict = {}   # mouvement ENOC qualifié (id) → quantité comptée dans les entrées de la période
    if bounds:
        lo, hi = min(b[0] for b in bounds.values()), max(b[1] for b in bounds.values())
        sites = list(bounds)

        def add(sid, when, key, qty, pk=None):
            t0, t1 = bounds.get(sid) or (None, None)
            if t0 and when and t0 < when <= t1 and qty is not None:
                tot[sid][key] += abs(float(qty))
                tot[sid]["n"] += 1
                if pk is not None:
                    counted[pk] = abs(float(qty))

        # Livraisons (EYDON / Carte Total) : mouvements ENOC qualifiés et intégrés, comme le bilan
        livrees: dict = {}   # site → dates des livraisons clôturées (option doublon des tickets validés)
        for pk, sid, acc, real, fam, qty in (EQ.objects.filter(site_id_resolved__in=sites, integration_status="INTEGRE")
                                             .exclude(type_family="PONCTION")
                                             .values_list("pk", "site_id_resolved", "accounting_at", "actual_operation_at", "type_family",
                                                          "integrated_quantity_l")):
            add(sid, acc or real, "carte_total_l" if fam == "TOTAL_CARD" else "eydon_l", qty, pk)
            if acc or real:
                livrees.setdefault(sid, []).append(acc or real)
        ndbl = enoc_validees_doublon_jours()
        # Tickets validés jamais clôturés (à partir de FUEL_APP_STOCK_START) → quantité approuvée, date de validation
        depuis = enoc_validees_depuis()
        if depuis:
            for pk, sid, appr_at, fam, qty, ref in (EQ.objects.filter(site_id_resolved__in=sites, integration_status="NON_INTEGRABLE",
                                                                 approved_at__date__gte=depuis,
                                                                 non_integration_cause="DEMANDE_NON_EXECUTEE",
                                                                 raw_status__iexact="validated", approved_quantity_l__gt=0,
                                                                 approved_at__isnull=False)
                                               .exclude(type_family="PONCTION").exclude(type_family__isnull=True)
                                               .values_list("pk", "site_id_resolved", "approved_at", "type_family", "approved_quantity_l",
                                                            "enoc_reference")):
                if ndbl and sid in tot and any(abs((appr_at - t).total_seconds()) <= ndbl * 86400 for t in livrees.get(sid, ())):
                    t0, t1 = bounds[sid]
                    if t0 < appr_at <= t1:   # doublon probable d'une livraison clôturée : non compté
                        tot[sid]["doublons_l"] = tot[sid].get("doublons_l", 0.0) + abs(float(qty))
                        tot[sid].setdefault("doublons_refs", []).append(ref)
                    continue
                avant = tot[sid]["carte_total_l"] + tot[sid]["eydon_l"] if sid in tot else None
                add(sid, appr_at, "carte_total_l" if fam == "TOTAL_CARD" else "eydon_l", qty, pk)
                if avant is not None and tot[sid]["carte_total_l"] + tot[sid]["eydon_l"] > avant:
                    tot[sid]["validees_l"] = tot[sid].get("validees_l", 0.0) + abs(float(qty))
                    tot[sid]["validees_n"] = tot[sid].get("validees_n", 0) + 1
        # Ponctions (Ajout / Retrait), vols, vidanges : registre des mouvements ENOC retenus, jamais rejetés
        unbalanced = {b["transfer_id"] for b in check_transfer_balance()}
        faites = ponctions_faites_seulement()
        for sid, mtype, when, qty, impact, tid, st in (MV.objects.filter(source_type="ENOC", site_id__in=sites, movement_type__in=list(ENOC_MOVE_KEY),
                                                                          retained_in_stock=True, movement_datetime__gt=lo, movement_datetime__lte=hi)
                                                       .exclude(status="REJECTED")
                                                       .exclude(source_event_id__startswith=DP.PREFIXE)   # déclarations : plus bas
                                                       .values_list("site_id", "movement_type", "movement_datetime", "quantity_l", "impact_stock_l",
                                                                    "transfer_id", "source_status")):
            if mtype.startswith("TRANSFERT") and tid in unbalanced:
                continue
            if faites and mtype.startswith("TRANSFERT") and str(st or "").strip().lower() not in PONCTION_FAITE:
                continue   # option A : ponction seulement validée (pas encore faite) → ni retrait ni ajout
            add(sid, when, ENOC_MOVE_KEY[mtype], impact if mtype.startswith("TRANSFERT") and impact is not None else qty)
    # Vols, pertes et écarts DÉCLARÉS dans ENOC (codes VOL-… / PER-…, 28/12/2026) : toujours montrés, comptés seulement si la règle
    # est active ; une perte / un écart appartient à son mois, quelles que soient les dates de relevé du site.
    decl = DP.du_tableau(rows, {s: (b[0].date(), b[1].date()) for s, b in bounds.items()})
    if DP.active():
        for sid, lignes in decl.items():
            for x in lignes:
                if x["compte"] and sid in tot:
                    tot[sid][x["cle"]] += x["litres"]
                    tot[sid]["n"] += 1
                    tot[sid]["declarations_l"] = tot[sid].get("declarations_l", 0.0) + x["litres"]
    for r in rows:
        t = tot.get(r["site_id"])
        d0, d1 = (bounds[r["site_id"]][0].date(), bounds[r["site_id"]][1].date()) if t else (None, None)
        r["ravitaillement"] = {**({k: round(t[k], 3) for k in RAV_KEYS} if t else dict.fromkeys(RAV_KEYS)),
                               "nb_mouvements_enoc": t["n"] if t else None, "source": "ENOC" if t else None,
                               **({"declarations_enoc": {"active": DP.active(), "comptees": False, "lignes": decl[r["site_id"]],
                                                         "litres_comptes": round((t or {}).get("declarations_l", 0.0), 3)}}
                                  if decl.get(r["site_id"]) else {}),
                               # Part des entrées venant de tickets validés non clôturés (quantité approuvée)
                               **({"dont_validees_non_cloturees_l": round(t["validees_l"], 3),
                                   "nb_validees_non_cloturees": t["validees_n"]} if t and t.get("validees_n") else {}),
                               # Option doublon : tickets validés non comptés (livraison clôturée sur le site à ±N jours)
                               **({"validees_doublons_ecartees_l": round(t["doublons_l"], 3),
                                   "validees_doublons_refs": t["doublons_refs"]} if t and t.get("doublons_refs") else {}),
                               "debut": d0.isoformat() if d0 else None, "fin": d1.isoformat() if d1 else None,
                               # « Date de Relevé Finale » : ligne du fichier de clôture (mois avec fichier) ; à partir de
                               # FUEL_APP_STOCK_START, date du bilan (relevé, sinon date initiale + même nombre de jours, 08/12/2026)
                               **_date_finale(r, details)}
    return counted


CLOSING_LOSS_KEYS = {"vole_closing_l": "vole_l", "vidange_closing_l": "vidange_l"}
# Volé / vidangé utilisés dans les calculs (variation de stock, synthèse) et affichés : vole_retenu_l / vidange_retenu_l =
# fichier de clôture sur une période de clôture ; déclarations ENOC (vole_l / fuite_l) sur une période personnalisée.
RAV_PERTES_ENOC = ("vole_l", "fuite_l")
RAV_PERTES_CALCUL = ("vole_retenu_l", "vidange_retenu_l")
RAV_PERTES_LIBELLE = {"vole_retenu_l": "qté volée", "vidange_retenu_l": "qté vidangée / fuite"}
PERTES_SRC_CLOSING, PERTES_SRC_ENOC = "Fichier de closing", "ENOC (période personnalisée)"
PERTES_SRC_ENOC_APP = "ENOC (aucun fichier de clôture pour ce mois)"


def ravitaillement_closing(rows: list[dict], lines: dict) -> None:
    """Ajoute au bloc « ravitaillement » la qté volée et la qté vidangée / fuite / écart de stock lues sur la ligne du fichier
    de clôture de la période (mêmes dates que le tableau). Valeur du fichier telle quelle ; case vide ou pas de ligne : None.
    Valeurs retenues (vole_retenu_l / vidange_retenu_l) : fichier de clôture ; période personnalisée : vols / vidanges ENOC."""
    for r in rows:
        line = (lines.get(r["site_id"]) or {}).get("fin") or {}
        rv = r.setdefault("ravitaillement", {})
        for out_key, file_key in CLOSING_LOSS_KEYS.items():
            rv[out_key] = _f(line.get(file_key))
        if _custom(r):
            src = (RAV_PERTES_ENOC, PERTES_SRC_ENOC)
        elif not line and _app_month(r):   # novembre et après : pas de fichier de clôture → vols / vidanges déclarés dans ENOC
            src = (RAV_PERTES_ENOC, PERTES_SRC_ENOC_APP)
        else:
            src = (tuple(CLOSING_LOSS_KEYS), PERTES_SRC_CLOSING)
        rv["vole_retenu_l"], rv["vidange_retenu_l"] = rv.get(src[0][0]), rv.get(src[0][1])
        rv["pertes_source"] = src[1]
        if rv.get("declarations_enoc"):   # déduites de la variation : règle active et pertes du mois lues dans ENOC
            rv["declarations_enoc"]["comptees"] = bool(src[0] == RAV_PERTES_ENOC and rv["declarations_enoc"]["litres_comptes"])


def _file_line_values(rows) -> dict:
    """site → {"ini": contexte, "fin": contexte} : ligne du fichier de clôture (valeurs de terrain) correspondant aux dates du
    bilan, cherchée parmi TOUS les relevés de clôture du site (un relevé commun à deux fichiers — ex. le 30/09, final de
    septembre et initial d'octobre — n'est enregistré qu'une fois, rattaché à un seul fichier).

    « ini » : ligne dont la Date de Relevé Initiale est celle du bilan (de préférence avec la même date finale) ;
    « fin » : ligne dont la Date de Relevé Finale est celle du bilan (de préférence avec la même date initiale).
    Bilan sans date initiale : ligne du stock final ; sans date finale : ligne du stock initial. Aucune ligne aux bonnes dates :
    vide (jamais une autre période).
    """
    from fuel_tracking.models import FuelStockObservation as Obs

    sites = {r["site_id"] for r in rows}
    lines: dict = {}
    for sid, c, at, lit, val, unit in (Obs.objects.filter(source_type="CLOSING", site_id__in=sites).exclude(validation_status="REJECTED")
                                       .values_list("site_id", "source_context", "observation_datetime", "level_liters", "level_value", "level_unit")):
        if isinstance(c, dict) and c.get("type") == "closing_periode" and c.get("periode"):
            per = (list(c["periode"]) + [None, None])[:2]
            key = (str(per[0] or "")[:10], str(per[1] or "")[:10])   # une entrée par ligne de fichier (relevés initial + final fusionnés)
            cur = lines.setdefault(sid, {}).setdefault(key, {})
            cur.update({k: v for k, v in c.items() if v is not None or k not in cur})
            niveau = lit if lit is not None else (val if unit == "L" else None)
            jour = str(at.date() if at else "")[:10]
            if niveau is not None and jour == key[0]:
                cur["_niveau_initial_l"] = float(niveau)   # relevé de la Date de Relevé Initiale de cette ligne
            if niveau is not None and jour == key[1]:
                cur["_niveau_final_l"] = float(niveau)
    out = {}
    for r in rows:
        d0, d1 = str(r["stock"].get("date_initial") or "")[:10], str(r["stock"].get("date_final") or "")[:10]
        cand = lines.get(r["site_id"], {})
        n1 = _line_month_n1(cand, r, d0)
        if _custom(r):
            # période personnalisée : dates de la période seulement, aucune valeur de terrain ; type de GE repris de la ligne de
            # clôture qui couvre la date de fin (sinon la date de début)
            cov = next((c for (a, b), c in sorted(cand.items()) if a < d1 <= b), None) \
                or next((c for (a, b), c in sorted(cand.items()) if a <= d0 < b), None) or {}
            syn = {"periode": [d0, d1], "personnalisee": True,
                   **{k: cov.get(k) for k in ("fabricant_ge", "type_ge", "fichier") if cov.get(k) is not None}}
            if cov.get("periode"):
                syn["periode_ge"] = cov["periode"]
            out[r["site_id"]] = {"ini": syn, "fin": syn, "n1": n1}
            continue
        # ligne du fichier de la période : mêmes dates que le bilan, sinon même Date de Relevé Finale, sinon même Date de
        # Relevé Initiale. Ses DEUX dates font foi pour tout le tableau (stock initial, ravitaillement, temps de marche, final).
        line = (cand.get((d0, d1)) if d0 and d1 else None) \
            or next((c for (a, b), c in sorted(cand.items()) if d1 and b == d1), None) \
            or next((c for (a, b), c in sorted(cand.items()) if d0 and a == d0), None)
        out[r["site_id"]] = {"ini": line or {}, "fin": line or {}, "n1": n1}
        if not line and _app_month(r):
            fx = _fixed_from_last_line(cand, d0 or d1)
            if fx:
                out[r["site_id"]]["fixe"] = fx
            # même principe qu'en octobre (09/12/2026) : relevé de terrain du fichier de clôture fait à la Date de Relevé
            # Initiale = relevé final de la ligne du mois précédent qui se termine ce jour-là
            prec = next((c for (a, b), c in sorted(cand.items()) if d0 and b == d0), None)
            if prec:
                out[r["site_id"]]["prec"] = prec
    return out


# Données FIXES d'un site lues dans le fichier de clôture (type de GE, capacité batterie, load AC, target mensuel) : novembre et
# après, aucun fichier de clôture → mêmes valeurs que le dernier fichier importé (octobre), décision de l'utilisateur du 09/12/2026.
# Jamais les valeurs de période (stocks, compteurs, dates, ravitaillement, pertes).
FIXED_LINE_KEYS = ("fabricant_ge", "type_ge", "batterie_ah", "load_ac_closing_w", "load_dc_closing_w", "target_mensuel_l", "target_source",
                   "fichier")


def _fixed_from_last_line(cand: dict, avant: str) -> dict | None:
    """Données fixes de la dernière ligne de fichier de clôture du site qui se termine au plus tard à `avant` (AAAA-MM-JJ, sinon la
    dernière ligne) ; {"periode_ge": période de cette ligne, "fixe_reprise": True, ...} ; aucune donnée fixe : None."""
    for (a, b), c in sorted(cand.items(), key=lambda kv: kv[0][1], reverse=True):
        if avant and b and b > avant:
            continue
        fx = {k: c.get(k) for k in FIXED_LINE_KEYS if c.get(k) is not None}
        if any(k in fx for k in ("type_ge", "batterie_ah", "load_ac_closing_w", "target_mensuel_l")):
            return {**fx, "periode_ge": [a, b], "fixe_reprise": True}
    return None


def fixed_line(lines: dict, site: str) -> dict:
    """Ligne du fichier de clôture de la période pour les données fixes ; mois sans fichier : données fixes du dernier fichier."""
    x = lines.get(site) or {}
    return x.get("fin") or x.get("fixe") or {}


MOIS_FR = ("JANVIER", "FÉVRIER", "MARS", "AVRIL", "MAI", "JUIN", "JUILLET", "AOÛT", "SEPTEMBRE", "OCTOBRE", "NOVEMBRE", "DÉCEMBRE")


def _month_of(d0: date | None, d1: date | None) -> date | None:
    """Mois (1ᵉʳ jour) d'une période = mois de son milieu : une ligne de closing du 30/08 au 01/10 est celle de septembre,
    une période du 01/10 au 31/10 (ou du 30/09 au 01/11) celle d'octobre."""
    if not d0 or not d1 or d1 < d0:
        return None
    mid = d0 + (d1 - d0) / 2
    return mid.replace(day=1)


def _prev_month(m: date) -> date:
    return (m - timedelta(days=1)).replace(day=1)


def month_label(m: date | None) -> str | None:
    return f"{MOIS_FR[m.month - 1]} {m.year}" if m else None


def month_days(m: date) -> int:
    import calendar

    return calendar.monthrange(m.year, m.month)[1]


def period_month(r: dict) -> date | None:
    """Mois N d'une ligne du tableau = mois de la période affichée (sélecteur de période)."""
    per = r.get("periode") or {}
    return _month_of(_day(per.get("debut")), _day(per.get("fin")))


def monthly_labels(d_from: date, d_to: date) -> dict:
    """Mois N (période affichée) et N-1, pour les en-têtes du bloc « ANALYSE ESTIMATION CONSOMMATION FUEL MENSUELLE »."""
    m = _month_of(d_from, d_to)
    m1 = _prev_month(m) if m else None
    return {"mois_n": m.strftime("%Y-%m") if m else None, "mois_n_libelle": month_label(m), "jours_mois_n": month_days(m) if m else None,
            "mois_n1": m1.strftime("%Y-%m") if m1 else None, "mois_n1_libelle": month_label(m1), "jours_mois_n1": month_days(m1) if m1 else None}


def _line_month_n1(cand: dict, r: dict, d0: str) -> dict | None:
    """Ligne du fichier de closing du mois N-1 du site (mois de son milieu = mois précédant celui du tableau) ; plusieurs :
    celle qui finit à la Date de Relevé Initiale de la période, sinon la plus récente. Aucune : None (jamais une autre période)."""
    m = period_month(r)
    if m is None:
        return None
    want = _prev_month(m)
    found = [((a, b), c) for (a, b), c in cand.items() if _month_of(_day(a), _day(b)) == want]
    if not found:
        return None
    found.sort(key=lambda x: (x[0][1] == d0, x[0][1]))
    (a, b), c = found[-1]
    return {**c, "periode": [a, b]}


# Alerte App Fuel du bloc mensuel : consigne du fichier Output App Fuel d'Ops (mise en forme de la colonne CB « Delta conso
# mois N Vs N-1 ») : vert si −200 L < Delta < 200 L, rouge foncé si Delta ≥ 200 L ou Delta ≤ −200 L (hausse ou baisse).
SEUIL_ALERTE_MENSUELLE_L = 200.0
def monthly_alert(delta, est, eq, mois_n: str | None, mois_n1: str | None, var=None, s: float = SEUIL_ALERTE_MENSUELLE_L,
                  formule: str | None = None) -> tuple:
    """(alerte, motif court, détail en langage clair) du bloc mensuel ; Delta absent : (None, None, None).
    Variation de stock négative : « Variation négative » prioritaire (décision du 26/11/2026), l'estimation du mois en découle.
    `s` = tolérance en L (seuil choisi à l'écran, défaut 200 L), `formule` = son calcul (ex. « max(50 L ; 5 % × 620 L) »)."""
    n, n1 = (mois_n or "mois en cours").lower(), (mois_n1 or "mois précédent").lower()
    st = _l0(s) + (f" ({formule})" if formule and not formule.endswith("L fixe") else "")
    if var is not None and float(var) < 0:
        return (ALERTE_VAR_NEGATIVE, f"variation de stock négative ({_l0(float(var))}) : estimation de {n} non comparable",
                f"La variation de stock de la période est négative ({_l0(float(var))}) : l'estimation de {n} qui en découle n'a pas "
                "de sens. Corriger d'abord le stock (début ou fin) ou la livraison manquante dans ENOC.")
    if delta is None:
        return None, None, None
    ok = abs(delta) < s
    motif = f"écart {abs(delta):.0f} L {'<' if ok else '≥'} seuil {st} (Delta {n} Vs {n1})"
    if ok:
        return (ALERTE_CONFORME, motif, f"Conso estimée de {n} ({_l0(est)}) proche de l'équivalent de {n1} ({_l0(eq)}) : "
                f"écart de {_l0(abs(delta))}, sous le seuil de {st}. Rien à faire.")
    if delta > 0:
        return (ALERTE_ECART, motif, f"Conso estimée de {n} ({_l0(est)}) supérieure de {_l0(delta)} à l'équivalent de {n1} "
                f"({_l0(eq)}), seuil {st}. À vérifier : vol ou fuite, stock relevé faux, mouvement mal saisi dans ENOC, "
                "ou hausse réelle du fonctionnement du GE (coupures Grid, panne solaire).")
    return (ALERTE_ECART, motif, f"Conso estimée de {n} ({_l0(est)}) inférieure de {_l0(abs(delta))} à l'équivalent de {n1} "
            f"({_l0(eq)}), seuil {st}. À vérifier : stock relevé faux, livraison non saisie dans ENOC, GE à l'arrêt ou en "
            "panne, ou site davantage alimenté par le Grid.")


# ── ANALYSE ESTIMATION CONSOMMATION FUEL MENSUELLE Vs TARGET (colonnes CE → CH du fichier Output App Fuel d'Ops) ─────────────
# Source du target : target du fichier Fuel & Grid Targets venant des onglets « KPIs par site » ou « New Target Senegal » (priorité,
# quelle que soit la redevance — règle v3 du 01/12/2026, = Reference Monthly Fuel Targets du closing), sinon Snowflake
# FACT_ENERGY_TARGETS_MTH.MTH_FUEL_TARGET du mois N s'il est renseigné, sinon target du fichier par l'abaque, sinon le target du
# fichier de clôture du mois.
# Delta = Target − Estimation (comme Ops : négatif = consommation au-dessus du target) ; target 0 comparé comme Ops ;
# alerte : |Delta| < 200 L conforme (mise en forme de la colonne CG du fichier).
SRC_TARGET_SF = "Snowflake FACT_ENERGY_TARGETS_MTH (MTH_FUEL_TARGET)"
TARGET_SF_TTL_OK, TARGET_SF_TTL_ERR = 6 * 3600, 600
PREFIX_TARGET_SF = "fuel-si:target-sf:v1"


def _fetch_targets_sf(month: str) -> tuple[dict[str, float], str | None]:
    """{SITE_ID: MTH_FUEL_TARGET} du mois AAAA-MM, Sénégal, valeurs renseignées seulement (SELECT seulement)."""
    from fuel_tracking.services import fuel_daily_facts_snowflake as M

    try:
        conn = M._connect()
        try:
            cur = conn.cursor()
            cur.execute(f"""SELECT UPPER(SITE_ID), MTH_FUEL_TARGET FROM {M.PROD}.FACT_ENERGY_TARGETS_MTH
                            WHERE MONTH_YEAR = %(m)s AND COUNTRY = 'Senegal' AND MTH_FUEL_TARGET IS NOT NULL""", {"m": month})
            raw = cur.fetchall()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 — Snowflake indisponible : target du fichier de clôture, avec message
        logger.warning("Targets fuel Snowflake non lus : %s", type(e).__name__)
        return {}, "Snowflake indisponible : target fuel lu dans le fichier de clôture."
    return {sid: float(v) for sid, v in raw if sid and v is not None}, None


def targets_sf(month: str | None) -> tuple[dict[str, float], str | None]:
    """Targets Snowflake du mois, en cache 6 h (10 min après une erreur) : une seule requête par mois pour tous les sites."""
    if not month:
        return {}, None
    key = f"{PREFIX_TARGET_SF}:{month}"
    try:
        got = cache.get(key)
    except Exception:  # noqa: BLE001
        got = None
    if isinstance(got, dict):
        return got.get("v") or {}, got.get("err")
    vals, err = _fetch_targets_sf(month)
    try:
        cache.set(key, {"v": vals, "err": err}, TARGET_SF_TTL_ERR if err else TARGET_SF_TTL_OK)
    except Exception:  # noqa: BLE001
        pass
    return vals, err


# Seuil de tolérance du bloc « Vs TARGET » choisi à l'écran (liste déroulante de la colonne « Seuil de tolérance Alerte (L) »,
# appliqué à TOUS les sites) : mêmes formules que la partie ANALYSE VARIATION DE STOCK (code « <minimum L>_<pourcentage> » →
# max(minimum ; pourcentage × |Fuel target [L/mois]|)), base = target du mois au lieu de la conso théorique. Défaut : 200 L fixe,
# consigne du fichier Output App Fuel (colonne CG) — en attente de la confirmation du Fuel Manager. Liste : SEUILS_TARGET (définie
# après SEUILS_ALERTE).


def seuil_target(code: str | None) -> tuple[str, float, float]:
    """Code de seuil du bloc « Vs TARGET » → (code retenu, minimum en L, pourcentage en fraction)."""
    code = code if code in SEUILS_TARGET else SEUIL_TARGET_DEFAUT
    mini, pct = code.split("_")
    return code, float(mini), float(pct) / 100


def _simulation(unique: dict | None) -> dict:
    """D11 : phrase écrite sous chaque liste de seuils (décembre 2026 et après) ; {} avant : rien ne change."""
    from fuel_tracking.services.regle_certification import formule_seuil

    return {} if unique is None else {
        "simulation": f"Simulation d'alerte : ne change pas la certification (règle du process : {formule_seuil(unique)})"}


def seuils_target_options(code: str | None, unique: dict | None = None) -> dict:
    """Liste déroulante du bloc « Vs TARGET » : seuil appliqué + choix possibles."""
    return {"code": seuil_target(code)[0], "defaut": SEUIL_TARGET_DEFAUT,
            "options": [{"code": k, "libelle": v} for k, v in SEUILS_TARGET.items()], **_simulation(unique)}


# Seuil de tolérance du bloc « Vs mois précédent » choisi à l'écran (même principe que le bloc « Vs TARGET ») : mêmes formules
# que la partie ANALYSE VARIATION DE STOCK, base = Equivalent conso mois N-1 (la référence comparée). Défaut : 200 L fixe,
# consigne du fichier Output App Fuel (colonne CB) — en attente de la confirmation du Fuel Manager. Liste : SEUILS_MENSUELS.


def seuil_mensuel(code: str | None) -> tuple[str, float, float]:
    """Code de seuil du bloc « Vs mois précédent » → (code retenu, minimum en L, pourcentage en fraction)."""
    code = code if code in SEUILS_MENSUELS else SEUIL_MENSUEL_DEFAUT
    mini, pct = code.split("_")
    return code, float(mini), float(pct) / 100


def seuils_mensuels_options(code: str | None, unique: dict | None = None) -> dict:
    """Liste déroulante du bloc « Vs mois précédent » : seuil appliqué + choix possibles."""
    return {"code": seuil_mensuel(code)[0], "defaut": SEUIL_MENSUEL_DEFAUT,
            "options": [{"code": k, "libelle": v} for k, v in SEUILS_MENSUELS.items()], **_simulation(unique)}


def target_alert(delta, est, tgt, mois_n: str | None, var=None, s: float = SEUIL_ALERTE_MENSUELLE_L,
                 formule: str | None = None) -> tuple:
    """(alerte, motif court, détail en langage clair) du bloc « Vs TARGET » ; Delta = Target − Estimation ; absent : None.
    `s` = tolérance en L (seuil choisi à l'écran), `formule` = son calcul (ex. « max(50 L ; 5 % × 725 L) »)."""
    n = (mois_n or "mois en cours").lower()
    if var is not None and float(var) < 0:
        return (ALERTE_VAR_NEGATIVE, f"variation de stock négative ({_l0(float(var))}) : estimation de {n} non comparable",
                f"La variation de stock de la période est négative ({_l0(float(var))}) : l'estimation de {n} qui en découle n'a pas "
                "de sens. Corriger d'abord le stock (début ou fin) ou la livraison manquante dans ENOC.")
    if delta is None:
        return None, None, None
    ok = abs(delta) < s
    st = _l0(s) + (f" ({formule})" if formule and not formule.endswith("L fixe") else "")
    motif = f"écart {abs(delta):.0f} L {'<' if ok else '≥'} seuil {st} (Target − Estimation {n})"
    if ok:
        return (ALERTE_CONFORME, motif, f"Conso estimée de {n} ({_l0(est)}) proche du target ({_l0(tgt)}) : écart de "
                f"{_l0(abs(delta))}, sous le seuil de {st}. Rien à faire.")
    if delta < 0:
        return (ALERTE_ECART, motif, f"Conso estimée de {n} ({_l0(est)}) au-dessus du target ({_l0(tgt)}) de {_l0(abs(delta))}, "
                f"seuil {st}. À vérifier : vol ou fuite, stock relevé faux, mouvement mal saisi dans ENOC, GE trop sollicité "
                "(coupures Grid, panne solaire ou batteries) ou target à revoir.")
    return (ALERTE_ECART, motif, f"Conso estimée de {n} ({_l0(est)}) en dessous du target ({_l0(tgt)}) de {_l0(delta)}, seuil "
            f"{st}. À vérifier : stock relevé faux, livraison non saisie dans ENOC, GE à l'arrêt ou en panne, ou target à revoir.")


def target_analysis(r: dict, lines: dict, sf: dict | None, sf_err: str | None = None, calc: dict | None = None,
                    seuil: str | None = None) -> dict:
    """Bloc « ANALYSE ESTIMATION CONSOMMATION FUEL MENSUELLE Vs TARGET » (formules du fichier Output App Fuel, CE → CH) :
      - target_mois_l = Fuel target [L/mois] : fichier Fuel & Grid Targets, onglet « KPIs par site » puis « New Target Senegal »
        (target annuel ÷ 12, quelle que soit la redevance — règle v3), sinon Snowflake MTH_FUEL_TARGET du mois N, sinon target du
        fichier par l'abaque (redevance « Oui » ; redevance « 0 » : pas de target),
        sinon (site absent de ce fichier) target du fichier de clôture ;
      - target_l_j = Fuel target [L/jr] = target_mois_l ÷ jours du mois N ;
      - delta_l = target_mois_l − estimation_mois_l (Estimation Consommation Mois N du bloc mensuel) ;
      - alerte : « Conforme » si |Delta| < 200 L, « En écart » sinon, « Variation négative » prioritaire.
    Donnée absente : null avec sa raison (jamais 0)."""
    m = period_month(r)
    jm = month_days(m) if m else None
    am = r.get("analyse_mensuelle") or {}
    est = am.get("estimation_mois_l")
    fin = fixed_line(lines, r["site_id"])   # mois sans fichier de clôture : target du dernier fichier (donnée fixe)
    v_sf = (sf or {}).get(r["site_id"].upper())
    tc = ((calc or {}).get("sites") or {}).get(r["site_id"].upper())
    from fuel_tracking.services.fuel_targets_calc import M_KPI, M_NEW

    site_t = tc is not None and tc.get("methode") in (M_KPI, M_NEW) and tc.get("target_mensuel_l") is not None
    if site_t:   # target propre au site (KPIs par site, puis New Target Senegal — règle v3), quelle que soit la redevance fuel
        from fuel_tracking.services.fuel_targets_calc import SRC_CALC

        tgt, motif = float(tc["target_mensuel_l"]), None
        src = f"{SRC_CALC} ({tc['methode']}) — {calc.get('fichier')}, date facture {calc.get('date_facture')}"
    elif v_sf is not None:
        tgt, src, motif = float(v_sf), f"{SRC_TARGET_SF}, {m:%Y-%m}", None
    elif tc is not None:
        from fuel_tracking.services.fuel_targets_calc import SRC_CALC

        tgt = float(tc["target_mensuel_l"]) if tc.get("target_mensuel_l") is not None else None
        src = (f"{SRC_CALC} ({tc.get('methode')}) — {calc.get('fichier')}, date facture {calc.get('date_facture')}"
               if tgt is not None else None)
        motif = None if tgt is not None else (tc.get("motif") or "target non calculé") + f" — {calc.get('fichier')}"
    elif fin.get("target_mensuel_l") is not None:
        tgt, src, motif = float(fin["target_mensuel_l"]), (f"{fin.get('target_source') or 'Fichier de clôture'} — {fin.get('fichier') or 'Closing'}"
                                                             + (f" (donnée fixe reprise, ligne {fin['periode_ge'][0]} → {fin['periode_ge'][1]})"
                                                                if fin.get("fixe_reprise") else "")), None
    else:
        tgt, src = None, None
        motif = (f"target fuel absent de Snowflake pour {m:%Y-%m} et du fichier de clôture du mois" if m else "mois de la période n.d.") \
            + (f" ({sf_err})" if sf_err else "")
    t_j = round(tgt / jm, 6) if tgt is not None and jm else None
    t_m = round(t_j * jm, 3) if t_j is not None else None
    delta = round(t_m - est, 3) if t_m is not None and est is not None else None
    delta_motif = None if delta is not None else " ; ".join(x for x in (
        t_m is None and f"target n.d. ({motif})", est is None and "estimation du mois n.d. ("
        + str(am.get("estimation_mois_motif") or am.get("conso_moyenne_motif") or am.get("delta_motif") or "n.d.") + ")") if x)
    var = (r.get("analyse_variation") or {}).get("variation_l")
    s_code, mini, pct = seuil_target(seuil)
    tol = round(max(mini, pct * abs(t_m)), 3) if t_m is not None else None
    formule = _seuil_formule(mini, pct, t_m) if t_m is not None else None
    tol_formule = f"{formule} = {_l0(tol)}" if tol is not None else None
    alerte, alerte_motif, alerte_detail = target_alert(delta, est, t_m, month_label(m), var,
                                                       tol if tol is not None else SEUIL_ALERTE_MENSUELLE_L, formule)
    from fuel_tracking.services import moteur_unique as MU

    nm = MU.non_mesuree(r.get("moteur"))     # C10
    if nm:
        alerte, alerte_motif, alerte_detail = None, nm, nm
    # Typologie / Puissance facturées : onglet « Akt Inv. Senegal » du fichier Fuel & Grid Targets en vigueur pour le mois
    # (affichées même sans target : redevance 0, non calculable) ; aucun fichier ou site absent : n.d. avec la raison.
    if calc is None:
        fact_motif = f"aucun fichier Fuel & Grid Targets importé applicable à {m:%Y-%m}" if m else "mois de la période n.d."
    elif tc is None:
        fact_motif = f"site absent du fichier Fuel & Grid Targets ({calc.get('fichier')})"
    else:
        fact_motif = None
    typo_f = (tc or {}).get("typologie_facturee")
    puis_f = (tc or {}).get("puissance_facturee")
    fact_src = f"{calc.get('fichier')} — Akt Inv. Senegal, date facture {calc.get('date_facture')}" if tc is not None else None
    return {"typologie_facturee": typo_f, "puissance_facturee": puis_f, "facturation_source": fact_src,
            "typologie_facturee_motif": fact_motif or (None if typo_f else "Typologie facturée vide dans le fichier"),
            "puissance_facturee_motif": fact_motif or (None if puis_f is not None else "Puissance Facturée vide dans le fichier"),
            "target_l_j": t_j, "target_mois_l": t_m, "target_source": src, "target_motif": motif, "jours_mois_n": jm,
            "mois_n_libelle": month_label(m), "estimation_mois_l": est, "delta_l": delta, "delta_motif": delta_motif,
            "seuil_alerte_l": tol, "tolerance_l": tol, "tolerance_formule": tol_formule, "seuil_code": s_code,
            "tolerance_motif": None if tol is not None else f"target n.d. ({motif})" if motif else "target n.d.",
            "alerte": alerte, "alerte_nd": MU.ND_NON_MESUREE if nm else None, "alerte_motif": alerte_motif or delta_motif,
            "alerte_detail": alerte_detail or (f"Calcul impossible : {delta_motif}." if delta_motif else None)}


def monthly_analysis(r: dict, lines: dict, seuil: str | None = None) -> dict:
    """Bloc « ANALYSE ESTIMATION CONSOMMATION FUEL MENSUELLE Vs CONSOMMATION FUEL MOIS PRÉCÉDENT » (formules du fichier Output
    App Fuel d'Ops, colonnes BX → CB) :
      - nb_jours = Date de Relevé Finale − Date de Relevé Initiale (mêmes dates que tout le tableau) ;
      - conso_moyenne_l_j = variation de stock considérée ÷ nb_jours ;
      - estimation_mois_l = conso_moyenne_l_j × jours du mois N (mois de la période affichée) ;
      - equivalent_n1_l = Qtité cons considérée de la ligne de closing du mois N-1 ÷ ses jours × jours du mois N ;
      - delta_l = estimation_mois_l − equivalent_n1_l ;
      - tolerance_l = seuil choisi à l'écran (SEUILS_MENSUELS, base = equivalent_n1_l ; défaut 200 L fixe) ;
      - alerte (Alerte App Fuel) : « Conforme » si |Delta| < seuil, « En écart » sinon, « Variation négative » prioritaire
        (voir monthly_alert).
    Donnée absente : null avec sa raison (jamais 0, contrairement au fichier d'Ops)."""
    m = period_month(r)
    jm = month_days(m) if m else None
    d0, d1 = file_dates(r, lines)
    nb = (d1 - d0).days if d0 and d1 and d1 > d0 else None
    var = (r.get("analyse_variation") or {}).get("variation_l")
    if nb is None:
        moy, moy_motif = None, "dates de relevé absentes"
    elif var is None:
        moy, moy_motif = None, "variation de stock n.d." + (f" ({(r.get('analyse_variation') or {}).get('variation_motif')})"
                                                           if (r.get("analyse_variation") or {}).get("variation_motif") else "")
    else:
        moy, moy_motif = round(float(var) / nb, 3), None
    est = round(moy * jm, 3) if moy is not None and jm else None
    n1 = (lines.get(r["site_id"]) or {}).get("n1") or {}
    per1 = (list(n1.get("periode") or []) + [None, None])[:2]
    a1, b1 = _day(per1[0]), _day(per1[1])
    j1 = (b1 - a1).days if a1 and b1 and b1 > a1 else None
    c1 = _f(n1.get("conso_closing_l"))
    m1 = _prev_month(m) if m else None
    if not n1:
        eq, eq_motif = None, f"aucune ligne de closing de {month_label(m1).lower()} pour ce site" if m1 else "mois de la période n.d."
    elif c1 is None:
        eq, eq_motif = None, "Qtité cons considérée vide dans le fichier de closing N-1"
    elif not j1:
        eq, eq_motif = None, "dates de relevé de la ligne de closing N-1 absentes"
    else:
        eq, eq_motif = round(c1 / j1 * jm, 3), None
    delta = round(est - eq, 3) if est is not None and eq is not None else None
    delta_motif = None if delta is not None else " ; ".join(x for x in (
        est is None and f"estimation du mois n.d. ({moy_motif})", eq is None and f"équivalent N-1 n.d. ({eq_motif})") if x)
    s_code, mini, pct = seuil_mensuel(seuil)
    tol = round(max(mini, pct * abs(eq)), 3) if eq is not None else None
    formule = _seuil_formule(mini, pct, eq) if eq is not None else None
    alerte, alerte_motif, alerte_detail = monthly_alert(delta, est, eq, month_label(m), month_label(m1), var,
                                                        tol if tol is not None else SEUIL_ALERTE_MENSUELLE_L, formule)
    return {"nb_jours": nb, "seuil_alerte_l": tol, "tolerance_l": tol, "seuil_code": s_code,
            "tolerance_formule": f"{formule} = {_l0(tol)}" if tol is not None else None,
            "tolerance_motif": None if tol is not None else f"équivalent N-1 n.d. ({eq_motif})", "alerte": alerte, "alerte_motif": alerte_motif or delta_motif,
            "alerte_detail": alerte_detail or (f"Calcul impossible : {delta_motif}." if delta_motif else None),
"conso_moyenne_l_j": moy, "conso_moyenne_motif": moy_motif,
            "mois_n": m.strftime("%Y-%m") if m else None, "mois_n_libelle": month_label(m), "jours_mois_n": jm,
            "estimation_mois_l": est, "mois_n1": m1.strftime("%Y-%m") if m1 else None, "mois_n1_libelle": month_label(m1),
            "conso_n1_l": c1, "jours_n1": j1, "periode_n1": [x.isoformat() if x else None for x in (a1, b1)] if n1 else None,
            "fichier_n1": n1.get("fichier"), "formule_n1_coherente": n1.get("formule_coherente"),
            "equivalent_n1_l": eq, "equivalent_n1_motif": eq_motif, "delta_l": delta, "delta_motif": delta_motif}


def _stock_at_month_edge(stock, d: date | None, edge: date, rate, rate_motif: str, quoi: str, date_lib: str, taux_lib: str) -> dict:
    """Stock retenu à la date de relevé ``d`` ramené à la date ``edge`` (veille du 1er jour, ou dernier jour du mois) :
    stock − taux (L/j) × jours entre le relevé et ``edge`` (0 si le relevé est le jour même ou après), plancher 0 L.
    Taux nécessaire mais absent : n.d. avec la raison (jamais un taux de 0 L/j)."""
    out = _stock_at_month_edge_calc(stock, d, edge, rate, rate_motif, quoi, date_lib, taux_lib)
    return {**out, "releve_l": None if stock is None else round(stock, 3), "date_releve": d.isoformat() if d else None,
            "date_estimee": edge.isoformat(), "taux_lib": taux_lib}


def _stock_at_month_edge_calc(stock, d, edge, rate, rate_motif, quoi, date_lib, taux_lib) -> dict:
    lib = edge.strftime("%d/%m/%Y")
    if stock is None:
        return {"l": None, "motif": f"{quoi} n.d.", "jours": None, "taux": None, "calcul": None, "plancher": False}
    if d is None:
        return {"l": None, "motif": f"{date_lib} absente", "jours": None, "taux": None, "calcul": None, "plancher": False}
    j = max(0, (edge - d).days)
    if j == 0:
        return {"l": round(stock, 3), "motif": None, "jours": 0, "taux": None, "plancher": False,
                "calcul": f"{quoi} du {d:%d/%m/%Y} ({_l0(stock)}) repris tel quel : relevé "
                          + ("du jour même" if d == edge else f"postérieur au {lib}") + ", aucun ajustement"}
    if rate is None:
        return {"l": None, "motif": f"{taux_lib} n.d. ({rate_motif}) : stock du {d:%d/%m/%Y} non ramené au {lib} ({j} j)",
                "jours": j, "taux": None, "calcul": None, "plancher": False}
    brut = stock - rate * j
    return {"l": round(max(0.0, brut), 3), "motif": None, "jours": j, "taux": round(rate, 3), "plancher": brut < 0,
            "calcul": f"{quoi} du {d:%d/%m/%Y} ({_l0(stock)}) − {taux_lib} {rate:.2f} L/j × {j} j (jusqu'au {lib}) = {_l0(brut)}"
                      + (" → plancher 0 L" if brut < 0 else "")}


def stock_estimate(r: dict, lines: dict) -> dict:
    """Bloc « ESTIMATION STOCK FUEL » (fichier Output App Fuel d'Ops, colonnes CJ / CK — règle reconstituée sur les 3 408
    lignes du fichier d'octobre 2026, aucun écart sur CJ) :
      - stock_debut_mois_l (Estimation Qté laissée au premier jour du mois) = Qtité laissée retenue initiale
        − conso moyenne journalière du mois N-1 (Qtité cons considérée N-1 ÷ ses jours) × jours entre la Date de Relevé
        Initiale et le dernier jour du mois N-1 ; relevé le dernier jour de N-1 ou après : stock initial tel quel ;
      - stock_fin_mois_l (Estimation Qté laissée au dernier jour du mois) = Qtité laissée retenue finale
        − Conso Moyenne sur la période [L/jr] × jours entre la Date de Relevé Finale et le dernier jour du mois N ;
        relevé le dernier jour ou après : stock final tel quel ;
      - plancher 0 L dans les deux cas (comme le fichier), signalé ;
      - taux nécessaire mais n.d. : n.d. avec la raison (le fichier d'Ops compte alors 0 L/j)."""
    m = period_month(r)
    if m is None:
        nd = {"stock_debut_mois_l": None, "stock_fin_mois_l": None}
        return {**nd, "stock_debut_motif": "mois de la période n.d.", "stock_fin_motif": "mois de la période n.d."}
    d0, d1 = file_dates(r, lines)
    am = r.get("analyse_mensuelle") or {}
    c1, j1 = _f(am.get("conso_n1_l")), am.get("jours_n1")
    t1 = c1 / j1 if c1 is not None and j1 else None
    t1_motif = am.get("equivalent_n1_motif") or "conso du mois N-1 n.d."
    veille = m - timedelta(days=1)
    fin_mois = m.replace(day=month_days(m))
    a = _stock_at_month_edge(_f((r.get("stock_initial_sources") or {}).get("retenue_l")), d0, veille, t1, t1_motif,
                             "Stock initial retenu", "Date de Relevé Initiale", f"conso moyenne {month_label(veille).lower()}")
    b = _stock_at_month_edge(_f((r.get("stock_final_sources") or {}).get("retenue_l")), d1, fin_mois, _f(am.get("conso_moyenne_l_j")),
                             am.get("conso_moyenne_motif") or "conso moyenne n.d.", "Stock final retenu", "Date de Relevé Finale",
                             "Conso Moyenne sur la période")
    return {"mois_n_libelle": month_label(m), "date_debut_mois": m.isoformat(), "date_fin_mois": fin_mois.isoformat(),
            "stock_debut_mois_l": a["l"], "stock_debut_motif": a["motif"], "stock_debut_calcul": a["calcul"],
            "stock_debut_jours": a["jours"], "stock_debut_taux_l_j": a["taux"], "stock_debut_plancher": a["plancher"],
            "stock_fin_mois_l": b["l"], "stock_fin_motif": b["motif"], "stock_fin_calcul": b["calcul"],
            "stock_fin_jours": b["jours"], "stock_fin_taux_l_j": b["taux"], "stock_fin_plancher": b["plancher"],
            **{f"{k}_{x}": o[x] for k, o in (("stock_debut", a), ("stock_fin", b)) for x in ("releve_l", "date_releve", "date_estimee", "taux_lib")}}


def closing_genset_types(lines: dict) -> dict:
    """site → (fabricant, type de GE, source affichée) lus sur la ligne du fichier de clôture de la période du tableau
    (jamais celle d'un autre mois). Ligne sans type : site absent (le type vient alors d'ENOC / Snowflake)."""
    from fuel_tracking.services.stock_file_analysis import ge_label

    out = {}
    for sid, line in lines.items():
        c = line.get("fin") or {}
        if not ge_label(c.get("type_ge")):
            c = line.get("fixe") or {}   # mois sans fichier de clôture : type du dernier fichier importé (09/12/2026)
        if ge_label(c.get("type_ge")):
            per = [str(x or "?")[:10] for x in (list(c.get("periode_ge") or c.get("periode") or []) + [None, None])[:2]]
            out[sid.upper()] = (c.get("fabricant_ge"), ge_label(c["type_ge"]),
                                f"Fichier de clôture ({c.get('fichier') or 'Closing'}, {per[0]} → {per[1]})"
                                + (" — donnée fixe reprise du dernier fichier" if c.get("fixe_reprise") else ""))
    return out


def file_dates(r: dict, lines: dict) -> tuple[date | None, date | None]:
    """(Date de Relevé Initiale, Date de Relevé Finale) de la ligne du fichier du site ; à défaut, dates du bilan."""
    per = (((lines.get(r["site_id"]) or {}).get("fin") or {}).get("periode") or [None, None]) + [None, None]
    return _day(per[0]) or _day(r["stock"].get("date_initial")), _day(per[1]) or _day(r["stock"].get("date_final"))


def _fms_runtimes(rows, lines) -> dict:
    """site → temps de marche GE (h) sur la plage du fichier (lendemain de la date initiale → date finale), depuis les faits
    journaliers Snowflake en base : « Alarme day_dg_on » (GENSET_REPORT.DG_RUNTIME_CALCULATED) et « Alarme day_rectifier_on »
    (règle de l'équipe data : créneaux 5 min au statut Good / Aged / Warning × 5/60 h, Down = 0 — RECTIFIER_EFFICIENCY_STATUS
    joint sur DATA_ID, tous les sites ; disponibilité = créneaux reçus ÷ 288 par jour). Jour hors 0-24 h ou absent : non compté
    (nombre de jours renseignés conservé) ; aucun jour : n.d., jamais 0. Sur un site raccordé au réseau, ces heures couvrent
    réseau + GE : affichées, mais jamais retenues comme temps de marche GE."""
    from fuel_tracking.models import FuelSiteDailyFacts as F, FuelSiteInventory as INV
    from django.db.models import Max

    from fuel_tracking.services.cph_engine import RUNTIME_MAX_H, SLOT_H, is_off_grid

    span = {}
    for r in rows:
        sid = r["site_id"].upper()
        li, lf = (lines.get(r["site_id"]) or {}).get("ini") or {}, (lines.get(r["site_id"]) or {}).get("fin") or {}
        d0, d1 = file_dates(r, lines)
        if d0 and d1 and d1 > d0:
            span[sid] = (d0, d1)
    if not span:
        return {}
    grid = {s.upper(): g for s, g in INV.objects.filter(site_id__in=list(span)).values_list("site_id", "grid_supply")}
    lo, hi = min(a for a, _ in span.values()), max(b for _, b in span.values())
    vus = F.objects.aggregate(d=Max("date"))["d"]
    acc = {s: {"dg_on": 0.0, "dg_on_jours": 0, "rect": 0.0, "rect_jours": 0, "rect_slots": 0, "ctrl": 0.0, "ctrl_jours": 0,
               "kwh": []} for s in span}
    for sid, d, dg_on, slots, active, dse, kwh in (
            F.objects.filter(site_id__in=list(span), date__gt=lo, date__lte=hi)
            .values_list("site_id", "date", "dg_on_runtime_h", "rectifier_slots", "rectifier_active_slots", "dse_runtime_h",
                         "dg_production_kwh")):
        s = sid.upper()
        d0, d1 = span.get(s, (None, None))
        if not d0 or not (d0 < d <= d1):
            continue
        if dg_on is not None and 0 <= dg_on <= RUNTIME_MAX_H:
            acc[s]["dg_on"] += float(dg_on)
            acc[s]["dg_on_jours"] += 1
        # Correctif 1 : compteur du contrôleur GE (GENSET_REPORT.DG_RUNTIME_CONTROLLER, « RH » du Support Group), jour 0-24 h
        if dse is not None and 0 <= dse <= RUNTIME_MAX_H:
            acc[s]["ctrl"] += float(dse)
            acc[s]["ctrl_jours"] += 1
        # Correctif 2 : énergie produite par le GE (DG_PRODUCTION_KWH) jour par jour, pour contrôler la cohérence des heures
        if kwh is not None and kwh >= 0:
            acc[s]["kwh"].append(float(kwh))
        if slots and active is not None and active * SLOT_H <= RUNTIME_MAX_H:
            acc[s]["rect"] += float(active * SLOT_H)
            acc[s]["rect_jours"] += 1
            acc[s]["rect_slots"] += int(slots)
    out = {}
    for s, a in acc.items():
        off = is_off_grid(grid.get(s))
        out[s] = {"jours": (span[s][1] - span[s][0]).days, "_span": span[s],
                  "jours_recus": max((min(span[s][1], vus or span[s][1]) - span[s][0]).days, 0),
                  "dg_on": round(a["dg_on"], 2) if a["dg_on_jours"] else None, "dg_on_jours": a["dg_on_jours"],
                  "rect": round(a["rect"], 2) if a["rect_jours"] else None, "rect_jours": a["rect_jours"],
                  "rect_dispo_pct": round(100 * a["rect_slots"] / (288 * (span[s][1] - span[s][0]).days), 1),
                  "rect_off_grid": off,
                  "rect_motif": None if a["rect_jours"] else "aucune donnée redresseur (RECTIFIER_EFFICIENCY_STATUS) sur la période",
                  "rect_source": RECT_HOURS_SRC_STATUS if a["rect_jours"] else None,
                  "ctrl": round(a["ctrl"], 2) if a["ctrl_jours"] else None, "ctrl_jours": a["ctrl_jours"],
                  "kwh_jours": a["kwh"]}
    return out



# Correctif 3 : heures redresseur des sites HORS RÉSEAU sans donnée RECTIFIER_EFFICIENCY_STATUS (cas de tous les sites hors
# réseau du tableau d'octobre 2026) lues dans GOLD.RECTIFIER_REPORT (SELECT seulement) : par jour, énergie produite ÷ puissance
# de sortie moyenne, bornée à 24 h ; jour sans puissance > 0 ou sans énergie : non compté. Reproduit le rect_on_time du Support
# Group sur 141 des 148 sites contrôlés, mais ≈ 24 % sous le compteur du contrôleur : dernière source de l'ordre, inchangé.
RECT_HOURS_SRC_STATUS = "RECTIFIER_EFFICIENCY_STATUS (créneaux 5 min)"
RECT_HOURS_SRC_REPORT = "GOLD.RECTIFIER_REPORT (énergie ÷ puissance moyenne)"
RECT_REPORT_TTL_OK, RECT_REPORT_TTL_ERR = 6 * 3600, 600
PREFIX_RECT_REPORT = "fuel-si:rect-report:v1"


def _rect_report_key(data_id, d0: date, d1: date) -> str:
    return f"{PREFIX_RECT_REPORT}:{int(data_id)}:{d0.isoformat()}:{d1.isoformat()}"


def _fetch_rect_report(need: dict) -> tuple[dict, str | None]:
    """need {site: (data_id, d0, d1)} → ({site: {"h", "jours"}}, erreur). Une requête pour tous les sites (SELECT seulement)."""
    from fuel_tracking.services import fuel_daily_facts_snowflake as M

    ids = sorted({int(d) for d, _, _ in need.values()})
    lo, hi = min(a for _, a, _ in need.values()), max(b for _, _, b in need.values())
    try:
        conn = M._connect()
        try:
            cur = conn.cursor()
            cur.execute(f"""SELECT DATA_ID, DATE, RECTIFIER_OUTPUT_POWER_AVG_KW, RECTIFIER_ENERGY_PRODUCTION
                            FROM {M.ANALYTICS}.RECTIFIER_REPORT
                            WHERE DATA_ID IN ({",".join(str(i) for i in ids)}) AND DATE > %(lo)s AND DATE <= %(hi)s""",
                        {"lo": lo, "hi": hi})
            raw = cur.fetchall()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 — Snowflake indisponible : heures redresseur n.d., avec message
        logger.warning("RECTIFIER_REPORT non lu : %s", type(e).__name__)
        return {}, "Snowflake indisponible : heures redresseur (RECTIFIER_REPORT) des sites hors réseau non lues."
    by: dict = {}
    for did, d, p, en in raw:
        by.setdefault(int(did), []).append((d.date() if hasattr(d, "date") else d, p, en))
    out = {}
    for sid, (did, d0, d1) in need.items():
        h = [min(float(en) / float(p), 24.0) for d, p, en in by.get(int(did), [])
             if d0 < d <= d1 and p is not None and float(p) > 0 and en is not None and float(en) >= 0]
        out[sid] = {"h": round(sum(h), 2) if h else None, "jours": len(h)}
    return out, None


def rect_report_hours(need: dict, fetch: bool = True) -> tuple[dict, str | None]:
    """Heures RECTIFIER_REPORT par site, en cache 6 h par (DATA_ID, période) — 10 min après une erreur. fetch=False : cache seul."""
    out, miss = {}, {}
    for sid, (did, d0, d1) in need.items():
        try:
            got = cache.get(_rect_report_key(did, d0, d1))
        except Exception:  # noqa: BLE001
            got = None
        if isinstance(got, dict):
            out[sid] = got
        else:
            miss[sid] = (did, d0, d1)
    if not miss or not fetch:
        return out, None
    vals, err = _fetch_rect_report(miss)
    for sid, (did, d0, d1) in miss.items():
        v = vals.get(sid) or {"h": None, "jours": 0, "err": err}
        out[sid] = v
        try:
            cache.set(_rect_report_key(did, d0, d1), v, RECT_REPORT_TTL_ERR if err else RECT_REPORT_TTL_OK)
        except Exception:  # noqa: BLE001
            pass
    return out, err


def _rect_report_fill(runtimes: dict, fetch: bool) -> str | None:
    """Complète les heures redresseur des sites hors réseau sans donnée RECTIFIER_EFFICIENCY_STATUS (correctif 3)."""
    from fuel_tracking.models import FuelSiteInventory as INV

    off = [s for s, rt in runtimes.items() if rt.get("rect_off_grid") is True and rt.get("rect") is None and rt.get("_span")]
    if not off:
        return None
    ids = {s.upper(): d for s, d in INV.objects.filter(site_id__in=off).values_list("site_id", "data_id") if d}
    need = {s: (ids[s], *runtimes[s]["_span"]) for s in off if s in ids}
    got, err = rect_report_hours(need, fetch) if need else ({}, None)
    for s in off:
        rt, v = runtimes[s], got.get(s)
        if s not in ids:
            rt["rect_motif"] = "aucune donnée redresseur (RECTIFIER_EFFICIENCY_STATUS) et DATA_ID inconnu : RECTIFIER_REPORT non lu"
        elif v is None:
            rt["rect_motif"] = "aucune donnée redresseur (RECTIFIER_EFFICIENCY_STATUS) ; RECTIFIER_REPORT en cours de lecture"
        elif v.get("h") is not None:
            rt.update(rect=v["h"], rect_jours=v["jours"], rect_source=RECT_HOURS_SRC_REPORT, rect_motif=None,
                      rect_dispo_pct=round(100 * v["jours"] / rt["jours"], 1) if rt.get("jours") else None)
        else:
            rt["rect_motif"] = (v.get("err") or "aucune donnée redresseur (RECTIFIER_EFFICIENCY_STATUS ni RECTIFIER_REPORT) "
                                "sur la période")
    return err


GE5_FIELDS = ("ge5_points", "ge5_active_points", "ge5_status1_points", "ge5_status_points", "ge5_low_points", "ge5_high_points",
              "ge5_median_kw", "ge5_min_kw", "ge5_max_kw")
GE5_KEYS = ("p5_ge_kw", "p5_ge_min_kw", "p5_ge_max_kw", "p5_ge_pct_bas", "p5_ge_pct_milieu", "p5_ge_pct_haut", "p5_ge_heures_actives",
            "p5_ge_jours", "p5_ge_motif", "tm_ge_status1_h", "tm_ge_status_jours", "tm_ge_status_motif")


GE5_MAX_KW = 1000.0   # au-delà : jamais une puissance de GE (ex. 429 496,73 kW = sentinelle 2^32 du panel), valeur ignorée


def _ge_5min(days, cap: float | None = None) -> dict:
    """Méthode « 5 minutes » de l'équipe data (extraction energy_runtime, F. Paulus LOKO ROKA), sur la période du site, à partir
    des indicateurs journaliers calculés sur les pas de 5 min de GFMS_DATA_TRACKER_NC (puissance active du GE > 0) :
      - médiane ≈ médiane des médianes du jour pondérée par les pas actifs ; min = plus petite min > 0 ; max = plus grand max ;
      - % du temps : pas sous le 10e centile du jour (bas), au-dessus du 90e (haut), le reste (milieu), ÷ pas actifs ;
      - heures GE en marche (statut) : pas au statut GE_STATUS = 1 × 5 min.
    Valeurs impossibles écartées (05/12/2026) : au-delà de GE5_MAX_KW (sentinelle du panel) ou du plafond du GE `cap`
    (105 % × kVA × 0,8, même plafond que la puissance GE EnerTrack) — jour dont la médiane est impossible écarté, min / max
    impossibles écartés. Affichage pour comparaison seulement : la puissance retenue et la conso théorique ne changent pas.
    Aucune mesure → n.d. + raison."""
    days = list(days)
    lim = min(GE5_MAX_KW, cap) if cap else GE5_MAX_KW
    ok = lambda v: v is not None and 0 < float(v) <= lim  # noqa: E731
    act0 = [d for d in days if (d.get("ge5_active_points") or 0) > 0 and d.get("ge5_median_kw") is not None]
    act = [d for d in act0 if ok(d["ge5_median_kw"])]
    ecartes = len(act0) - len(act)
    st = [d for d in days if (d.get("ge5_status_points") or 0) > 0]
    out = dict.fromkeys(GE5_KEYS)
    out["p5_ge_jours"], out["tm_ge_status_jours"] = len(act), len(st)
    if st:
        out["tm_ge_status1_h"] = round(sum(d.get("ge5_status1_points") or 0 for d in st) * 5 / 60, 2)
    else:
        out["tm_ge_status_motif"] = "aucun statut GE (GE_STATUS) reçu sur la période"
    if not act and ecartes:
        out["p5_ge_motif"] = (f"{ecartes} jour(s) de mesure écarté(s) : puissance GE impossible (> {lim:g} kW, valeur invalide "
                              "remontée par le panel)")
        return out
    if not act:
        recus = any((d.get("ge5_points") or 0) > 0 for d in days)
        out["p5_ge_motif"] = ("puissance GE remontée à 0 sur toute la période : le panel ne mesure pas la puissance du GE" if recus
                              else "aucune mesure de 5 min (GFMS_DATA_TRACKER_NC) sur la période")
        return out
    xs = sorted((float(d["ge5_median_kw"]), d["ge5_active_points"]) for d in act)
    tot, acc = sum(w for _, w in xs), 0
    for v, w_ in xs:
        acc += w_
        if acc >= tot / 2:
            out["p5_ge_kw"] = round(v, 2)
            break
    mins = [float(d["ge5_min_kw"]) for d in act if ok(d.get("ge5_min_kw"))]
    maxs = [float(d["ge5_max_kw"]) for d in act if ok(d.get("ge5_max_kw"))]
    out["p5_ge_min_kw"] = round(min(mins), 2) if mins else None
    out["p5_ge_max_kw"] = round(max(maxs), 2) if maxs else None
    lo = sum(d.get("ge5_low_points") or 0 for d in act)
    hi = sum(d.get("ge5_high_points") or 0 for d in act)
    out.update(p5_ge_pct_bas=round(100 * lo / tot, 1), p5_ge_pct_haut=round(100 * hi / tot, 1),
               p5_ge_pct_milieu=round(100 * (tot - lo - hi) / tot, 1), p5_ge_heures_actives=round(tot * 5 / 60, 2))
    if ecartes:
        out["p5_ge_motif"] = f"{ecartes} jour(s) écarté(s) : puissance GE impossible (> {lim:g} kW, valeur invalide remontée par le panel)"
    return out


def _power_medians(rows, lines, kinds: dict, kva: dict) -> dict:
    """site → puissances médianes mesurées (kW) sur la plage du fichier (lendemain de la date initiale → date finale), depuis les
    faits journaliers Snowflake en base (aucun appel Snowflake) :
      redresseur : règle équipe data (23/11/2026), RECTIFIER_EFFICIENCY_STATUS : par mesure P_DC ÷ (rendement/100) ÷ 1000,
                   mesures valides (Good/Aged/Warning, P_DC > 0, rendement 70-100 %) ; jour qualifié si ≥ 50 % de 288 pas.
                   Retenue : 1. médiane des médianes des jours qualifiés (RECTIFIER_MEDIAN_DAY) ; 2. sinon médiane de
                   toutes les mesures valides de la période (RECTIFIER_MEDIAN_PERIOD) ; 3. sinon null
                   (PUISSANCE_REDRESSEUR_INDISPONIBLE) avec le motif, jamais 0 ;
      grid       : médiane des puissances AC journalières (AC_METER.ACT_ACTIVE_POWER_AVG, déjà en kW), mesures > 0 ;
      générateur : médiane, sur les jours où le GE a tourné, de DG_PRODUCTION_KWH ÷ DG_RUNTIME_CALCULATED (GENSET_REPORT) ;
                   jour au-delà de 105 % × kVA × 0,8 écarté (kVA = fichier Base GE, sinon PRP GENSET DB) ;
      min / max (redresseur, générateur, grid) : plus petite et plus grande des valeurs qui servent à la médiane ;
      load DC telco : médiane des LOAD_W journaliers (AVERAGE_LOAD, W → kW), mesures > 0 ;
      recharge batterie : médiane du jour de l'équipe data (GOLD.BATTERY_REPORT) — voir _batt_power ;
    Aucune mesure : n.d. (jamais 0) avec la raison."""
    from statistics import median

    from fuel_tracking.models import FuelSiteDailyFacts as F
    from fuel_tracking.services import cph_power_v2 as PW
    from fuel_tracking.services.cph_engine import RUNTIME_MAX_H

    span = {r["site_id"].upper(): file_dates(r, lines) for r in rows}
    span = {k: v for k, v in span.items() if v[0] and v[1] and v[1] > v[0]}
    if not span:
        return {}
    lo, hi = min(a for a, _ in span.values()), max(b for _, b in span.values())
    facts: dict = {}
    for f in (F.objects.filter(site_id__in=list(span), date__gt=lo, date__lte=hi)
              .values("site_id", "date", "p_dc_day_kw", "p_dc_ge_tracker_kw", "p_dc_rect_active_kw", "eff_ge_tracker",
                      "eff_rect_active", "ac_active_power_avg_w", "dg_on_runtime_h", "dg_production_kwh", "load_dc_w",
                      "battery_telemetry_points", "battery_charge_slots", "battery_charge_median_kw",
                      "battery_charge_median_current_a", "battery_charge_median_voltage_v", "battery_charge_values_kw",
                      "rect_power_points",
                      "rect_power_median_kw", "rect_power_values_kw", "rect_power_min_kw", "rect_power_max_kw",
                      "rect_power_n_min", "rect_power_n_max", "ac_power_min_kw", "ac_power_max_kw", "ac_power_points",
                      "ac_power_n_min", "ac_power_n_max", "measured_conso_l", *GE5_FIELDS)):
        sid = f["site_id"].upper()
        d0, d1 = span.get(sid, (None, None))
        if d0 and d0 < f["date"] <= d1:
            facts.setdefault(sid, {})[f["date"]] = f   # plusieurs DATA_ID pour un site : dernier lu (rare)
    # Niveau de cuve FMS de fin de journée, relevé initial INCLUS (conso fuel sensor par le niveau)
    levels: dict = {}
    for sid, d, lvl in (F.objects.filter(site_id__in=list(span), date__gte=lo, date__lte=hi, fms_level_l__isnull=False)
                        .values_list("site_id", "date", "fms_level_l")):
        s_ = sid.upper()
        d0, d1 = span.get(s_, (None, None))
        if d0 and d0 <= d <= d1:
            levels.setdefault(s_, {})[d] = lvl
    out = {}
    for sid, (d0, d1) in span.items():
        fx = facts.get(sid) or {}
        load = [float(f["load_dc_w"]) / 1000 for f in fx.values() if f["load_dc_w"] is not None and f["load_dc_w"] > 0]
        bp = _batt_power(fx.values(), (d1 - d0).days)
        rp = _rect_power(fx.values(), (d1 - d0).days)
        # AC_METER.ACT_ACTIVE_POWER_AVG est déjà en kW (vérifié en prod : BKL_0086 ≈ 24 kW brut) — aucune division
        grid = [float(f["ac_active_power_avg_w"]) for f in fx.values() if f["ac_active_power_avg_w"] is not None and f["ac_active_power_avg_w"] > 0]
        # Générateur : puissance réellement débitée par le GE quand il tourne, jour par jour
        # (GENSET_REPORT : DG_PRODUCTION_KWH ÷ DG_RUNTIME_CALCULATED), puis médiane sur la période.
        cap = PW.cap_kw(kva.get(sid)) if kva.get(sid) else None
        ge_days, ge_h, hors_plafond, en_marche = [], [], 0, 0
        for f in fx.values():
            h, kwh = f["dg_on_runtime_h"], f["dg_production_kwh"]
            if h is None or kwh is None or not (0 < h <= RUNTIME_MAX_H) or kwh < 0:
                continue
            en_marche += 1
            kw = float(kwh) / float(h)
            if cap is not None and kw > cap:
                hors_plafond += 1   # jour incohérent avec la puissance nominale du GE : écarté, jamais retouché
                continue
            ge_days.append(kw)
            ge_h.append(float(h))
        ge, ge_motif = (round(median(ge_days), 2) if ge_days else None), None
        if not ge_days:
            if en_marche:
                ge_motif = f"{hors_plafond} jour(s) de marche au-delà de 105 % × kVA × 0,8 ({cap:.1f} kW) : écartés"
            elif any((f["dg_on_runtime_h"] or 0) > 0 for f in fx.values()):
                ge_motif = "GE en marche mais production (DG_PRODUCTION_KWH) non reçue sur la période"
            elif any(f["dg_on_runtime_h"] is not None for f in fx.values()):
                ge_motif = "GE à l'arrêt sur la période (Day DG On = 0 h)"
            else:
                ge_motif = "aucune donnée GENSET_REPORT sur la période"
        out[sid] = {**rp,
                    "p_grid_kw": round(median(grid), 2) if grid else None, "p_grid_jours": len(grid),
                    # Grid (décision du 03/12/2026) : moyenne des min / max journaliers des relevés AC > 0, % du temps sur ces relevés
                    **_minmax_jours("p_grid", [f for f in fx.values() if f["ac_active_power_avg_w"] is not None and f["ac_active_power_avg_w"] > 0],
                                    "du compteur AC (Grid)", "ac_power_min_kw", "ac_power_max_kw", "ac_power_n_min", "ac_power_n_max", "ac_power_points"),
                    "p_ge_kw": ge, "p_ge_jours": len(ge_days), "p_ge_motif": ge_motif, **_ge_5min(fx.values(), cap),
                    "p_ge_min_kw": round(min(ge_days), 2) if ge_days else None, "p_ge_max_kw": round(max(ge_days), 2) if ge_days else None,
                    "p_load_dc_kw": round(median(load), 2) if load else None, "p_load_dc_jours": len(load),
                    "p_load_dc_min_kw": round(min(load), 2) if load else None, "p_load_dc_max_kw": round(max(load), 2) if load else None,
                    "p_load_dc_motif": None if load else "aucune donnée AVERAGE_LOAD (load DC) sur la période",
                    **_bandes("p_ge", ge_days, ge, ge_h),
                    **_bandes("p_load_dc", load, round(median(load), 2) if load else None),
                    **bp, **_fuel_sensor_conso(levels.get(sid) or {}, d0, d1),
                    **_fuel_sensor_conso_avant(fx.values(), (d1 - d0).days)}
    return out


def _fuel_sensor_conso_avant(facts, nb_jours: int) -> dict:
    """ANCIEN calcul de la conso fuel sensor, gardé en colonne « Avant » pour comparaison (décision du 27/11/2026) : somme des
    baisses que Snowflake a lui-même signalées jour par jour (VW_FUEL_REPORT : QUALITY_STATUS = 'OK', VALID_POINT_COUNT ≥ 2,
    DROP_DETECTED = TRUE → volume de la baisse ; ni baisse ni remplissage signalé → 0 L ; sinon jour non compté).
    Aucun jour mesurable → null (jamais 0) ; jours manquants → réserve. N'est plus utilisé dans aucun calcul."""
    vals = [float(f["measured_conso_l"]) for f in facts if f.get("measured_conso_l") is not None]
    detectes = sum(1 for v in vals if v > 0)
    if not vals:
        return {"conso_fuel_sensor_avant_l": None, "conso_fuel_sensor_avant_jours": 0, "conso_fuel_sensor_avant_baisses": 0,
                "conso_fuel_sensor_avant_motif": "aucun jour mesurable par le fuel sensor (VW_FUEL_REPORT) sur la période",
                "conso_fuel_sensor_avant_reserve": False}
    manque = max(nb_jours - len(vals), 0)
    return {"conso_fuel_sensor_avant_l": round(sum(vals), 2), "conso_fuel_sensor_avant_jours": len(vals),
            "conso_fuel_sensor_avant_baisses": detectes,
            "conso_fuel_sensor_avant_motif": f"{manque} jour(s) sur {nb_jours} sans mesure fuel sensor : somme partielle" if manque else None,
            "conso_fuel_sensor_avant_reserve": bool(manque)}


# Conso fuel sensor par le niveau de cuve (validée par le Fuel Manager le 26/11/2026) : les drapeaux DROP_DETECTED /
# REFILL_DETECTED de VW_FUEL_REPORT ne se déclenchent presque jamais (vérifié en lecture seule sur octobre 2026 : BKL_0675,
# niveau 580 → 292 L sans aucune baisse détectée). Hausse d'au moins 50 L d'un jour à l'autre = remplissage ; en dessous = bruit.
SEUIL_REMPLISSAGE_CAPTEUR_L = 50.0


def _fuel_sensor_conso(levels: dict, d0, d1) -> dict:
    """Consommation Snowflake fuel sensor sur la période, à partir du niveau de cuve de fin de journée (LAST_VALID_LEVEL,
    faits journaliers en base) : niveau au relevé initial − niveau au relevé final + remplissages vus par le capteur
    (hausse ≥ 50 L entre deux jours relevés consécutifs). Niveau absent à l'une des deux dates → null avec la raison
    (jamais 0) ; jours sans niveau entre les deux → réserve (un remplissage peut ne pas avoir été vu)."""
    nb_jours = (d1 - d0).days if d0 and d1 else 0
    base = {"conso_fuel_sensor_jours_periode": nb_jours, "conso_fuel_sensor_niveau_debut_l": None, "conso_fuel_sensor_niveau_fin_l": None,
            "conso_fuel_sensor_remplissages": 0, "conso_fuel_sensor_remplissages_l": None}
    serie = sorted((d, float(v)) for d, v in (levels or {}).items() if v is not None and d0 <= d <= d1) if d0 and d1 else []
    l0 = next((v for d, v in serie if d == d0), None)
    l1 = next((v for d, v in serie if d == d1), None)
    jours = sum(1 for d, _ in serie if d > d0)
    if l0 is None or l1 is None:
        manque = " et ".join(x for x, v in (("au relevé initial", l0), ("au relevé final", l1)) if v is None)
        return {**base, "conso_fuel_sensor_l": None, "conso_fuel_sensor_jours": jours, "conso_fuel_sensor_reserve": False,
                "conso_fuel_sensor_niveau_debut_l": l0, "conso_fuel_sensor_niveau_fin_l": l1,
                "conso_fuel_sensor_motif": f"niveau de cuve FMS absent {manque} (VW_FUEL_REPORT)"}
    sauts = [b - a for (_, a), (_, b) in zip(serie, serie[1:]) if b - a >= SEUIL_REMPLISSAGE_CAPTEUR_L]
    rempli = sum(sauts)
    conso = round(l0 - l1 + rempli, 2)
    manque = max(nb_jours - jours, 0)
    motifs = []
    if manque:
        motifs.append(f"{manque} jour(s) sur {nb_jours} sans niveau FMS : un remplissage a pu ne pas être vu")
    if conso < 0:
        motifs.append("niveau final au-dessus du niveau initial sans remplissage ≥ 50 L vu par le capteur : à vérifier")
    return {**base, "conso_fuel_sensor_l": conso, "conso_fuel_sensor_jours": jours, "conso_fuel_sensor_reserve": bool(motifs),
            "conso_fuel_sensor_motif": " ; ".join(motifs) or None, "conso_fuel_sensor_niveau_debut_l": round(l0, 2),
            "conso_fuel_sensor_niveau_fin_l": round(l1, 2), "conso_fuel_sensor_remplissages": len(sauts),
            "conso_fuel_sensor_remplissages_l": round(rempli, 2) if sauts else 0.0}


# Sélection de la puissance retenue et consommation théorique (bloc ESTIMATION)
SEL_SRC_GE, SEL_SRC_RECT = "PUISSANCE_MEDIANE_GE", "PUISSANCE_MEDIANE_REDRESSEUR"
SEL_SRC_LOAD_BATT, SEL_SRC_LOAD = "LOAD_DC_PLUS_RECHARGE_BATTERIE", "LOAD_DC_SEUL"
SEL_SRC_GRID = "PUISSANCE_GRID_MEDIANE"   # dernier recours (décision du 26/11/2026) : toutes les autres puissances n.d.
SEL_SRC_FORMULE_CLOSING = "LOAD_PLUS_RECHARGE_BATTERIE_FORMULE_CLOSING"

# Formule du Closing « Puissance maximale Disponible recharge batterie [W] » (décision du 05/12/2026), pour les sites sans
# puissance GE ni redresseur et sans recharge batterie mesurée dans Snowflake, mais dont le GE a tourné :
#   recharge (W) = min(PRP kVA × 0,8 × 1000 − Load DC × 1,05 × 1,025 ÷ 0,95 − Load AC × 1,025 ; Capacité batterie Ah × 0,19 × 56,4)
#   (PRP 0 → 0) ; puissance débitée par le GE = Load DC × 1,05 × 1,025 ÷ 0,95 + Load AC × 1,025 + recharge
#   (= « % Charge du GE Boost Time » × PRP du Closing).
CLOSING_PF, CLOSING_DC_COEF, CLOSING_AC_COEF = 0.8, 1.05 * 1.025 / 0.95, 1.025
CLOSING_FACTEUR_CHARGE_BATT, CLOSING_TENSION_BATT_V = 0.19, 56.4


def puissance_ge_formule_closing(load_dc_kw, load_ac_kw, prp_kva, batterie_ah) -> tuple[float | None, float | None, str | None]:
    """(puissance GE kW, recharge batterie kW, raison si n.d.) selon la formule du Closing. Load AC absent → non ajouté
    (raison donnée) ; Load DC, PRP ou capacité batterie absents → n.d. (jamais 0 inventé)."""
    if load_dc_kw is None:
        return None, None, "Load DC telco n.d."
    if not prp_kva:
        return None, None, "Puissance PRP (kVA) n.d."
    if batterie_ah is None:
        return None, None, "capacité batterie installée (Ah) absente du fichier Base GE et du fichier de clôture"
    charge_w = load_dc_kw * 1000 * CLOSING_DC_COEF + (load_ac_kw or 0) * 1000 * CLOSING_AC_COEF
    dispo_w = min(prp_kva * CLOSING_PF * 1000 - charge_w, batterie_ah * CLOSING_FACTEUR_CHARGE_BATT * CLOSING_TENSION_BATT_V)
    dispo_w = max(dispo_w, 0.0)   # charge déjà au-delà de la PRP : aucune recharge disponible (jamais négative)
    return round((charge_w + dispo_w) / 1000, 2), round(dispo_w / 1000, 2), None
TAUX_CHARGE_MAX = 1.05            # au-delà de 105 % de la PRP : puissance incohérente avec le GE, aucune conso calculée
TAUX_CHARGE_EXTRAPOLATION = 0.5   # en dessous de 50 % : extrapolation de la parabole (points 50 / 75 / 100 %)


def _bandes(prefix: str, values: list, med: float | None, poids: list | None = None) -> dict:
    """Répartition du temps mesuré d'une puissance entre ses trois niveaux, à partir des MÊMES valeurs que sa médiane
    (décision du 02/12/2026, revue le 03/12 : « si on a une mesure, on doit avoir un pourcentage de temps ») :
    chaque valeur est rattachée au niveau le PLUS PROCHE parmi la plus petite valeur (minimale), la médiane et la plus grande
    valeur (crête) ; égalité → médiane. La plus petite et la plus grande valeur appartiennent donc toujours à leur niveau
    (pourcentage > 0 dès qu'elles diffèrent de la médiane). % de temps = part des valeurs de chaque niveau, pondérée par
    `poids` (heures de marche GE du jour pour le générateur, 1 par valeur sinon). Puissance crête / minimale = moyenne
    (pondérée) des valeurs du niveau. Aucune valeur → n.d."""
    keys = ("pct_crete", "pct_mediane", "pct_min", "crete_moy_kw", "min_moy_kw")
    out = {f"{prefix}_{k}": None for k in keys}
    if not values or med is None:
        return out
    w = list(poids) if poids is not None else [1.0] * len(values)
    tot = sum(w)
    if tot <= 0:
        return out
    lo, hi = min(values), max(values)
    crete, mini = [], []
    for v, p in zip(values, w):
        d_lo, d_med, d_hi = abs(v - lo), abs(v - med), abs(v - hi)
        if d_hi < d_med and d_hi <= d_lo:
            crete.append((v, p))
        elif d_lo < d_med and d_lo < d_hi:
            mini.append((v, p))
    moy = lambda xs: round(sum(v * p for v, p in xs) / sum(p for _, p in xs), 2) if xs and sum(p for _, p in xs) > 0 else None  # noqa: E731
    pc, pm = sum(p for _, p in crete) / tot * 100, sum(p for _, p in mini) / tot * 100
    out.update({f"{prefix}_pct_crete": round(pc, 1), f"{prefix}_pct_min": round(pm, 1), f"{prefix}_pct_mediane": round(100 - pc - pm, 1),
                f"{prefix}_crete_moy_kw": moy(crete), f"{prefix}_min_moy_kw": moy(mini)})
    return out


SRC_PREFIX = {SEL_SRC_GE: "p_ge", SEL_SRC_RECT: "p_rect", SEL_SRC_LOAD_BATT: "p_load_dc", SEL_SRC_LOAD: "p_load_dc", SEL_SRC_GRID: "p_grid",
              SEL_SRC_FORMULE_CLOSING: "p_load_dc"}


def _niveau_kw(e: dict, out: dict, p_source):
    """Puissance GE d'un niveau (min / crête…) à partir de la valeur de la source : formule du Closing appliquée au Load DC du
    niveau, ou valeur + recharge batterie (Load DC + recharge), ou valeur telle quelle."""
    if p_source is None:
        return None
    if out.get("p_retenue_source") == SEL_SRC_FORMULE_CLOSING:
        return puissance_ge_formule_closing(p_source, _kw_w(e.get("load_ac_closing_w")), _prp_kva(e), e.get("batterie_ah"))[0]
    extra = (e.get("p_batt_kw") or 0) if SRC_PREFIX.get(out.get("p_retenue_source")) == "p_load_dc" else 0
    return round(p_source + extra, 2)


def _conso_ponderee(e: dict, out: dict) -> dict:
    """Conso théorique pondérée par le temps passé à chaque niveau de la puissance retenue (décision du 02/12/2026 ; niveaux : voir _bandes) :
    Σ CPH(P niveau) × Temps de marche GE retenu × % du temps du niveau, niveaux crête (moyenne des crêtes), médiane
    (puissance retenue) et minimale (moyenne des minimales). Même courbe a, b, c et même PRP que la conso théorique.
    Une étape impossible → null avec la raison, jamais 0 (sauf GE à l'arrêt : 0 L)."""
    r = {"conso_ponderee_l": None, "conso_ponderee_motif": None, "conso_ponderee_detail": None, "conso_ponderee_extrapolation": False}
    if e.get("tm_retenu_h") == 0:
        r["conso_ponderee_l"], r["conso_ponderee_motif"] = 0.0, "GE à l'arrêt sur la période (temps de marche retenu 0 h) : 0 L"
        return r
    pre = SRC_PREFIX.get(out.get("p_retenue_source"))
    if out.get("p_retenue_kw") is None or pre is None:
        r["conso_ponderee_motif"] = out.get("conso_theorique_motif") or "puissance retenue n.d."
        return r
    if out.get("cph_a") is None or not e.get("prp_kw"):
        r["conso_ponderee_motif"] = out.get("conso_theorique_motif") or "courbe CPH ou PRP n.d."
        return r
    if e.get("tm_retenu_h") is None:
        r["conso_ponderee_motif"] = "Temps de marche GE retenu n.d."
        return r
    pct = {k: e.get(f"{pre}_pct_{k}") for k in ("crete", "mediane", "min")}
    if any(v is None for v in pct.values()):
        r["conso_ponderee_motif"] = "répartition du temps par niveau de puissance n.d. (valeurs journalières absentes)"
        return r
    # Load DC + recharge batterie : la recharge s'ajoute à chaque niveau ; formule du Closing : appliquée au Load DC du niveau
    niveaux = (("crête", _niveau_kw(e, out, e.get(f"{pre}_crete_moy_kw")), pct["crete"]), ("médiane", out["p_retenue_kw"], pct["mediane"]),
               ("minimale", _niveau_kw(e, out, e.get(f"{pre}_min_moy_kw")), pct["min"]))
    a, b, c, prp, tm = out["cph_a"], out["cph_b"], out["cph_c"], e["prp_kw"][0], float(e["tm_retenu_h"])
    total, detail = 0.0, []
    for nom, p, part in niveaux:
        if not part:
            detail.append({"niveau": nom, "p_kw": p, "pct": part, "heures": 0.0, "cph_l_h": None, "litres": 0.0})
            continue
        if p is None:
            r["conso_ponderee_motif"] = f"puissance {nom} n.d."
            return r
        x = p / prp
        if x > TAUX_CHARGE_MAX:
            r["conso_ponderee_motif"] = f"puissance {nom} {p:g} kW > 105 % de la PRP ({prp:g} kW) : incohérente avec le GE"
            return r
        cph = a * x * x + b * x + c
        if cph <= 0:
            r["conso_ponderee_motif"] = f"CPH ≤ 0 à {x * 100:.1f} % de charge (niveau {nom}, hors domaine de la courbe)"
            return r
        if x < TAUX_CHARGE_EXTRAPOLATION:
            r["conso_ponderee_extrapolation"] = True
        h = tm * part / 100
        litres = cph * h
        total += litres
        detail.append({"niveau": nom, "p_kw": p, "pct": part, "heures": round(h, 2), "cph_l_h": round(cph, 3), "litres": round(litres, 2)})
    r["conso_ponderee_l"], r["conso_ponderee_detail"] = round(total, 2), detail
    if r["conso_ponderee_extrapolation"]:
        r["conso_ponderee_motif"] = "un niveau à moins de 50 % de charge : estimation mathématique (extrapolation de la courbe)"
    return r


def _kw_w(v) -> float | None:
    return None if v is None else round(float(v) / 1000, 4)


def _prp_kva(e: dict) -> float | None:
    kva = e.get("prp_kva") or []
    return float(kva[0]) if len(kva) == 1 and kva[0] else None


def theoretical_conso(e: dict) -> dict:
    """Bloc ESTIMATION (voir _theoretical_conso_cph). Correctif 4 : GE à l'arrêt sur toute la période (0 h retenu, cohérent
    avec les kWh produits et les autres sources — correctif 2) → conso théorique 0 L, même si puissance / PRP / courbe sont
    n.d. (CPH × 0 h = 0 quel que soit le CPH) ; les étapes intermédiaires gardent leur valeur ou leur raison."""
    out = _theoretical_conso_cph(e)
    if e.get("tm_non_fiable"):
        out["conso_theorique_l"], out["conso_theorique_motif"] = None, e.get("tm_non_fiable_motif")
    elif e.get("tm_retenu_h") == 0:
        out["conso_theorique_l"] = 0.0
        out["conso_theorique_motif"] = "GE à l'arrêt sur la période (temps de marche retenu 0 h) : 0 L"
    out.update(_conso_ponderee(e, out))
    out.update(cph_min_med_max(e, out))
    return out


CPH_NIVEAUX = (("min", "min_kw", "minimale"), ("median", None, "médiane"), ("max", "max_kw", "maximale"))


def cph_min_med_max(e: dict, out: dict) -> dict:
    """CPH (L/h) aux puissances minimale, médiane et maximale de la SOURCE de la puissance retenue (décision du 05/12/2026) :
    puissance redresseur retenue → CPH aux puissances redresseur min / médiane / max ; GE → GE ; Load DC (+ recharge batterie
    médiane, ajoutée à chaque niveau) → Load DC ; Grid → Grid. Min / max = valeurs déjà affichées (mêmes valeurs journalières
    que la médiane). Même courbe a, b, c et même PRP que le CPH théorique (le CPH médian est donc le CPH théorique).
    Une étape impossible → null avec la raison, jamais 0."""
    r = {f"cph_{k}_{s}": None for k, _, _ in CPH_NIVEAUX for s in ("l_h", "p_kw", "taux_charge", "motif")}
    r.update({f"cph_{k}_extrapolation": False for k, _, _ in CPH_NIVEAUX})
    pre = SRC_PREFIX.get(out.get("p_retenue_source"))
    base_motif = None
    if out.get("p_retenue_kw") is None or pre is None:
        base_motif = out.get("p_retenue_motif") or "puissance retenue n.d."
    elif out.get("cph_a") is None or len(e.get("prp_kw") or []) != 1:
        base_motif = out.get("taux_charge_motif") or out.get("conso_theorique_motif") or "courbe CPH ou PRP n.d."
    if base_motif:
        for k, _, _ in CPH_NIVEAUX:
            r[f"cph_{k}_motif"] = base_motif
        return r
    a, b, c, prp = out["cph_a"], out["cph_b"], out["cph_c"], e["prp_kw"][0]
    for k, champ, nom in CPH_NIVEAUX:
        p = out["p_retenue_kw"] if champ is None else _niveau_kw(e, out, e.get(f"{pre}_{champ}"))
        if p is None:
            r[f"cph_{k}_motif"] = f"puissance {nom} n.d. pour la source retenue"
            continue
        x = p / prp
        r[f"cph_{k}_p_kw"], r[f"cph_{k}_taux_charge"] = p, round(x, 4)
        if x > TAUX_CHARGE_MAX:
            r[f"cph_{k}_motif"] = f"puissance {nom} {p:g} kW > 105 % de la PRP ({prp:g} kW) : incohérente avec le GE"
            continue
        cph = a * x * x + b * x + c
        if cph <= 0:
            r[f"cph_{k}_motif"] = f"CPH ≤ 0 à {x * 100:.1f} % de charge (hors domaine de la courbe)"
            continue
        r[f"cph_{k}_l_h"] = round(cph, 3)
        if x < TAUX_CHARGE_EXTRAPOLATION:
            r[f"cph_{k}_extrapolation"] = True
            r[f"cph_{k}_motif"] = "charge < 50 % : estimation mathématique (extrapolation de la courbe)"
    return r


def _theoretical_conso_cph(e: dict) -> dict:
    """Bloc ESTIMATION, à partir des champs déjà calculés de la ligne :
    1. puissance retenue = max(Puissance médiane GE, Puissance médiane redresseur) — la médiane redresseur est déjà
       P_DC ÷ rendement mesuré (règle équipe data), elle n'est pas redivisée ; si aucune des deux : Load DC telco +
       Recharge batterie (Load DC seul, avec réserve, tant que la recharge batterie est n.d.) ; si toutes ces puissances
       manquent : Puissance Grid médiane mesurée (compteur AC : charge du site que le GE alimente quand il tourne) ;
    2. taux de charge = puissance retenue ÷ Puissance PRP (kW) du GE ;
    3. CPH (L/h) = a·x² + b·x + c (x = taux de charge en fraction, a, b, c de GENSET DB selon le type de GE) ;
       conso théorique (L) = CPH × Temps de marche GE retenu.
    Une étape impossible → null avec la raison, jamais 0."""
    out = {"p_retenue_kw": None, "p_retenue_source": None, "p_retenue_motif": None, "p_retenue_reserve": False,
           "taux_charge": None, "taux_charge_motif": None, "cph_l_h": None, "cph_a": None, "cph_b": None, "cph_c": None,
           "cph_extrapolation": False, "conso_theorique_l": None, "conso_theorique_motif": None, "p_formule_recharge_kw": None}
    ge, rect = e.get("p_ge_kw"), e.get("p_rect_kw")
    cand = [(v, src) for v, src in ((ge, SEL_SRC_GE), (rect, SEL_SRC_RECT)) if v is not None and v > 0]
    if cand:
        out["p_retenue_kw"], out["p_retenue_source"] = max(cand, key=lambda x: x[0])
    elif e.get("p_load_dc_kw") is not None:
        batt = e.get("p_batt_kw")
        out["p_retenue_kw"] = round(e["p_load_dc_kw"] + (batt or 0), 2)
        out["p_retenue_source"] = SEL_SRC_LOAD_BATT if batt is not None else SEL_SRC_LOAD
        if batt is None:
            f_kw, f_batt, f_motif = (puissance_ge_formule_closing(e["p_load_dc_kw"], _kw_w(e.get("load_ac_closing_w")), _prp_kva(e),
                                                                  e.get("batterie_ah"))
                                     if (e.get("tm_retenu_h") or 0) > 0 else (None, None, "GE sans temps de marche"))
            if f_kw is not None:
                out["p_retenue_kw"], out["p_retenue_source"] = f_kw, SEL_SRC_FORMULE_CLOSING
                out["p_formule_recharge_kw"] = f_batt
                out["p_retenue_motif"] = (
                    f"recharge batterie Snowflake n.d. : formule du Closing — Load DC {e['p_load_dc_kw']:g} kW × 1,05 × 1,025 ÷ 0,95"
                    + (f" + Load AC {_kw_w(e.get('load_ac_closing_w')):g} kW × 1,025" if e.get("load_ac_closing_w") is not None
                       else " (Load AC absent du fichier : non ajouté)")
                    + f" + recharge disponible {f_batt:g} kW (min(PRP × 0,8 − charge ; {e.get('batterie_ah'):g} Ah × 0,19 × 56,4 V)"
                    + (f", capacité batterie : {e['batterie_ah_source']})" if e.get("batterie_ah_source") else ")"))
            else:
                out["p_retenue_reserve"] = True
                out["p_retenue_motif"] = ("recharge batterie n.d. : Load DC telco seul (puissance probablement sous-estimée)"
                                          + (f" ; formule du Closing impossible : {f_motif}" if f_motif else ""))
    elif e.get("p_grid_kw") is not None and e["p_grid_kw"] > 0:
        out["p_retenue_kw"], out["p_retenue_source"] = e["p_grid_kw"], SEL_SRC_GRID
        out["p_retenue_motif"] = "puissances GE, redresseur et load DC n.d. : Puissance Grid médiane mesurée retenue"
    else:
        out["p_retenue_motif"] = "aucune puissance médiane (GE, redresseur, load DC, Grid) sur la période"
        out["taux_charge_motif"] = out["conso_theorique_motif"] = "puissance retenue n.d."
        return out
    p = out["p_retenue_kw"]
    prp, curves = e.get("prp_kw") or [], e.get("courbes_cph") or []
    if len(prp) > 1 or len(curves) > 1:
        out["taux_charge_motif"] = out["conso_theorique_motif"] = "plusieurs GE sur le site : GE en marche non identifié"
        return out
    if not prp:
        out["taux_charge_motif"] = out["conso_theorique_motif"] = "Puissance PRP (kW) n.d." + (f" ({e['prp_motif']})" if e.get("prp_motif") else "")
        return out
    x = p / prp[0]
    if x > TAUX_CHARGE_MAX:
        out["taux_charge_motif"] = out["conso_theorique_motif"] = (
            f"puissance retenue {p:g} kW > 105 % de la PRP ({prp[0]:g} kW) : incohérente avec le GE")
        return out
    out["taux_charge"] = round(x, 4)
    abc = curves[0] if curves else None
    if not abc:
        out["conso_theorique_motif"] = f"courbe a, b, c du type « {e.get('type_ge')} » absente ou ambiguë dans GENSET DB"
        return out
    a, b, c = abc
    out["cph_a"], out["cph_b"], out["cph_c"] = a, b, c
    cph = a * x * x + b * x + c
    out["cph_extrapolation"] = x < TAUX_CHARGE_EXTRAPOLATION
    if cph <= 0:
        out["conso_theorique_motif"] = f"CPH ≤ 0 à {x * 100:.1f} % de charge (hors domaine de la courbe)"
        return out
    out["cph_l_h"] = round(cph, 3)
    if e.get("tm_retenu_h") is None:
        out["conso_theorique_motif"] = "Temps de marche GE retenu n.d."
        return out
    out["conso_theorique_l"] = round(cph * e["tm_retenu_h"], 2)
    if out["cph_extrapolation"]:
        out["conso_theorique_motif"] = "charge < 50 % : estimation mathématique (extrapolation de la courbe)"
    return out


RETENUE_SRC_CPH = "calcul cph et temps de marche GE"


def retained_estimation(e: dict) -> dict:
    """Estimation Conso Fuel Théorique retenue (L) et sa source, règle d'Ops (fichier Output App Fuel, vérifiée sur
    3 409 lignes) : la conso théorique CPH × Temps de marche GE retenu, et elle seule. La conso fuel sensor n'est jamais
    retenue à sa place, même quand le CPH n'est pas calculable (deux sources distinctes, jamais mélangées).
    Conso théorique n.d. → null + la même raison, source null ; 0 reste 0."""
    v = e.get("conso_theorique_l")
    if v is None:
        return {"conso_retenue_l": None, "conso_retenue_source": None,
                "conso_retenue_motif": e.get("conso_theorique_motif") or "Consommation théorique n.d."}
    return {"conso_retenue_l": v, "conso_retenue_source": RETENUE_SRC_CPH, "conso_retenue_motif": None}


# Bloc « ANALYSE VARIATION DE STOCK Vs ESTIMATION THÉORIQUE » (décision du 26/11/2026, règles retrouvées sur les 3 408 lignes
# du fichier Output App Fuel d'Ops d'octobre 2026) ; seuil « Grande différence » : |DELTA| > 100 L (Ops : 51 « Oui » ≥ 102 L,
# 350 « Non » ≤ 99 L, aucune ligne à 100 L).
SEUIL_GRANDE_DIFFERENCE_L = 100.0
# Alerte App Fuel (process de validation conso fuel, novembre 2026) : site conforme si
# |Variation de stock − Consommation théorique| ≤ max(50 L ; 5 % de la consommation théorique).
ALERTE_TOLERANCE_MIN_L, ALERTE_TOLERANCE_PCT = 50.0, 0.05
# Seuil de tolérance choisi à l'écran (liste déroulante de la colonne « Seuil de tolérance Alerte ») et appliqué à TOUS les
# sites : code « <minimum L>_<pourcentage> » → max(minimum ; pourcentage × conso théorique). Code inconnu ou absent : règle du
# process, max(50 L ; 5 %).
SEUIL_ALERTE_DEFAUT = "50_5"
SEUILS_ALERTE = {
    "50_5": "max(50 L ; 5 % de la conso théorique) — règle du process",
    "50_10": "max(50 L ; 10 % de la conso théorique)",
    "100_5": "max(100 L ; 5 % de la conso théorique)",
    "100_10": "max(100 L ; 10 % de la conso théorique)",
    "50_0": "50 L fixe",
    "100_0": "100 L fixe",
    "0_5": "5 % de la conso théorique",
    "0_10": "10 % de la conso théorique",
}
# D11 (30/12/2026) : option préparée pour l'Energy Desk, à simuler seulement ; elle ne sert de règle que si une version de la règle la porte
SEUIL_ADDITIF = "50p10"
SEUILS_ADDITIFS = {SEUIL_ADDITIF: ("50 L + 10 % de la conso théorique — option à l'étude, pas la règle", {"fixe_l": 50.0, "pct": 10.0, "additif": True})}


def seuil_alerte(code: str | None) -> tuple[str, float, float]:
    """Code de seuil → (code retenu, minimum en L, pourcentage en fraction)."""
    code = code if code in SEUILS_ALERTE else SEUIL_ALERTE_DEFAUT
    mini, pct = code.split("_")
    return code, float(mini), float(pct) / 100


# C10 (version 5 du 29/12/2026) : même seuil par défaut que la certification, max(50 L ; 5 %) ; les autres restent au choix
SEUIL_TARGET_DEFAUT = SEUIL_MENSUEL_DEFAUT = "50_5"
_seuils_sur = lambda base: {**{k: v.replace("de la conso théorique", base) for k, v in SEUILS_ALERTE.items()},  # noqa: E731
                            "200_0": "200 L fixe — ancienne consigne du fichier Output App Fuel"}
SEUILS_TARGET, SEUILS_MENSUELS = _seuils_sur("du target"), _seuils_sur("de l'équivalent N-1")


def seuils_alerte_options(code: str | None, unique: dict | None = None) -> dict:
    """Liste déroulante de l'écran : seuil appliqué + choix possibles. `unique` : règle de certification du mois (décembre 2026 et après) ;
    D11 : la liste simule une alerte, et le dit ; le choix par défaut est la règle elle-même."""
    if unique is None:
        return {"code": seuil_alerte(code)[0], "defaut": SEUIL_ALERTE_DEFAUT, "options": [{"code": k, "libelle": v} for k, v in SEUILS_ALERTE.items()]}
    from fuel_tracking.services.regle_certification import formule_seuil

    libs = {**SEUILS_ALERTE, SEUIL_ALERTE_DEFAUT: f"{formule_seuil(unique).replace(' %', ' % de la conso théorique')} — règle du process",
            **{k: v[0] for k, v in SEUILS_ADDITIFS.items()}}
    return {"code": code if code in libs else SEUIL_ALERTE_DEFAUT, "defaut": SEUIL_ALERTE_DEFAUT, "options": [{"code": k, "libelle": v} for k, v in libs.items()],
            **_simulation(unique)}


def _regle_choisie(code: str | None, unique: dict | None) -> tuple[str, dict]:
    """Seuil de l'alerte pour une ligne du moteur unique : la règle de certification par défaut, sinon la simulation choisie."""
    from fuel_tracking.services.regle_certification import DEFAUT, resume

    if code in SEUILS_ADDITIFS:
        return code, SEUILS_ADDITIFS[code][1]
    code, mini, pct = seuil_alerte(code)
    return code, (unique or resume(DEFAUT)) if code == SEUIL_ALERTE_DEFAUT else {"fixe_l": mini, "pct": round(pct * 100, 4), "additif": False}


def _formule_regle(r: dict, theo: float) -> str:
    """D2 : la base du seuil est écrite, au dixième de litre : « max(50 L ; 5 % × 1 199,7 L) »."""
    p = f"{r['pct']:g} % × {_l1(theo)}"
    if r["additif"]:
        return f"{r['fixe_l']:g} L + {p}"
    return f"max({r['fixe_l']:g} L ; {p})" if r["fixe_l"] and r["pct"] else f"{r['fixe_l']:g} L fixe" if r["fixe_l"] else p


def _l1(v: float) -> str:
    return f"{v:,.1f} L".replace(",", " ").replace(".", ",")


def _seuil_formule(mini: float, pct: float, theo: float) -> str:
    p = f"{pct * 100:g} % × {_l0(theo)}"
    return f"max({mini:g} L ; {p})" if mini and pct else (f"{mini:g} L fixe" if mini else p)
ALERTE_CONFORME, ALERTE_ECART = "Conforme", "En écart"
# Variation de stock négative (décision du 26/11/2026) : alerte à part, prioritaire, même sans conso théorique — physiquement
# impossible (plus de carburant à la fin que début + entrées) : donnée de stock ou mouvement à corriger avant toute comparaison.
ALERTE_VAR_NEGATIVE = "Variation négative"


def _interval_days(r: dict) -> int | None:
    """Jours entre le relevé de début et le relevé de fin retenus (dates des blocs de stock) ; une date absente : None."""
    a = _day((r.get("stock_initial_sources") or {}).get("date"))
    b = _day((r.get("stock_final_sources") or {}).get("date"))
    return (b - a).days if a and b else None


def stock_vs_theoretical(r: dict, seuil: str | None = None) -> dict:
    """Ligne enrichie → bloc « analyse_variation » :
      - conso_theorique_retenue_l : Estimation Conso Fuel Théorique retenue (bloc ESTIMATION) ;
      - variation_l : stock initial retenu + EYDON + CARTE TOTAL + Ajout − Retrait − Volé − Vidangé / Fuite − stock final retenu,
        seulement si les deux stocks retenus existent, que les mouvements ENOC ont été lus et que le volé / vidangé du fichier de
        clôture est renseigné (même règle que la synthèse) ; volé / vidangé : RAV_PERTES_CALCUL (fichier de clôture) ;
        négative conservée ;
      - delta_l = conso théorique retenue − variation de stock (moteur unique : conso du mois hors régularisations d'un mois déjà envoyé) ;
      - moteur unique (décembre 2026 et après, D1 et D2) : voir `verdict_unique` ; avant :
      - grande_difference : « Oui » si |DELTA| > 100 L, « Non » sinon ;
      - alerte : « Conforme » si |DELTA| ≤ tolérance, « En écart » sinon (à instruire) ; tolérance = seuil choisi à l'écran
        (`seuil`, voir SEUILS_ALERTE), par défaut max(50 L ; 5 % × conso théorique).
    Une valeur absente reste null (jamais 0), avec sa raison."""
    f = lambda v: None if v is None else float(v)  # noqa: E731
    e = r.get("estimation_theorique") or {}
    rv = r.get("ravitaillement") or {}
    ini, fin = f((r.get("stock_initial_sources") or {}).get("retenue_l")), f((r.get("stock_final_sources") or {}).get("retenue_l"))
    theo = f(e.get("conso_retenue_l"))
    theo_motif = None if theo is not None else (e.get("conso_retenue_motif") or "Consommation théorique n.d.")
    nj = _interval_days(r)
    jmin, jmax = interval_bounds()
    mu = r.get("moteur")
    if mu is not None:   # moteur unique (P1-11) : conso du bilan, jamais recalculée ici
        return _analyse_unique(r, mu, e, theo, theo_motif, seuil)
    if ini is None or fin is None:
        var, var_motif = None, " et ".join(m for m, v in (("stock initial retenu n.d.", ini), ("stock final retenu n.d.", fin)) if v is None)
    elif _app_month(r) and not _custom(r) and nj is not None and not jmin <= nj <= jmax:
        # R-10 (spec v1.2) : intervalle hors [10 ; 45] j → prorata non fiable, variation non validable
        var, var_motif = None, f"SE-02 : intervalle de {nj} j entre les relevés de début et de fin, hors [{jmin} ; {jmax}] j (R-10)"
    elif rv.get("source") != "ENOC":
        var, var_motif = None, "mouvements ENOC non lus (dates de relevé absentes du fichier)"
    elif any(rv.get(k) is None for k in RAV_PERTES_CALCUL):
        manque = " et ".join(RAV_PERTES_LIBELLE[k] for k in RAV_PERTES_CALCUL if rv.get(k) is None)
        var, var_motif = None, f"{manque} non renseignée ({(rv.get('pertes_source') or PERTES_SRC_CLOSING).lower()})"
    else:
        var = ini + sum(f(rv.get(k)) or 0 for k in ("eydon_l", "carte_total_l", "ajout_l")) \
            - sum(f(rv.get(k)) or 0 for k in ("retrait_l", *RAV_PERTES_CALCUL)) - fin
        var, var_motif = round(var, 3), None
    seuil, mini, pct = seuil_alerte(seuil)
    tol = round(max(mini, pct * abs(theo)), 3) if theo is not None else None
    tol_formule = f"{_seuil_formule(mini, pct, theo)} = {_l0(tol)}" if tol is not None else None
    alerte = alerte_motif = alerte_detail = None
    if theo is None or var is None:
        delta, grand = None, None
        motif = " ; ".join(m for m in (theo_motif and f"Conso théorique : {theo_motif}", var_motif and f"Variation de stock : {var_motif}") if m)
    else:
        base, theo_c = var, theo
        delta = round(theo_c - base, 3)
        grand, motif = ("Oui" if abs(delta) > SEUIL_GRANDE_DIFFERENCE_L else "Non"), None
        ok = abs(delta) <= tol
        alerte = ALERTE_CONFORME if ok else ALERTE_ECART
        alerte_motif = (f"écart {abs(delta):.0f} L {'≤' if ok else '>'} tolérance {tol:.0f} L ({_seuil_formule(mini, pct, theo_c)})"
                        + ("" if ok else " : à instruire (vol, stock terrain incorrect ou mouvement mal tracé)"))
        # Détail en langage clair (décision du 26/11/2026) : ce qui s'est passé, la tolérance, quoi vérifier
        tol_txt = f"tolérance {_l0(tol)}" + ("" if not pct or tol == mini else f" = {pct * 100:g} % de la conso théorique")
        if ok:
            alerte_detail = (f"Écart de {_l0(abs(delta))} entre le stock consommé ({_l0(base)}) et la conso théorique du GE "
                             f"({_l0(theo_c)}) : dans la {tol_txt}. Rien à faire.")
        elif delta < 0:
            alerte_detail = (f"Le stock a baissé de {_l0(base)} alors que le GE aurait dû consommer {_l0(theo_c)} : "
                             f"{_l0(abs(delta))} de trop ({tol_txt}). À vérifier sur site : vol, stock relevé faux "
                             "ou mouvement mal saisi dans ENOC.")
        else:
            alerte_detail = (f"Le stock a baissé de {_l0(base)} alors que le GE aurait dû consommer {_l0(theo_c)} : "
                             f"{_l0(abs(delta))} de moins que prévu ({tol_txt}). À vérifier sur site : stock relevé faux, "
                             "mouvement mal saisi dans ENOC, ou site qui fonctionne anormalement.")
    if var is not None and var < 0:
        alerte = ALERTE_VAR_NEGATIVE
        alerte_motif = f"variation de stock négative ({_l0(var)}) : stock ou mouvement à corriger avant comparaison"
        alerte_detail = (f"Le stock a augmenté de {_l0(abs(var))} de plus que les livraisons enregistrées : c'est impossible. "
                         "Une livraison ou un ajout manque dans ENOC, ou un relevé de stock (début ou fin) est faux. "
                         "À corriger avant de comparer avec la conso théorique.")
    from fuel_tracking.services.regle_certification import certifier

    # Lot R1 (addendum PO-1, 17/12/2026) : statut de la règle UNIQUE du module Fuel, sur la conso retenue (variation nette des
    # pertes qualifiées) ; règle en vigueur à la fin de la période. L'ancienne « Alerte App Fuel » reste à côté (§ 1.4).
    cert = certifier(theo, var, jour=(r.get("periode") or {}).get("fin"))
    if cert["statut"] == "NON_CALCULABLE" and (theo is None or var is None):
        cert["motif"] = motif or cert["motif"]
    return {**_mesure_affichee(None, e, var, var_motif), "conso_theorique_retenue_l": theo, "conso_theorique_motif": theo_motif, "variation_l": var, "variation_motif": var_motif,
            "certification": cert, "non_certifiable": None, "delta_l": delta, "grande_difference": grand, "motif": motif, "seuil_l": SEUIL_GRANDE_DIFFERENCE_L,
            "tolerance_l": tol, "tolerance_formule": tol_formule, "seuil_code": seuil, "alerte": alerte, "alerte_motif": alerte_motif or (motif if alerte is None else None),
            "alerte_detail": alerte_detail or (f"Calcul impossible : {motif}." if motif else None)}


BORNE_ESTIMEE_ND = "n.d. — borne estimée"


def _analyse_unique(r: dict, mu: dict, e: dict, theo: float | None, theo_motif: str | None, code: str | None) -> dict:
    """Bloc « analyse_variation » d'une ligne du moteur unique (décembre 2026 et après). Corrections v6 du 30/12/2026 :
      - D1 : l'analyse n° 3 et l'alerte lisent le DELTA affiché (théorique − variation mesurée, entre deux relevés réels) contre un seul seuil :
        |DELTA| > seuil → « Oui » et « En écart » ; sinon « Non » et « Conforme ». Avec la règle du process, c'est aussi la règle de certification.
        Plusieurs bilans dans le mois : chacun a son seuil, comme la certification.
      - D2 : le seuil se calcule sur la théorique de ce DELTA ; sans DELTA, sur la théorique affichée de la ligne. Sa base est écrite.
      - D3 : « Variation négative » est le statut du site, jamais une seconde définition.
      - D11 : un autre seuil choisi à l'écran simule l'alerte ; `certifiable_avec_seuil` dit ce qu'il donnerait, la certification ne bouge pas."""
    from fuel_tracking.services import moteur_unique as MU

    f = lambda v: None if v is None else float(v)  # noqa: E731
    fiable = not e.get("tm_non_fiable")            # C9.2 : 0 h lue alors que la cuve a baissé, aucun écart à lire
    var = f(mu.get("conso_l"))
    var_motif = None if var is not None else (mu.get("motif") or "conso non calculable")
    cmp_, theo_c = f(mu.get("conso_comparee_l")), f(MU.theo_comparee(mu)) if fiable else None
    aff = _mesure_affichee(mu, e, var, var_motif)
    borne_est, mois = bool(mu.get("borne_estimee")), mu.get("type") in ("MOIS", "MOIS_MULTIPLES")
    mesurable = bool(mu.get("mesurable")) and not borne_est and theo_c is not None and var is not None
    delta = round(theo_c - (cmp_ if cmp_ is not None else var), 3) if mesurable else None      # part de la période affichée (totaux)
    ecart, base = aff["delta_mesure_l"], aff["theorique_mesuree_l"]
    if ecart is None or base is None:
        ecart, base = delta, theo_c if delta is not None else theo if theo is not None else theo_c
    parts = [(p["conso_theorique_l"], p["conso_theorique_l"] - p["variation_l"]) for p in (mu.get("mesure") or {}).get("parts") or []
             if p.get("conso_theorique_l") is not None] if aff["delta_mesure_l"] is not None else []
    parts = parts if len(parts) > 1 else [(base, ecart)] if ecart is not None else []

    code, choisi = _regle_choisie(code, mu.get("regle"))
    from fuel_tracking.services.chaines_stock import seuil_litres
    from fuel_tracking.services.regle_certification import formule_seuil

    seuils = [seuil_litres(t, choisi) for t, _ in parts] or ([seuil_litres(base, choisi)] if base is not None else [])
    tol = round(sum(seuils), 3) if seuils else None
    formule = " ; ".join(_formule_regle(choisi, t) for t, _ in parts) if len(parts) > 1 else _formule_regle(choisi, base) if base is not None else None
    dedans = lambda rg: all(abs(d) <= seuil_litres(t, rg) for t, d in parts)  # noqa: E731
    negatif, non_cert = MU.variation_negative(mu), mu.get("non_certifiable")
    # Un bilan fermé par deux relevés réels a son verdict, même si la conso déclarée ou la théorique du mois entier manque (NDM_1778, 31/12/2026) :
    # c'est cet écart-là que lit la certification.
    mesure_reelle = aff["delta_mesure_l"] is not None and MU.bilan_ferme(mu.get("statut_bilan"))
    lisible = bool(parts) and not non_cert and (mesurable or negatif or mesure_reelle)      # A2 : une borne ou une livraison estimée ne donne aucun verdict

    alerte = alerte_motif = alerte_detail = grand = motif = dans = None
    if borne_est and var is not None:      # C8.4 : ni écart, ni verdict sur une borne estimée
        motif = f"{BORNE_ESTIMEE_ND} : {mu.get('borne_estimee_motif') or 'aucun relevé réel de fin'}"
        alerte_detail = f"Écart non mesurable, borne estimée ({mu.get('borne_estimee_motif') or 'aucun relevé réel de fin'}). Relevé réel à faire."
    elif theo_c is None or var is None:
        motif = " ; ".join(m for m in (theo_motif and f"Conso théorique : {theo_motif}", var_motif and f"Variation de stock : {var_motif}") if m)
    elif not mesurable:                    # P1-14 : fin estimée → rien n'est mesuré
        motif = "écart non mesurable : " + (mu.get("motif") or "fin de période estimée")
    if lisible:
        ok, dans = dedans(choisi), dedans(mu.get("regle"))
        grand, alerte = ("Non", ALERTE_CONFORME) if ok else ("Oui", ALERTE_ECART)
        m = mu.get("mesure") or {}
        j = lambda x: f"{x[8:10]}/{x[5:7]}"  # noqa: E731
        ou = f", du {j(m['debut'])} au {j(m['fin'])}" if m.get("debut") and aff["delta_mesure_l"] is not None else ""
        plus = f" ; {len(parts)} bilans, chacun contre son seuil" if len(parts) > 1 else ""
        alerte_motif = f"écart {_l1(abs(ecart))} {'≤' if ok else '>'} seuil {_l1(tol)} ({formule}){plus}"
        if len(parts) > 1 and not ok and abs(ecart) <= tol:
            alerte_motif = f"au moins un des {len(parts)} bilans du mois dépasse son seuil ({formule}), même si leur somme ({_l1(abs(ecart))}) n'en dit rien"
        conso = base - ecart
        alerte_detail = f"Conso mesurée {_l0(conso)}, conso théorique {_l0(base)}{ou} : écart de {_l0(abs(ecart))}, seuil {_l0(tol)}{plus}. "
        if ok and mois and mu.get("certification") and not mu.get("certifie"):
            alerte_detail += f"Dans le seuil, pas certifié : {MU.motif_non_certifie(mu)}."
        elif ok:
            alerte_detail += "Rien à faire."
        elif mu.get("certifie"):
            alerte_detail += f"Déjà traité : bilan terrain « {mu.get('certification_libelle') or 'certifié'} ». Rien à qualifier."
        else:
            alerte_detail += ("De trop : à vérifier sur site (vol, relevé faux ou mouvement mal saisi dans ENOC)." if ecart < 0 else
                              "De moins que prévu : à vérifier sur site (relevé faux, mouvement mal saisi dans ENOC ou site qui fonctionne anormalement).")
        if cmp_ is not None and var is not None and abs(cmp_ - var) > 0.5:
            alerte_detail += f" La régularisation d'un mois déjà envoyé ({_l0(var - cmp_)}) n'est pas dans cet écart."
    elif non_cert and ecart is not None:   # A2 : écart donné pour information, ni « dans le seuil » ni « hors seuil »
        alerte_motif = f"non certifiable : {non_cert}"
        alerte_detail = f"Écart de {_l0(abs(ecart))} donné pour information : {non_cert}. À revoir quand un relevé réel ou la clôture du ticket sera là."
    if negatif:                            # D3 : le statut du site, le même dans la vue Direction, le filtre et la ligne Total
        alerte, alerte_motif = ALERTE_VAR_NEGATIVE, MU.motif_negatif(mu)
        alerte_detail = (alerte_motif[0].upper() + alerte_motif[1:] + ". À corriger avant toute comparaison avec la conso théorique.")

    simule, certifiable, cert_motif = code != SEUIL_ALERTE_DEFAUT, None, None
    if not mois:
        cert_motif = "période d'analyse, jamais certifiée : choisir un mois entier"
    elif mu.get("hors_chaine") or mu.get("mois_bloque"):
        cert_motif = mu.get("motif")
    elif lisible and not negatif:
        certifiable = "Oui" if ok or mu.get("certifie") else "Non"
        cert_motif = (alerte_motif + (" ; relevé converti avec réserve : décision du validateur" if ok and "RESERVE" in str(mu.get("certification")) else "")) if not mu.get("certifie") else f"déjà certifié avec la règle du process, {formule_seuil(mu.get('regle'))}"
    else:
        certifiable = "Non"
        cert_motif = "aucun seuil ne le certifie : " + str((alerte_motif if negatif else None) or non_cert or motif or mu.get("certification_libelle") or "aucun écart mesuré")
    return {**aff, "conso_theorique_retenue_l": theo, "conso_theorique_motif": theo_motif, "variation_l": var, "variation_motif": var_motif,
            "certification": MU.certification(r), "non_certifiable": non_cert, "delta_l": delta, "grande_difference": grand, "motif": motif, "seuil_l": tol,
            "tolerance_l": tol, "tolerance_formule": None if tol is None else f"{formule} = {_l1(tol)}", "tolerance_base_l": None if len(parts) > 1 else base,
            "seuil_code": code, "seuil_simule": simule, "dans_seuil": dans, "seuil_certification_l": round(sum(seuil_litres(t, mu.get("regle")) for t, _ in parts), 3) if parts else None,
            "certifiable_avec_seuil": certifiable, "certifiable_motif": cert_motif,
            "alerte": alerte, "alerte_motif": alerte_motif or (motif if alerte is None else None),
            "alerte_detail": alerte_detail or (f"Calcul impossible : {motif}." if motif else None)}


def _mesure_affichee(mu: dict | None, e: dict, var: float | None, var_motif: str | None) -> dict:
    """C8.2, C8.3 : la conso déclarée (chaîne comptable), la variation mesurée entre deux relevés réels (chaîne terrain, à ses dates) et leur
    écart, chacun sous son nom. Avant décembre 2026, une seule chaîne existe : la variation du tableau est la variation mesurée."""
    if mu is None:
        return {"conso_declaree_l": None, "variation_mesuree_l": var, "variation_mesuree_motif": var_motif}
    m = mu.get("mesure") or {}
    v, t = m.get("variation_l"), None if e.get("tm_non_fiable") else m.get("conso_theorique_l")
    j = lambda x: f"{x[8:10]}/{x[5:7]}/{x[:4]}"  # noqa: E731
    motif = None
    if v is None:
        motif = (f"{BORNE_ESTIMEE_ND} : {mu.get('borne_estimee_motif') or 'aucun relevé réel de fin'}" if mu.get("borne_estimee")
                 else mu.get("motif") or "aucun bilan mesuré entre deux relevés réels")
    note = None if v is None else (f"entre les relevés du {j(m['debut'])} et du {j(m['fin'])}" + (f", {m['bilans']} bilans" if m.get("bilans", 1) > 1 else "")
                                   + (" ; livraison non confirmée" if m.get("non_confirmee") else ""))
    return {"conso_declaree_l": var, "variation_mesuree_l": v, "variation_mesuree_motif": motif, "variation_mesuree_note": note,
            "theorique_mesuree_l": t, "delta_mesure_l": None if v is None or t is None else round(t - v, 3),
            "variation_mesuree_base": None if v is None or m.get("stock_debut_l") is None else {k: m[k] for k in ("debut", "fin", "stock_debut_l", "entrees_l", "pertes_l", "stock_fin_l")},
            "theorique_comparee_l": mu.get("theorique_comparee_l"), "conso_comparee_l": mu.get("conso_comparee_l"),
            "taux_projection_l_j": mu.get("taux_projection_l_j"), "taux_projection_source": mu.get("taux_projection_source")}


def _l0(v: float) -> str:
    """Litres arrondis à l'unité, séparateur de milliers français : 1234.6 → « 1 235 L »."""
    return f"{round(v):,} L".replace(",", " ")


BATT_SRC_DAY, BATT_SRC_PERIOD = "BATTERY_CHARGE_MEDIAN_DAY", "BATTERY_CHARGE_MEDIAN_PERIOD"
BATT_SRC_NO_TELEMETRY, BATT_SRC_NO_CHARGE = "BATTERY_CHARGE_TELEMETRY_UNAVAILABLE", "NO_BATTERY_CHARGING_MEASURED"
BATT_SRC_NONE = "BATTERY_CHARGE_POWER_UNAVAILABLE"
BATT_LOW_POSITIVE_INTERVALS = 12   # moins d'1 h de charge mesurée sur la période : réserve affichée (seuil à confirmer)


def _batt_power(facts, nb_jours: int) -> dict:
    """Puissance Médiane Recharge batterie sur la période, à partir des faits journaliers (GOLD.BATTERY_REPORT : médiane du
    jour de courant × tension ÷ 1000 sur les mesures en charge, calculée par l'équipe data) ; jour qualifié si pas de 5 min
    reçus ≥ 50 % de 288.
    1. médiane des médianes des jours qualifiés ayant de la charge (BATTERY_CHARGE_MEDIAN_DAY) ;
    2. aucun jour qualifié avec charge → null (BATTERY_CHARGE_POWER_UNAVAILABLE), règle prudente validée le 24/11/2026 ;
    aucune télémétrie → null (BATTERY_CHARGE_TELEMETRY_UNAVAILABLE) ; télémétrie sans charge → null
    (NO_BATTERY_CHARGING_MEASURED). Jamais 0, jamais ajoutée à P_DC."""
    from statistics import median

    days = [f for f in facts if f.get("battery_telemetry_points")]
    obs = sum(f["battery_telemetry_points"] for f in days)
    pos = sum(f.get("battery_charge_slots") or 0 for f in days)
    qual = lambda f: f["battery_telemetry_points"] / RECT_DAY_SLOTS >= RECT_QUALIFIED_RATIO
    q = [f for f in days if qual(f) and (f.get("battery_charge_slots") or 0) > 0 and f.get("battery_charge_median_kw") is not None]
    med = lambda xs: round(median(xs), 3) if xs else None
    day_kw = med([float(f["battery_charge_median_kw"]) for f in q])
    cur = med([float(f["battery_charge_median_current_a"]) for f in q if f.get("battery_charge_median_current_a") is not None])
    volt = med([float(f["battery_charge_median_voltage_v"]) for f in q if f.get("battery_charge_median_voltage_v") is not None])
    reserve = None
    if not obs:
        kw, src, motif = None, BATT_SRC_NO_TELEMETRY, "aucune télémétrie batterie (BATTERY_REPORT) sur la période"
    elif not pos:
        kw, src = None, BATT_SRC_NO_CHARGE
        motif = f"télémétrie présente ({obs} pas de 5 min) mais aucun courant de charge positif sur la période"
    elif day_kw is not None:
        kw, src, motif = day_kw, BATT_SRC_DAY, None
    else:
        kw, src = None, BATT_SRC_NONE
        nq = sum(1 for f in days if not qual(f) and (f.get("battery_charge_slots") or 0) > 0)
        motif = (f"aucun jour ≥ {RECT_QUALIFIED_RATIO * 100:.0f} % de télémétrie avec une puissance de charge"
                 + (f" ({nq} jour(s) en charge sous ce seuil, non retenus)" if nq else
                    " (jours en charge sans puissance fournie par BATTERY_REPORT)"))
    if kw is not None and pos < BATT_LOW_POSITIVE_INTERVALS:
        reserve = f"seulement {pos} pas de 5 min en charge sur la période : médiane peu représentative"
    return {"p_batt_kw": round(kw, 3) if kw is not None else None, "p_batt_jours": len(q),
            "p_batt_median_day_kw": day_kw, "p_batt_median_period_kw": None,
            "p_batt_current_a": cur, "p_batt_voltage_v": volt,
            "p_batt_dispo_pct": round(100 * obs / (RECT_DAY_SLOTS * nb_jours), 1) if nb_jours > 0 else None,
            "p_batt_pos": pos, "p_batt_source": src, "p_batt_motif": motif, "p_batt_reserve": reserve}


def _minmax(prefix: str, mins: list, maxs: list, n_min: int, n_max: int, n: int, motif: str | None) -> dict:
    moy = lambda xs: round(sum(xs) / len(xs), 2) if xs else None  # noqa: E731
    pmin, pmax = moy(mins), moy(maxs)
    out = {f"{prefix}_min_kw": pmin, f"{prefix}_max_kw": pmax, f"{prefix}_min_max_jours": len(mins), f"{prefix}_min_max_motif": motif,
           f"{prefix}_pct_crete": None, f"{prefix}_pct_mediane": None, f"{prefix}_pct_min": None,
           f"{prefix}_crete_moy_kw": pmax, f"{prefix}_min_moy_kw": pmin}   # niveaux de la conso pondérée = moyennes des max / min journaliers
    if n > 0:
        pc, pm = 100 * n_max / n, 100 * n_min / n
        out.update({f"{prefix}_pct_crete": round(pc, 1), f"{prefix}_pct_min": round(pm, 1), f"{prefix}_pct_mediane": round(100 - pc - pm, 1)})
    return out


def _rect_minmax(mins, maxs, n_min, n_max, n, motif) -> dict:
    return _minmax("p_rect", mins, maxs, n_min, n_max, n, motif)


def _minmax_jours(prefix: str, jours: list, src: str, f_min: str, f_max: str, f_nmin: str, f_nmax: str, f_pts: str) -> dict:
    """Puissance min / max (décision du 03/12/2026) sur les jours de la période du site (Date initiale → Date finale) :
    MOYENNE des plus petites mesures de chaque jour et MOYENNE des plus grandes ; % du temps = part des mesures intrajournalières
    de ces jours rattachées au min, à la médiane ou au max de leur jour (niveau le plus proche ; égalité → médiane).
    Jours synchronisés avant cette version (min / max journaliers absents) : n.d. + raison, jamais l'ancien calcul en silence."""
    ok = [f for f in jours if f.get(f_min) is not None and f.get(f_max) is not None]
    if not ok:
        motif = (f"min / max journaliers {src} absents : relancer la synchronisation Snowflake de la période (sync_fuel_daily_facts)"
                 if jours else None)
        return _minmax(prefix, [], [], 0, 0, 0, motif)
    motif = None if len(ok) == len(jours) else f"min / max journaliers disponibles sur {len(ok)} jour(s) sur {len(jours)} : resynchronisation partielle"
    avec_n = [f for f in ok if f.get(f_nmin) is not None and f.get(f_nmax) is not None and f.get(f_pts)]
    return _minmax(prefix, [float(f[f_min]) for f in ok], [float(f[f_max]) for f in ok],
                   sum(f[f_nmin] for f in avec_n), sum(f[f_nmax] for f in avec_n), sum(f[f_pts] for f in avec_n), motif)


def _rect_minmax_jours(jours: list) -> dict:
    return _minmax_jours("p_rect", jours, "du redresseur", "rect_power_min_kw", "rect_power_max_kw", "rect_power_n_min",
                         "rect_power_n_max", "rect_power_points")


def _rect_minmax_valeurs(jours: list) -> dict:
    """Même règle quand aucun jour n'est qualifié : min / max et niveaux calculés sur les mesures valides gardées pour chaque jour."""
    from statistics import median

    mins, maxs, n_min, n_max, n = [], [], 0, 0, 0
    for vals in jours:
        vals = [float(v) for v in vals if v is not None]
        if not vals:
            continue
        lo, md, hi = min(vals), median(vals), max(vals)
        mins.append(lo)
        maxs.append(hi)
        for v in vals:
            d_lo, d_md, d_hi = abs(v - lo), abs(v - md), abs(v - hi)
            n_max += d_hi < d_md and d_hi <= d_lo
            n_min += d_lo < d_md and d_lo < d_hi
        n += len(vals)
    return _rect_minmax(mins, maxs, n_min, n_max, n, None)


RECT_DAY_SLOTS = 288          # pas de 5 min par jour
RECT_QUALIFIED_RATIO = 0.5    # jour qualifié : mesures valides ≥ 50 % des pas attendus
RECT_SRC_DAY, RECT_SRC_PERIOD, RECT_SRC_NONE = "RECTIFIER_MEDIAN_DAY", "RECTIFIER_MEDIAN_PERIOD", "PUISSANCE_REDRESSEUR_INDISPONIBLE"


def _rect_power(facts, nb_jours: int) -> dict:
    """Puissance redresseur retenue sur la période (règle équipe data) à partir des faits journaliers."""
    from statistics import median

    days = [f for f in facts if f.get("rect_power_points")]
    qualified = [float(f["rect_power_median_kw"]) for f in days
                 if f["rect_power_median_kw"] is not None and f["rect_power_points"] / RECT_DAY_SLOTS >= RECT_QUALIFIED_RATIO]
    pts = sum(f["rect_power_points"] for f in days)
    dispo = round(100 * pts / (RECT_DAY_SLOTS * nb_jours), 1) if nb_jours > 0 else None
    day_kw = round(median(qualified), 3) if qualified else None
    # Médiane de la période : toutes les mesures valides, connues seulement quand aucun jour n'est qualifié (repli)
    values = [x for f in days if not (f["rect_power_points"] / RECT_DAY_SLOTS >= RECT_QUALIFIED_RATIO)
              for x in (f.get("rect_power_values_kw") or [])]
    period_kw = round(median(values), 3) if values and not qualified else None
    if day_kw is not None:
        kw, src, motif = day_kw, RECT_SRC_DAY, None
    elif period_kw is not None:
        kw, src = period_kw, RECT_SRC_PERIOD
        motif = (f"aucun jour ≥ {RECT_QUALIFIED_RATIO * 100:.0f} % de disponibilité : médiane des {len(values)} mesure(s) "
                 "valide(s) de la période")
    else:
        kw, src = None, RECT_SRC_NONE
        motif = ("aucune mesure redresseur valide sur la période (statut Good/Aged/Warning, P_DC > 0, rendement 70-100 %)"
                 if not days else "mesures redresseur valides sans détail disponible : resynchronisation nécessaire")
    if day_kw is not None:
        mm = _rect_minmax_jours([f for f in days if f["rect_power_median_kw"] is not None
                                 and f["rect_power_points"] / RECT_DAY_SLOTS >= RECT_QUALIFIED_RATIO])
    elif period_kw is not None:
        mm = _rect_minmax_valeurs([f.get("rect_power_values_kw") or [] for f in days
                                   if not (f["rect_power_points"] / RECT_DAY_SLOTS >= RECT_QUALIFIED_RATIO)])
    else:
        mm = _rect_minmax_jours([])
    return {**mm,
            "p_rect_kw": round(kw, 2) if kw is not None else None, "p_rect_jours": len(qualified),
            "p_rect_median_day_kw": day_kw, "p_rect_median_period_kw": period_kw, "p_rect_dispo_pct": dispo,
            "p_rect_source": src, "p_rect_motif": motif}


def enrich(rows: list[dict], fetch: bool = True, seuil: str | None = None, seuil_target: str | None = None,
           seuil_mensuel: str | None = None) -> str | None:
    """Ajoute à chaque ligne du tableau les blocs « inventaire » et « stock_initial_sources ». Retourne un message si Snowflake a échoué.
    `seuil` : seuil de tolérance de l'Alerte App Fuel choisi à l'écran (SEUILS_ALERTE), appliqué à toutes les lignes ;
    `seuil_target` : seuil de tolérance du bloc « Vs TARGET » (SEUILS_TARGET, mêmes formules, base = target du mois) ;
    `seuil_mensuel` : seuil du bloc « Vs mois précédent » (SEUILS_MENSUELS, mêmes formules, base = équivalent N-1)."""
    from core.models import Site

    from fuel_tracking.models import FuelSiteInventory as INV

    ids = [r["site_id"] for r in rows]
    sites = {s["site_id"].upper(): s for s in Site.objects.filter(site_id__in=ids).values(
        "site_id", "zone", "site_type", "installed_site_type", "ordered_typology", "billing_typology")}
    zones = dict(Site.ZONE_CHOICES)
    grid = {sid.upper(): g for sid, g in INV.objects.filter(site_id__in=ids).values_list("site_id", "grid_supply")}
    from fuel_tracking.services import moteur_unique as MU

    # C9 (version 5 du 29/12/2026) : règles du temps de marche pour les périodes des chaînes de stock ; novembre 2026 et avant inchangés
    v5 = MU.concerne(max((d for d in (_day((r.get("periode") or {}).get("fin")) for r in rows) if d), default=None))
    if v5:
        fenetre_des_chaines(rows)
    lines = _file_line_values(rows)
    pairs = row_pairs(rows, lines)
    guards, gerr = _guard_readings(pairs, fetch)
    refuels = _refuel_readings(pairs)   # niveaux avant / après refueling (copie ENOC en base)
    gfiles = guard_file_readings(pairs)   # fichiers des sociétés de gardiennage importés (mois sans fichier de clôture seulement)
    sf, err = _snowflake_points(pairs, fetch)
    fiab, ferr = _fms_reliabilities(pairs, fetch)   # taux de fiabilité calculé : affiché (exigé seulement si FUEL_FMS_EXIGER_TAUX)
    # novembre et après : Date de Relevé Finale = relevé automatique le plus proche (avant tout calcul sur la période, 10/12/2026)
    caps = tank_capacities(ids)   # plafond des relevés de stock (règle du 10/12/2026)
    from fuel_tracking.services import fiabilite_capteurs as FC

    statuts = FC.statuts()   # statut déclaré par le Fuel Manager : conditionne le Fuel Sensor retenu (règle du 02/12/2026)
    terrain_enoc = _terrain_enoc(rows)   # relevés de terrain ENOC (registre local, copiés d'ENOC toutes les 15 min)
    app_final_dates(rows, lines, guards, refuels, gfiles, sf, fiab, caps, statuts, terrain_enoc)
    counted = ravitaillement(rows)
    ravitaillement_closing(rows, lines)   # qtés volée / vidangée du fichier de clôture (affichage, hors calcul de variation)
    runtimes = _fms_runtimes(rows, lines)
    fen = {}
    if v5:
        for r in rows:
            a, b = file_dates(r, lines)
            x = sf.get((r["site_id"], b)) or {}
            if a and b and b > a and (x.get("index_h") is None or x.get("index_fige")):
                fen[r["site_id"].upper()] = (a, b)
    der_index = derniers_index(fen)
    rerr = _rect_report_fill(runtimes, fetch)   # correctif 3 : RECTIFIER_REPORT des sites hors réseau sans RECTIFIER_EFFICIENCY_STATUS
    _closing_ge = closing_genset_types(lines)   # type de GE lu sur la ligne du fichier de clôture du mois (2ᵉ source)
    _ge_now = __import__("fuel_tracking.services.ge_info", fromlist=["x"]).sites_info((r["site_id"] for r in rows), _closing_ge)
    from fuel_tracking.services.base_ge import latest_batteries as _latest_batteries, latest_types as _latest_types

    _batt_base, _batt_file = _latest_batteries()   # capacité batterie (Ah) du fichier Base GE : source prioritaire
    from fuel_tracking.services.base_ge import INVENTAIRE_FIELDS as _INV_F, latest_inventaire as _latest_inventaire

    _inv_base, _inv_file = _latest_inventaire()   # bloc INVENTAIRE du fichier Base GE (16/12/2026) : prioritaire

    _base_kva = {k: v[1] for k, v in _latest_types()[0].items() if v[1]}
    _kinds = {}
    from core.models import Site as _Site

    for _sid, _a, _b in _Site.objects.filter(site_id__in=[r["site_id"] for r in rows]).values_list("site_id", "installed_site_type", "site_type"):
        _k = _a or _b
        _kinds[_sid.upper()] = {"INDOOR": "Indoor", "OUTDOOR": "Outdoor"}.get(_k, _k)
    _kva = {s: float(_base_kva[s]) if s in _base_kva else (sum((_ge_now.get(s) or {}).get("prp_kva") or []) or None)
            for s in {r["site_id"].upper() for r in rows}}
    powers = _power_medians(rows, lines, _kinds, _kva)
    from fuel_tracking.services import ge_info as G

    ge = G.sites_info((r["site_id"] for r in rows), _closing_ge)   # Base GE en direct (dernier fichier importé) + sources en cache
    tsf: dict = {}   # mois AAAA-MM → (targets Snowflake, erreur) : une requête par mois, en cache 6 h
    err = " ".join(m for m in (err, gerr, ferr, rerr) if m) or None
    for r in rows:
        s = sites.get(r["site_id"].upper()) or {}
        kind = s.get("installed_site_type") or s.get("site_type")
        r["inventaire"] = {
            "region": (zones.get(s.get("zone")) or "").upper() or None, "latitude": None, "longitude": None, "sla": None,
            "indoor_outdoor": {"INDOOR": "Indoor", "OUTDOOR": "Outdoor"}.get(kind, kind),
            "on_grid": grid.get(r["site_id"].upper()), "typologie_cible": s.get("ordered_typology"), "typologie_facturee": s.get("billing_typology"),
            **FC.champs_site(statuts, r["site_id"]),   # statut de fiabilité du Fuel Sensor déclaré par le Fuel Manager
        }
        fusion_inventaire(r["inventaire"], _inv_base.get(r["site_id"].upper()) or {}, _inv_file, _INV_F)
        # Date de Relevé Initiale de la ligne du fichier du site (jamais une autre date) ; quantité de terrain = relevé de cette ligne
        d = file_dates(r, lines)[0]
        li0 = (lines.get(r["site_id"]) or {}).get("ini") or {}
        terrain = (_f(li0.get("_niveau_initial_l")) if li0.get("_niveau_initial_l") is not None
                   else (r["stock"].get("initial_l") if (r["stock"].get("source_initial") or "").lower() == "closing"
                         and str(d or "") == str(_day(r["stock"].get("date_initial")) or "") else None))
        lp = (lines.get(r["site_id"]) or {}).get("prec") or {}   # mois sans fichier : ligne du mois précédent finie à la date initiale
        if terrain is None and lp:
            terrain = _f(lp.get("stock_terrain_final_l") if lp.get("stock_terrain_final_l") is not None
                         else (lp.get("_niveau_final_l") if lp.get("_niveau_final_l") is not None
                               else (lp.get("stock_final_l") if "stock_initial_l" in lp else None)))
        if _custom(r):
            terrain = None   # période personnalisée : aucun relevé de terrain (le fichier n'en a qu'aux dates de clôture)
        app_m = _app_month(r)
        g = enoc_reading(guards.get((r["site_id"], d)), refuels.get((r["site_id"], d)),
                         gfiles.get((r["site_id"], d)) if app_m else None) if d else {}
        p = sf.get((r["site_id"], d), {}) if d else {}
        fms, idx = p.get("niveau_l"), p.get("index_h")
        idx_ok = idx if p.get("index_fige") is not True else None   # index figé (lost-comm) : affiché, jamais retenu
        ok_i, ecart_i = fms_retenable(fiab, r["site_id"], d, fms is not None, statuts)   # niveau seulement (décision du 05/12/2026)
        # relevé de terrain ENOC du jour (mois sans fichier de clôture, 21/12/2026) : première source, et relevé de terrain affiché
        te_i = (terrain_enoc.get((r["site_id"].upper(), d)) or {}) if app_m and d and not _custom(r) else {}
        if terrain is None and te_i.get("litres") is not None:
            terrain = te_i["litres"]
        # ordre : Fuel Sensor FMS (si fiable) → relevé ENOC (gardien / refueling) → relevé de terrain (absent en période personnalisée)
        enoc_i, enoc_motif_i = enoc_litres_retenables(g, terrain)
        cand_i, hors_i = _plausibles(caps.get(r["site_id"]), *_terrain_enoc_first(
            te_i, [(fms if ok_i else None, SRC_FMS), (enoc_i, g.get("source")), (terrain, SRC_TERRAIN)]))
        retenue, src = _first_of(*cand_i)
        line = (lines.get(r["site_id"]) or {}).get("ini") or {}
        cpt_terrain = _f(line.get("compteur_terrain_initial_h") if line.get("compteur_terrain_initial_h") is not None
                         else lp.get("compteur_terrain_final_h"))
        if cpt_terrain is None:
            cpt_terrain = te_i.get("compteur")   # compteur horaire du relevé de terrain ENOC
        # ordre : Index Compteur FMS (panel GE, sans condition Fuel Sensor : décision du 05/12/2026 ; jamais figé) → Société de
        # gardiennage → relevé de terrain du fichier de clôture
        cpt, csrc = _first_of((idx_ok, SRC_INDEX_FMS), (g.get("compteur"), g.get("source_compteur")),
                              (cpt_terrain, SRC_TERRAIN))
        r["stock_initial_sources"] = {
            "date": d.isoformat() if d else None, "terrain_l": terrain, "gardiennage_l": g.get("litres"), "fms_l": fms,
            "retenue_l": retenue, "source": src, "compteur_terrain_h": cpt_terrain, "compteur_gardiennage_h": g.get("compteur"), "compteur_fms_h": idx,
            "compteur_fms_dernier_ts": p.get("index_dernier_ts"), "compteur_fms_fige": p.get("index_fige"),
            "compteur_fms_motif": p.get("index_fige_motif"),
            "compteur_retenu_h": cpt, "source_compteur": csrc, "releve_enoc": _releve_detail(g), "fms_ecarte_motif": ecart_i,
            "enoc_ecarte_motif": enoc_motif_i if src != SRC_FMS else None, "hors_capacite_motifs": hors_i,
            **_fiab_fields(fiab, r["site_id"], d),
        }
        # Bloc « ESTIMATION CONSOMMATION FUEL THÉORIQUE » : fabricant / type de GE (Snowflake, sinon ENOC)
        r["estimation_theorique"] = {**{"fabricant_ge": None, "type_ge": None, "source_ge": None, "prp_kva": None, "prp_kw": None,
                                        "prp_motif": None, "prp_source": None}, **(ge.get(r["site_id"].upper()) or {})}
        # Temps de marche GE (bloc ESTIMATION) — plage du fichier : lendemain de la date initiale → date finale
        rt = runtimes.get(r["site_id"].upper()) or {}
        li, lf = (lines.get(r["site_id"]) or {}).get("ini") or {}, (lines.get(r["site_id"]) or {}).get("fin") or {}
        # Temps de marche GE (relevé de terrain) = Relevé Visuel Compteur genset (relevé de terrain) à la date finale − à la date
        # initiale, les deux relevés affichés dans le tableau (mêmes valeurs que le fichier). Jamais repris d'une colonne de
        # résultat (ex. KLD_0203 : fichier 740,08 h alors que 1 448,52 − 744,44 = 704,08 h). Relevé manquant, compteur final
        # inférieur à l'initial ou écart > 24 h par jour : n.d., raison au survol.
        tm_terrain, tm_terrain_motif = None, None
        ci, cf = _f(li.get("compteur_terrain_initial_h")), _f(lf.get("compteur_terrain_final_h"))
        jours = rt.get("jours") or 0
        if ci is None or cf is None:
            tm_terrain_motif = "relevé de terrain initial ou final absent du fichier" if (ci is None) != (cf is None) else None
        elif cf < ci:
            tm_terrain_motif = f"compteur final ({cf:g} h) inférieur au compteur initial ({ci:g} h)"
        elif jours and cf - ci > 24 * jours:
            tm_terrain_motif = f"écart des compteurs incohérent ({cf - ci:.0f} h sur {jours} jours)"
        else:
            tm_terrain = round(cf - ci, 2)
        fi, ff = r["stock_initial_sources"].get("compteur_fms_h"), None
        r["estimation_theorique"].update(
            tm_dg_on_h=rt.get("dg_on"), tm_dg_on_jours=rt.get("dg_on_jours"),
            tm_rectifier_h=rt.get("rect"), tm_rectifier_jours=rt.get("rect_jours"), tm_rectifier_motif=rt.get("rect_motif"),
            tm_rectifier_dispo_pct=rt.get("rect_dispo_pct"), tm_rectifier_off_grid=rt.get("rect_off_grid"),
            tm_rectifier_source=rt.get("rect_source"),
            tm_controleur_h=rt.get("ctrl"), tm_controleur_jours=rt.get("ctrl_jours"),
            tm_controleur_motif=None if rt.get("ctrl") is not None else "aucune valeur DG_RUNTIME_CONTROLLER (GENSET_REPORT) sur la période",
            tm_jours_periode=rt.get("jours"), tm_terrain_h=tm_terrain, tm_terrain_motif=tm_terrain_motif,
            _kwh_jours=rt.get("kwh_jours") or [])
        # Puissances médianes mesurées (bloc ESTIMATION) — plage du fichier, faits journaliers Snowflake en base
        pw = powers.get(r["site_id"].upper()) or {}
        r["estimation_theorique"].update(p_rect_kw=pw.get("p_rect_kw"), p_rect_jours=pw.get("p_rect_jours"),
                                         p_rect_median_day_kw=pw.get("p_rect_median_day_kw"),
                                         p_rect_median_period_kw=pw.get("p_rect_median_period_kw"),
                                         p_rect_dispo_pct=pw.get("p_rect_dispo_pct"), p_rect_source=pw.get("p_rect_source"),
                                         p_rect_motif=pw.get("p_rect_motif"),
                                         p_ge_kw=pw.get("p_ge_kw"), p_ge_jours=pw.get("p_ge_jours"), p_ge_motif=pw.get("p_ge_motif"),
                                         **{k: pw.get(k) for k in GE5_KEYS},   # méthode 5 min (équipe data), comparaison
                                         p_grid_kw=pw.get("p_grid_kw"), p_grid_jours=pw.get("p_grid_jours"),
                                         # min / max : mêmes valeurs journalières que la médiane (même filtre, même période)
                                         **{k: pw.get(k) for k in ("p_rect_min_kw", "p_rect_max_kw", "p_ge_min_kw", "p_ge_max_kw",
                                                                   "p_grid_min_kw", "p_grid_max_kw", "p_rect_min_max_motif", "p_rect_min_max_jours",
                                                                   "p_load_dc_min_kw", "p_load_dc_max_kw",
                                                                   "p_grid_min_max_motif", "p_grid_min_max_jours")},
                                         # % du temps à chaque niveau (crête / médiane / minimale) et puissances moyennes des niveaux
                                         **{f"{pre}_{k}": pw.get(f"{pre}_{k}") for pre in ("p_rect", "p_ge", "p_grid", "p_load_dc")
                                            for k in ("pct_crete", "pct_mediane", "pct_min", "crete_moy_kw", "min_moy_kw")},
                                         p_load_dc_kw=pw.get("p_load_dc_kw"), p_load_dc_jours=pw.get("p_load_dc_jours"),
                                         p_load_dc_motif=pw.get("p_load_dc_motif"),
                                         **{k: pw.get(k) for k in ("p_batt_kw", "p_batt_jours", "p_batt_median_day_kw",
                                                                   "p_batt_median_period_kw", "p_batt_current_a", "p_batt_voltage_v",
                                                                   "p_batt_dispo_pct", "p_batt_pos", "p_batt_source",
                                                                   "p_batt_motif", "p_batt_reserve",
                                                                   "conso_fuel_sensor_l", "conso_fuel_sensor_jours",
                                                                   "conso_fuel_sensor_jours_periode", "conso_fuel_sensor_motif",
                                                                   "conso_fuel_sensor_reserve", "conso_fuel_sensor_niveau_debut_l",
                                                                   "conso_fuel_sensor_niveau_fin_l", "conso_fuel_sensor_remplissages",
                                                                   "conso_fuel_sensor_remplissages_l", "conso_fuel_sensor_avant_l",
                                                                   "conso_fuel_sensor_avant_jours", "conso_fuel_sensor_avant_baisses",
                                                                   "conso_fuel_sensor_avant_motif", "conso_fuel_sensor_avant_reserve")})
        # Bloc « DONNÉES DE STOCK FINAL », à la Date de Relevé Finale de la ligne du fichier (seule date retenue ; absente → n.d.)
        line = (lines.get(r["site_id"]) or {}).get("fin") or {}
        df = _day((line.get("periode") or [None, None])[1])   # Date de Relevé Finale du fichier (absente → n.d.)
        if df is None and _app_month(r):   # novembre et après : Date de Relevé Finale du bilan (relevé ou date calculée), 09/12/2026
            df = _day(r["stock"].get("date_final"))
        gf = enoc_reading(guards.get((r["site_id"], df)), refuels.get((r["site_id"], df)),
                          gfiles.get((r["site_id"], df)) if app_m else None) if df else {}
        pf = sf.get((r["site_id"], df), {}) if df else {}
        di = der_index.get(r["site_id"].upper()) or {}
        if di.get("index_h") is not None:      # C9.1 : dernier index reçu avant la fin de la période, avec sa date
            pf = {**pf, "index_h": di["index_h"], "index_dernier_ts": di["index_dernier_ts"], "index_fige": False, "index_fige_motif": None}
        # quantité de terrain : colonne du fichier (Output App Fuel « relevé de terrain », Closing « Qtité laissée à la date du relevé »)
        terrain_f = _f(line.get("stock_terrain_final_l") if line.get("stock_terrain_final_l") is not None
                       else (line.get("stock_final_l") if "stock_initial_l" in line else None))   # ancien contexte Closing
        cpt_terrain_f = _f(line.get("compteur_terrain_final_h"))
        te_f = (terrain_enoc.get((r["site_id"].upper(), df)) or {}) if app_m and df and not _custom(r) else {}
        if terrain_f is None and te_f.get("litres") is not None:
            terrain_f = te_f["litres"]   # relevé de terrain ENOC du jour (21/12/2026)
        if cpt_terrain_f is None:
            cpt_terrain_f = te_f.get("compteur")
        # ordre (quantité) : Fuel Sensor (si fiable) → relevé ENOC → relevé de terrain du fichier ; compteur : Index FMS du panel GE
        # (sans condition Fuel Sensor, décision du 05/12/2026 ; jamais figé) → relevé ENOC → relevé de terrain
        auto_f = _final_auto(r, lines)
        ok_f, ecart_f = (fms_final_retenable(fiab, r["site_id"], df, pf.get("niveau_l") is not None, statuts) if auto_f
                         else fms_retenable(fiab, r["site_id"], df, pf.get("niveau_l") is not None, statuts))
        enoc_f, enoc_motif_f = enoc_litres_retenables(gf, terrain_f)
        cand_f, hors_f = _plausibles(caps.get(r["site_id"]), *_terrain_enoc_first(
            te_f, [(pf.get("niveau_l") if ok_f else None, SRC_FMS), (enoc_f, gf.get("source")), (terrain_f, SRC_TERRAIN)]))
        ret_f, src_f = _first_of(*cand_f)
        idx_f_ok = pf.get("index_h") if pf.get("index_fige") is not True else None   # index figé (lost-comm) : jamais retenu
        cpt_f, csrc_f = _first_of((idx_f_ok, SRC_INDEX_FMS), (gf.get("compteur"), gf.get("source_compteur")),
                                  (cpt_terrain_f, SRC_TERRAIN))
        r["stock_final_sources"] = {
            "date": df.isoformat() if df else None, "terrain_l": terrain_f, "gardiennage_l": gf.get("litres"), "fms_l": pf.get("niveau_l"),
            "retenue_l": ret_f, "source": src_f, "compteur_terrain_h": cpt_terrain_f, "compteur_gardiennage_h": gf.get("compteur"),
            "compteur_fms_h": pf.get("index_h"), "compteur_retenu_h": cpt_f, "source_compteur": csrc_f,
            "compteur_fms_date": (di["jour"] if di.get("jour") else df).isoformat() if df and pf.get("index_h") is not None else None,
            "compteur_fms_report_j": (df - di["jour"]).days if df and di.get("jour") else 0 if pf.get("index_h") is not None else None,
            "compteur_fms_dernier_ts": pf.get("index_dernier_ts"), "compteur_fms_fige": pf.get("index_fige"),
            "compteur_fms_motif": pf.get("index_fige_motif"),
            "releve_enoc": _releve_detail(gf), "fms_ecarte_motif": ecart_f,
            "enoc_ecarte_motif": enoc_motif_f if src_f != SRC_FMS else None, "hors_capacite_motifs": hors_f,
            "retenue_motif": _final_nd_motif(r) if auto_f and ret_f is None else None,
            "date_decalee": r["stock"].get("date_final_decalee") if auto_f else None,
            **_fiab_fields(fiab, r["site_id"], df),
        }
        # Temps de marche GE (Index Compteur FMS) = compteur FMS à la date finale − compteur FMS à la date initiale
        ff = pf.get("index_h")
        # Temps de marche GE (Index Compteur FMS) = Relevé Visuel Compteur genset (Index Compteur FMS) final − initial (relevés affichés)
        r["estimation_theorique"]["tm_index_fms_h"] = round(ff - fi, 2) if fi is not None and ff is not None and ff >= fi else None
        r["estimation_theorique"]["tm_index_fms_motif"] = (None if fi is not None and ff is not None and ff >= fi else
                                                         "relevé FMS initial ou final absent" if (fi is None) != (ff is None) else
                                                         f"compteur FMS final ({ff:g} h) inférieur à l'initial ({fi:g} h)" if fi is not None and ff is not None else None)
        # Index panel figé (lost-comm) à l'une des deux dates : temps de marche Index FMS n.d., raison au survol (décision du 04/12/2026)
        figes = [m for m in (r["stock_initial_sources"].get("compteur_fms_motif") if r["stock_initial_sources"].get("compteur_fms_fige") else None,
                             pf.get("index_fige_motif") if pf.get("index_fige") else None) if m]
        if figes and r["estimation_theorique"]["tm_index_fms_h"] is not None:
            r["estimation_theorique"]["tm_index_fms_h"] = None
            r["estimation_theorique"]["tm_index_fms_motif"] = " ; ".join(figes)
        # Temps de marche GE (compteur contrôleur), décision du Fuel Manager du 08/12/2026 : DIFFÉRENCE des deux index compteur de
        # la carte panel GE lus par EnerTrack dans Snowflake (GENSET_REPORT.TOTAL_DG_RUNNING_HOUR) aux dates initiale et finale — plus
        # la somme des heures journalières DG_RUNTIME_CONTROLLER (partielle quand des jours manquent). Index absent ou figé, ou final <
        # initial → n.d. avec la raison, jamais calculé.
        _et = r["estimation_theorique"]
        _et.update(tm_controleur_index_initial_h=fi, tm_controleur_index_final_h=ff)
        if fi is None or ff is None:
            _m = ("index compteur panel GE " + " et ".join(x for x, v in (("initial", fi), ("final", ff)) if v is None)
                  + " absent (Snowflake) : temps de marche n.d.")
            _et.update(tm_controleur_h=None, tm_controleur_jours=None, tm_controleur_motif=_m)
        elif figes:
            _et.update(tm_controleur_h=None, tm_controleur_jours=None, tm_controleur_motif=" ; ".join(figes))
        elif ff < fi:
            _et.update(tm_controleur_h=None, tm_controleur_jours=None,
                       tm_controleur_motif=f"index compteur panel GE final ({ff:g} h) inférieur à l'initial ({fi:g} h) : n.d.")
        else:
            _et.update(tm_controleur_h=round(ff - fi, 2), tm_controleur_jours=_et.get("tm_jours_periode"), tm_controleur_motif=None)
        if di.get("motif") and ff is None and fi is not None:
            _et.update(tm_index_fms_motif=di["motif"], tm_controleur_motif=di["motif"])
        if v5:
            a, b = file_dates(r, lines)
            n_rec = rt.get("jours_recus")
            _et.update(_regle_v5=True, tm_jours_recus=n_rec, tm_fenetre_debut=(a + timedelta(days=1)).isoformat() if a else None,
                       tm_fenetre_fin=min(b, a + timedelta(days=n_rec)).isoformat() if a and b and n_rec else None, tm_secteur=secteur_declare(r["inventaire"]))
            if _et["tm_secteur"]:      # D6 : la Base GE en vigueur décide ; une correction de sa colonne « On-grid / Off-grid » suffit
                _et["tm_rectifier_off_grid"] = False
            if di.get("jour") and a:
                _et["tm_index_fms_jours"] = (di["jour"] - a).days
                if _et.get("tm_controleur_h") is not None:
                    _et["tm_controleur_jours"] = _et["tm_index_fms_jours"]
            elif _et.get("tm_index_fms_h") is not None:
                _et["tm_index_fms_jours"] = _et.get("tm_jours_periode")
        # Temps de marche GE (relevé de terrain), décision du 04/12/2026 : les relevés d'index compteur faits SUR SITE passent avant
        # l'alarme day_dg_on. Fichier de clôture d'abord ; à défaut, relevé visuel du compteur saisi dans ENOC (gardien / refueling).
        h_t, m_t, src_t = terrain_runtime(
            (ci, "fichier de clôture"), (cf, "fichier de clôture"),
            (r["stock_initial_sources"].get("compteur_gardiennage_h"), "relevé ENOC"),
            (r["stock_final_sources"].get("compteur_gardiennage_h"), "relevé ENOC"), jours)
        r["estimation_theorique"].update(tm_terrain_h=h_t, tm_terrain_motif=m_t, tm_terrain_source=src_t)
        # Source de donnée Temps de marche GE : ordre d'Ops (fichier Output App Fuel d'octobre, 400 sites) complété par les
        # correctifs du 01/12/2026 : Index Compteur FMS → compteur contrôleur GE → relevé de terrain → Alarme day_dg_on FMS →
        # Alarme day_rectifier_on FMS (hors réseau), source incohérente avec les kWh produits écartée (voir retained_runtime).
        e = r["estimation_theorique"]
        # formule du Closing (recharge batterie) : capacité batterie du fichier Base GE (décision du Fuel Manager du 07/12/2026),
        # à défaut celle de la ligne du fichier de clôture ; load AC de la ligne du fichier de clôture
        _ah_base = _batt_base.get(r["site_id"].upper())
        _fx = (lines.get(r["site_id"]) or {}).get("fixe") or {}   # mois sans fichier de clôture : dernier fichier (09/12/2026)
        _ah_clo = _f(next((x.get("batterie_ah") for x in (li, lf, _fx) if x.get("batterie_ah") is not None), None))
        e["batterie_ah"] = _ah_base if _ah_base is not None else _ah_clo
        e["batterie_ah_source"] = (f"Fichier Base GE ({_batt_file})" if _ah_base is not None else
                                   ("fichier de clôture" + (" (donnée fixe reprise du dernier fichier)" if li.get("batterie_ah") is None
                                                             and lf.get("batterie_ah") is None else "")) if _ah_clo is not None else None)
        e["load_ac_closing_w"] = _f(next((x.get("load_ac_closing_w") for x in (li, lf, _fx) if x.get("load_ac_closing_w") is not None), None))
        e.update(retained_runtime(e))
        e.pop("_kwh_jours", None)   # valeurs journalières de contrôle, hors API
        e.pop("_regle_v5", None)
        e.update(theoretical_conso(e))
        e.update(retained_estimation(e))
        refuel_double_count(r, counted or {})   # niveau après refueling retenu : refueling aligné sur le relevé
        r["analyse_variation"] = stock_vs_theoretical(r, seuil)
        if estime_incoherent_ecarte():
            ecarter_estime_incoherent(r, seuil)
        if fms_incoherent_ecarte():
            ecarter_fms_incoherent(r, seuil)
        if r.get("boost"):   # site sans GE et sans cuve (Pure Solar boosté…) : variation = carburant reçu (17/12/2026)
            from fuel_tracking.services.sites_boostes import analyse as _analyse_boost

            _ab = _analyse_boost(r)
            if _ab is not None:
                r["analyse_variation"] = _ab
        # Point 3 (17/12/2026) : variation n.d. mais preuve de conso → conso et stock ESTIMÉS (affichage, jamais un relevé)
        from fuel_tracking.services.conso_estimee import bloc as _conso_estimee

        r["conso_estimee"] = _conso_estimee(r, caps.get(r["site_id"]))
        r["analyse_mensuelle"] = monthly_analysis(r, lines, seuil=seuil_mensuel)
        pm = period_month(r)
        mk = pm.strftime("%Y-%m") if pm else None
        if mk not in tsf:
            from fuel_tracking.services.fuel_targets_calc import targets_for

            tsf[mk] = (*targets_sf(mk), targets_for(mk))
        r["analyse_target"] = target_analysis(r, lines, *tsf[mk], seuil=seuil_target)
        r["estimation_stock"] = stock_estimate(r, lines)
    # P1-11 (28/12/2026) : période qui finit après novembre 2026 → un seul moteur ; l'ancienne règle ci-dessus ne sert plus qu'aux
    # colonnes d'information (compteurs, puissances). Stocks, flux, conso et certification viennent des chaînes de stock.
    if MU.appliquer(rows, *MU.periode_des_lignes(rows)):
        fuel_sensor_des_bornes(rows)
        fuel_sensor_recent(rows, *MU.periode_des_lignes(rows))
        from fuel_tracking.services import lecture_tableau as LT

        for r in rows:
            if not r.get("moteur"):
                continue
            pm = period_month(r)
            mk = pm.strftime("%Y-%m") if pm else None
            ge_a_l_arret(r["estimation_theorique"])
            r["analyse_variation"] = stock_vs_theoretical(r, seuil)
            r["analyse_mensuelle"] = MU.analyse_mensuelle(r, monthly_analysis(r, lines, seuil=seuil_mensuel))
            r["analyse_target"] = target_analysis(r, lines, *tsf[mk], seuil=seuil_target)
            r["estimation_stock"] = MU.estimation_stock(r, stock_estimate(r, lines))
            r["incoherences"] = LT.incoherences(r)
        coherence_inventaire(rows)
    return err


SANS_GE_FACTURES = ("SITE FACTURE SANS GE", "SITE HORS SCOPE ESCO")


def coherence_inventaire(rows: list[dict]) -> None:
    """A9 : « À vérifier » quand un site facturé sans GE, ou hors scope ESCO, a un GE dans la Base GE ou du carburant au 1er. Affichage seul."""
    import unicodedata

    from fuel_tracking.services.chaine_comptable import sites_base_ge

    plat = lambda x: " ".join(unicodedata.normalize("NFD", str(x or "")).encode("ascii", "ignore").decode().upper().split())  # noqa: E731
    try:
        ge = sites_base_ge()
    except Exception:  # noqa: BLE001 — Base GE illisible : colonne n.d., avec son motif
        ge = None
    for r in rows:
        inv = r.setdefault("inventaire", {}) or {}
        st, stock = inv.get("statut_facture_ge"), (r.get("estimation_stock") or {}).get("stock_debut_mois_l")
        v = m = None
        if not st:
            m = "statut de facturation absent de la Base GE"
        elif ge is None:
            m = "Base GE illisible"
        else:
            faits = [x for x in ("GE présent dans la Base GE" if str(r.get("site_id") or "").upper() in ge else None,
                                 f"stock au 1er de {_l0(stock)}" if (stock or 0) > 0 else None) if x] if plat(st) in SANS_GE_FACTURES else []
            v = "À vérifier" if faits else "Cohérent"
            m = f"{' et '.join(faits)}, alors que le statut est « {st} »" if faits else None
        inv.update(coherence_inventaire=v, coherence_motif=m)
        r["inventaire"] = inv


# Visibilité de chaque source de temps de marche GE sur la période d'observation (décision du 26/11/2026) : seule une
# source vue sur PLUS de 50 % de la période entre dans le choix du temps de marche retenu.
TM_VISIBILITE_MIN_PCT = 50.0


def secteur_declare(inv: dict) -> str | None:
    """D6 (30/12/2026) : le redresseur ne remplace day_dg_on que sur un site sans secteur. Rend la référence qui dit « secteur » (Base GE, sinon Snowflake)."""
    from fuel_tracking.services.cph_engine import is_off_grid

    v = inv.get("on_grid")
    return f"{'Base GE' if (inv.get('sources') or {}).get('on_grid') else 'inventaire Snowflake'} : {v}" if is_off_grid(v) is False else None


def fusion_inventaire(inv: dict, inv_b: dict, fichier: str | None, champs) -> dict:
    """Bloc INVENTAIRE + valeurs du fichier Base GE (demande du 16/12/2026) : la valeur du fichier passe devant (Gestion des sites /
    Snowflake en secours) et ajoute les autres colonnes ; case vide du fichier → valeur d'avant, sinon None (jamais inventée).
    « sources » : champs déjà présents remplacés par le fichier."""
    src = {}
    for k in champs:
        if inv_b.get(k) is not None:
            if k in inv:
                src[k] = SOURCE_BASE_GE
            inv[k] = inv_b[k]
        else:
            inv.setdefault(k, None)
    inv["sources"] = src or None
    inv["base_ge_fichier"] = fichier if inv_b else None
    return inv


def _releve_detail(g: dict) -> dict | None:
    """Détail du relevé ENOC affiché au survol de la colonne « Société de gardiennage / Refueling ENOC »."""
    if not g or (g.get("litres") is None and g.get("compteur") is None and not g.get("ecartes")):
        return None
    # « litres » (niveau lu) : nécessaire à refuel_double_count pour reconnaître un ticket non clôturé retenu comme niveau avant +
    # quantité approuvée (sans lui, la livraison comprise dans le stock final n'était jamais ajoutée aux entrées, 14/12/2026)
    keep = ("type", "heure", "ref", "litres", "quantite_l", "famille", "mouvement", "cloture", "approuve_l", "importe",
            "avant_l", "apres_l", "calcul", "mouvements")
    return {"source": g.get("source"), "releve": {k: (g.get("releve") or {}).get(k) for k in keep} if g.get("releve") else None,
            "source_compteur": g.get("source_compteur"),
            "releve_compteur": {k: (g.get("releve_compteur") or {}).get(k) for k in keep} if g.get("releve_compteur") else None,
            "nb_releves": g.get("nb_releves"), "ecartes": g.get("ecartes")}


def fiabilite_seuil_pct() -> float:
    from django.conf import settings
    return float(getattr(settings, "FUEL_FMS_FIABILITE_SEUIL_PCT", FMS_FIABILITE_SEUIL_PCT))


def fms_exiger_taux() -> bool:
    from django.conf import settings
    return bool(getattr(settings, "FUEL_FMS_EXIGER_TAUX", False))


def fms_retenable(fiab: dict, site: str, d: date | None, has_fms: bool, statuts: dict | None = None) -> tuple[bool, str | None]:
    """Le niveau Fuel Sensor du site au jour `d` peut-il être retenu ? Retourne (retenable, motif
    d'écartement) ; le motif n'est donné que si une valeur FMS existait et a été écartée.
    - `statuts` fourni (cas normal, règle du Fuel Manager du 02/12/2026) : oui seulement si le statut de fiabilité DÉCLARÉ du
      Fuel Sensor est « Oui » (fichier « Fiabilité capteurs ») ; + taux calculé ≥ seuil si FUEL_FMS_EXIGER_TAUX ;
    - `statuts` absent (None) : ancienne règle, taux de fiabilité calculé renseigné et ≥ seuil."""
    pct = ((fiab.get((site, d)) or {}).get("fiabilite_pct")) if d else None
    seuil = fiabilite_seuil_pct()
    taux_ok = pct is not None and pct >= seuil
    if statuts is not None:
        decl = (statuts.get((site or "").upper()) or {}).get("fuel_sensor")
        ok = decl is True and (taux_ok or not fms_exiger_taux())
        if ok or not has_fms:
            return ok, None
        if decl is None:
            raison = ("statut de fiabilité non renseigné (aucun fichier « Fiabilité capteurs » importé)" if not statuts
                      else "statut de fiabilité non renseigné pour ce site (fichier « Fiabilité capteurs »)")
        elif decl is False:
            raison = "statut de fiabilité « Non » (fichier « Fiabilité capteurs »)"
        else:
            raison = "fiabilité non renseignée" if pct is None else f"fiabilité {pct:g} % < {seuil:g} %"
        return False, f"Fuel Sensor écarté : {raison} (règle du 02/12/2026)"
    if taux_ok:
        return True, None
    if not has_fms:
        return False, None
    raison = "fiabilité non renseignée" if pct is None else f"fiabilité {pct:g} % < {seuil:g} %"
    return False, f"Fuel Sensor écarté : {raison} (règle du 02/12/2026)"


def _fiab_fields(fiab: dict, site: str, d: date | None) -> dict:
    """Champs « fiabilité Fuel Sensor » d'un bloc de stock (fms_fiabilite_pct + détail) ; pas encore lue / pas de date : None."""
    v = fiab.get((site, d)) if d else None
    if v is None:
        return {"fms_fiabilite_pct": None, "fms_certification": None,
                "fms_fiabilite": {"fiabilite_motif": "date de relevé absente" if not d else "lecture FMS en cours"}}
    return {"fms_fiabilite_pct": v.get("fiabilite_pct"), "fms_fiabilite": v,
            "fms_certification": (v.get("certification") or {}).get("libelle")}


# Correctif 2 (compteur figé) : heures d'une source incohérentes avec l'énergie produite par le GE quand
# kWh produits (DG_PRODUCTION_KWH) ÷ heures > PRP × (1 + 10 %) — un GE ne peut pas débiter plus que sa puissance PRP — ou quand
# la source donne 0 h alors que le GE a produit ≥ 1 kWh, ou qu'une autre source retenable montre plus d'1 h de marche.
TM_PRP_MARGE = 0.10
TM_KWH_MIN = 1.0
TM_MARCHE_MIN_H = 1.0
TM_JOUR_H = 24.0   # une source qui compte plus de 24 h par jour de la période est physiquement impossible : écartée


def _tol_h(a: float, b: float) -> float:
    """Écart toléré entre deux temps de marche : max(10 h, 20 % de la plus grande valeur) (même règle que terrain_check)."""
    return max(TM_TERRAIN_ECART_MIN_H, TM_TERRAIN_ECART_PCT * max(a, b))
TM_SOURCES = (("tm_index_fms", "Index Compteur FMS", "FMS"),
              ("tm_controleur", "compteur contrôleur GE", "Compteur contrôleur GE (index panel GE final − initial)"),
              ("tm_terrain", "relevé de terrain", "relevé de terrain"),
              ("tm_dg_on", "Alarme day_dg_on FMS", "Alarme day_dg_on FMS"),
              ("tm_rectifier", "Alarme day_rectifier_on FMS", "Alarme day_rectifier_on FMS"))
# Réponse du Fuel Manager du 31/12/2026 : repli accepté sur un site sans secteur, et dit comme tel (décembre 2026 et après)
SRC_REPLI_REDRESSEUR = "temps redresseur (repli, site sans secteur)"


def cle_source(libelle: str | None) -> str | None:
    """Clé `tm_…` de la source de temps de marche affichée ; None si le libellé n'en est pas une."""
    return "tm_rectifier" if libelle == SRC_REPLI_REDRESSEUR else next((k for k, _, x in TM_SOURCES if x == libelle), None)


def _kwh_ge(e: dict) -> float | None:
    """Énergie produite par le GE sur la période (kWh) : somme des jours renseignés ; jour au-delà de 24 h × 105 % de la PRP
    écarté (valeur aberrante). Aucun jour : None."""
    prp = e.get("prp_kw") or []
    cap = 24 * TAUX_CHARGE_MAX * prp[0] if len(prp) == 1 and prp[0] else None
    days = [k for k in (e.get("_kwh_jours") or []) if cap is None or k <= cap]
    return round(sum(days), 2) if days else None


def _temps_v5(e: dict, out: dict, vis: dict, bad: dict, jours: float, redresseur: bool, retenu: bool) -> dict:
    """C9.3 et C9.4 : fenêtre et plafond du temps de marche ; source avec réserve quand aucune n'est retenue. Une valeur avec réserve s'affiche,
    mais ne sert jamais à projeter le stock."""
    fmt = lambda h: f"{h:g}".replace(".", ",")  # noqa: E731
    plafond = TM_JOUR_H * jours
    r = {"tm_fenetre_h": plafond or None, "tm_retenu_reserve": False, "tm_retenu_reserve_motif": None, "tm_plafonne": False, "tm_alerte_plafond": None,
         "tm_non_fiable": False, "tm_non_fiable_motif": None, "tm_rectifier_controle": None}
    if e.get("tm_dg_on_h") is not None and e.get("tm_rectifier_h") is not None:
        r["tm_rectifier_controle"] = (f"contrôle seulement : le redresseur a fonctionné {fmt(e['tm_rectifier_h'])} h, sur secteur comme sur GE ; "
                                      f"day_dg_on : {fmt(e['tm_dg_on_h'])} h")
    toutes = [(k, label, src, float(e[f"{k}_h"])) for k, label, src in TM_SOURCES
              if e.get(f"{k}_h") is not None and (k != "tm_rectifier" or redresseur)]
    trop = [x for x in toutes if plafond and x[3] > plafond + 1e-6]
    if trop:
        d = lambda s: f"{s[8:10]}/{s[5:7]}" if s else "?"  # noqa: E731
        r["tm_alerte_plafond"] = (f"{trop[0][1]} : {fmt(trop[0][3])} h lues pour {fmt(plafond)} h possibles, du {d(e.get('tm_fenetre_debut'))} 0 h "
                                  f"au {d(e.get('tm_fenetre_fin'))} 24 h")
    if retenu or not toutes:
        return r
    possibles = [x for x in toutes if x not in trop]
    if possibles:
        k, label, src, h = max(possibles, key=lambda x: (not bad.get(x[0]), vis.get(x[0]) or 0, x[3]))
        r.update(tm_retenu_h=h, tm_source=src, tm_retenu_reserve=True,
                 tm_retenu_reserve_motif=bad.get(k) or f"{label} : vue sur {vis.get(k) or 0:g} % des jours reçus seulement, heures à confirmer")
        if h == 0:
            r.update(tm_non_fiable=True, tm_non_fiable_motif=f"temps de marche non fiable : {r['tm_retenu_reserve_motif']}")
    else:
        r.update(tm_retenu_h=plafond, tm_source=trop[0][2], tm_retenu_reserve=True, tm_plafonne=True,
                 tm_retenu_reserve_motif=f"plafonné à la durée de la période : {r['tm_alerte_plafond']}")
    return r


P5_VALEURS = ("p5_ge_kw", "p5_ge_min_kw", "p5_ge_max_kw", "p5_ge_pct_bas", "p5_ge_pct_milieu", "p5_ge_pct_haut")


def ge_a_l_arret(e: dict) -> None:
    """C9.5 : GE à 0 h sur la période → aucune puissance « méthode 5 min » (elle vient de quelques mesures isolées), motif à la place."""
    if e.get("tm_retenu_h") != 0 or e.get("p5_ge_kw") is None:
        return
    e["p5_ge_motif"] = f"GE à l'arrêt : 0 h de marche ({e.get('tm_source') or 'source n.d.'}) ; {e['p5_ge_kw']:g} kW lus par le panel, non retenus"
    e["p5_ge_arret"] = True
    e.update({k: None for k in P5_VALEURS if k in e})


def retained_runtime(e: dict) -> dict:
    """Visibilité (%) de chaque source de temps de marche GE et temps de marche retenu.
      - Alarme day_dg_on FMS : jours renseignés (GENSET_REPORT) ÷ jours de la période ;
      - compteur contrôleur GE (index panel GE final − initial, décision du 08/12/2026) : 100 % quand les deux index existent ;
      - Alarme day_rectifier_on FMS : créneaux 5 min reçus ÷ (288 × jours de la période) — ou, hors réseau sans
        RECTIFIER_EFFICIENCY_STATUS, jours RECTIFIER_REPORT calculables ÷ jours de la période ;
      - Index Compteur FMS et relevé de terrain : compteur cumulatif lu aux deux dates du fichier → 100 % quand les deux
        relevés existent et sont cohérents (l'écart couvre toute la période), sinon n.d.
    Ordre : Index Compteur FMS → compteur contrôleur GE (correctif 1) → relevé de terrain → day_dg_on → day_rectifier_on (ce
    dernier seulement hors réseau). Une source à 50 % de visibilité ou moins est écartée ; une source incohérente est écartée
    aussi (la suivante est retenue, la ligne porte « compteur à vérifier ») : énergie produite par le GE (correctif 2, compteur
    figé), plus de 24 h par jour de la période, compteur contrôleur dépassé au-delà de la tolérance par le relevé de terrain
    ou par les deux alarmes concordantes. Un 0 h confirmé par le relevé de terrain reste cohérent.
    Si toutes les sources visibles sont incohérentes : n.d. (jamais un chiffre faux), raison au survol.
    C9 (à partir de décembre 2026) : visibilité comptée sur les jours reçus de Snowflake ; day_rectifier_on n'est qu'un contrôle dès que
    day_dg_on existe ; aucune source retenue mais une existe : la mieux vue est donnée avec réserve, plafonnée à la durée de la période."""
    v5 = bool(e.get("_regle_v5"))
    jours = (e.get("tm_jours_recus") if v5 else None) or e.get("tm_jours_periode") or 0
    redresseur = e.get("tm_rectifier_off_grid") is True and not (v5 and e.get("tm_dg_on_h") is not None)
    pct = lambda n: round(100 * n / jours, 1) if jours > 0 and n is not None else None  # noqa: E731
    vis = {
        "tm_index_fms": (pct(e["tm_index_fms_jours"]) if v5 and e.get("tm_index_fms_jours") else 100.0) if e.get("tm_index_fms_h") is not None else None,
        "tm_controleur": (pct(e["tm_controleur_jours"]) if v5 and e.get("tm_controleur_jours") else 100.0) if e.get("tm_controleur_h") is not None else None,
        "tm_terrain": 100.0 if e.get("tm_terrain_h") is not None else None,
        "tm_dg_on": pct(e.get("tm_dg_on_jours")) if e.get("tm_dg_on_h") is not None else None,
        "tm_rectifier": ((pct(e.get("tm_rectifier_jours")) if v5 else e.get("tm_rectifier_dispo_pct")) if e.get("tm_rectifier_h") is not None else None),
    }
    vis = {k: (min(float(v), 100.0) if v is not None else None) for k, v in vis.items()}
    ok = lambda k: vis[k] is not None and vis[k] > TM_VISIBILITE_MIN_PCT  # noqa: E731
    out = {f"{k}_visibilite_pct": v for k, v in vis.items()}
    prp = e.get("prp_kw") or []
    prp = prp[0] if len(prp) == 1 and prp[0] else None
    kwh = _kwh_ge(e)
    # sources retenables : visibles, et redresseur seulement hors réseau (sinon heures réseau + GE)
    cands = [(k, label, src, float(e[f"{k}_h"])) for k, label, src in TM_SOURCES
             if ok(k) and e.get(f"{k}_h") is not None and (k != "tm_rectifier" or redresseur)]

    h_of = {k: h for k, _, _, h in cands}
    if e.get("tm_rectifier_off_grid") is True and ok("tm_rectifier"):
        h_of["tm_rectifier"] = float(e["tm_rectifier_h"])     # contrôle du compteur contrôleur, même quand il ne peut pas être retenu
    terrain = h_of.get("tm_terrain")
    if terrain is not None and jours > 0 and terrain > TM_JOUR_H * jours + 1e-6:
        terrain = None   # relevé impossible : ne sert pas de référence aux autres sources

    def incoherence(k: str, h: float) -> str | None:
        if jours > 0 and h > TM_JOUR_H * jours + 1e-6:
            return (f"{h:g} h > {TM_JOUR_H * jours:g} h (24 h × {jours:g} jours de la période) : temps de marche impossible, "
                    "relevé ou compteur à vérifier")
        if h == 0:
            if kwh is not None and kwh >= TM_KWH_MIN:
                return f"0 h alors que le GE a produit {kwh:g} kWh sur la période : compteur figé, à vérifier"
            if k != "tm_terrain" and terrain is not None and terrain <= _tol_h(terrain, 0.0):
                return None   # le relevé de terrain (compteur lu sur site) confirme l'arrêt du GE : 0 h cohérent (14/12 KLK_0668)
            run = [(lab, v) for k2, lab, _, v in cands if k2 != k and v >= TM_MARCHE_MIN_H]
            if run:
                return f"0 h alors que {run[0][0]} indique {run[0][1]:g} h de marche : compteur figé, à vérifier"
            return None
        if kwh is not None and prp and kwh / h > prp * (1 + TM_PRP_MARGE):
            return (f"{kwh:g} kWh ÷ {h:g} h = {kwh / h:.1f} kW > PRP + {TM_PRP_MARGE * 100:g} % ({prp * (1 + TM_PRP_MARGE):.1f} kW) : "
                    "heures sous-estimées (compteur figé), à vérifier")
        if k == "tm_controleur":
            # compteur contrôleur qui sous-compte (investigations Energy Desk vs EnerTrack, octobre 2026) : le relevé de terrain,
            # ou à défaut les alarmes day_dg_on ET day_rectifier_on (hors réseau) concordantes entre elles, le dépassent de
            # plus que la tolérance max(10 h, 20 %) → compteur figé, la source suivante est retenue.
            if terrain is not None:
                if terrain - h > _tol_h(terrain, h):
                    return (f"compteur contrôleur {h:g} h < relevé de terrain {terrain:g} h (écart {terrain - h:+.2f} h > toléré "
                            f"{_tol_h(terrain, h):.2f} h) : compteur contrôleur sous-estimé (figé), à vérifier")
                return None
            dg, rc = h_of.get("tm_dg_on"), h_of.get("tm_rectifier")
            if dg is not None and rc is not None and abs(dg - rc) <= _tol_h(dg, rc) and min(dg, rc) - h > _tol_h(min(dg, rc), h):
                return (f"compteur contrôleur {h:g} h < Alarmes day_dg_on {dg:g} h et day_rectifier_on {rc:g} h concordantes "
                        f"(écart > toléré {_tol_h(min(dg, rc), h):.2f} h) : compteur contrôleur sous-estimé (figé), à vérifier")
        return None

    bad = {}
    for k, _, _, h in cands:   # contrôle jusqu'à la première source cohérente : les suivantes ne seraient pas retenues
        bad[k] = incoherence(k, h)
        if not bad[k]:
            break
    ecartees = []
    for k, label, _ in TM_SOURCES:
        if e.get(f"{k}_h") is not None and not ok(k):
            ecartees.append(f"{label} ({vis[k]:g} %)" if vis[k] is not None else label)
            out[f"{k}_ecart_motif"] = f"visibilité {vis[k]:g} % ≤ {TM_VISIBILITE_MIN_PCT:g} % : non retenue" if vis[k] is not None else "visibilité n.d. : non retenue"
        elif bad.get(k):
            court = ("incohérent avec les kWh produits" if "kWh" in bad[k] else "plus de 24 h par jour" if "impossible" in bad[k]
                     else "sous-estimé" if "sous-estimé" in bad[k] else "0 h")
            ecartees.append(f"{label} ({court})")
            out[f"{k}_ecart_motif"] = bad[k]
        else:
            out[f"{k}_ecart_motif"] = None
    if v5 and e.get("tm_secteur") and e.get("tm_rectifier_h") is not None and e.get("tm_dg_on_h") is None:
        out["tm_rectifier_ecart_motif"] = (f"non retenu : site avec secteur ({e['tm_secteur']}), le redresseur tourne aussi sur le réseau, "
                                           "ses heures ne sont pas celles du GE")
        ecartees.append("day_rectifier_on (site avec secteur)")
    keep = [(h, src) for k, _, src, h in cands if not bad.get(k)]
    out["tm_retenu_h"], out["tm_source"] = keep[0] if keep else (None, None)
    if v5:
        out.update(_temps_v5(e, out, vis, bad, jours, redresseur, bool(keep)))
        if cle_source(out["tm_source"]) == "tm_rectifier":
            out["tm_source"] = SRC_REPLI_REDRESSEUR
    flagged = [label for k, label, _, _ in cands if bad.get(k)]
    out["tm_compteur_a_verifier"] = bool(flagged)
    out["tm_compteur_motif"] = (None if not flagged else
                                f"{', '.join(flagged)} écarté(s) : {bad[next(k for k, *_ in cands if bad.get(k))]}"
                                + ("" if keep else " ; aucune autre source cohérente : temps de marche n.d." if not v5 else
                                   f" ; aucune autre source cohérente : {out['tm_retenu_h']:g} h données avec réserve"
                                   if out["tm_retenu_h"] is not None else " ; aucune autre source cohérente"))
    out["tm_kwh_ge"] = kwh
    out["tm_sources_ecartees"] = ecartees or None
    out.update(terrain_check(e, vis))
    return out


# Contrôle du relevé de terrain (compteur horaire relevé sur site) contre les autres sources de temps de marche GE (01/12/2026) :
# écart toléré = max(10 h, 20 % de la plus grande des deux valeurs). Affichage seulement : le temps de marche retenu ne change pas.
TM_TERRAIN_ECART_MIN_H = 10.0
TM_TERRAIN_ECART_PCT = 0.20
TERRAIN_COHERENT, TERRAIN_ECART, TERRAIN_NON_COMPARABLE = "Cohérent", "En écart", "Non comparable"


def terrain_check(e: dict, vis: dict | None = None) -> dict:
    """Relevé de terrain comparé à l'Index Compteur FMS, au compteur contrôleur GE, à l'Alarme day_dg_on FMS et (hors réseau) à
    l'Alarme day_rectifier_on FMS. Seules les sources vues sur plus de 50 % de la période sont comparées (une source peu visible
    compte forcément moins d'heures). Relevé de terrain absent : None avec la raison (jamais « Cohérent » par défaut)."""
    t = e.get("tm_terrain_h")
    if t is None:
        return {"tm_terrain_controle": None, "tm_terrain_controle_detail": None,
                "tm_terrain_controle_motif": e.get("tm_terrain_motif") or "relevé de terrain absent (compteur initial et final)"}
    vis = vis or {}
    det, ignorees = [], []
    for k, label, _ in TM_SOURCES:
        if k == "tm_terrain" or e.get(f"{k}_h") is None:
            continue
        if k == "tm_rectifier" and e.get("tm_rectifier_off_grid") is not True:
            continue
        if not (vis.get(k) is not None and vis[k] > TM_VISIBILITE_MIN_PCT):
            ignorees.append(label)
            continue
        h = float(e[f"{k}_h"])
        tol = max(TM_TERRAIN_ECART_MIN_H, TM_TERRAIN_ECART_PCT * max(t, h))
        d = round(t - h, 2)
        det.append({"source": label, "h": round(h, 2), "ecart_h": d, "tolerance_h": round(tol, 2),
                    "ecart_pct": round(100 * d / h, 1) if h else None, "coherent": abs(d) <= tol})
    if not det:
        return {"tm_terrain_controle": TERRAIN_NON_COMPARABLE, "tm_terrain_controle_detail": [],
                "tm_terrain_controle_motif": "aucune autre source de temps de marche visible sur plus de 50 % de la période"
                + (f" (écartée(s) : {', '.join(ignorees)})" if ignorees else "")}
    ko = [x for x in det if not x["coherent"]]
    motif = None if not ko else "; ".join(
        f"relevé de terrain {t:g} h vs {x['source']} {x['h']:g} h : écart {x['ecart_h']:+g} h (toléré ± {x['tolerance_h']:g} h)" for x in ko)
    return {"tm_terrain_controle": TERRAIN_ECART if ko else TERRAIN_COHERENT, "tm_terrain_controle_detail": det,
            "tm_terrain_controle_motif": motif}


def enoc_litres_retenables(g: dict, terrain) -> tuple[float | None, str | None]:
    """Quantité ENOC utilisable pour le stock retenu. Relevé de gardien : retenu tel quel. Ticket de refueling (algo du Fuel
    Manager du 05/12/2026) :
      - ticket NON clôturé : relevé de terrain s'il existe, sinon niveau avant (L) + quantité approuvée ;
      - ticket clôturé : niveau APRÈS ravitaillement déclaré dans le ticket (mesure du technicien), sinon relevé de terrain
        (jamais d'estimation ni de niveau avant ; pas de terrain → rien d'ENOC).
    Un niveau avant en cm seul n'est jamais pris pour des litres. Retourne (litres ENOC à retenir, raison quand ENOC est écarté)."""
    g = g or {}
    x = g.get("releve") or {}
    t = x.get("type")
    if t in (None, "gardien", "gardien_fichier", "gardien_fichier_estime", "apres", "fm"):
        return g.get("litres"), None
    ref = x.get("ref") or ""
    cloture = bool(x.get("cloture")) or t == "apres" or (t == "apres_estime" and x.get("cloture"))
    if cloture and t == "apres_estime" and x.get("avant_plus_livre") and enoc_avant_plus_livre():
        # P1 (Fuel Manager, 15/12/2026) : niveau avant + quantité livrée, estimé avec réserve ; le relevé de terrain passe devant
        if terrain is not None:
            return None, f"ticket ENOC {ref} clôturé (niveau avant + livré, estimé) : relevé de terrain retenu".replace("  ", " ")
        return g.get("litres"), None
    if cloture:
        quoi = ("saisi après coup par l'import du suivi refueling, sans niveau après mesuré par le technicien" if x.get("importe")
                else "clôturé sans niveau après ravitaillement déclaré")
        suite = "relevé de terrain retenu" if terrain is not None else "pas de relevé de terrain : aucune valeur ENOC retenue"
        return None, f"ticket ENOC {ref} {quoi} : {suite} (règle du 05/12/2026)".replace("  ", " ")
    # ticket non clôturé
    if t == "avant":
        est = None if x.get("litres") is None or x.get("approuve_l") is None else round(x["litres"] + x["approuve_l"], 3)
    else:
        est = g.get("litres")
    if terrain is not None:
        return None, f"ticket ENOC {ref} non clôturé : relevé de terrain retenu (règle du 05/12/2026)".replace("  ", " ")
    if est is None:
        return None, (f"ticket ENOC {ref} non clôturé sans quantité approuvée : niveau avant déclaré dans la demande, pas une "
                      "mesure — aucune valeur ENOC retenue").replace("  ", " ")
    return est, None


def terrain_runtime(ini_fichier, fin_fichier, ini_enoc, fin_enoc, jours) -> tuple[float | None, str | None, str | None]:
    """Temps de marche GE (relevé de terrain) = index compteur relevé sur site à la date finale − à la date initiale.
    Chaque argument : (index en h ou None, libellé). Paires essayées dans l'ordre : fichier/fichier, ENOC/ENOC, fichier/ENOC,
    ENOC/fichier (même compteur physique lu sur site). Paire retenue : les deux index présents, final ≥ initial et écart
    ≤ 24 h × jours. Aucune : (None, raison de la première paire présente, None), jamais 0 par défaut."""
    motif = None
    for (a, la), (b, lb) in ((ini_fichier, fin_fichier), (ini_enoc, fin_enoc), (ini_fichier, fin_enoc), (ini_enoc, fin_fichier)):
        a, b = _f(a), _f(b)
        if a is None or b is None:
            continue
        src = la if la == lb else f"{la} (initial) / {lb} (final)"
        if b < a:
            motif = motif or f"compteur final ({b:g} h) inférieur au compteur initial ({a:g} h) — {src}"
        elif jours and b - a > 24 * jours:
            motif = motif or (f"écart des compteurs incohérent ({b - a:.0f} h sur {jours} jours : initial {a:g} h, final {b:g} h) — "
                              f"{src}")
        else:
            return round(b - a, 2), None, src
    if motif is None and any(_f(x[0]) is not None for x in (ini_fichier, fin_fichier, ini_enoc, fin_enoc)):
        motif = "relevé de terrain initial ou final absent (fichier de clôture et ENOC)"
    return None, motif, None


def _plausibles(cap, *candidates) -> tuple[list, list | None]:
    """Candidats (valeur, source) d'un stock retenu, ceux au-delà du plafond de la cuve remplacés par None (règle du 10/12/2026) ;
    + les raisons (« source : motif ») ou None."""
    out, motifs = [], []
    for v, src in candidates:
        ok, motif = stock_plausible(v, cap)
        out.append((v if ok else None, src))
        if not ok:
            motifs.append(f"{src} : {motif}")
    return out, motifs or None


def _first_of(*candidates):
    """Première valeur présente (jamais 0 par défaut), avec sa source ; (None, None) si aucune."""
    return next(((v, s) for v, s in candidates if v is not None), (None, None))


# ── Ligne de totaux du tableau (comme la ligne SUBTOTAL du fichier Output App Fuel / Closing) ──
TOTAL_FIELDS = {
    "stock_initial_sources": ("terrain_l", "gardiennage_l", "fms_l", "retenue_l", "compteur_terrain_h", "compteur_gardiennage_h",
                              "compteur_fms_h", "compteur_retenu_h"),
    "ravitaillement": ("eydon_l", "carte_total_l", "ajout_l", "retrait_l", "vole_l", "fuite_l", "vole_retenu_l", "vidange_retenu_l"),
    "stock_final_sources": ("terrain_l", "gardiennage_l", "fms_l", "retenue_l", "compteur_terrain_h", "compteur_gardiennage_h",
                            "compteur_fms_h", "compteur_retenu_h"),
    "estimation_theorique": ("prp_kva", "prp_kw", "tm_dg_on_h", "tm_rectifier_h", "tm_terrain_h", "tm_index_fms_h", "tm_controleur_h",
                             "tm_retenu_h",
                             "p_rect_kw", "p_ge_kw", "p_grid_kw", "p_load_dc_kw", "p_batt_kw", "p_retenue_kw", "p5_ge_kw", "tm_ge_status1_h",
                             "conso_theorique_l", "conso_ponderee_l", "conso_fuel_sensor_l", "conso_fuel_sensor_avant_l", "conso_retenue_l", "batterie_ah"),
    "stock_initial_terrain": ("terrain_l", "gardiennage_l", "fms_l", "retenue_l"),
    "stock_final_terrain": ("terrain_l", "gardiennage_l", "fms_l", "retenue_l"),
    "analyse_variation": ("conso_theorique_retenue_l", "variation_l", "delta_l", "conso_boost_l", "conso_declaree_l", "variation_mesuree_l", "delta_mesure_l"),
    "analyse_mensuelle": ("nb_jours", "conso_moyenne_l_j", "estimation_mois_l", "equivalent_n1_l", "delta_l"),
    "analyse_target": ("target_l_j", "target_mois_l", "estimation_mois_l", "delta_l"),
    "estimation_stock": ("stock_debut_mois_l", "stock_fin_mois_l"),
    "conso_estimee": ("conso_l", "stock_final_l", "stock_initial_l"),
    "dernier_releve": ("quantite_l", "fms_l"),
}
# Colonnes qui ne s'additionnent pas (note du 31/12/2026, F3) : moyenne seule, sur les sites qui ont une valeur
MOYENNE_FIELDS = {
    "stock_initial_sources": ("fms_fiabilite_pct",), "stock_final_sources": ("fms_fiabilite_pct",),
    "estimation_theorique": ("tm_dg_on_visibilite_pct", "tm_rectifier_visibilite_pct", "tm_terrain_visibilite_pct", "tm_index_fms_visibilite_pct",
                             "tm_controleur_visibilite_pct", "p_rect_min_kw", "p_rect_max_kw", "p_ge_min_kw", "p_ge_max_kw", "p_grid_min_kw", "p_grid_max_kw",
                             "p5_ge_min_kw", "p5_ge_max_kw", "taux_charge", "cph_l_h", "cph_min_l_h", "cph_median_l_h", "cph_max_l_h"),
    "analyse_variation": ("tolerance_l", "taux_projection_l_j"), "analyse_mensuelle": ("tolerance_l",), "analyse_target": ("tolerance_l",),
}
# CPH, puissances, taux, visibilités, index de compteur, seuils et L/jour : même règle que `estMoyenne` à l'écran (lectureTableau.tsx)
NON_ADDITIF = re.compile(r"(_pct|_kw|_kva|_l_h|_l_j|\.taux_charge|\.tolerance_l|\.compteur_\w+_h)$")
# Colonnes texte : « total » = nombre de sites renseignés (case vide / « n.d. » non comptée)
TOTAL_COUNTS = {"estimation_theorique": ("fabricant_ge", "type_ge", "source_ge", "tm_source", "p_retenue_source"),
                "stock_final_terrain": ("date",), "dernier_releve": ("date", "fms_date"), "incoherences": ("codes",)}
# Colonnes à deux valeurs : « total » = nombre de sites avec la valeur signalée (1ʳᵉ), `sites` = nombre de sites renseignés
TOTAL_OUI = {"estimation_theorique": {"tm_terrain_controle": ("En écart", "Cohérent", "Non comparable")},
             "analyse_variation": {"grande_difference": ("Oui", "Non"), "certifiable_avec_seuil": ("Oui", "Non"),
                                   "alerte": (ALERTE_ECART, ALERTE_CONFORME, ALERTE_VAR_NEGATIVE)},
             "analyse_mensuelle": {"alerte": (ALERTE_ECART, ALERTE_CONFORME, ALERTE_VAR_NEGATIVE)},
             "analyse_target": {"alerte": (ALERTE_ECART, ALERTE_CONFORME, ALERTE_VAR_NEGATIVE)}}


def fuel_sensor_des_bornes(rows: list[dict]) -> None:
    """C7 : niveau du Fuel Sensor le jour de chaque borne terrain, pour information seulement (jamais retenu)."""
    blocs = [(r["site_id"], _day(b["date"]), b) for r in rows for b in (r.get("stock_initial_terrain"), r.get("stock_final_terrain")) if b and b.get("date")]
    pts = _snowflake_points({(s, d) for s, d, _ in blocs}) [0] if blocs else {}
    for s, d, b in blocs:
        b["fms_l"] = (pts.get((s, d)) or {}).get("niveau_l")


def fuel_sensor_recent(rows: list[dict], d1: date, d2: date) -> None:
    """Dernier niveau du Fuel Sensor reçu dans la période (faits Snowflake déjà en base), à côté du dernier relevé réel. Information seulement :
    l'addendum v1.2.1 (§ 2) ne l'admet pas comme relevé."""
    from fuel_tracking.models import FuelSiteDailyFacts as F

    blocs = {str(r["site_id"]).upper(): r["dernier_releve"] for r in rows if r.get("dernier_releve") is not None}
    vus = {str(s).upper(): (j, float(v)) for s, j, v in F.objects.filter(site_id__in=list(blocs), fms_level_l__gte=0, date__range=(d1, d2))
           .order_by("site_id", "-date").distinct("site_id").values_list("site_id", "date", "fms_level_l")} if blocs else {}
    for s, b in blocs.items():
        j, v = vus.get(s, (None, None))
        b["fms_date"], b["fms_l"] = j.isoformat() if j else None, v


def enriched_copy(rows: list[dict], seuil: str | None = None, seuil_target: str | None = None,
                  seuil_mensuel: str | None = None) -> list[dict]:
    """Copie des lignes enrichie comme à l'affichage (cache uniquement, aucun appel Snowflake / ENOC) ; lignes d'origine intactes."""
    import copy

    rows = copy.deepcopy(rows)
    enrich(rows, fetch=False, seuil=seuil, seuil_target=seuil_target, seuil_mensuel=seuil_mensuel)
    return rows


def totals(rows: list[dict], enriched: bool = False) -> dict:
    """Totaux de chaque colonne chiffrée sur TOUS les sites du filtre (et non la seule page) : {bloc: {champ: {total, sites}}}.
    Valeurs lues comme à l'affichage, sans aucun appel à Snowflake / ENOC (cache uniquement). Case « n.d. » : non comptée
    (jamais 0) ; `sites` = nombre de sites ayant une valeur. Plusieurs GE sur un site : leurs puissances sont additionnées."""
    if not enriched:
        rows = enriched_copy(rows)
    out: dict = {}
    for bloc, champ, somme in [(b, c, s) for groupe, s in ((TOTAL_FIELDS, True), (MOYENNE_FIELDS, False)) for b, champs in groupe.items() for c in champs]:
        vals = []
        for r in rows:
            v = (r.get(bloc) or {}).get(champ)
            if isinstance(v, list):
                v = sum(x for x in v if x is not None) if any(x is not None for x in v) else None
            if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):   # médianes en Decimal
                vals.append(float(v))
        out.setdefault(bloc, {})[champ] = {"total": round(sum(vals), 2) if vals and somme else None, "sites": len(vals)}
        if NON_ADDITIF.search(f"{bloc}.{champ}"):
            out[bloc][champ]["moyenne"] = round(sum(vals) / len(vals), 4) if vals else None
    for bloc, champs in TOTAL_COUNTS.items():
        for champ in champs:
            n = sum(1 for r in rows if str((r.get(bloc) or {}).get(champ) or "").strip())
            out.setdefault(bloc, {})[champ] = {"total": n, "sites": n, "comptage": True}
    for bloc, champs in TOTAL_OUI.items():
        for champ, (flag, *others) in champs.items():
            vals = [(r.get(bloc) or {}).get(champ) for r in rows]
            out.setdefault(bloc, {})[champ] = {"total": sum(1 for v in vals if v == flag), "sites": sum(1 for v in vals if v in (flag, *others)),
                                               "oui": True, "valeur": flag}
            if len(others) > 1:   # valeurs signalées en plus (ex. « Variation négative »)
                out[bloc][champ]["autres"] = {o: sum(1 for v in vals if v == o) for o in others[1:]}
    from fuel_tracking.services.lecture_tableau import FERMEE

    etats = [x["etat"] for r in rows if (x := r.get("fin_periode") or {}).get("etat")]
    out["fin_periode"] = {"etat": {"total": etats.count(FERMEE), "sites": len(etats), "oui": True, "valeur": "fermée(s)"}}
    cert = [c["statut"] for r in rows if (c := (r.get("analyse_variation") or {}).get("certification") or {}).get("statut")]
    out["analyse_variation"]["certifies"] = {"total": cert.count("CERTIFIE"), "sites": len(cert), "oui": True, "valeur": "certifié(s)"}      # chiffre clé du bloc replié
    return out

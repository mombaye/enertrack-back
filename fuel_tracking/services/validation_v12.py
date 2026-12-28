"""Validation mensuelle des consommations fuel — moteur de la spécification Fuel Manager v1.2 (09/12/2026).

Référence : SN_EnerTrack_Spec_Validation_Conso_Fuel_v1.2 (Energy Desk). Chaque règle porte son identifiant (R-xx), chaque
paramètre son code (PARAM_*), chaque contrôle son code (DQ-xx, MV-xx, HR-xx, SE-xx, LD-xx, CP-xx, RP-xx, PO-xx, BO-xx, FI-xx).

Ce module est PUR : aucune lecture de base, aucun appel réseau. Il reçoit, pour un site et un mois, des entrées déjà lues
(relevés bruts, mouvements bruts, heures par source, charge, modèles de GE, références des mois précédents) et un jeu de
paramètres, et rend un résultat + des drapeaux. Deux appels avec les mêmes entrées et les mêmes paramètres donnent exactement
le même résultat (R-01, test T25). Il ne corrige JAMAIS une donnée brute : il la retient, la rejette ou la signale (§4).

Les adaptateurs qui construisent les entrées depuis ENOC / Snowflake / Base GE sont dans validation_v12_inputs.py.
"""
from __future__ import annotations

import copy
import math
from datetime import date, datetime, timedelta
from statistics import median

# ── §2 Paramètres : valeurs de départ (surchargées par la table config_parameters, jamais en dur ailleurs) ──────────────
DEFAULT_PARAMS: dict = {
    "PARAM_TOL_ABS_L": 50.0,
    "PARAM_TOL_REL": 0.05,
    "PARAM_SURVEILLER_MULT": 2.0,
    "PARAM_U_CPH_HIGH": 0.05,
    "PARAM_U_CPH_LOW": 0.15,
    "PARAM_U_HOURS_SINGLE_P1": 0.05,
    "PARAM_U_HOURS_SINGLE_OTHER": 0.10,
    "PARAM_HOURS_AGREE_ABS_H": 5.0,
    "PARAM_HOURS_AGREE_REL": 0.10,
    "PARAM_CPH_NOLOAD_FRACTION": 0.25,
    "PARAM_TAU_MIN": 0.05,
    "PARAM_TAU_MAX": 1.10,
    "PARAM_AGING_START_Y": 5,
    "PARAM_AGING_RATE_Y": 0.0,
    "PARAM_M1_RATIO_LOW": 0.5,
    "PARAM_M1_RATIO_HIGH": 2.0,
    "PARAM_M1_ABS_L": 200.0,
    "PARAM_INTERVAL_MIN_D": 10,
    "PARAM_INTERVAL_MAX_D": 45,
    "PARAM_START_WINDOW": [-15, 10],
    "PARAM_END_WINDOW": [-15, 1],
    "PARAM_CM_LITRE_TOL_ABS": 20.0,
    "PARAM_CM_LITRE_TOL_REL": 0.03,
    "PARAM_DELIVERY_CHECK_ABS": 20.0,
    "PARAM_DELIVERY_CHECK_REL": 0.05,
    "PARAM_PONCTION_DATE_TOL_D": 1,
    "PARAM_PONCTION_QTY_TOL_REL": 0.05,
    "PARAM_SENSOR_AGREE_ABS_L": 50.0,
    "PARAM_SENSOR_AGREE_REL_CAP": 0.05,
    "PARAM_SENSOR_MAX_GAP_H": 24,
    "PARAM_LOCK_DAY": 3,
    "PARAM_LOCK_TIME": "12:00",
    # Dérogations décidées le 10/12/2026 en attendant le Fuel Manager, limitées aux mois listés (AAAA-MM) :
    #  - charge GE = kWh GE de l'intervalle ÷ heures retenues si les heures DG ON manquent, sinon médiane 5 min (confiance ≤ B) ;
    #  - sonde fiable admise sans relevé manuel des 30 jours précédents (R-12 d non vérifiable, confiance ≤ B).
    "PARAM_DEROGATIONS_MOIS": ["2026-11"],
    "PARAM_KWH_COUVERTURE_MIN": 0.9,
}
PARAM_UNITS = {"PARAM_TOL_ABS_L": "L", "PARAM_HOURS_AGREE_ABS_H": "h", "PARAM_AGING_START_Y": "ans", "PARAM_AGING_RATE_Y": "/an",
               "PARAM_M1_ABS_L": "L", "PARAM_INTERVAL_MIN_D": "j", "PARAM_INTERVAL_MAX_D": "j", "PARAM_START_WINDOW": "j",
               "PARAM_END_WINDOW": "j", "PARAM_CM_LITRE_TOL_ABS": "L", "PARAM_DELIVERY_CHECK_ABS": "L", "PARAM_PONCTION_DATE_TOL_D": "j",
               "PARAM_SENSOR_AGREE_ABS_L": "L", "PARAM_SENSOR_MAX_GAP_H": "h", "PARAM_LOCK_DAY": "J+"}

# Statuts (§3.3)
CONFORME, A_SURVEILLER, A_INSTRUIRE, NON_VALIDABLE, HORS_PERIMETRE = "CONFORME", "A_SURVEILLER", "A_INSTRUIRE", "NON_VALIDABLE", "HORS_PERIMETRE"
BLOQUANT, MAJEUR, INFO = "BLOQUANT", "MAJEUR", "INFO"
METHODES_ADMISES = ("RELEVE_CM", "SONDE", "RELEVE_LITRES")   # R-05
FM, ASSISTANT_FM, OM, EDESK = "Fuel Manager", "Assistant Fuel Manager", "O&M", "Energy Desk"

# Catalogue des drapeaux : gravité, rôle cible, action attendue (R-52 : jamais de nom de personne)
FLAGS = {
    "PE-01": (INFO, EDESK, "Vérifier le changement d'attribut du site en cours de mois"),
    "DQ-01": (BLOQUANT, ASSISTANT_FM, "Saisir un relevé mesuré (cm ou sonde) : un stock calculé n'est pas une mesure"),
    "DQ-02": (MAJEUR, ASSISTANT_FM, "Vérifier le relevé de fin : stock probablement calculé, pas mesuré"),
    "DQ-03": (INFO, ASSISTANT_FM, "Relever la hauteur en cm (cuve à géométrie connue)"),
    "DQ-04": (MAJEUR, ASSISTANT_FM, "Corriger la conversion cm → litres à la source"),
    "DQ-05": (BLOQUANT, ASSISTANT_FM, "Corriger le relevé : hauteur ou litres hors de la cuve"),
    "DQ-06": (BLOQUANT, OM, "Fiabiliser les cotes de la cuve (géométrie ou table de jaugeage)"),
    "DQ-07": (MAJEUR, ASSISTANT_FM, "Vérifier le relevé : même hauteur recopiée alors que le GE a tourné"),
    "DQ-08": (MAJEUR, ASSISTANT_FM, "Deux relevés du même jour incohérents : vérifier le moins fiable"),
    "SE-01": (BLOQUANT, ASSISTANT_FM, "Saisir le relevé manquant dans eNOC"),
    "SE-02": (BLOQUANT, ASSISTANT_FM, "Intervalle entre relevés hors limites : saisir un relevé plus proche de la fin de mois"),
    "MV-01": (MAJEUR, FM, "Clôturer ou annuler la demande eNOC validée"),
    "MV-02": (BLOQUANT, ASSISTANT_FM, "Renseigner la quantité réelle du ticket eNOC clôturé"),
    "MV-03": (MAJEUR, FM, "Vérifier la quantité livrée : écart avec les niveaux avant / après"),
    "MV-04": (MAJEUR, FM, "Hausse de stock sans entrée clôturée : livraison ou ajout non tracé"),
    "MV-05": (MAJEUR, FM, "Livraison supérieure à la place disponible dans la cuve"),
    "MV-06": (MAJEUR, FM, "Doublon de ticket : en annuler un dans eNOC"),
    "MV-07": (INFO, EDESK, "Mouvement proche d'un relevé sans niveaux : vérifier son rattachement"),
    "HR-01": (INFO, EDESK, "Source d'heures rejetée (hors 0–24 h / jour)"),
    "HR-02": (INFO, OM, "Index non monotone sans remise à zéro tracée"),
    "HR-03": (INFO, EDESK, "Heures redresseur ignorées sur un site raccordé au réseau"),
    "HR-04": (INFO, EDESK, "Couverture des données d'heures incomplète"),
    "HR-05": (MAJEUR, OM, "Index carte panel (P1) aberrant : vérifier la carte"),
    "HR-06": (MAJEUR, EDESK, "Sources d'heures discordantes : vérifier sur site"),
    "LD-01": (MAJEUR, EDESK, "Taux de charge hors bornes : vérifier puissance et modèle de GE"),
    "LD-02": (INFO, EDESK, "Pas de mesure de charge : théorique non calculable"),
    "LD-03": (INFO, EDESK, "Charge = kWh GE ÷ heures retenues (heures DG ON absentes) — dérogation du mois"),
    "LD-04": (INFO, EDESK, "Charge = médiane 5 min de la puissance GE (pas une moyenne) — dérogation du mois, confiance ≤ B"),
    "CP-01": (BLOQUANT, EDESK, "Compléter le modèle de GE (GENSET DB, points 50 / 75 / 100 %)"),
    "RP-01": (BLOQUANT, EDESK, "Aucune référence pour le repli M-1 : corriger les heures, la charge ou le modèle"),
    "RP-02": (MAJEUR, EDESK, "Validé par repli deux mois de suite : corriger la cause (heures, charge, modèle)"),
    "PO-01": (MAJEUR, FM, "Ponction non appariée : retrait sans ajout correspondant (ou l'inverse)"),
    "BO-01": (MAJEUR, EDESK, "Écart de bouclage : stock d'ouverture ou mouvement mal daté"),
    "FI-01": (BLOQUANT, EDESK, "Aucune consommation estimable pour la Finance"),
    "R-12": (INFO, EDESK, "Mesure sonde non fiable : relevé manuel utilisé"),
    "TODO_SPEC": (INFO, EDESK, "Cas non couvert par la spécification : à trancher par l'Energy Desk"),
}
# Drapeaux qui ne concernent que la théorique (renvoient au repli M-1, sans rendre le site non validable, R-29 / R-27)
THEO_ONLY = {"CP-01", "LD-02"}
# Drapeaux qui ne plafonnent pas le statut (informatifs, ou portés sur la Finance seulement)
NO_CAP = {"BO-01", "FI-01", "TODO_SPEC"}


def params(overrides: dict | None = None) -> dict:
    """Jeu de paramètres : valeurs de départ + surcharges (table config_parameters)."""
    p = dict(DEFAULT_PARAMS)
    p.update(overrides or {})
    return p


def _r(v, n=3):
    return None if v is None else round(float(v), n)


def _day(v) -> date | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


def _ts(v) -> datetime:
    if isinstance(v, datetime):
        return v.replace(tzinfo=None)
    if isinstance(v, date):
        return datetime.combine(v, datetime.min.time())
    return datetime.fromisoformat(str(v)).replace(tzinfo=None)


def _last_day(m: date) -> date:
    nxt = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
    return nxt - timedelta(days=1)


class Flags(list):
    def add(self, code: str, message: str, objet_ref=None, gravite: str | None = None, **extra):
        g, role, action = FLAGS.get(code, (INFO, EDESK, ""))
        self.append({"code": code, "gravite": gravite or g, "message": message, "objet_ref": objet_ref,
                     "action_attendue": action, "role_cible": role, **extra})

    def has(self, *codes) -> bool:
        return any(f["code"] in codes for f in self)


# ── §5.2 Conversion cm → litres (R-06, R-07) ─────────────────────────────────────────────────────────────────────────
def cyl_horiz_litres(diametre_cm: float, longueur_cm: float, h_cm: float) -> float:
    """R-07 : cylindre horizontal, V(h) = L × [R²·arccos((R−h)/R) − (R−h)·√(2Rh − h²)] / 1000 (litres)."""
    R, L, h = diametre_cm / 2.0, longueur_cm, max(0.0, min(h_cm, diametre_cm))
    return L * (R * R * math.acos((R - h) / R) - (R - h) * math.sqrt(max(0.0, 2 * R * h - h * h))) / 1000.0


def tank_litres(tank: dict, h_cm: float) -> float | None:
    """R-06 : table de jaugeage (interpolation linéaire) sinon géométrie ; None si ni l'une ni l'autre (DQ-06)."""
    table = sorted((float(a), float(b)) for a, b in (tank.get("table_jaugeage") or []))
    if len(table) >= 2:
        if h_cm <= table[0][0]:
            return table[0][1]
        for (h0, v0), (h1, v1) in zip(table, table[1:]):
            if h0 <= h_cm <= h1:
                return v0 + (v1 - v0) * (h_cm - h0) / (h1 - h0) if h1 > h0 else v1
        return table[-1][1]
    g = (tank.get("geometrie") or "").upper()
    d, L, l, H = (tank.get(k) for k in ("diametre_cm", "longueur_cm", "largeur_cm", "hauteur_cm"))
    if g == "CYL_HORIZ" and d and L:
        return cyl_horiz_litres(float(d), float(L), h_cm)
    if g == "CYL_VERT" and d:
        return math.pi * (float(d) / 2) ** 2 * h_cm / 1000.0
    if g == "RECT" and L and l:
        return float(L) * float(l) * h_cm / 1000.0
    return None


def tank_has_geometry(tank: dict) -> bool:
    return tank_litres(tank, 1.0) is not None


def tank_height(tank: dict) -> float | None:
    g = (tank.get("geometrie") or "").upper()
    if g == "CYL_HORIZ":
        return tank.get("diametre_cm")
    return tank.get("hauteur_cm")


# ── S2 / S3 : qualité des relevés et sélection début / fin (§5) ─────────────────────────────────────────────────────
SOURCE_RANK = {"SONDE": 3, "TECHNICIEN": 2, "GARDIEN": 1}


def admit_readings(tank: dict, readings: list[dict], p: dict, flags: Flags, ge_hours_positive: bool) -> list[dict]:
    """Relevés admis d'une cuve, chacun avec ses litres retenus (`litres`), sa méthode et son rang de fiabilité.
    R-05, DQ-01 à DQ-08, R-12 (sonde : le champ `sonde_fiable` est calculé par l'adaptateur)."""
    out, sondes_ko = [], []
    cap = tank.get("capacite_l")
    H = tank_height(tank)
    for rd in sorted(readings, key=lambda x: _ts(x["ts"])):
        ref = rd.get("reading_id")
        m = (rd.get("methode") or "INCONNU").upper()
        if m not in METHODES_ADMISES:
            flags.add("DQ-01", f"Relevé {ref} du {_day(rd['ts']):%d/%m} : méthode {m}, exclu (R-05).", ref, tank_id=tank.get("tank_id"),
                      exclu=True)
            continue
        if m == "SONDE" and not rd.get("sonde_fiable"):
            sondes_ko.append(rd)
            continue
        if rd.get("conversion_impossible"):
            flags.add("DQ-06", f"Relevé {ref} du {_day(rd['ts']):%d/%m} en cm : cuve sans géométrie exploitable, aucune conversion.", ref,
                      exclu=True)
            continue
        h = rd.get("hauteur_cm")
        decl = rd.get("litres_declares")
        # capacité inconnue : plafond physique STOCK_MAX_L (règle du 10/12/2026, ex. 111 311 L saisis sur ZIG_0568)
        if (h is not None and (h < 0 or (H and h > H))) or (decl is not None and (decl < 0 or (cap and decl > cap)
                                                                                  or (not cap and decl > STOCK_MAX_L))):
            flags.add("DQ-05", f"Relevé {ref} du {_day(rd['ts']):%d/%m} hors de la cuve (h={h} cm, {decl} L, "
                               + (f"capacité {cap} L)." if cap else f"capacité inconnue, plafond {STOCK_MAX_L:g} L)."), ref, exclu=True)
            continue
        litres = None
        if m == "RELEVE_CM" or (h is not None and m != "SONDE"):
            calc = tank_litres(tank, float(h)) if h is not None else None
            if calc is None:
                if decl is None:
                    flags.add("DQ-06", f"Relevé {ref} en cm sur une cuve sans géométrie ni table de jaugeage : inexploitable.", ref,
                              exclu=True)
                    continue
                litres = float(decl)
            else:
                litres = calc
                if decl is not None and abs(float(decl) - calc) > max(p["PARAM_CM_LITRE_TOL_ABS"], p["PARAM_CM_LITRE_TOL_REL"] * calc):
                    flags.add("DQ-04", f"Relevé {ref} : {decl:g} L déclarés, {calc:.1f} L recalculés depuis {h:g} cm — litres recalculés utilisés.", ref)
        else:
            litres = float(decl) if decl is not None else None
            if litres is None:
                flags.add("DQ-01", f"Relevé {ref} sans litres ni hauteur : exclu.", ref, exclu=True)
                continue
            if m == "RELEVE_LITRES" and tank_has_geometry(tank):
                flags.add("DQ-03", f"Relevé {ref} en litres sans cm sur une cuve à géométrie connue.", ref)
        out.append({**rd, "methode": m, "litres": litres, "rang": SOURCE_RANK.get((rd.get("role") or "").upper(), 1 if m != "SONDE" else 3)})
    if sondes_ko:
        last = max(sondes_ko, key=lambda x: _ts(x["ts"]))
        flags.add("R-12", f"{len(sondes_ko)} mesure(s) sonde non fiable(s) du {_day(sondes_ko[0]['ts']):%d/%m} au {_day(last['ts']):%d/%m} : "
                          f"relevé manuel utilisé (dernier motif : {last.get('sonde_motif') or 'critères R-12'}).", last.get("reading_id"))
    # DQ-07 : même hauteur ≥ 3 relevés consécutifs alors que le GE tourne
    if ge_hours_positive:
        run = []
        for rd in out:
            h = rd.get("hauteur_cm")
            if h is not None and run and run[-1].get("hauteur_cm") == h:
                run.append(rd)
            else:
                run = [rd] if h is not None else []
            if len(run) == 3:
                flags.add("DQ-07", f"Même hauteur {h:g} cm sur 3 relevés consécutifs alors que le GE a tourné.", rd.get("reading_id"))
                for x in run:
                    x["fige"] = True
    return out


def _one_per_day(readings: list[dict], movements: list[dict], p: dict, flags: Flags, tol_l: float) -> dict:
    """Un relevé par jour (DQ-08) : deux relevés du même jour écartés de plus de la tolérance sans mouvement entre eux → le plus
    fiable (sonde validée > technicien > gardien) est retenu, écart signalé ; sinon le plus tardif."""
    by_day: dict = {}
    for rd in readings:
        by_day.setdefault(_day(rd["ts"]), []).append(rd)
    keep = {}
    for d, lst in by_day.items():
        lst = sorted(lst, key=lambda x: _ts(x["ts"]))
        if len(lst) > 1:
            lo, hi = lst[0], lst[-1]
            moved = any(_ts(lo["ts"]) < _ts(m["ts"]) <= _ts(hi["ts"]) for m in movements)
            if not moved and abs(hi["litres"] - lo["litres"]) > tol_l:
                best = max(lst, key=lambda x: (x["rang"], _ts(x["ts"])))
                flags.add("DQ-08", f"Deux relevés le {d:%d/%m} ({lo['litres']:.0f} L / {hi['litres']:.0f} L) sans mouvement : "
                                   f"retenu {best['litres']:.0f} L (source la plus fiable).", best.get("reading_id"))
                keep[d] = best
                continue
        keep[d] = lst[-1]
    return keep


def select_reading(per_day: dict, target: date, window: list, inside_before: bool) -> dict | None:
    """R-08 : relevé admis le plus proche de `target` dans [target + window[0] ; target + window[1]] ; à distance égale, celui
    à l'intérieur du mois (`inside_before` : pour la fin, le jour avant ; pour le début, le jour après)."""
    a, b = int(window[0]), int(window[1])
    cands = [(d, rd) for d, rd in per_day.items() if a <= (d - target).days <= b]
    if not cands:
        return None

    def key(x):
        k = (x[0] - target).days
        outside = (k > 0) if inside_before else (k < 0)
        return (abs(k), outside)
    return min(cands, key=key)[1]


# ── S4 : variation de stock (§6) ─────────────────────────────────────────────────────────────────────────────────────
IN_TYPES, OUT_TYPES = ("LIVRAISON", "AJOUT"), ("RETRAIT", "VOL", "PERTE")


def admit_movements(movements: list[dict], t0: datetime, t1: datetime, tanks: dict, p: dict, flags: Flags,
                    readings: list[dict] | None = None) -> tuple[list[dict], list[dict]]:
    """Mouvements admis dans ]t0 ; t1] (R-14) + mouvements en attente (MV-01). R-15 : ticket clôturé avec quantité réelle > 0,
    jamais la quantité approuvée. MV-02, MV-03, MV-05, MV-06, MV-07. VOL / PERTE : déclarations (R-17)."""
    admitted, pending, seen = [], [], {}
    for m in sorted(movements, key=lambda x: _ts(x["ts"])):
        ts = _ts(m["ts"])
        typ = (m.get("type") or "").upper()
        ref = m.get("ticket") or m.get("movement_id")
        statut = (m.get("statut") or "").upper()
        if typ in ("VOL", "PERTE"):
            milieu = t0 + (t1 - t0) / 2   # perte déclarée pour un mois (ENOC PER-…) : celui que couvre l'intervalle de relevés
            if (milieu.year, milieu.month) == (ts.year, ts.month) if m.get("mois_entier") else t0 < ts <= t1:
                admitted.append({**m, "qte": float(m.get("qte_reelle_l") or m.get("qte_l") or 0)})
            continue
        if not (t0 < ts <= t1):
            near = readings and any(abs((ts - _ts(r["ts"])).total_seconds()) < 86400 for r in readings)
            if near and m.get("niveau_avant_cm") is None and statut == "CLOTURE" and ts.date() in (t0.date(), t1.date()):
                flags.add("MV-07", f"Ticket {ref} du {ts:%d/%m %H:%M} hors intervalle, à moins d'un jour d'un relevé, sans niveaux.", ref)
            continue
        if statut == "VALIDEE":
            flags.add("MV-01", f"Demande eNOC {ref} ({typ}, {m.get('qte_approuvee_l') or 0:g} L) validée non clôturée : exclue de la variation.", ref)
            pending.append(m)
            continue
        if statut != "CLOTURE":
            continue
        q = m.get("qte_reelle_l")
        if q is None or float(q) <= 0:
            flags.add("MV-02", f"Ticket {ref} clôturé sans quantité réelle : exclu.", ref)
            continue
        q = float(q)
        key = (typ, ts.date(), round(q, 1))
        if key in seen:
            flags.add("MV-06", f"Doublon : tickets {seen[key]} et {ref} ({typ}, {q:g} L, {ts:%d/%m}) — compté une fois.", ref)
            continue
        seen[key] = ref
        tank = tanks.get(m.get("tank_id")) or (next(iter(tanks.values())) if len(tanks) == 1 else None)
        av, ap = m.get("niveau_avant_cm"), m.get("niveau_apres_cm")
        if tank and av is not None and ap is not None and typ in IN_TYPES:
            va, vp = tank_litres(tank, float(av)), tank_litres(tank, float(ap))
            if va is not None and vp is not None and abs((vp - va) - q) > max(p["PARAM_DELIVERY_CHECK_ABS"], p["PARAM_DELIVERY_CHECK_REL"] * q):
                flags.add("MV-03", f"Ticket {ref} : {q:g} L livrés, niveaux avant/après = {vp - va:.0f} L.", ref)
            if va is not None and tank.get("capacite_l") and q > float(tank["capacite_l"]) - va + 1e-6:
                flags.add("MV-05", f"Ticket {ref} : {q:g} L livrés pour {float(tank['capacite_l']) - va:.0f} L de place disponible.", ref)
        la, lp = m.get("niveau_avant_l"), m.get("niveau_apres_l")
        if (av is None or ap is None) and la is not None and lp is not None and typ in IN_TYPES:
            if abs((float(lp) - float(la)) - q) > max(p["PARAM_DELIVERY_CHECK_ABS"], p["PARAM_DELIVERY_CHECK_REL"] * q):
                flags.add("MV-03", f"Ticket {ref} : {q:g} L livrés, niveaux avant/après = {float(lp) - float(la):.0f} L.", ref)
            if tank and tank.get("capacite_l") and q > float(tank["capacite_l"]) - float(la) + 1e-6:
                flags.add("MV-05", f"Ticket {ref} : {q:g} L livrés pour {float(tank['capacite_l']) - float(la):.0f} L de place disponible.", ref)
        admitted.append({**m, "qte": q})
    return admitted, pending


def sum_moves(moves: list[dict]) -> dict:
    out = {"LIVRAISON": 0.0, "AJOUT": 0.0, "RETRAIT": 0.0, "VOL": 0.0, "PERTE": 0.0}
    for m in moves:
        t = (m.get("type") or "").upper()
        if t in out:
            out[t] += float(m.get("qte") or 0)
    return out


def check_unexplained_rises(series: list[dict], moves: list[dict], tol_l: float, flags: Flags):
    """MV-04 : hausse de stock entre deux relevés consécutifs > tolérance sans mouvement entrant clôturé entre les deux."""
    for a, b in zip(series, series[1:]):
        rise = b["litres"] - a["litres"]
        if rise > tol_l and not any(_ts(a["ts"]) < _ts(m["ts"]) <= _ts(b["ts"]) and (m.get("type") or "").upper() in IN_TYPES
                                    for m in moves):
            flags.add("MV-04", f"Hausse de {rise:.0f} L entre le {_day(a['ts']):%d/%m} et le {_day(b['ts']):%d/%m} sans entrée clôturée.",
                      b.get("reading_id"))


# ── S5 : heures de marche, contrôle croisé (§7.1) ────────────────────────────────────────────────────────────────────
HOUR_SOURCES = ("P1_PANEL", "P2_REDRESSEUR", "P3_DG_ON", "P4_TERRAIN")


def _hours_of(src: dict) -> float | None:
    if src.get("heures") is not None:
        return float(src["heures"])
    a, b = src.get("index_debut_h"), src.get("index_fin_h")
    return None if a is None or b is None else float(b) - float(a)


def select_hours(sources: dict, jours: int, grid_connected: bool, p: dict, flags: Flags, genset_id=None) -> dict:
    """R-20 à R-25. sources = {"P1_PANEL": {"heures" | "index_debut_h"/"index_fin_h", "couverture", "remise_a_zero"}, ...}.
    Retourne heures_min, heures_max, sources (valeurs de chaque source), retenues, regle (1 à 6)."""
    valid, detail, cover = {}, {}, {}
    for k in HOUR_SOURCES:
        s = sources.get(k)
        if not s:
            continue
        h = _hours_of(s)
        detail[k] = _r(h, 2)
        if h is None:
            continue
        if k == "P2_REDRESSEUR" and grid_connected:
            flags.add("HR-03", f"GE {genset_id} : heures redresseur ({h:.0f} h) ignorées, site raccordé au réseau.", genset_id)
            continue
        a, b = s.get("index_debut_h"), s.get("index_fin_h")
        if a is not None and b is not None and float(b) < float(a) and not s.get("remise_a_zero"):
            flags.add("HR-02", f"GE {genset_id} : index {k} non monotone ({float(a):g} → {float(b):g} h) : source rejetée.", genset_id)
            continue
        if h < 0 or h > 24 * jours:
            flags.add("HR-01", f"GE {genset_id} : {k} = {h:.0f} h sur {jours} j : source rejetée.", genset_id)
            continue
        c = s.get("couverture")
        if c is not None and c < 0.5:
            flags.add("HR-04", f"GE {genset_id} : {k} couverture {c:.0%} < 50 % : source rejetée.", genset_id)
            continue
        if c is not None and c < 0.9:
            flags.add("HR-04", f"GE {genset_id} : {k} couverture {c:.0%} < 90 % : incertitude doublée.", genset_id)
        valid[k], cover[k] = h, (2.0 if c is not None and c < 0.9 else 1.0)

    top = max(valid.values(), default=0)
    if top > 24:
        for k in [k for k, h in valid.items() if h == 0]:
            flags.add("HR-04", f"GE {genset_id} : {k} = 0 h sur tout l'intervalle alors qu'une autre source compte {top:.0f} h : "
                               "source non remontée, écartée.", genset_id)
            del valid[k]
            cover.pop(k, None)

    def agree(x, y):
        return abs(x - y) <= max(p["PARAM_HOURS_AGREE_ABS_H"], p["PARAM_HOURS_AGREE_REL"] * max(x, y))

    res = {"sources": detail, "retenues": [], "regle": 6, "heures_min": None, "heures_max": None}
    if not valid:
        return res
    order = [k for k in HOUR_SOURCES if k in valid]
    primary = "P1_PANEL" if "P1_PANEL" in valid else order[0]
    others = [k for k in order if k != primary]
    single_u = p["PARAM_U_HOURS_SINGLE_P1"] if primary == "P1_PANEL" else p["PARAM_U_HOURS_SINGLE_OTHER"]
    with_primary = [k for k in others if agree(valid[primary], valid[k])]
    if with_primary:
        keep = [primary] + with_primary
        regle = 1 if primary == "P1_PANEL" else 5
    elif not others:
        u = single_u * cover[primary]
        h = valid[primary]
        res.update(heures_min=_r(h * (1 - u), 3), heures_max=_r(h * (1 + u), 3), retenues=[primary],
                   regle=2 if primary == "P1_PANEL" else 5, source_unique=True)
        return res
    else:
        pairs = [(a, b) for i, a in enumerate(others) for b in others[i + 1:] if agree(valid[a], valid[b])]
        if pairs:
            keep = sorted({x for pr in pairs for x in pr}, key=HOUR_SOURCES.index)
            flags.add("HR-05", f"GE {genset_id} : {primary} ({valid[primary]:.0f} h) en désaccord avec "
                               + " et ".join(f"{k} ({valid[k]:.0f} h)" for k in keep) + " qui concordent : sources concordantes retenues.",
                      genset_id)
            regle = 3
        else:
            keep = order
            flags.add("HR-06", f"GE {genset_id} : sources d'heures discordantes ("
                               + ", ".join(f"{k} {valid[k]:.0f} h" for k in order) + ").", genset_id)
            regle = 4
    hs = [valid[k] for k in keep]
    res.update(heures_min=_r(min(hs), 3), heures_max=_r(max(hs), 3), retenues=keep, regle=regle, source_unique=False)
    return res


# ── S6 : taux de charge, CPH, théorique en bande (§7.2 à §7.5) ──────────────────────────────────────────────────────
def cph_at(model: dict, tau: float, p: dict) -> tuple[float | None, str | None]:
    """R-28 : τ ≥ 0,50 → courbe quadratique ; τ < 0,50 → droite des points 50 % / 75 %, plancher fraction × cph_100."""
    c50, c75, c100 = (model.get(k) for k in ("cph_50", "cph_75", "cph_100"))
    a, b, c = (model.get(k) for k in ("coef_a", "coef_b", "coef_c"))
    if tau >= 0.5:
        if None in (a, b, c):
            return None, None
        return float(a) * tau * tau + float(b) * tau + float(c), "QUAD"
    if None in (c50, c75, c100):
        return None, None
    v = float(c50) + (tau - 0.5) * (float(c75) - float(c50)) / 0.25
    floor = p["PARAM_CPH_NOLOAD_FRACTION"] * float(c100)
    return (floor, "PLANCHER") if v < floor else (v, "AFFINE")


def hours_from_daily(ge: dict, d0: date, d1: date, c0=None, c1=None) -> dict:
    """Sources d'heures P1 à P4 et puissance moyenne GE en marche sur ]d0 ; d1] depuis les faits journaliers du site
    (ge["journalier"] = {jour ISO: {index_h, index_fige, dg_on_h, kwh, rect_h, rect_slots}}) et les compteurs terrain des
    relevés retenus (c0, c1). Aucune valeur n'est inventée : jour absent = trou de couverture (HR-04)."""
    J = ge.get("journalier") or {}
    nj = (d1 - d0).days
    days = [(d0 + timedelta(days=i)).isoformat() for i in range(1, nj + 1)]
    out: dict = {}
    i0, i1 = (J.get(d0.isoformat()) or {}), (J.get(d1.isoformat()) or {})
    if i0.get("index_h") is not None and i1.get("index_h") is not None and not i0.get("index_fige") and not i1.get("index_fige"):
        out["P1_PANEL"] = {"index_debut_h": i0["index_h"], "index_fin_h": i1["index_h"], "couverture": 1.0}
    dg = [J[d]["dg_on_h"] for d in days if (J.get(d) or {}).get("dg_on_h") is not None]
    if dg and nj:
        out["P3_DG_ON"] = {"heures": sum(dg), "couverture": len(dg) / nj}
    rh = [(J[d]["rect_h"], J[d].get("rect_slots") or 0) for d in days if (J.get(d) or {}).get("rect_h") is not None]
    if rh and nj:
        out["P2_REDRESSEUR"] = {"heures": sum(h for h, _ in rh), "couverture": min(1.0, sum(n for _, n in rh) / (288 * nj))}
    if c0 is not None and c1 is not None:
        out["P4_TERRAIN"] = {"index_debut_h": c0, "index_fin_h": c1, "couverture": 1.0}
    kwh_days = [J[d]["kwh"] for d in days if (J.get(d) or {}).get("kwh") is not None]
    ge5 = [J[d]["ge5_median_kw"] for d in days if (J.get(d) or {}).get("ge5_median_kw") is not None]
    kwh = [(J[d]["kwh"], J[d]["dg_on_h"]) for d in days
           if (J.get(d) or {}).get("kwh") is not None and 0 < ((J.get(d) or {}).get("dg_on_h") or 0) <= 24]
    pmoy = sum(k for k, _ in kwh) / sum(h for _, h in kwh) if kwh else None
    return {"heures": out, "p_moy_kw": pmoy, "p_moy_jours": len(kwh),
            "kwh_total": sum(kwh_days) if kwh_days else None, "kwh_couverture": len(kwh_days) / nj if nj else None,
            "ge5_jours_kw": ge5,
            "index_fige": bool(i0.get("index_fige") or i1.get("index_fige"))}


STOCK_MAX_L = 20000.0   # = stock_initial_sources.STOCK_MAX_L : plafond d'un relevé si la capacité de la cuve est inconnue
GE5_MAX_KW = 1000.0   # = stock_initial_sources.GE5_MAX_KW (sentinelle du panel)


def derogation(mois, p: dict) -> bool:
    return mois is not None and _day(mois).strftime("%Y-%m") in (p.get("PARAM_DEROGATIONS_MOIS") or [])


def theo_genset(ge: dict, jours: int, p: dict, flags: Flags, mois: date | None = None) -> dict:
    """Heures (R-20 à R-25), τ (R-26, R-27), CPH (R-28, R-29, R-29b), THEO basse / centrale / haute (§7.4) pour un GE."""
    gid = ge.get("genset_id")
    if ge.get("theo_impossible"):
        flags.add("TODO_SPEC", f"GE {gid} : {ge['theo_impossible']}", gid)
        return {"genset_id": gid, "heures": {"sources": {}, "retenues": [], "regle": 6, "heures_min": None, "heures_max": None},
                "tau": None, "cph": None, "cph_methode": None, "theo": None}
    hrs = select_hours(ge.get("heures") or {}, jours, bool(ge.get("grid_connected")), p, flags, gid)
    out = {"genset_id": gid, "heures": hrs, "tau": None, "cph": None, "cph_methode": None, "theo": None}
    if ge.get("heures_exactes") is not None:   # heures déjà arbitrées (tests T13, T14, T22) : sans incertitude d'heures
        h = float(ge["heures_exactes"])
        hrs.update(heures_min=h, heures_max=h, regle=hrs.get("regle") or 1, retenues=hrs.get("retenues") or ["EXACTES"])
    if hrs["heures_min"] is None:
        return out
    model = ge.get("model") or {}
    if not model or model.get("cph_50") is None or model.get("cph_75") is None or model.get("cph_100") is None:
        flags.add("CP-01", f"GE {gid} : modèle {model.get('modele') or 'inconnu'} absent de GENSET DB ou points 50/75/100 % manquants.", gid)
        return out
    pmoy = ge.get("p_moy_kw")
    zero = []
    if pmoy is not None and float(pmoy) <= 0 and (hrs["heures_max"] or 0) > 0:
        # 0 kW alors que le GE a tourné : valeur par défaut de la source, pas une mesure (absent ≠ 0) — jamais bornée à τ_min
        zero.append(f"puissance mesurée {float(pmoy):g} kW")
        pmoy = None
    charge = "KWH_DG_ON" if pmoy is not None else None
    if pmoy is None and derogation(mois, p):
        hc = (hrs["heures_min"] + hrs["heures_max"]) / 2
        if ge.get("kwh_total") is not None and ge["kwh_total"] <= 0 and hc > 0:
            zero.append(f"{ge['kwh_total']:g} kWh GE sur l'intervalle")
        if ge.get("kwh_total") is not None and ge["kwh_total"] > 0 and (ge.get("kwh_couverture") or 0) >= p["PARAM_KWH_COUVERTURE_MIN"] and hc > 0:
            pmoy, charge = ge["kwh_total"] / hc, "KWH_HEURES_RETENUES"
            flags.add("LD-03", f"GE {gid} : charge {pmoy:.2f} kW = {ge['kwh_total']:.0f} kWh ÷ {hc:.0f} h retenues (heures DG ON absentes).", gid)
        else:
            # Même filtre que la méthode 5 min du Suivi Conso (décision du 05/12/2026) : médiane du jour > 105 % × kVA × 0,8
            # (ou > GE5_MAX_KW, sentinelle du panel) ou ≤ 0 = valeur impossible, jour écarté.
            kva_ = model.get("kva") or ge.get("kva_nominal")
            cap = min(GE5_MAX_KW, 1.05 * float(kva_) * 0.8) if kva_ else GE5_MAX_KW
            vals = ge.get("ge5_jours_kw") or ([ge["ge5_median_kw"]] if ge.get("ge5_median_kw") is not None else [])
            okv = [float(v) for v in vals if 0 < float(v) <= cap]
            if okv:
                pmoy, charge = median(okv), "GE5_MEDIANE"
                flags.add("LD-04", f"GE {gid} : charge {pmoy:.2f} kW = médiane 5 min de la puissance GE sur {len(okv)} j "
                                   f"(kWh insuffisants){f' ; {len(vals) - len(okv)} j impossibles écartés (> {cap:.1f} kW)' if len(okv) < len(vals) else ''}.", gid)
            elif vals:
                zero.append(f"puissance 5 min impossible sur les {len(vals)} j (> {cap:.1f} kW = 105 % du GE)")
    out["charge_methode"] = charge
    kva, cos = model.get("kva") or ge.get("kva_nominal"), ge.get("cos_phi") or model.get("cos_phi") or 0.8
    if pmoy is None or not kva:
        flags.add("LD-02", f"GE {gid} : pas de mesure de charge GE en marche"
                           + (f" ({' ; '.join(zero)} alors que le GE a tourné {hrs['heures_max']:.0f} h : valeur non mesurée)" if zero else "")
                           + ".", gid)
        return out
    tau = float(pmoy) / (float(kva) * float(cos))
    if tau < p["PARAM_TAU_MIN"] or tau > p["PARAM_TAU_MAX"]:
        flags.add("LD-01", f"GE {gid} : taux de charge {tau:.2f} hors [{p['PARAM_TAU_MIN']} ; {p['PARAM_TAU_MAX']}] : borné.", gid)
        tau = min(max(tau, p["PARAM_TAU_MIN"]), p["PARAM_TAU_MAX"])
    cph, meth = cph_at(model, tau, p)
    if cph is None:
        flags.add("CP-01", f"GE {gid} : courbe GENSET DB incomplète pour τ = {tau:.2f}.", gid)
        return out
    age = None
    if ge.get("date_mise_service") and mois:
        age = (_last_day(mois) - _day(ge["date_mise_service"])).days / 365.25
        cph *= 1 + p["PARAM_AGING_RATE_Y"] * max(0.0, age - p["PARAM_AGING_START_Y"])
    u = p["PARAM_U_CPH_HIGH"] if tau >= 0.5 else p["PARAM_U_CPH_LOW"]
    hmin, hmax = hrs["heures_min"], hrs["heures_max"]
    out.update(tau=_r(tau, 4), cph=_r(cph, 4), cph_methode=meth, u_cph=u, age_ans=_r(age, 1),
               theo={"basse": hmin * cph * (1 - u), "centrale": (hmin + hmax) / 2 * cph, "haute": hmax * cph * (1 + u)})
    return out


# ── S7 : verdict (§8) ───────────────────────────────────────────────────────────────────────────────────────────────
def verdict(vs: float, basse: float, centrale: float, haute: float, p: dict) -> dict:
    """R-30 à R-33 : tolérance sur THEO centrale, trois statuts, sens de l'écart, écart hors bande conforme."""
    tol = max(p["PARAM_TOL_ABS_L"], p["PARAM_TOL_REL"] * centrale)
    lo, hi = basse - tol, haute + tol
    k = p["PARAM_SURVEILLER_MULT"]
    if lo <= vs <= hi:
        statut, sens, hors = CONFORME, "NUL", 0.0
    else:
        sens = "SUR" if vs > hi else "SOUS"
        hors = vs - hi if vs > hi else lo - vs
        statut = A_SURVEILLER if basse - k * tol <= vs <= haute + k * tol else A_INSTRUIRE
    return {"tolerance_l": _r(tol), "bande_conforme": [_r(lo), _r(hi)], "statut": statut, "sens_ecart": sens,
            "ecart_hors_bande_l": _r(hors)}


SENS_TXT = {"SUR": "du carburant est sorti sans être expliqué par le GE : vol non déclaré, stock de fin sous-estimé, livraison "
                   "surestimée ou retrait non tracé",
            "SOUS": "la cuve a moins baissé que ne l'exigent les heures : livraison ou ajout non tracé, stock de fin surestimé "
                    "(souvent calculé), heures surestimées ou CPH trop haut"}


def cap_status(statut: str, flags: Flags) -> str:
    """R-34 (+ R-41, R-38, HR-06, LD-01, DQ-02) : BLOQUANT → NON_VALIDABLE ; MAJEUR → au mieux A_SURVEILLER."""
    # Relevé exclu (DQ-01, DQ-05, DQ-06) : son effet est l'exclusion ; s'il manque alors un relevé de début ou de fin, SE-01
    # (BLOQUANT) rend le site non validable. Interprétation de R-34 à confirmer par le Fuel Manager.
    codes = [f for f in flags if f["code"] not in NO_CAP and f["code"] not in THEO_ONLY and not f.get("exclu")]
    if any(f["gravite"] == BLOQUANT for f in codes):
        return NON_VALIDABLE
    if statut == CONFORME and any(f["gravite"] == MAJEUR for f in codes):
        return A_SURVEILLER
    return statut


# ── S8 : repli M-1 (§9) ─────────────────────────────────────────────────────────────────────────────────────────────
def repli_m1(vs: float, jours: int, refs: list[dict], p: dict, flags: Flags) -> dict:
    """R-35 à R-38. refs = mois M-1..M-3 : {"mois", "statut", "methode_reference", "vs_l", "jours", "valide"}."""
    rates = [float(x["vs_l"]) / float(x["jours"]) for x in refs
             if x.get("statut") == CONFORME and x.get("methode_reference") == "THEORIQUE" and x.get("vs_l") is not None and x.get("jours")]
    if not rates:
        flags.add("RP-01", "Aucun mois de référence CONFORME par la théorique sur M-1 à M-3.")
        return {"statut": NON_VALIDABLE, "methode_reference": "AUCUNE", "r_ref": None}
    r_ref = median(rates)
    attendu = r_ref * jours
    ecart = abs(vs - attendu)
    ratio = (vs / jours) / r_ref if r_ref >= 1 else None
    if ratio is not None and p["PARAM_M1_RATIO_LOW"] <= ratio <= p["PARAM_M1_RATIO_HIGH"]:
        statut = CONFORME
    elif ecart <= p["PARAM_M1_ABS_L"]:
        statut = CONFORME
    else:
        statut = A_INSTRUIRE
    prev = next((x for x in sorted(refs, key=lambda x: str(x.get("mois")), reverse=True)), None)
    if statut == CONFORME and prev and prev.get("methode_reference") == "REPLI_M1" and prev.get("valide"):
        flags.add("RP-02", "Site validé par repli M-1 deux mois de suite.")
    return {"statut": statut, "methode_reference": "REPLI_M1", "r_ref": _r(r_ref, 4), "ratio": _r(ratio, 4), "ecart_abs_l": _r(ecart),
            "hypotheses": "dysfonctionnement de l'automatisme du GE, hausse de charge, coupure réseau prolongée (site grid)"}


# ── S9 : prorata, projection, bouclage (§11) ────────────────────────────────────────────────────────────────────────
def project_end_of_month(stock_fin: float, d_fin: date, D: date, conso_jour: float, moves_between: list[dict]) -> float:
    """R-46 : stock de fin de mois projeté depuis le relevé de fin (mouvements entre le relevé et la fin du mois inclus)."""
    s = sum_moves(moves_between)
    ent, sor = s["LIVRAISON"] + s["AJOUT"], s["RETRAIT"] + s["VOL"] + s["PERTE"]
    if d_fin <= D:
        return stock_fin + ent - sor - conso_jour * (D - d_fin).days
    return stock_fin - ent + sor + conso_jour * (d_fin - D).days


def project_start_of_month(stock_debut: float, d_debut: date, first: date, conso_jour: float, moves_between: list[dict]) -> float:
    """R-45 premier mois : stock projeté au 1er (veille du 1er à 24 h) depuis le relevé de début."""
    s = sum_moves(moves_between)
    ent, sor = s["LIVRAISON"] + s["AJOUT"], s["RETRAIT"] + s["VOL"] + s["PERTE"]
    eve = first - timedelta(days=1)
    if d_debut <= eve:
        return stock_debut + ent - sor - conso_jour * (eve - d_debut).days
    return stock_debut - ent + sor + conso_jour * (d_debut - eve).days


WEAK_METHODES = ("RELEVE_LITRES", "RELEVE_CM_CUVE_NON_VALIDEE", "SONDE_SANS_CONCORDANCE")


def confidence(stocks_methodes: list[str], hours: list[dict], taus: list, majeurs: bool, repli: bool, force: bool,
               charges: list | None = None) -> str:
    """§11.4 : A / B / C (+ dérogations : sonde sans concordance R-12 d, charge en médiane 5 min = faiblesses)."""
    if repli or force:
        return "C"
    weak = 0
    if any(m in WEAK_METHODES for m in stocks_methodes):
        weak += 1
    if any(c == "GE5_MEDIANE" for c in charges or []):
        weak += 1
    if any(h.get("source_unique") or h.get("regle") in (2, 5) for h in hours):
        weak += 1
    if any(t is not None and t < 0.5 for t in taus):
        weak += 1
    if majeurs:
        weak += 1
    return "A" if weak == 0 else "B" if weak == 1 else "C"


# ── Pipeline complet d'un site pour un mois (§4) ────────────────────────────────────────────────────────────────────
def evaluate_site(inp: dict, p: dict | None = None) -> dict:
    """S1 à S10 pour un site et un mois. Entrées (toutes déjà lues, jamais modifiées) :
      mois (1er du mois), site_id, perimetre {parc_esco, avec_ge, facture, fuel_gere, est_hub},
      cuves [{tank_id, geometrie, diametre_cm, longueur_cm, largeur_cm, hauteur_cm, capacite_l, table_jaugeage, releves: [...]}],
      mouvements [{movement_id, ticket, type, ts, statut CLOTURE|VALIDEE|..., qte_reelle_l, qte_approuvee_l, tank_id,
                   niveau_avant_cm, niveau_apres_cm, site_contrepartie_id, apparie}],
      gensets [{genset_id, model, heures {P1_PANEL…}, p_moy_kw, grid_connected, date_mise_service, heures_exactes}],
      references_m1 [...], sd_publie_l (stock de fin de mois publié en M-1), force {...}.
    """
    p = params(p)
    inp = copy.deepcopy(inp)   # entrées jamais modifiées (instantané R-01)
    flags = Flags()
    for f in inp.get("flags_entree") or []:
        flags.add(f["code"], f["message"], f.get("objet_ref"))
    mois = _day(inp["mois"])
    first, D = date(mois.year, mois.month, 1), _last_day(mois)
    jours_mois = (D - first).days + 1
    res: dict = {"site_id": inp.get("site_id"), "mois": first.isoformat(), "flags": flags, "statut": None,
                 "methode_reference": "AUCUNE", "confiance": None}
    per = inp.get("perimetre") or {}
    # S1 — périmètre (R-03)
    if per and not (per.get("parc_esco", True) and per.get("avec_ge", True) and per.get("facture", True) and per.get("fuel_gere", True)):
        res.update(statut=HORS_PERIMETRE, motif="R-03 : hors périmètre (ESCO, GE, facturé, fuel géré)")
        return res
    for chg in per.get("changements") or []:
        flags.add("PE-01", f"Changement d'attribut en cours de mois : {chg}.")
    gensets = inp.get("gensets") or []
    ge_positive = any((_hours_of(s) or 0) > 0 for g in gensets for s in (g.get("heures") or {}).values()) \
        or any((g.get("heures_exactes") or 0) > 0 for g in gensets) \
        or any((v.get("dg_on_h") or 0) > 0 for g in gensets for v in (g.get("journalier") or {}).values())
    tanks = {t["tank_id"]: t for t in inp.get("cuves") or []}
    moves_all = inp.get("mouvements") or []
    # S2 / S3 — relevés admis et sélection (R-05 à R-13)
    sel = {}
    for tid, t in tanks.items():
        adm = admit_readings(t, t.get("releves") or [], p, flags, ge_positive)
        per_day = _one_per_day(adm, moves_all, p, flags, p["PARAM_TOL_ABS_L"])
        s0 = select_reading(per_day, first, p["PARAM_START_WINDOW"], inside_before=False)
        s1 = select_reading(per_day, D, p["PARAM_END_WINDOW"], inside_before=True)
        if s0 is None or s1 is None:
            flags.add("SE-01", f"Relevé {'de début' if s0 is None else 'de fin'} manquant cuve {tid}.", tid)
        sel[tid] = (s0, s1, sorted(per_day.values(), key=lambda x: _ts(x["ts"])))
    if not tanks:
        flags.add("SE-01", "Aucune cuve connue pour le site.")
    if flags.has("SE-01"):
        res.update(statut=NON_VALIDABLE, motif="SE-01 : relevé de début ou de fin manquant")
        return _finish(res, inp, p, flags, None, first, D, jours_mois)
    t0 = min(_ts(s0["ts"]) for s0, _, _ in sel.values())
    t1 = max(_ts(s1["ts"]) for _, s1, _ in sel.values())
    if len({_day(s0["ts"]) for s0, _, _ in sel.values()}) > 1 or len({_day(s1["ts"]) for _, s1, _ in sel.values()}) > 1:
        flags.add("TODO_SPEC", "Cuves relevées à des dates différentes : intervalle du site = du plus ancien relevé de début au plus "
                               "récent relevé de fin.")
    nj = (t1.date() - t0.date()).days
    res.update(reading_start_id=[s0.get("reading_id") for s0, _, _ in sel.values()],
               reading_end_id=[s1.get("reading_id") for _, s1, _ in sel.values()],
               ts_start=t0.isoformat(), ts_end=t1.isoformat(), nb_jours_intervalle=nj,
               stock_start_l=_r(sum(s0["litres"] for s0, _, _ in sel.values())),
               stock_end_l=_r(sum(s1["litres"] for _, s1, _ in sel.values())),
               source_stock={"debut": [s0.get("source_system") for s0, _, _ in sel.values()],
                             "fin": [s1.get("source_system") for _, s1, _ in sel.values()],
                             "methodes": sorted({x["methode"] + ("_CUVE_NON_VALIDEE" if x.get("conversion_reserve") else "")
                                                 + ("_SANS_CONCORDANCE" if x.get("sonde_sans_concordance") else "")
                                                 for pair in sel.values() for x in pair[:2]})})
    if not p["PARAM_INTERVAL_MIN_D"] <= nj <= p["PARAM_INTERVAL_MAX_D"]:
        flags.add("SE-02", f"Intervalle de {nj} j entre relevés, hors [{p['PARAM_INTERVAL_MIN_D']} ; {p['PARAM_INTERVAL_MAX_D']}] j.")
        res.update(statut=NON_VALIDABLE, motif="SE-02 : intervalle hors limites")
        return _finish(res, inp, p, flags, None, first, D, jours_mois)
    # S4 — mouvements et VS (R-14 à R-17)
    all_readings = [x for _, _, series in sel.values() for x in series]
    moves, pending = admit_movements(moves_all, t0, t1, tanks, p, flags, all_readings)
    for m in moves:
        if (m.get("type") or "").upper() in ("RETRAIT", "AJOUT") and m.get("apparie") is False:
            flags.add("PO-01", f"Ponction {m.get('ticket') or m.get('movement_id')} ({m['type']}, {m['qte']:g} L) non appariée.",
                      m.get("ticket") or m.get("movement_id"))
    for _, _, series in sel.values():
        check_unexplained_rises([x for x in series if t0 <= _ts(x["ts"]) <= t1], moves, p["PARAM_TOL_ABS_L"], flags)
    s = sum_moves(moves)
    vs = res["stock_start_l"] + s["LIVRAISON"] + s["AJOUT"] - s["RETRAIT"] - s["VOL"] - s["PERTE"] - res["stock_end_l"]
    res.update(livraisons_l=_r(s["LIVRAISON"]), ajouts_l=_r(s["AJOUT"]), retraits_l=_r(s["RETRAIT"]), vols_l=_r(s["VOL"]),
               pertes_l=_r(s["PERTE"]), vs_l=_r(vs), mouvements_en_attente=[m.get("ticket") or m.get("movement_id") for m in pending],
               source_vols="AUCUNE_DECLARATION" if not any((m.get("type") or "").upper() in ("VOL", "PERTE") for m in moves) else "DECLARATIONS")
    if ge_positive and abs(res["stock_end_l"] - (res["stock_start_l"] + s["LIVRAISON"] + s["AJOUT"] - s["RETRAIT"])) <= 1.0:
        flags.add("DQ-02", "Stock de fin = stock de début + livraisons + ajouts − retraits alors que le GE a tourné : stock de fin "
                           "probablement calculé, pas mesuré.")
    # S5 / S6 — THEO (heures et charge sur l'intervalle exact des relevés retenus, R-20)
    if len(sel) == 1:
        s0_, s1_, _ = next(iter(sel.values()))
        c0, c1 = s0_.get("compteur"), s1_.get("compteur")
    else:
        c0 = c1 = None
    for g in gensets:
        if "journalier" in g:
            hd = hours_from_daily(g, t0.date(), t1.date(), c0, c1)
            if hd["index_fige"]:
                flags.add("HR-04", f"GE {g.get('genset_id')} : index carte panel figé (perte de communication) : P1 écartée.",
                          g.get("genset_id"))
            g["heures"] = hd["heures"]
            if g.get("p_moy_kw") is None:
                g["p_moy_kw"] = hd["p_moy_kw"]
            g.update(kwh_total=hd["kwh_total"], kwh_couverture=hd["kwh_couverture"], ge5_jours_kw=hd["ge5_jours_kw"])
    ges = [theo_genset(g, nj, p, flags, first) for g in gensets]
    theo_ok = bool(ges) and all(g["theo"] for g in ges)
    res["gensets"] = [{k: v for k, v in g.items() if k != "theo"} | {"theo": {k: _r(v) for k, v in (g["theo"] or {}).items()} or None}
                      for g in ges]
    if not gensets:
        flags.add("TODO_SPEC", "Aucun GE connu pour le site : théorique non calculable.")
    if theo_ok:
        basse = sum(g["theo"]["basse"] for g in ges)
        cent = sum(g["theo"]["centrale"] for g in ges)
        haute = sum(g["theo"]["haute"] for g in ges)
        v = verdict(vs, basse, cent, haute, p)
        res.update(theo_basse_l=_r(basse), theo_centrale_l=_r(cent), theo_haute_l=_r(haute), methode_reference="THEORIQUE",
                   heures_min=_r(sum(g["heures"]["heures_min"] for g in ges)), heures_max=_r(sum(g["heures"]["heures_max"] for g in ges)),
                   tau=ges[0]["tau"] if len(ges) == 1 else None, cph_central=ges[0]["cph"] if len(ges) == 1 else None,
                   cph_methode=ges[0]["cph_methode"] if len(ges) == 1 else None, **v)
        res["statut_brut"] = v["statut"]
        res["statut"] = cap_status(v["statut"], flags)
    else:
        rp = repli_m1(vs, nj, inp.get("references_m1") or [], p, flags)
        res.update(**{k: v for k, v in rp.items() if k != "statut"}, statut_brut=rp["statut"],
                   tolerance_l=_r(max(p["PARAM_TOL_ABS_L"], 0.0)))
        res["statut"] = NON_VALIDABLE if rp["statut"] == NON_VALIDABLE else cap_status(rp["statut"], flags)
        res["sens_ecart"] = None
    if res.get("sens_ecart") in SENS_TXT:
        res["sens_explication"] = SENS_TXT[res["sens_ecart"]]
    return _finish(res, inp, p, flags, ges if theo_ok else None, first, D, jours_mois)


def _finish(res: dict, inp: dict, p: dict, flags: Flags, ges, first: date, D: date, jours_mois: int) -> dict:
    """S9 / S10 : forçage, prorata, projection, bouclage, sorties Finance, confiance."""
    if res.get("statut") != HORS_PERIMETRE:
        # Lot R1 (addendum PO-1, 17/12/2026) : statut de la règle UNIQUE du module Fuel, publié à côté du statut v1.2 pendant la
        # période de migration (§ 1.4) ; théorique = THEO centrale, retenue = variation de stock nette des vols et pertes (vs_l).
        # Les drapeaux deviennent des motifs : ils ne changent pas le statut de la règle unique.
        from fuel_tracking.services.regle_certification import certifier

        cert = certifier(res.get("theo_centrale_l"), res.get("vs_l"), jour=D)
        cert["drapeaux"] = [f"{f['code']} : {f['message']}" for f in flags
                            if f.get("gravite") in (BLOQUANT, MAJEUR) and not f.get("exclu")]
        res["certification"] = cert
    force = inp.get("force") or {}
    if force.get("statut") and res.get("statut") in (A_SURVEILLER, A_INSTRUIRE):
        res.update(force=True, force_par=force.get("par"), force_motif=force.get("motif"), force_piece=force.get("piece"),
                   statut_avant_forcage=res["statut"], statut=force["statut"])
    else:
        res["force"] = False
    valide = res.get("statut") == CONFORME or bool(res.get("force")) or bool(inp.get("valide_manuellement"))
    nj = res.get("nb_jours_intervalle")
    vs = res.get("vs_l")
    conso_jour = (vs / nj) if (valide and vs is not None and nj) else None
    res["valide"] = valide
    res["conso_jour_l"] = _r(conso_jour)
    moves = inp.get("mouvements") or []
    closed = [{**m, "qte": float(m.get("qte_reelle_l") or 0)} for m in moves
              if (m.get("statut") or "").upper() == "CLOTURE" and (m.get("qte_reelle_l") or 0) > 0
              or (m.get("type") or "").upper() in ("VOL", "PERTE")]
    month_moves = [m for m in closed if first <= _ts(m["ts"]).date() <= D]
    sm = sum_moves(month_moves)
    tol = res.get("tolerance_l") or p["PARAM_TOL_ABS_L"]
    sd_pub = inp.get("sd_publie_l")
    if conso_jour is not None:
        res["conso_mois_prorata_l"] = _r(conso_jour * jours_mois)
        t0, t1 = _ts(res["ts_start"]), _ts(res["ts_end"])
        eve = datetime.combine(first - timedelta(days=1), datetime.max.time())
        dD = datetime.combine(D, datetime.max.time())
        between_end = [m for m in closed if min(t1, dD) < _ts(m["ts"]) <= max(t1, dD)]
        sf = project_end_of_month(res["stock_end_l"], t1.date(), D, conso_jour, between_end)
        if sd_pub is None:
            between_start = [m for m in closed if min(t0, eve) < _ts(m["ts"]) <= max(t0, eve)]
            sd = project_start_of_month(res["stock_start_l"], t0.date(), first, conso_jour, between_start)
            res["stock_debut_mois_source"] = "PROJETE_DEPUIS_RELEVE"
        else:
            sd = float(sd_pub)
            res["stock_debut_mois_source"] = "PUBLIE_M-1"
        conso_pub = sd + sm["LIVRAISON"] + sm["AJOUT"] - sm["RETRAIT"] - sm["VOL"] - sm["PERTE"] - sf
        ecart = conso_pub - conso_jour * jours_mois
        if abs(ecart) > tol:
            flags.add("BO-01", f"Écart de bouclage {ecart:.0f} L (> {tol:.0f} L).")
        res.update(stock_debut_mois_l=_r(sd), stock_fin_mois_l=_r(sf), conso_mois_l=_r(conso_pub), ecart_bouclage_l=_r(ecart),
                   finance_statut="VALIDE")
    elif res.get("statut") != HORS_PERIMETRE:
        # R-49 : site non validé à la clôture → ligne ESTIME, confiance C
        r_ref = res.get("r_ref")
        if r_ref is None:
            rates = [float(x["vs_l"]) / float(x["jours"]) for x in (inp.get("references_m1") or [])
                     if x.get("statut") == CONFORME and x.get("methode_reference") == "THEORIQUE" and x.get("vs_l") is not None and x.get("jours")]
            r_ref = median(rates) if rates else None
        if r_ref is not None:
            cm, src = r_ref * jours_mois, "REFERENCE_M1"
        elif res.get("theo_centrale_l") is not None and nj:
            cm, src = res["theo_centrale_l"] * jours_mois / nj, "THEO_CENTRALE"
        else:
            cm, src = 0.0, "AUCUNE"
            flags.add("FI-01", "Aucune consommation estimable : 0 L envoyé à la Finance, à régulariser en M+1.")
        sd, sd_src = (float(sd_pub), "PUBLIE_M-1") if sd_pub is not None else (None, None)
        if sd is None and res.get("stock_start_l") is not None and res.get("ts_start"):
            # R-45 premier mois : stock projeté au 1er depuis le relevé de début, au rythme estimé du mois
            t0 = _ts(res["ts_start"])
            eve = datetime.combine(first - timedelta(days=1), datetime.max.time())
            between = [m for m in closed if min(t0, eve) < _ts(m["ts"]) <= max(t0, eve)]
            sd = project_start_of_month(res["stock_start_l"], t0.date(), first, cm / jours_mois, between)
            sd_src = "PROJETE_DEPUIS_RELEVE"
        sf = None if sd is None else sd + sm["LIVRAISON"] + sm["AJOUT"] - sm["RETRAIT"] - sm["VOL"] - sm["PERTE"] - cm
        res.update(conso_mois_l=_r(cm), stock_debut_mois_l=_r(sd), stock_fin_mois_l=_r(sf), finance_statut="ESTIME",
                   finance_source_estimation=src, stock_debut_mois_source=sd_src)
        if sd is None:
            flags.add("TODO_SPEC", "Stock de début de mois non publié en M-1 et aucun relevé : stock de fin de mois non calculable (R-49).")
    res.update(livraisons_mois_l=_r(sm["LIVRAISON"]), transferts_nets_l=_r(sm["AJOUT"] - sm["RETRAIT"]),
               vols_mois_l=_r(sm["VOL"]), pertes_mois_l=_r(sm["PERTE"]))
    # Confiance (§11.4)
    if res.get("statut") == HORS_PERIMETRE:
        res["confiance"] = None
    elif res.get("finance_statut") == "ESTIME":
        res["confiance"] = "C"
    else:
        methodes = (res.get("source_stock") or {}).get("methodes") or []
        majeurs = any(f["gravite"] == MAJEUR for f in flags if f["code"] not in NO_CAP)
        res["confiance"] = confidence(methodes, [g["heures"] for g in (ges or [])], [g["tau"] for g in (ges or [])], majeurs,
                                      res.get("methode_reference") == "REPLI_M1", bool(res.get("force")),
                                      [g.get("charge_methode") for g in (ges or [])])
    res["flags"] = list(flags)
    return res


def pair_ponctions(movements: list[dict], p: dict | None = None) -> None:
    """R-40 : chaque RETRAIT au site A a un AJOUT au site B (même ticket, ou date ± PARAM_PONCTION_DATE_TOL_D et quantité ±
    PARAM_PONCTION_QTY_TOL_REL). Marque chaque mouvement `apparie` = True / False (liste pays entière, en place)."""
    p = params(p)
    ret = [m for m in movements if (m.get("type") or "").upper() == "RETRAIT"]
    aj = [m for m in movements if (m.get("type") or "").upper() == "AJOUT"]
    used = set()
    for r in ret:
        q = float(r.get("qte_reelle_l") or 0)
        match = None
        for i, a in enumerate(aj):
            if i in used:
                continue
            if r.get("ticket") and r.get("ticket") == a.get("ticket"):
                match = i
                break
            if r.get("site_contrepartie_id") and a.get("site_id") != r.get("site_contrepartie_id"):
                continue
            qa = float(a.get("qte_reelle_l") or 0)
            if abs((_ts(a["ts"]) - _ts(r["ts"])).total_seconds()) <= p["PARAM_PONCTION_DATE_TOL_D"] * 86400 \
                    and abs(qa - q) <= p["PARAM_PONCTION_QTY_TOL_REL"] * max(q, qa, 1e-9) and a.get("site_id") != r.get("site_id"):
                match = i
                break
        r["apparie"] = match is not None
        if match is not None:
            used.add(match)
            aj[match]["apparie"] = True
    for i, a in enumerate(aj):
        if i not in used:
            a["apparie"] = False


def network_indicator(movements: list[dict]) -> dict:
    """R-42 : Σ ajouts − Σ retraits du pays (doit tendre vers 0)."""
    a = sum(float(m.get("qte_reelle_l") or 0) for m in movements if (m.get("type") or "").upper() == "AJOUT")
    r = sum(float(m.get("qte_reelle_l") or 0) for m in movements if (m.get("type") or "").upper() == "RETRAIT")
    return {"ajouts_l": _r(a), "retraits_l": _r(r), "solde_l": _r(a - r),
            "nb_ajouts": sum(1 for m in movements if (m.get("type") or "").upper() == "AJOUT"),
            "nb_retraits": sum(1 for m in movements if (m.get("type") or "").upper() == "RETRAIT")}

# estimation/algo_v12.py
"""
Nouveau calcul de l'estimation grid (v1.2), calculé À CÔTÉ de l'algorithme v1.1 pour comparaison (30/12/2026).
Il ne change ni la consommation retenue ni la provision : la bascule attend l'accord de l'Energy Desk.

Fonctions pures, sans base ni Snowflake. Deux constats sur les factures réelles d'août à octobre 2026 :
  - un compteur qui s'écarte toujours du même pourcentage de la facture reste utilisable, une fois corrigé de son propre écart
    (l'étape 2a de la v1.1 le rejette) ;
  - la dernière facture prévoit mieux le mois suivant que la moyenne des trois dernières.

Règle, dans l'ordre :
  M2  les deux compteurs (grid et AC) ont un rapport facture / mesure stable et donnent la même conso → leur moyenne ;
  M1  un seul compteur stable (ou deux qui se contredisent : le plus stable) → mesure × rapport du site ;
  MF  compteur moins stable mais proche de la dernière facture → moyenne des deux ;
  F   sinon → dernière facture, ramenée aux jours du mois. Exception « rattrapage » : si les deux dernières factures s'écartent de
      la précédente en sens opposés de plus de 10 % (trop facturé puis rattrapé, ou l'inverse) → moyenne des trois ;
  None  aucune facture : non calculable (un compteur ne peut pas être corrigé sans facture).
« Stable » = au moins 2 périodes, chaque rapport à ±5 % de leur médiane. Garde-fou : mesure corrigée hors de 0,5 à 2 fois la
dernière facture → la facture l'emporte.

Rattrapage (30/12/2026) : ~700 sites ont été facturés trop haut en décembre 2025 (+17 %) puis trop bas en janvier 2026 (−25 %), sans
que leur compteur bouge ; février reprenait la facture de janvier. Rejeu sur 14 mois : février 53 → 79 % de sites justes, les autres
mois entre −1,1 et +1,6 point.

Score = part des sites de même situation tombés à ±10 % de leur facture (rejeu août–octobre 2026), pas un barème de points.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from statistics import median
from typing import Optional

from .algo_v1 import _d, factures_suspectes

D0 = Decimal("0")
VERSION = "1.2.1"

DEFAULT_PARAMS_V12: dict = {
    "V12_NB_PERIODES": 3,                    # dernières périodes facturées comparées au compteur
    "V12_NB_PERIODES_MIN": 2,
    "V12_MIN_KWH": 100,                      # factures et mesures plus petites ignorées
    "V12_RATIO_BORNES": ["0.3", "3"],        # rapport facture / mesure au-delà duquel le compteur n'est pas crédible
    "V12_STABILITE": "0.05",                 # M1, M2
    "V12_STABILITE_FACTURE": "0.10",         # MF : stabilité demandée …
    "V12_ACCORD_FACTURE": "0.15",            # … et écart maximal avec la dernière facture
    "V12_ACCORD_COMPTEURS": "0.10",          # M2 : écart maximal entre les deux compteurs
    "V12_GARDE_FACTURE": ["0.5", "2"],
    "V12_RATTRAPAGE": "0.10",                # F : écarts opposés des deux dernières factures face à la précédente
    "V12_FACTURE_RECENTE_JOURS": 45,         # au-delà, la facture du mois précédent manque
    # Taux de réussite mesurés (sites à ±10 % de la facture), août–octobre 2026
    "V12_SCORES": {"M2": 95, "M1": 90, "MF": 83},
    "V12_SCORES_FACTURE": [["0.07", 81], ["0.15", 56], ["0.30", 46], [None, 27]],   # selon |dernière facture / moyenne des 3 − 1|
    "V12_SCORE_UNE_FACTURE": 55,             # stabilité des factures inconnue
    "V12_MALUS_FACTURE_ANCIENNE": -16,       # facture du mois précédent absente
}


def _p(params: dict, cle: str):
    return params.get(cle, DEFAULT_PARAMS_V12[cle])


def _n(params: dict, cle: str) -> Decimal:
    return Decimal(str(_p(params, cle)))


def rapport_site(paires: list[tuple], params: dict) -> dict:
    """
    Rapport facture / mesure du site sur ses dernières périodes. ``paires`` = [(facture, mesure)], plus récente d'abord.
    Retourne {k, n, ecart} : médiane, nombre de périodes, plus grand écart d'un rapport à la médiane.
    k = None si aucune période utilisable ou rapport hors bornes.
    """
    seuil = _n(params, "V12_MIN_KWH")
    rapports = []
    for f, m in paires:
        f, m = _d(f), _d(m)
        if f is None or m is None or f < seuil or m < seuil:
            continue
        rapports.append(f / m)
        if len(rapports) >= int(_p(params, "V12_NB_PERIODES")):
            break
    if not rapports:
        return {"k": None, "n": 0, "ecart": None}
    k = Decimal(str(median(rapports)))
    lo, hi = (Decimal(str(b)) for b in _p(params, "V12_RATIO_BORNES"))
    return {"k": k if lo <= k <= hi else None, "n": len(rapports), "ecart": max(abs(r / k - 1) for r in rapports)}


def derniere_facture(factures: list[dict], nb_jours: int, debut: date, params: dict) -> Optional[dict]:
    """
    Dernière facture utilisable, ramenée au mois. ``factures`` = [{conso, jours, fin, numero}], plus récente d'abord.
    Les factures nulles, sans durée ou suspectes (> 5 × la médiane du site, règle A2) sont passées.
    ``ecart`` = |dernière / moyenne des 3 dernières − 1|, None avec une seule facture. ``rattrapage`` : les deux dernières s'écartent
    de la troisième en sens opposés ; ``moyenne`` = moyenne des 3, ramenée au mois (None sans rattrapage).
    """
    suspectes = factures_suspectes([(f["conso"], f["jours"]) for f in factures], params)
    bonnes = []
    for i, f in enumerate(factures):
        c = _d(f["conso"])
        if i in suspectes or c is None or c < _n(params, "V12_MIN_KWH") or not f["jours"] or f["jours"] <= 0:
            continue
        bonnes.append((c / Decimal(int(f["jours"])), f))
        if len(bonnes) >= 3:
            break
    if not bonnes:
        return None
    par_jour, f = bonnes[0]
    ecart = abs(par_jour / (sum(j for j, _ in bonnes) / len(bonnes)) - 1) if len(bonnes) > 1 else None
    seuil, moyenne = _n(params, "V12_RATTRAPAGE"), None
    if len(bonnes) == 3:
        derniere, avant = (bonnes[i][0] / bonnes[2][0] - 1 for i in (0, 1))
        if min(abs(derniere), abs(avant)) > seuil and derniere * avant < 0:
            moyenne = sum(j for j, _ in bonnes) / 3 * nb_jours
    age = (debut - f["fin"]).days if f.get("fin") else None
    return {"kwh": par_jour * nb_jours, "numero": f.get("numero"), "fin": f.get("fin"), "nb": len(bonnes), "ecart": ecart,
            "rattrapage": moyenne is not None, "moyenne": moyenne,
            "recente": age is not None and age <= int(_p(params, "V12_FACTURE_RECENTE_JOURS"))}


def score_facture(fac: dict, params: dict) -> int:
    if fac["ecart"] is None:
        s = int(_p(params, "V12_SCORE_UNE_FACTURE"))
    else:
        s = next(int(pts) for seuil, pts in _p(params, "V12_SCORES_FACTURE") if seuil is None or fac["ecart"] <= Decimal(str(seuil)))
    return s if fac["recente"] else max(0, s + int(_p(params, "V12_MALUS_FACTURE_ANCIENNE")))


def estimer(mesure, acm, paires_mesure: list[tuple], paires_acm: list[tuple], factures: list[dict], nb_jours: int, debut: date,
            params: dict) -> dict:
    """
    ``mesure`` / ``acm`` : conso du mois lue sur le compteur grid / AC, déjà ramenée au mois (None si moins de 20 jours, ou
    index AC revenu en arrière). Retourne {kwh, etape, score, compteurs, facture, motif}.
    """
    seuil = _n(params, "V12_MIN_KWH")
    fac = derniere_facture(factures, nb_jours, debut, params)
    compteurs = {}
    for nom, valeur, paires in (("grid", _d(mesure), paires_mesure), ("acm", _d(acm), paires_acm)):
        r = rapport_site(paires, params)
        lue = valeur if valeur is not None and valeur >= seuil else None
        compteurs[nom] = {**r, "mesure": valeur, "corrigee": lue * r["k"] if lue is not None and r["k"] is not None else None}
    out = {"version": VERSION, "kwh": None, "etape": None, "score": None, "compteurs": compteurs, "facture": fac, "motif": None}
    if fac is None:
        out["motif"] = "SANS_FACTURE"
        return out

    lo, hi = (Decimal(str(b)) for b in _p(params, "V12_GARDE_FACTURE"))
    utiles = [c for c in compteurs.values() if c["corrigee"] is not None and c["n"] >= int(_p(params, "V12_NB_PERIODES_MIN"))]
    dans = [c for c in utiles if lo * fac["kwh"] <= c["corrigee"] <= hi * fac["kwh"]]
    if len(dans) < len(utiles):
        out["motif"] = "MESURE_LOIN_FACTURE"

    stables = sorted((c for c in dans if c["ecart"] <= _n(params, "V12_STABILITE")), key=lambda c: c["ecart"])
    if len(stables) == 2 and abs(stables[0]["corrigee"] / stables[1]["corrigee"] - 1) > _n(params, "V12_ACCORD_COMPTEURS"):
        stables = stables[:1]
    if stables:
        out["etape"] = f"M{len(stables)}"
        out["kwh"] = sum(c["corrigee"] for c in stables) / len(stables)
    else:
        proches = [c["corrigee"] for c in dans if c["ecart"] <= _n(params, "V12_STABILITE_FACTURE")
                   and abs(c["corrigee"] / fac["kwh"] - 1) <= _n(params, "V12_ACCORD_FACTURE")]
        out["etape"] = "MF" if proches else "F"
        out["kwh"] = (fac["moyenne"] if not proches and fac["rattrapage"] else (sum(proches) + fac["kwh"]) / (len(proches) + 1))
    out["score"] = score_facture(fac, params) if out["etape"] == "F" else int(_p(params, "V12_SCORES")[out["etape"]])
    return out

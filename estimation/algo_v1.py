# estimation/algo_v1.py
"""
Algorithme d'estimation de la provision grid v1.0 (dossier Améliorations v1.1,
exigences ES-01, ES-02, ES-04, ES-05, ES-06, ES-07, ES-10).

Fonctions pures, sans accès base ni Snowflake : le module ``estimation.tasks``
rassemble les entrées, ce module décide.

Cascade (la première règle satisfaite donne l'étape) :
  0   hors périmètre                                  → 0, OUT_OF_SCOPE
  1   mesure retenue, à ±20 % de l'historique H       → mesure × K, confiance A
  2a  mesure rejetée (écart > 20 % de H)              → H, confiance B, MEASURE_REJECTED
  3   mesure retenue sans H, corroborée ACM à ±10 %   → mesure × K, confiance B
  2b  pas de mesure retenue, H connu                  → H, confiance B
  4   cible, sinon charge × 24 × D                    → confiance C, THEORETICAL
  NC  aucune source

v1.1 (validée le 09/12/2026, décisions D5 à D8) :
  - ES-13 : K propre au site aux étapes 1 et 3, borné [K réseau ; 1,25] ;
  - ES-14 : étape 4 = première source parmi ACM du mois, load PwC / PwM,
    load proposé, load retenu M−1 (× F calibré), puis cible Aktivco ;
    sinon NC et NO_LOAD_MANUAL. Le load AC (rang 2) est absent (DA-17) ;
  - ES-15 : THEO_GAP si |mesure / théorique − 1| > 40 % (rangs 1 à 3), sans rejet ;
  - CE-30 : C27, écart = 1 − FMS / SENELEC sur les périodes facturées,
    > +15 % METER_UNDER, < −10 % METER_OVER, _PERSISTENT sur 2 périodes.

Corrections v1.1 (note Energy Desk du 22/12/2026, audit du 16/12 ; seuils A4/A5 validés le 23/12) :
  - A2 : facture > 5 × la médiane des factures du site → exclue de l'historique, FACTURE_SUSPECTE ;
    estimation 2a/2b > 3 × R et > 10 000 kWh (R = max(médiane des 6 dernières factures ; théorique))
    → HISTO_OUTLIER ; rejet (passage à l'étape 4) seulement si HISTO_OUTLIER_MODE = REJET,
    en alerte seule par défaut le temps de calibrer ;
  - A3 : S = médiane des rapports par site (et non plus rapport des sommes), S brut exporté ;
  - A4 : K brut du site > 1,25 → la mesure n'est plus utilisée (étape 2 sur l'historique, sinon 4), K_CAP ;
    K site retenu seulement s'il est stable sur 3 périodes (rapports à ±10 % de leur médiane), sinon K réseau ;
  - A5 : F du site = Σ kWh facturés / Σ théorique sur ses 3 dernières périodes facturées, borné 0,5–2,0,
    prioritaire sur le F réseau (typologie / source).

Étape 5 (fournisseurs tiers) et prorata de mise en service : non implémentés,
faute de données (montants tiers, dates de raccordement — DA-09).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from statistics import median
from typing import Optional

D0 = Decimal("0")
ALGO_VERSION = "1.1.1"

# Paramètres par défaut (surchargés par billing.GridParameter, voir senelec_engine.get_params)
DEFAULT_PARAMS_ESTIMATION: dict = {
    "ESTIM_COUVERTURE_MIN_JOURS": 20,      # ES-01 : fenêtre d'index minimale
    "ESTIM_ZERO_REF_MIN_KWH": 300,         # ES-02 : R > 300 kWh …
    "ESTIM_ZERO_RATIO": "0.05",            # … et mesure < 5 % × R → ZERO_METER
    "ESTIM_PIC_RATIO": "3",                # mesure > 3 × R …
    "ESTIM_PIC_MIN_KWH": 5000,             # … et > 5 000 kWh → SPIKE
    "ESTIM_TOLERANCE_HISTO": "0.20",       # ES-05 : étape 1 si |mesure / H − 1| ≤ 20 %
    "ESTIM_TOLERANCE_ACM": "0.10",         # ES-05 : étape 3 si |ACM / mesure − 1| ≤ 10 %
    "ESTIM_HISTO_NB_MOIS": 3,              # ES-04 : 3 derniers mois facturés non nuls
    "K_BORNES": ["0.95", "1.10"],          # ES-06
    "K_MIN_SITES": 100,
    "K_MIN_KWH": 100,
    "K_FORCE": None,                       # forçage tracé (TR-07)
    "S_BORNES": ["0.90", "1.10"],          # ES-07
    "S_MIN_SITES": 100,
    "S_FORCE": None,
    "PART_K2_DEFAUT": "0.17",              # ES-09
    # v1.1
    "K_SITE_MAX": "1.25",                  # ES-13 : plafond (plancher = K réseau, D6)
    "K_SITE_RATIO_BORNES": ["0.5", "2"],   # rapports hors bornes ignorés
    "K_SITE_NB_PERIODES": 3,
    "THEO_GAP_SEUIL": "0.40",              # ES-15
    "THEO_ACM_PLAUSIBILITE": ["0.5", "2.5"],   # ES-14 rang 1 : ACM face au load DC × 24 h
    "F_MIN_SITES": 30,                     # ES-14 : sites minimum pour calibrer F (à confirmer)
    "C27_SEUIL_SOUS_MESURE": "0.15",       # CE-30 (D5)
    "C27_SEUIL_SUR_MESURE": "0.10",
    # Corrections v1.1 (note du 22/12/2026)
    "HISTO_SUSPECT_RATIO": "5",            # A2.1 : facture > 5 × médiane du site → exclue
    "HISTO_SUSPECT_MIN_FACTURES": 3,       # médiane calculée à partir de 3 factures non nulles
    "HISTO_OUTLIER_RATIO": "3",            # A2.3 : estimation > 3 × R …
    "HISTO_OUTLIER_MIN_KWH": 10000,        # … et > 10 000 kWh
    "HISTO_OUTLIER_NB_FACTURES": 6,        # A2.2 : R = max(médiane des 6 dernières factures ; théorique)
    "HISTO_OUTLIER_MODE": "ALERTE",        # A2.4 : ALERTE (signal seul) puis REJET une fois le seuil calibré
    "K_SITE_STABILITE": "0.10",            # A4.2 : rapports à ±10 % de leur médiane (validé 23/12)
    "K_SITE_STABILITE_NB": 3,
    "F_SITE_BORNES": ["0.5", "2"],         # A5 : bornes du F site (validé 23/12)
    "F_SITE_NB_PERIODES": 3,
    # A7 : fiabilité (maquette v2 du 24/12/2026 ; retrouve ses effectifs par classe sur le lot de novembre)
    "FIAB_BASE_ETAPES": {"1": 90, "3": 80, "2a": 60, "2b": 55, "4": 40, "TARGET": 30, "NC": 0},
    "FIAB_AJUSTEMENTS": {"K_SITE_3P": 5, "K_RESEAU": -5, "K_PLAFOND": -15, "C27_PERSISTANT": -10, "COMPTEUR_ZERO": -10,
                         "MESURE_PARTIELLE": -10, "ECART_THEORIQUE": -10, "PIC": -20, "HISTO_COURT": -10,
                         "ECART_HISTO": -15, "HORS_NORME": -25},
    "FIAB_CLASSES": {"A": 85, "B": 70, "C": 50},
    "FIAB_ECART_HISTO": "0.40",
    "FIAB_HORS_NORME_RATIO": "3",
    "FIAB_NB_MOIS_CALIBRATION": 4,
    "FIAB_CALIBRATION_MIN_SITES": 20,
}

# Rangs de la conso théorique (ES-14) ; le rang 2 (load AC) n'a pas de donnée (DA-17)
RANG_SOURCE = {"ACM": 1, "LOAD_AC": 2, "LOAD_DC": 3, "PWC": 3, "PWM": 3, "ANALYSIS_LOAD": 4, "LOAD_M1": 5, "TARGET": 6}
SOURCES_AVEC_F = ("LOAD_DC", "PWC", "PWM", "ANALYSIS_LOAD", "LOAD_M1")

CONFIANCE = {"1": "A", "2a": "B", "2b": "B", "3": "B", "5": "B", "4": "C"}


def _d(x) -> Optional[Decimal]:
    if x is None:
        return None
    return x if isinstance(x, Decimal) else Decimal(str(x))


def _p(params: dict, cle: str) -> Decimal:
    return Decimal(str(params[cle]))


# ─────────────────────────────────────────────────────────────────────────────
# Briques
# ─────────────────────────────────────────────────────────────────────────────

def mesure_mensuelle(delta_kwh, jours, nb_jours_mois: int, params: dict) -> tuple[Optional[Decimal], Optional[str]]:
    """
    ES-01 : mesure = Δ index × D / jours couverts, si la fenêtre couvre au moins
    20 jours ; sinon mesure absente et indicateur PARTIAL_COVERAGE.
    Aucune donnée → (None, None).
    """
    delta = _d(delta_kwh)
    if delta is None or not jours or jours <= 0:
        return None, None
    if jours < int(params["ESTIM_COUVERTURE_MIN_JOURS"]):
        return None, "PARTIAL_COVERAGE"
    return max(D0, delta) * Decimal(nb_jours_mois) / Decimal(int(jours)), None


def factures_suspectes(factures: list[tuple], params: dict) -> set:
    """
    A2.1 : indices des factures dont les kWh dépassent 5 × la médiane des factures
    non nulles du site (au moins 3). ``factures`` = [(conso_kwh, nb_jours), …].
    """
    valeurs = [(i, _d(c)) for i, (c, _) in enumerate(factures) if _d(c) is not None and _d(c) > D0]
    if len(valeurs) < int(params["HISTO_SUSPECT_MIN_FACTURES"]):
        return set()
    seuil = _p(params, "HISTO_SUSPECT_RATIO") * Decimal(str(median([v for _, v in valeurs])))
    return {i for i, v in valeurs if v > seuil}


def reference_histo(factures: list[tuple], nb_jours_mois: int, params: dict) -> Optional[Decimal]:
    """A2.2 : médiane des 6 dernières factures non nulles, ramenées au mois estimé (kWh / jour × D)."""
    journalieres = []
    for conso, jours in factures:
        c = _d(conso)
        if c is None or c <= D0 or not jours or jours <= 0:
            continue
        journalieres.append(c / Decimal(int(jours)))
        if len(journalieres) >= int(params["HISTO_OUTLIER_NB_FACTURES"]):
            break
    if not journalieres:
        return None
    return Decimal(str(median(journalieres))) * Decimal(nb_jours_mois)


def historique(factures: list[tuple], nb_jours_mois: int, s: Decimal, params: dict) -> tuple[Optional[Decimal], int]:
    """
    ES-04 : H = moyenne des consommations journalières des 3 dernières factures
    non nulles × D × S. ``factures`` = [(conso_kwh, nb_jours), …], plus récente
    en premier. Une facture à zéro est un mois non facturé, pas une conso nulle.
    """
    journalieres = []
    for conso, jours in factures:
        c = _d(conso)
        if c is None or c <= D0 or not jours or jours <= 0:
            continue
        journalieres.append(c / Decimal(int(jours)))
        if len(journalieres) >= int(params["ESTIM_HISTO_NB_MOIS"]):
            break
    if not journalieres:
        return None, 0
    moy = sum(journalieres) / Decimal(len(journalieres))
    return moy * Decimal(nb_jours_mois) * s, len(journalieres)


def garde_fou(mesure: Decimal, reference: Optional[Decimal], params: dict) -> Optional[str]:
    """ES-02 : ZERO_METER ou SPIKE par rapport à la référence R (historique, sinon cible)."""
    if reference is None or reference <= D0:
        return None
    if reference > _p(params, "ESTIM_ZERO_REF_MIN_KWH") and mesure < _p(params, "ESTIM_ZERO_RATIO") * reference:
        return "ZERO_METER"
    if mesure > _p(params, "ESTIM_PIC_RATIO") * reference and mesure > _p(params, "ESTIM_PIC_MIN_KWH"):
        return "SPIKE"
    return None


def _borner(v: Decimal, bornes) -> Decimal:
    lo, hi = Decimal(str(bornes[0])), Decimal(str(bornes[1]))
    return min(hi, max(lo, v))


def calibrer_k(paires: list[tuple], params: dict) -> tuple[Decimal, int, str]:
    """
    ES-06 : K = médiane(facture / mesure FMS) sur les sites fiables
    (facture et mesure > 100 kWh), bornée 0,95–1,10 ; 1,00 sous 100 sites.
    ``paires`` = [(facture_kwh, fms_kwh), …] sur la même période.
    Retourne (K, nombre de sites, origine CALCULE / FORCE / DEFAUT).
    """
    if params.get("K_FORCE") not in (None, ""):
        return Decimal(str(params["K_FORCE"])), 0, "FORCE"
    seuil = _p(params, "K_MIN_KWH")
    ratios = [Decimal(str(f)) / Decimal(str(m)) for f, m in paires
              if f is not None and m is not None and Decimal(str(f)) > seuil and Decimal(str(m)) > seuil]
    if len(ratios) < int(params["K_MIN_SITES"]):
        return Decimal("1.00"), len(ratios), "DEFAUT"
    k = _borner(Decimal(str(median(ratios))), params["K_BORNES"])
    return k.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP), len(ratios), "CALCULE"


def calibrer_s_detail(sites: list[tuple], params: dict) -> dict:
    """
    ES-07 corrigé (A3) : S = médiane, sur les sites ayant les 4 factures de N−1, du
    rapport conso journalière du mois / moyenne journalière des 3 mois précédents ;
    bornée 0,90–1,10, 1,00 sous 100 sites. ``sites`` = [(journalier_mois, [j1, j2, j3]), …].
    Retourne {s, brut (avant bornage), n, origine, hors_bornes}.
    """
    if params.get("S_FORCE") not in (None, ""):
        return {"s": Decimal(str(params["S_FORCE"])), "brut": None, "n": 0, "origine": "FORCE", "hors_bornes": False}
    ratios = []
    for j_mois, precedents in sites:
        if j_mois is None or not precedents or len(precedents) < 3 or any(p is None or p <= 0 for p in precedents):
            continue
        if j_mois <= 0:
            continue
        moy = sum(Decimal(str(p)) for p in precedents) / Decimal(len(precedents))
        ratios.append(Decimal(str(j_mois)) / moy)
    n = len(ratios)
    if n < int(params["S_MIN_SITES"]):
        brut = Decimal(str(median(ratios))).quantize(Decimal("0.000001")) if ratios else None
        return {"s": Decimal("1.00"), "brut": brut, "n": n, "origine": "DEFAUT", "hors_bornes": False}
    brut = Decimal(str(median(ratios))).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    s = _borner(brut, params["S_BORNES"])
    return {"s": s.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP), "brut": brut, "n": n,
            "origine": "CALCULE", "hors_bornes": s != brut}


def calibrer_s(sites: list[tuple], params: dict) -> tuple[Decimal, int, str]:
    d = calibrer_s_detail(sites, params)
    return d["s"], d["n"], d["origine"]


def _ratios_valides(paires: list[tuple], params: dict) -> list[Decimal]:
    """Rapports facture / FMS d'un site, plus récent d'abord, énergies ≥ 100 kWh, rapport dans [0,5 ; 2]."""
    seuil = _p(params, "K_MIN_KWH")
    lo, hi = (Decimal(str(b)) for b in params["K_SITE_RATIO_BORNES"])
    out = []
    for f, m in paires:
        f, m = _d(f), _d(m)
        if f is None or m is None or f < seuil or m < seuil:
            continue
        r = f / m
        if lo <= r <= hi:
            out.append(r)
    return out


def k_site_detail(paires: list[tuple], k_reseau: Decimal, params: dict) -> dict:
    """
    ES-13 corrigé (A4) : K brut = médiane des rapports facture / FMS des 3 dernières
    périodes alignées du site.
      - K brut > 1,25 → source CAP : la mesure ne doit pas servir (compteur qui sous-mesure) ;
      - 3 rapports à ±10 % de leur médiane → K site = max(K réseau ; K brut) ;
      - sinon (moins de 3 périodes ou dispersion) → K réseau, instable = True si des rapports existent.
    Retourne {k, source SITE / RESEAU / CAP, n, brut, instable}.
    """
    ratios = _ratios_valides(paires, params)[: int(params["K_SITE_NB_PERIODES"])]
    if not ratios:
        return {"k": k_reseau, "source": "RESEAU", "n": 0, "brut": None, "instable": False}
    brut = Decimal(str(median(ratios))).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    if brut > _p(params, "K_SITE_MAX"):
        return {"k": k_reseau, "source": "CAP", "n": len(ratios), "brut": brut, "instable": False}
    tol = _p(params, "K_SITE_STABILITE")
    stable = (len(ratios) >= int(params["K_SITE_STABILITE_NB"])
              and all(abs(r / brut - 1) <= tol for r in ratios))
    if not stable:
        return {"k": k_reseau, "source": "RESEAU", "n": len(ratios), "brut": brut, "instable": True}
    return {"k": max(k_reseau, brut), "source": "SITE", "n": len(ratios), "brut": brut, "instable": False}


def k_site(paires: list[tuple], k_reseau: Decimal, params: dict) -> tuple[Decimal, str, int]:
    d = k_site_detail(paires, k_reseau, params)
    return d["k"], d["source"], d["n"]


def c27(paires: list[tuple], params: dict) -> tuple[Optional[str], Optional[Decimal]]:
    """
    CE-30 : écart = 1 − FMS / SENELEC sur la dernière période comparable ;
    > +15 % → METER_UNDER, < −10 % → METER_OVER ; même côté sur la période
    comparable précédente → suffixe _PERSISTENT. ``paires`` = [(facture, fms)],
    plus récente d'abord. Retourne (indicateur ou None, écart de la dernière période).
    """
    seuil = _p(params, "K_MIN_KWH")
    ecarts = []
    for f, m in paires:
        f, m = _d(f), _d(m)
        if f is None or m is None or f < seuil or m <= D0:
            continue
        ecarts.append(1 - m / f)
        if len(ecarts) == 2:
            break
    if not ecarts:
        return None, None

    def cote(e):
        if e > _p(params, "C27_SEUIL_SOUS_MESURE"):
            return "METER_UNDER"
        if e < -_p(params, "C27_SEUIL_SUR_MESURE"):
            return "METER_OVER"
        return None

    c = cote(ecarts[0])
    if c and len(ecarts) > 1 and cote(ecarts[1]) == c:
        c += "_PERSISTENT"
    return c, ecarts[0]


def energie_load(load_w, nb_jours: int) -> Optional[Decimal]:
    w = _d(load_w)
    if w is None or w <= D0:
        return None
    return w * 24 * Decimal(nb_jours) / Decimal("1000")


def calibrer_f(observations: list[tuple], params: dict) -> dict:
    """
    ES-14 (D7) : F = médiane(facture / (load × 24 h × jours)) par source et
    typologie, et par source toutes typologies (clé typologie None).
    ``observations`` = [(source, typologie, facture_kwh, load_w, jours)].
    Retourne {(source, typologie): (F, n)} pour les groupes d'au moins F_MIN_SITES sites.
    """
    groupes: dict = {}
    seuil = _p(params, "K_MIN_KWH")
    for source, typo, facture, load_w, jours in observations:
        f, e = _d(facture), energie_load(load_w, jours or 0)
        if f is None or e is None or f < seuil or e <= D0:
            continue
        r = f / e
        if typo:
            groupes.setdefault((source, typo), []).append(r)
        groupes.setdefault((source, None), []).append(r)
    mini = int(params["F_MIN_SITES"])
    return {
        cle: (Decimal(str(median(v))).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), len(v))
        for cle, v in groupes.items() if len(v) >= mini
    }


def facteur_f_site(factures: list[tuple], load_w, params: dict) -> dict:
    """
    A5 : F du site = Σ kWh facturés / Σ (load × 24 h × jours) sur ses 3 dernières
    périodes facturées non nulles. Le load est celui du mois estimé (pas d'historique
    des loads). Retenu s'il porte sur 3 périodes et reste dans [0,5 ; 2] ; sinon None.
    Retourne {f, brut, n}.
    """
    w = _d(load_w)
    if w is None or w <= D0:
        return {"f": None, "brut": None, "n": 0}
    seuil = _p(params, "K_MIN_KWH")
    fact = theo = D0
    n = 0
    for conso, jours in factures:
        c = _d(conso)
        if c is None or c < seuil or not jours or jours <= 0:
            continue
        fact += c
        theo += energie_load(w, int(jours))
        n += 1
        if n >= int(params["F_SITE_NB_PERIODES"]):
            break
    if n == 0 or theo <= D0:
        return {"f": None, "brut": None, "n": n}
    brut = (fact / theo).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    lo, hi = (Decimal(str(b)) for b in params["F_SITE_BORNES"])
    ok = n >= int(params["F_SITE_NB_PERIODES"]) and lo <= brut <= hi
    return {"f": brut if ok else None, "brut": brut, "n": n}


def facteur_f(table: dict, source: str, typologie) -> tuple[Decimal, str]:
    """F de la typologie, sinon F de la source toutes typologies, sinon 1,00 (indicateur F_DEFAULT)."""
    if (source, typologie) in table and typologie is not None:
        return table[(source, typologie)][0], "TYPOLOGIE"
    if (source, None) in table:
        return table[(source, None)][0], "SOURCE"
    return Decimal("1.00"), "DEFAUT"


@dataclass
class Theorique:
    kwh: Optional[Decimal] = None
    rang: Optional[int] = None
    source: Optional[str] = None
    load_w: Optional[Decimal] = None
    f: Optional[Decimal] = None
    f_origine: Optional[str] = None


def theorique(acm_kwh: Optional[Decimal], loads: list[tuple], cible: Optional[Decimal], typologie,
              table_f: dict, nb_jours: int, params: dict, factures: Optional[list] = None) -> Theorique:
    """
    ES-14 : première source disponible dans l'ordre des rangs.
    ``loads`` = [(source, load_w)] parmi LOAD_DC (Snowflake, depuis le 30/12/2026), PWC, PWM, ANALYSIS_LOAD, LOAD_M1.
    Rang 1 (ACM) retenu s'il est plausible face au load DC × 24 h (0,5 à 2,5),
    ou si aucun load DC ne permet de le vérifier.
    """
    par_source = {src: _d(w) for src, w in loads if _d(w) is not None and _d(w) > D0}
    if acm_kwh is not None and acm_kwh > D0:
        dc = par_source.get("LOAD_DC") or par_source.get("PWC") or par_source.get("PWM")
        ref = energie_load(dc, nb_jours) if dc else None
        lo, hi = (Decimal(str(b)) for b in params["THEO_ACM_PLAUSIBILITE"])
        if ref is None or lo * ref <= acm_kwh <= hi * ref:
            return Theorique(kwh=acm_kwh, rang=1, source="ACM")
    for src in SOURCES_AVEC_F:
        if src in par_source:
            fs = facteur_f_site(factures or [], par_source[src], params)
            f, origine = (fs["f"], "SITE") if fs["f"] is not None else facteur_f(table_f, src, typologie)
            return Theorique(kwh=energie_load(par_source[src], nb_jours) * f, rang=RANG_SOURCE[src], source=src,
                             load_w=par_source[src], f=f, f_origine=origine)
    if cible is not None and cible > D0:
        return Theorique(kwh=cible, rang=6, source="TARGET")
    return Theorique()


# ─────────────────────────────────────────────────────────────────────────────
# Cascade
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class EntreeSite:
    nb_jours: int                                   # D, jours du mois estimé
    hors_perimetre: bool = False
    mesure_delta_kwh: Optional[Decimal] = None      # FMS grid : énergie relevée sur la fenêtre
    mesure_jours: int = 0                           # jours couverts par la fenêtre
    acm_delta_kwh: Optional[Decimal] = None         # compteur AC : Δ index
    acm_jours: int = 0
    factures: list = field(default_factory=list)    # [(conso, jours)], plus récente d'abord
    cible_kwh: Optional[Decimal] = None             # cible Aktivco du mois
    charge_w: Optional[Decimal] = None              # charge du site (W), analysis_load
    # v1.1
    k_paires: list = field(default_factory=list)    # [(facture, fms)] périodes alignées, plus récente d'abord
    loads: list = field(default_factory=list)       # [(source, W)] : LOAD_DC, PWC, PWM, ANALYSIS_LOAD, LOAD_M1
    typologie: Optional[str] = None


@dataclass
class SortieSite:
    etape: str
    kwh: Optional[Decimal]
    confiance: Optional[str]
    indicateurs: list = field(default_factory=list)
    mesure_kwh: Optional[Decimal] = None
    acm_kwh: Optional[Decimal] = None
    histo_kwh: Optional[Decimal] = None
    histo_nb: int = 0
    reference_kwh: Optional[Decimal] = None
    source_theorique: Optional[str] = None          # source retenue à l'étape 4 (ACM, PWC, …, TARGET)
    k_utilise: Optional[Decimal] = None
    k_source: Optional[str] = None                  # SITE / RESEAU
    k_periodes: int = 0
    theo: Theorique = field(default_factory=Theorique)
    c27_ecart: Optional[Decimal] = None
    # Corrections v1.1 (22/12/2026)
    k_brut: Optional[Decimal] = None
    f_site: dict = field(default_factory=dict)          # A5 : {f, brut, n, source} sur le premier load disponible
    reference_outlier_kwh: Optional[Decimal] = None     # A2 : R
    factures_suspectes: int = 0                          # A2.1 : factures exclues de l'historique


def estimer(e: EntreeSite, k: Decimal, s: Decimal, params: dict, table_f: Optional[dict] = None) -> SortieSite:
    if e.hors_perimetre:
        return SortieSite(etape="0", kwh=D0, confiance=None, indicateurs=["OUT_OF_SCOPE"])

    flags: list[str] = []
    D = e.nb_jours
    mesure, f = mesure_mensuelle(e.mesure_delta_kwh, e.mesure_jours, D, params)
    if f:
        flags.append(f)
    acm, _ = mesure_mensuelle(e.acm_delta_kwh, e.acm_jours, D, params)
    # A2.1 : factures suspectes exclues de l'historique (signalées si elles touchent les 6 dernières)
    suspectes = factures_suspectes(e.factures, params)
    factures = [f for i, f in enumerate(e.factures) if i not in suspectes]
    recentes = [i for i, (c, _) in enumerate(e.factures) if _d(c) is not None and _d(c) > D0]
    recentes = recentes[: int(params["HISTO_OUTLIER_NB_FACTURES"])]
    if suspectes & set(recentes):
        flags.append("FACTURE_SUSPECTE")
    h, h_nb = historique(factures, D, s, params)
    cible = _d(e.cible_kwh) if e.cible_kwh is not None and _d(e.cible_kwh) > D0 else None
    reference = h if h is not None else cible

    out = SortieSite(etape="NC", kwh=None, confiance=None, mesure_kwh=mesure, acm_kwh=acm,
                     histo_kwh=h, histo_nb=h_nb, reference_kwh=reference, factures_suspectes=len(suspectes))

    # v1.1 : K du site (ES-13), concordance des compteurs (C27), conso théorique (ES-14)
    kd = k_site_detail(e.k_paires, k, params)
    k_utilise, out.k_source, out.k_periodes, out.k_brut = kd["k"], kd["source"], kd["n"], kd["brut"]
    k_cap = kd["source"] == "CAP"
    if k_cap:
        flags.append("K_CAP")
    elif kd["instable"]:
        flags.append("K_SITE_INSTABLE")
    flag27, out.c27_ecart = c27(e.k_paires, params)
    if flag27:
        flags.append(flag27)
    loads = list(e.loads)
    if e.charge_w is not None and not any(src == "ANALYSIS_LOAD" for src, _ in loads):
        loads.append(("ANALYSIS_LOAD", e.charge_w))
    theo = theorique(acm, loads, cible, e.typologie, table_f or {}, D, params, factures=factures)
    out.theo = theo
    # A5 : F du site exporté pour tout site ayant un load, même hors étape 4
    for src in SOURCES_AVEC_F:
        w = next((_d(v) for x, v in loads if x == src and _d(v) is not None and _d(v) > D0), None)
        if w is not None:
            out.f_site = {**facteur_f_site(factures, w, params), "source": src}
            break

    # Garde-fous : une mesure à zéro ou aberrante est écartée (= pas de mesure)
    if mesure is not None:
        g = garde_fou(mesure, reference, params)
        if g:
            flags.append(g)
            mesure = None

    # ES-15 : la théorique signale, elle ne rejette jamais la mesure
    if (mesure is not None and theo.kwh is not None and theo.kwh > D0 and theo.rang is not None and theo.rang <= 3
            and abs(mesure / theo.kwh - 1) > _p(params, "THEO_GAP_SEUIL")):
        flags.append("THEO_GAP")

    tol_h = _p(params, "ESTIM_TOLERANCE_HISTO")
    tol_acm = _p(params, "ESTIM_TOLERANCE_ACM")

    if mesure is not None and h is not None and h > D0:
        if k_cap:                                   # A4 : K brut > 1,25 → historique
            out.etape, out.kwh = "2a", h
        elif abs(mesure / h - 1) <= tol_h:
            out.etape, out.kwh = "1", mesure * k_utilise
        else:
            flags.append("MEASURE_REJECTED")
            out.etape, out.kwh = "2a", h
    elif mesure is not None and h is None:
        if k_cap:                                   # A4 : pas d'historique → étape 4
            pass
        elif acm is not None and mesure > D0 and abs(acm / mesure - 1) <= tol_acm:
            out.etape, out.kwh = "3", mesure * k_utilise
        else:
            flags.append("MEASURE_NOT_CONFIRMED")
    elif h is not None:
        out.etape, out.kwh = "2b", h

    if out.etape in ("1", "3"):
        out.k_utilise = k_utilise

    # A2.2–A2.4 : estimation par l'historique face à R = max(médiane des 6 dernières factures ; théorique)
    if out.etape in ("2a", "2b") and out.kwh is not None:
        r_h = reference_histo(factures, D, params)
        r = max([v for v in (r_h, theo.kwh) if v is not None and v > D0], default=None)
        out.reference_outlier_kwh = r
        if (r is not None and out.kwh > _p(params, "HISTO_OUTLIER_RATIO") * r
                and out.kwh > _p(params, "HISTO_OUTLIER_MIN_KWH")):
            flags.append("HISTO_OUTLIER")
            if str(params.get("HISTO_OUTLIER_MODE", "ALERTE")).upper() == "REJET":
                out.etape, out.kwh = "NC", None

    if out.kwh is None:
        if theo.kwh is not None:
            out.etape, out.kwh, out.source_theorique = "4", theo.kwh, theo.source
            flags.append("THEORETICAL")
            if theo.f_origine == "DEFAUT":
                flags.append("F_DEFAULT")
        else:
            flags.append("NO_LOAD_MANUAL")

    out.confiance = CONFIANCE.get(out.etape)
    out.indicateurs = flags
    return out

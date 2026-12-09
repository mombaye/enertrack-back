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

Étape 5 (fournisseurs tiers) et prorata de mise en service : non implémentés,
faute de données (montants tiers, dates de raccordement — DA-09).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from statistics import median
from typing import Optional

D0 = Decimal("0")
ALGO_VERSION = "1.0.0"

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
}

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


def calibrer_s(sites: list[tuple], params: dict) -> tuple[Decimal, int, str]:
    """
    ES-07 : S = conso journalière du mois de l'année N−1 / moyenne journalière
    des 3 mois précédents de N−1, sur les sites ayant les 4 factures, bornée
    0,90–1,10 ; 1,00 sous 100 sites. ``sites`` = [(journalier_mois, [j1, j2, j3]), …].
    Agrégation : rapport des sommes (règle à confirmer avec la spécification).
    """
    if params.get("S_FORCE") not in (None, ""):
        return Decimal(str(params["S_FORCE"])), 0, "FORCE"
    num = den = D0
    n = 0
    for j_mois, precedents in sites:
        if j_mois is None or not precedents or len(precedents) < 3 or any(p is None or p <= 0 for p in precedents):
            continue
        if j_mois <= 0:
            continue
        num += Decimal(str(j_mois))
        den += sum(Decimal(str(p)) for p in precedents) / Decimal(len(precedents))
        n += 1
    if n < int(params["S_MIN_SITES"]) or den <= D0:
        return Decimal("1.00"), n, "DEFAUT"
    s = _borner(num / den, params["S_BORNES"])
    return s.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP), n, "CALCULE"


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
    charge_w: Optional[Decimal] = None              # charge du site (W)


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
    source_theorique: Optional[str] = None          # TARGET / LOAD


def estimer(e: EntreeSite, k: Decimal, s: Decimal, params: dict) -> SortieSite:
    if e.hors_perimetre:
        return SortieSite(etape="0", kwh=D0, confiance=None, indicateurs=["OUT_OF_SCOPE"])

    flags: list[str] = []
    D = e.nb_jours
    mesure, f = mesure_mensuelle(e.mesure_delta_kwh, e.mesure_jours, D, params)
    if f:
        flags.append(f)
    acm, _ = mesure_mensuelle(e.acm_delta_kwh, e.acm_jours, D, params)
    h, h_nb = historique(e.factures, D, s, params)
    cible = _d(e.cible_kwh) if e.cible_kwh is not None and _d(e.cible_kwh) > D0 else None
    reference = h if h is not None else cible

    out = SortieSite(etape="NC", kwh=None, confiance=None, mesure_kwh=mesure, acm_kwh=acm,
                     histo_kwh=h, histo_nb=h_nb, reference_kwh=reference)

    # Garde-fous : une mesure à zéro ou aberrante est écartée (= pas de mesure)
    if mesure is not None:
        g = garde_fou(mesure, reference, params)
        if g:
            flags.append(g)
            mesure = None

    tol_h = _p(params, "ESTIM_TOLERANCE_HISTO")
    tol_acm = _p(params, "ESTIM_TOLERANCE_ACM")

    if mesure is not None and h is not None and h > D0:
        if abs(mesure / h - 1) <= tol_h:
            out.etape, out.kwh = "1", mesure * k
        else:
            flags.append("MEASURE_REJECTED")
            out.etape, out.kwh = "2a", h
    elif mesure is not None and h is None:
        if acm is not None and mesure > D0 and abs(acm / mesure - 1) <= tol_acm:
            out.etape, out.kwh = "3", mesure * k
        else:
            flags.append("MEASURE_NOT_CONFIRMED")
    elif h is not None:
        out.etape, out.kwh = "2b", h

    if out.kwh is None:
        charge = _d(e.charge_w)
        if cible is not None:
            out.etape, out.kwh, out.source_theorique = "4", cible, "TARGET"
            flags.append("THEORETICAL")
        elif charge is not None and charge > D0:
            out.etape, out.kwh, out.source_theorique = "4", charge * 24 * Decimal(D) / Decimal("1000"), "LOAD"
            flags.append("THEORETICAL")

    out.confiance = CONFIANCE.get(out.etape)
    out.indicateurs = flags
    return out

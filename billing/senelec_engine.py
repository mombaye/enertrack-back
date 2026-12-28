# billing/senelec_engine.py
"""
Moteur tarifaire SENELEC unique (exigence TR-03 du dossier Améliorations v1.1).

Une fonction pure, ``calculer_htva``, appelée par les deux modules :
  - la certification recalcule une facture importée ;
  - l'estimation chiffre une consommation estimée.

Aucune valeur métier n'est codée en dur dans le calcul : tarifs (TariffRate,
datés) et paramètres (GridParameter, datés) sont passés en entrée. Les valeurs
par défaut ci-dessous ne servent que si la table des paramètres est vide ou
inaccessible ; la migration billing/0016 les recopie dans la table, avec leur
source.

Deux branches (aiguillage par code tarif) :
  - clients spéciaux (PGP, PFP, DGP, MTCU, MTG, MTLU, …) : K1/K2, majoration
    transformateur, prime fixe, pénalité de dépassement, cos φ, TCO, redevance ;
  - clients généraux BT (DPP, DMP, PPP, PMP) : trois tranches dont les largeurs
    (base 60 jours) sont proratisées puis tronquées, TCO, redevance.
Tout autre code → « type non pris en charge », jamais un calcul par défaut.

La TVA n'est pas calculée : elle attend la décision D2.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Optional

logger = logging.getLogger(__name__)

D0 = Decimal("0")
D30 = Decimal("30")
D60 = Decimal("60")

# Version du moteur : à incrémenter à chaque changement de formule (TR-06).
ENGINE_VERSION = "1.2.0"   # 1.2.0 : taux cos φ imposé (estimation, A6 de la note grid du 22/12/2026)

# ─────────────────────────────────────────────────────────────────────────────
# Paramètres par défaut (repli si GridParameter est vide ou inaccessible)
# ─────────────────────────────────────────────────────────────────────────────
DEFAULT_PARAMS: dict = {
    # Aiguillage (TR-03)
    "POLICES_CLIENT_SPECIAL": ["PGP", "PFP", "DGP", "MTCU", "MTG", "MTLU", "HTG", "HTS", "EP"],
    "POLICES_CLIENT_GENERAL": ["DPP", "DMP", "PPP", "PMP"],
    # Taxe communale : polices raccordées en BT (critère du sigle tant que la
    # tension de raccordement par site n'est pas disponible — DA-05, CE-13).
    "TCO_POLICES": ["PGP", "PFP", "DGP", "DPP", "DMP", "PPP", "PMP"],
    "TCO_TAUX": "0.025",
    # Largeur des tranches BT en kWh pour 60 jours : [LCT1, LCT2], 3e = le reste
    "TRANCHES_BT_60J": {"DPP": [150, 100], "DMP": [50, 250], "PPP": [50, 450], "PMP": [100, 400]},
    # Redevance mensuelle (FCFA / 30 jours), proratisée au nombre de jours (HA-01)
    "REDEVANCE_MENSUELLE": {
        "DPP": 429, "PPP": 429, "DMP": 1427, "PMP": 1427,
        "MTG": 15850, "MTLU": 15850, "MTCU": 15850, "PGP": 15850, "PFP": 15850, "DGP": 15850,
    },
    # Barème cos φ : [borne basse, borne haute, taux %] sur cos φ arrondi à 2 décimales
    "BAREME_COSPHI": [
        ["1.00", "1.00", "-3.75"], ["0.99", "0.99", "-3.00"], ["0.98", "0.98", "-2.25"],
        ["0.97", "0.97", "-1.50"], ["0.96", "0.96", "-0.75"], ["0.80", "0.95", "0"],
        ["0.75", "0.79", "5"], ["0.70", "0.74", "10"], ["0.65", "0.69", "15"],
        ["0.60", "0.64", "20"], ["0.55", "0.59", "30"], ["0.50", "0.54", "40"],
        ["0.45", "0.49", "50"], ["0.40", "0.44", "65"], ["0.01", "0.39", "80"],
    ],
    # Pertes transformateur : kVA → [αa, βa] ; lecture au palier inférieur ou égal
    "PERTES_TRANSFO": {
        "25": ["0.028", "0.115"], "50": ["0.022", "0.19"], "75": ["0.0198", "0.255"],
        "100": ["0.0175", "0.32"], "125": ["0.0163", "0.3783"], "160": ["0.0147", "0.46"],
        "200": ["0.0143", "0.55"], "225": ["0.0137", "0.6"], "250": ["0.013", "0.65"],
        "275": ["0.0128", "0.6962"], "300": ["0.0125", "0.7423"], "315": ["0.0124", "0.77"],   # HA-03, voir billing/0019
        "350": ["0.0120", "0.8359"], "375": ["0.0118", "0.8829"], "400": ["0.0115", "0.93"],
        "425": ["0.0114", "0.9725"], "450": ["0.0113", "1.015"], "475": ["0.0111", "1.0575"],
        "500": ["0.0109", "1.1"], "525": ["0.0109", "1.1385"], "550": ["0.0107", "1.1769"],
        "575": ["0.0106", "1.2154"], "600": ["0.0105", "1.2538"], "625": ["0.0103", "1.2923"],
        "630": ["0.0103", "1.30"], "650": ["0.0102", "1.3308"],
    },
    "PENALITE_DEPASSEMENT_COEF": "1.5",
    # Seuils de la certification (CE-08, CE-09, CE-19) — valeurs actuelles
    # conservées tant que les décisions ne sont pas prises.
    "SEUIL_VARIATION_MONTANT_PCT": "7",       # D1 : 5 ou 7
    "SEUIL_CERTIF_MESURE": "0.05",            # |mesure / facturé − 1| ≤ 5 % → certifié
    "SEUIL_ANALYSE_MESURE": "0.50",           # ≤ 50 % → analyses ; au-delà → mesure à vérifier
    "SEUIL_INCOHERENCE_RATIOS": "0.50",       # |ratio période − ratio 30 j| maximal
    "JOURS_DERNIERE_FACTURE_ANCIENNE": 60,    # CE-19 : 45 (spécial) / 90 (général) proposés
    # Estimation (A6.3, réponse B5) : cos φ d'un site non mesuré = taux du barème des dernières factures.
    #   PRUDENTE : malus toujours repris ; bonus repris seulement si CHACUNE des N dernières factures a un bonus ;
    #   MOYENNE  : moyenne des N dernières factures, bonus compris ;  AUCUNE : poste cos φ nul (règle v1.1).
    "COSPHI_ESTIMATION_REGLE": "PRUDENTE",
    "COSPHI_ESTIMATION_NB_FACTURES": 3,
}

PARAM_SOURCES: dict = {
    "BAREME_COSPHI": "Mesuré sur 1 808 factures SENELEC importées (taux imprimé / montant énergie), 09/12/2026",
    "PERTES_TRANSFO": "Table du moteur de certification ; palier 630 kVA βa = 1,30 vérifié sur 2 factures (1,33 auparavant)",
    "REDEVANCE_MENSUELLE": "Analyse certification v4 (HA-01) ; PMP 1 427/mois vérifié sur 105 factures. À confirmer SENELEC (DA-01)",
    "TRANCHES_BT_60J": "Analyse certification v4, module 14 ; troncature vérifiée sur factures PMP",
    "COSPHI_ESTIMATION_REGLE": "Réponse B5 proposée le 28/12/2026 (prudence comptable) — à faire valider par la Finance",
}


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def d(x) -> Decimal:
    """Convertit en Decimal ; None ou valeur illisible → 0."""
    if x is None:
        return D0
    try:
        return Decimal(str(x))
    except (InvalidOperation, ValueError):
        return D0


def q3(x: Decimal) -> Decimal:
    return x.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)


def normalize_police(raw: str | None) -> str | None:
    """Extrait le code police (ex. 'MT (DGP)' → 'DGP')."""
    if not raw:
        return None
    s = str(raw).strip().upper()
    m = re.search(r"\(([^)]+)\)", s)
    if m:
        return m.group(1).strip().upper()
    return s or None


def get_params(ref_date: date | None = None, extra_defaults: dict | None = None) -> dict:
    """
    Paramètres en vigueur à ``ref_date`` : valeurs par défaut (plus celles d'un
    module appelant, ``extra_defaults``), remplacées par les lignes GridParameter
    valides à cette date (la plus récente l'emporte).
    """
    params = dict(DEFAULT_PARAMS)
    if extra_defaults:
        params.update(extra_defaults)
    ref = ref_date or date.today()
    try:
        from django.db.models import Q
        from billing.models import GridParameter

        rows = (
            GridParameter.objects
            .filter(date_debut__lte=ref)
            .filter(Q(date_fin__isnull=True) | Q(date_fin__gte=ref))
            .order_by("cle", "date_debut")
            .values_list("cle", "valeur")
        )
        for cle, valeur in rows:   # tri croissant : la plus récente écrase
            params[cle] = valeur
    except Exception as exc:       # table absente (migration non jouée), base indisponible
        logger.warning("[senelec_engine] paramètres par défaut utilisés : %s", exc)
    return params


def segment(police: str | None, params: dict) -> str | None:
    """'SPECIAL', 'GENERAL' ou None (type non pris en charge)."""
    if not police:
        return None
    if police in params["POLICES_CLIENT_SPECIAL"]:
        return "SPECIAL"
    if police in params["POLICES_CLIENT_GENERAL"]:
        return "GENERAL"
    return None


@dataclass
class TarifValeurs:
    k1: Decimal
    k2: Decimal
    k3: Optional[Decimal]
    prime_fixe: Decimal
    source: str = ""


def charger_tarif(police: str, ref_date: date) -> TarifValeurs | None:
    """Grille TariffRate en vigueur à la date de début de période (CE-11)."""
    from billing.models import TariffRate

    tr = (
        TariffRate.objects
        .filter(category__iexact=police, date_debut__lte=ref_date, date_fin__gte=ref_date)
        .order_by("-date_debut")
        .first()
    )
    if not tr:
        return None
    return TarifValeurs(
        k1=d(tr.energie_k1), k2=d(tr.energie_k2),
        k3=d(tr.energie_k3) if tr.energie_k3 is not None else None,
        prime_fixe=d(tr.prime_fixe),
        source=f"TariffRate#{tr.pk} {tr.date_debut}→{tr.date_fin}",
    )


def coefficients_pertes(puissance_kva, params: dict) -> tuple[Decimal, Decimal] | None:
    """
    (αa, βa) au palier inférieur ou égal à la puissance du transformateur.
    Sous le premier palier : premier palier. Au-delà du dernier palier : None
    (aucune majoration — constaté sur toutes les factures > 650 kVA importées).
    """
    if puissance_kva is None:
        return None
    kva = d(puissance_kva)
    if kva <= D0:
        return None
    table = {Decimal(str(k)): v for k, v in params["PERTES_TRANSFO"].items()}
    paliers = sorted(table)
    if kva > paliers[-1]:
        return None
    retenu = paliers[0]
    for p in paliers:
        if p <= kva:
            retenu = p
    a, b = table[retenu]
    return Decimal(str(a)), Decimal(str(b))


def taux_cosphi(cosphi, params: dict) -> tuple[Decimal | None, str | None]:
    """
    Taux cos φ en % pour un cos φ arrondi à 2 décimales.
    (None, None)      : cos φ absent (≤ 0 ou non renseigné) → poste nul ;
    (None, "message") : cos φ hors barème → calcul impossible, jamais 0 silencieux.
    """
    if cosphi is None:
        return None, None
    cp = d(cosphi)
    if cp <= D0:
        return None, None
    cp = cp.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    for lo, hi, taux in params["BAREME_COSPHI"]:
        if Decimal(str(lo)) <= cp <= Decimal(str(hi)):
            return Decimal(str(taux)), None
    return None, f"cos φ {cp} hors barème"


# ─────────────────────────────────────────────────────────────────────────────
# Moteur
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class Quantites:
    """Quantités à chiffrer : lues sur une facture ou issues d'une estimation."""
    police: str
    nb_jours: int
    # Clients spéciaux
    conso_k1: Decimal = D0
    conso_k2: Decimal = D0
    rappel_k1: Decimal = D0
    rappel_k2: Decimal = D0
    puissance_transfo: Optional[Decimal] = None
    h1: Optional[Decimal] = None          # heures transformateur ; None → 24 × NbJ
    cosphi: Optional[Decimal] = None      # None → poste cos φ nul
    taux_cosphi_impose: Optional[Decimal] = None   # estimation : taux en % déjà décidé (remplace cosphi) ; certification : None
    ps: Decimal = D0
    pmax: Decimal = D0
    # Clients généraux BT : énergie totale (index unique)
    conso_bt: Decimal = D0


@dataclass
class ResultatTarif:
    htva: Optional[Decimal] = None
    erreur: Optional[str] = None
    segment: Optional[str] = None
    montant_k1: Decimal = D0
    montant_k2: Decimal = D0
    montant_k3: Decimal = D0
    majoration_kwh: Decimal = D0
    majoration_k1_kwh: Decimal = D0        # part de la majoration portée en K1 (le reste est en K2)
    prime_fixe: Decimal = D0
    penalite: Decimal = D0
    montant_nrj: Decimal = D0
    montant_cosphi: Decimal = D0
    montant_tco: Decimal = D0
    montant_redevance: Decimal = D0
    tranches: tuple = ()
    notes: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.erreur is None and self.htva is not None


def calculer_htva(qte: Quantites, tarif: TarifValeurs | None, params: dict) -> ResultatTarif:
    """Montant HTVA SENELEC d'une période. Fonction pure (aucun accès base)."""
    res = ResultatTarif()
    police = qte.police
    seg = segment(police, params)
    res.segment = seg
    if seg is None:
        res.erreur = f"Type de tarif non pris en charge : {police or 'non renseigné'}"
        return res
    if tarif is None:
        res.erreur = f"Tarif introuvable pour {police}"
        return res
    if not qte.nb_jours or qte.nb_jours <= 0:
        res.erreur = "Nombre de jours de la période manquant"
        return res

    nb_j = Decimal(str(qte.nb_jours))

    if seg == "GENERAL":
        lct = params["TRANCHES_BT_60J"].get(police)
        if not lct:
            res.erreur = f"Tranches BT non paramétrées pour {police}"
            return res
        e = max(D0, d(qte.conso_bt))
        # Largeurs proratisées puis tronquées à l'entier (HA-05)
        s1 = (Decimal(str(lct[0])) * nb_j / D60).to_integral_value(rounding=ROUND_DOWN)
        s2 = (Decimal(str(lct[1])) * nb_j / D60).to_integral_value(rounding=ROUND_DOWN)
        t1 = min(e, s1)
        t2 = min(max(e - s1, D0), s2)
        t3 = max(e - s1 - s2, D0)
        tarif_k3 = tarif.k3 if tarif.k3 is not None else tarif.k2
        res.tranches = (t1, t2, t3, s1, s2)
        res.montant_k1 = t1 * tarif.k1
        res.montant_k2 = t2 * tarif.k2
        res.montant_k3 = t3 * tarif_k3
        res.montant_nrj = res.montant_k1 + res.montant_k2 + res.montant_k3
    else:
        k1 = d(qte.conso_k1)
        k2 = d(qte.conso_k2)
        # Majoration transformateur, rappels inclus (CE-07), au kWh entier
        coef = coefficients_pertes(qte.puissance_transfo, params)
        if coef is not None:
            aa, ba = coef
            wa = k1 + k2 + d(qte.rappel_k1) + d(qte.rappel_k2)
            if qte.h1 is None or d(qte.h1) <= D0:
                h1 = Decimal("24") * nb_j
                res.notes.append("H1 absent : 24 h × jours")
            else:
                h1 = d(qte.h1)
            base = k1 + k2
            # Pièce de rappel seul (aucune énergie relevée sur la période) :
            # SENELEC n'applique pas de majoration (constaté sur les factures importées).
            if wa > D0 and base > D0:
                ma = (aa * wa + ba * h1).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                ma_k1 = (ma * k1 / base).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                res.majoration_kwh = ma
                res.majoration_k1_kwh = ma_k1
                k1 = k1 + ma_k1
                k2 = k2 + (ma - ma_k1)
        res.montant_k1 = (k1 + d(qte.rappel_k1)) * tarif.k1
        res.montant_k2 = (k2 + d(qte.rappel_k2)) * tarif.k2
        pf = tarif.prime_fixe
        ps = d(qte.ps)
        res.prime_fixe = pf / D30 * ps * nb_j                                  # × PS (CE-01)
        depassement = max(D0, d(qte.pmax) - ps)
        res.penalite = Decimal(str(params["PENALITE_DEPASSEMENT_COEF"])) * pf / D30 * depassement * nb_j
        res.montant_nrj = res.montant_k1 + res.montant_k2 + res.prime_fixe + res.penalite
        if qte.taux_cosphi_impose is not None:
            taux, err = d(qte.taux_cosphi_impose), None
        else:
            taux, err = taux_cosphi(qte.cosphi, params)
        if err:
            res.erreur = err
            return res
        if taux is not None:
            res.montant_cosphi = res.montant_nrj * taux / Decimal("100")

    if police in params["TCO_POLICES"]:
        res.montant_tco = Decimal(str(params["TCO_TAUX"])) * (res.montant_nrj + res.montant_cosphi)

    redevance = params["REDEVANCE_MENSUELLE"].get(police)
    if redevance is None:
        res.notes.append(f"Redevance non paramétrée pour {police}")
    else:
        res.montant_redevance = Decimal(str(redevance)) / D30 * nb_j

    res.htva = q3(res.montant_nrj + res.montant_cosphi + res.montant_tco + res.montant_redevance)
    return res


def quantites_depuis_facture(invoice, police: str, nb_jours: int) -> Quantites:
    """Lit les quantités d'une SonatelInvoice."""
    k1 = max(D0, d(invoice.nouvel_index_k1) - d(invoice.ancien_index_k1))
    k2 = max(D0, d(invoice.nouvel_index_k2) - d(invoice.ancien_index_k2))
    h1 = invoice.conso_h1
    if h1 is None and invoice.nouvel_index_h1 is not None and invoice.ancien_index_h1 is not None:
        h1 = d(invoice.nouvel_index_h1) - d(invoice.ancien_index_h1)
    conso_bt = d(invoice.conso_facturee)
    if conso_bt <= D0:
        conso_bt = max(D0, d(invoice.ni_cg) - d(invoice.ai_cg))
    return Quantites(
        police=police, nb_jours=nb_jours,
        conso_k1=k1, conso_k2=k2,
        rappel_k1=d(invoice.rappel_k1), rappel_k2=d(invoice.rappel_k2),
        puissance_transfo=invoice.puissance_transfo,
        h1=d(h1) if h1 is not None else None,
        cosphi=invoice.valeur_cosinus_phi,
        ps=d(invoice.puissance_souscrite), pmax=d(invoice.puissance_max_relevee),
        conso_bt=conso_bt,
    )

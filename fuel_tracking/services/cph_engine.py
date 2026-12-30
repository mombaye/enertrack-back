# fuel_tracking/services/cph_engine.py
"""
Moteur Suivi Carburant / CPH — instruction globale validée + abaque CPH GE
PRP 50 Hz (décision métier du 28/09/2026).

Calcul au grain site/jour sur la plage EXACTE demandée (jamais ramenée au
mois), à partir des faits bruts Snowflake stockés dans FuelSiteDailyFacts.
Aucune valeur inventée : une donnée absente reste None avec un motif, aucun
COALESCE(…, 0), aucun repli silencieux — chaque jour garde la source retenue
et le motif de rejet des autres sources.

Chaîne de calcul (instruction §4 à §7) :
  runtime_ge_h      priorité DSE > redresseur (off-grid) > Day DG On > compteur
                    terrain, parmi les sources disponibles ≥ 50 % de la période
  p_ge_retenue_kw   outdoor : production GE / runtime DSE, sinon P_DC / rendement
                    indoor  : P_DC pendant GE / rendement + load AC historique
  charge_ge         p_ge_retenue_kw / p_ge_prp_kw
  cph_l_h           a·charge² + b·charge + c   (courbe PRP validée uniquement)
  conso_l_jour      runtime_ge_h × cph_l_h
  conso_stock_l     initial + livraisons + rajouts − retraits − vols − vidanges − final
  ecart_l           conso_stock_l − conso_theorique_l
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from fuel_tracking.services import cph_power_v2 as _PW2
from fuel_tracking.services.regle_certification import CERTIFIE, certifier

RULE_VERSION = "CPH-PRP-50HZ-2026-12-29"  # C9 : le redresseur n'est plus un temps de marche du GE quand Day DG On existe

# Sources puissance issues de la cascade de médianes (cph_power_v2)
PW_MEDIANE_JOUR = _PW2.SRC_JOUR
PW_MEDIANE_MOIS = _PW2.SRC_MOIS
PW_MEDIANE_PERIODE = _PW2.SRC_PERIODE

# Seuils adaptés aux agrégats journaliers (1 valeur/jour, pas des intervalles 5 min).
# Les seuils d'origine (min_month=30, min_period=30) supposent de la mesure sub-journalière.
# Ici : 1 jour = 1 mesure → on abaisse pour rester cohérent avec les données disponibles.
_DAILY_FACTS_THRESHOLDS = _PW2.Thresholds(
    min_day=1,         # 1 agrégat journalier suffit pour la médiane du jour
    min_month=5,       # ≥ 5 jours distincts dans le mois civil
    min_month_days=5,
    min_period=3,      # ≥ 3 jours distincts dans la période sélectionnée
    min_period_days=3,
    dispersion_ratio=2.0,
)

D0 = Decimal("0")
MIN_AVAILABILITY = Decimal("0.5")
RUNTIME_MAX_H = Decimal("24")
SLOT_H = Decimal("5") / Decimal("60")
TRACKER_MIN_COVERAGE_MIN = 1296          # 90 % de 1 440 min : intervalles continus
AC_REFERENCE_LOOKBACK_DAYS = 60          # historique indoor avant le début de période
AC_REFERENCE_MIN_DAYS = 5                # jours de référence minimum pour la médiane
POWER_CAP_RATIO = Decimal("1.05")        # refus au-delà de 105 % × kVA × cos φ
EXTRAPOLATION_BELOW = Decimal("0.5")     # charge < 50 % : estimation mathématique
MAX_PERIOD_DAYS = 92                     # écran Contrôle CPH (détail jour par jour)
MAX_PERIOD_DAYS_CONSO = 366              # Suivis Consommations : simulation sur toute période (23/12/2026)

# Sources runtime (priorité stricte, instruction §4)
RT_DSE = "DSE"
RT_REDRESSEUR = "REDRESSEUR"
RT_DAY_DG_ON = "DAY_DG_ON"
RT_COMPTEUR = "COMPTEUR_TERRAIN"
RUNTIME_PRIORITY = [RT_DSE, RT_REDRESSEUR, RT_DAY_DG_ON, RT_COMPTEUR]
# Champs bruts Snowflake d'heures de marche : présents mais rejetés → RUNTIME_NON_QUALIFIE.
RAW_RUNTIME_FIELDS = ("dse_runtime_h", "dg_on_runtime_h", "tracker_runtime_h", "rectifier_active_slots")
RUNTIME_LABEL_SHORT = {RT_DSE: "DSE", RT_REDRESSEUR: "redresseur", RT_DAY_DG_ON: "Day DG On", RT_COMPTEUR: "compteur"}
RUNTIME_LABELS = {
    RT_DSE: "DSE / contrôleur GE (GENSET_REPORT.DG_RUNTIME_CONTROLLER)",
    RT_REDRESSEUR: "Redresseur actif, créneaux 5 min (RECTIFIER_EFFICIENCY_STATUS)",
    RT_DAY_DG_ON: "Day DG On (GENSET_REPORT.DG_RUNTIME_CALCULATED)",
    RT_COMPTEUR: "Compteur horaire terrain (GFMS_DATA_TRACKER_NC)",
}

# Sources puissance (instruction §5)
PW_PRODUCTION = "PRODUCTION_GE"
PW_DC_REDRESSEUR = "DC_REDRESSEUR"
PW_INDOOR = "ESTIMATION_HISTORIQUE_LOAD_AC"   # P_DC pendant GE + load AC historique (jamais ACT_ACTIVE_POWER_AVG direct)

# Méthodes de puissance (chaîne de repli, dans cet ordre) et codes de rejet par méthode
PM_DIRECT = "DIRECT_DSE_PRODUCTION"
PM_PDC = "PDC_REDRESSEUR"
PM_INDOOR = "INDOOR_PDC_LOAD_AC"
POWER_METHODS = (PM_DIRECT, PM_PDC, PM_INDOOR)
PR_P_DSE_INDISPONIBLE = "P_DSE_INDISPONIBLE"
PR_P_DSE_INCOHERENTE = "P_DSE_INCOHERENTE"
PR_PDC_GE_INDISPONIBLE = "PDC_GE_INDISPONIBLE"
PR_PDC_NEGATIF = "PDC_NEGATIF"
PR_LOAD_AC_INDISPONIBLE = "LOAD_AC_INDISPONIBLE"
PR_LOAD_AC_INCOHERENT = "LOAD_AC_INCOHERENT"
PR_LOAD_AC_UNITE_SUSPECTE = "LOAD_AC_UNITE_SUSPECTE"
PR_CONFIGURATION_INCONNUE = "CONFIGURATION_INCONNUE"
BATTERIE_NON_INTEGREE = "BATTERIE_NON_INTEGREE — validation du sens énergétique requise"

# Statuts du load AC historique indoor : une médiane à 0 n'est valable que si elle est mesurée.
AC_QUALIFIE = "LOAD_AC_QUALIFIE"
AC_MESURE_ZERO = "LOAD_AC_MESURE_ZERO"
AC_INDISPONIBLE = PR_LOAD_AC_INDISPONIBLE
AC_INCOHERENT = PR_LOAD_AC_INCOHERENT
AC_UNITE_SUSPECTE = PR_LOAD_AC_UNITE_SUSPECTE

# Statuts séparés CPH / rapprochement stock
SC_CPH_CALCULE = "CPH_CALCULE"
SC_CPH_PARTIEL = "CPH_PARTIEL"
SC_CPH_NON_CALCULE = "CPH_NON_CALCULE"
SR_CALCULE = "RAPPROCHEMENT_CALCULE"
SR_STOCK_ABSENT = "RAPPROCHEMENT_NON_CALCULE_STOCK_ABSENT"
SR_MOUVEMENTS_ABSENTS = "RAPPROCHEMENT_NON_CALCULE_MOUVEMENTS_ABSENTS"
SR_CPH_INCOMPLET = "RAPPROCHEMENT_NON_CALCULE_CPH_INCOMPLET"

# Périmètre : seuls les sites avec GE confirmé par Snowflake (DG_COUNT > 0) sont calculés ;
# les autres sites du référentiel sont affichés « hors calcul » avec leur motif, jamais à 0 L.
PERIMETRE_GE = "GE"
PERIMETRE_SANS_GE = "SANS_GE"
SC_NON_CONCERNE = "NON_CONCERNE_SANS_GE"
MC_SITE_SANS_GE = "SITE_SANS_GE"
MC_GE_A_CONFIRMER = "GE_NON_CONFIRME_SNOWFLAKE"
C_NON_CONCERNE = "NON_CONCERNE_SANS_GE"
R_NON_CONCERNE = "NON_CONCERNE"

# Puissance active nominale estimée du GE = kVA de la courbe × facteur de puissance (0,8 par défaut).
NOMINAL_POWER_FACTOR = Decimal("0.8")

# Motifs précis d'absence de CPH (cph_l_h = NULL, conso_estimee_l = NULL)
MC_RUNTIME_INDISPONIBLE = "RUNTIME_INDISPONIBLE"
MC_RUNTIME_NON_QUALIFIE = "RUNTIME_NON_QUALIFIE"
MC_PUISSANCE_INDISPONIBLE = "PUISSANCE_INDISPONIBLE"
PW_SAISIE = "PUISSANCE_SAISIE"   # lot R3 § 4 : puissance du GE saisie (Energy Desk Manager local)
MC_PUISSANCE_HORS_LIMITE = "PUISSANCE_HORS_LIMITE"
MC_PUISSANCE_NOMINALE_ABSENTE = "PUISSANCE_NOMINALE_ABSENTE"
MC_RENDEMENT_INVALIDE = "RENDEMENT_REDRESSEUR_INVALIDE"
MC_COURBE_CPH_MANQUANTE = "COURBE_CPH_MANQUANTE"
MC_MAPPING_A_VALIDER = "MAPPING_GE_A_VALIDER"
MC_MODELE_AMBIGU = "MODELE_GE_AMBIGU"
MC_SITE_MULTI_GE = "SITE_MULTI_GE"
MC_TYPE_GE_ABSENT = "TYPE_GE_ABSENT"
MC_PERIODE_INCOMPLETE = "PERIODE_INCOMPLETE"   # jour postérieur à la dernière synchronisation Snowflake

# Statuts journaliers
DAY_CPH_CALCULE = "CPH_CALCULE"
DAY_GE_ARRET = "GE_A_L_ARRET"
DAY_RUNTIME_ABSENT = "RUNTIME_ABSENT"
DAY_PUISSANCE_ABSENTE = "PUISSANCE_ABSENTE"
DAY_COURBE_ABSENTE = "COURBE_ABSENTE"
DAY_PUISSANCE_HORS_PLAFOND = "PUISSANCE_HORS_PLAFOND"
DAY_CPH_HORS_DOMAINE = "CPH_HORS_DOMAINE"

# Statuts de période (CPH)
CPH_COMPLET = "COMPLET"
CPH_PARTIEL = "PARTIEL"
CPH_NON_CALCULE_PERIODE = "NON_CALCULE"

# Statuts rapprochement : règle UNIQUE du module Fuel (lot R1, addendum PO-1 du 17/12/2026) → Certifié / Non certifié ; les
# deux statuts « non calculable » (données incomplètes, CPH non calculé) gardent leur raison. Le niveau intermédiaire
# « à justifier » de l'ancienne règle CPH-PRP-50HZ-2026-10-02 (max(100 L ; 10 %) / max(200 L ; 20 %)) est supprimé ; l'ancien
# statut reste publié à côté pendant un mois (champ statut_ancien, § 1.4).
R_CERTIFIE = "CERTIFIE"
R_NON_CERTIFIE = "NON_CERTIFIE"
R_DONNEES_INCOMPLETES = "DONNEES_INCOMPLETES"
R_CPH_NON_CALCULE = "CPH_NON_CALCULE"
R_SEVERITY = {R_CERTIFIE: 1, R_DONNEES_INCOMPLETES: 2, R_CPH_NON_CALCULE: 3, R_NON_CERTIFIE: 5}
R_ANCIEN_OK, R_ANCIEN_A_JUSTIFIER, R_ANCIEN_A_INVESTIGUER = "OK", "A_JUSTIFIER", "A_INVESTIGUER"   # ancienne règle (affichage § 1.4)
LIVRAISONS_ENOC_A_CONTROLER = "LIVRAISONS_ENOC_A_CONTROLER"
LIVRAISONS_ENOC_RACCORDEES = "LIVRAISONS_ENOC_RACCORDEES"

OBSERVATION_VALIDATED_STATUSES = {"valide", "validee", "validated", "ok"}

DEFAULT_THRESHOLDS = {
    "seuil_ok_pct": Decimal("10"), "seuil_aj_pct": Decimal("20"),
    "seuil_ok_l": Decimal("100"), "seuil_aj_l": Decimal("200"),
}


@dataclass
class Curve:
    curve_id: str
    label: str
    status: str
    prp_kva: Decimal
    prp_kw: Decimal
    power_factor: Decimal
    a: Decimal
    b: Decimal
    c: Decimal
    source: str = ""


@dataclass
class SiteContext:
    site_id: str
    country: str | None = None
    data_id: int | None = None
    site_name: str | None = None
    zone: str | None = None
    kind: str | None = None                 # "INDOOR" / "OUTDOOR" / None
    kind_source: str | None = None
    grid_supply: str | None = None
    off_grid: bool | None = None
    dg_count: int | None = None
    ge_label: str | None = None
    curve: Curve | None = None
    curve_reason: str | None = None         # pourquoi aucune courbe n'est appliquée
    data_issue: str | None = None           # anomalie bloquante de rattachement des faits
    match: dict | None = None               # correspondance plaque → courbe (statut, score, méthode…)
    curve_code: str | None = None           # motif précis si curve est None (COURBE_CPH_MANQUANTE…)
    ge_kva: Decimal | None = None           # puissance nominale de l'inventaire (Base GE), information
    facture_avec_ge: bool | None = None     # fichier ESCO « Facturation avec GE » (information, non bloquant)
    site_type: str | None = None            # On-Grid / Off-Grid (Base GE, sinon Snowflake)
    configuration_fichier: str | None = None  # Indoor / Outdoor déclaré dans le fichier de facturation
    puissance_saisie_kw: Decimal | None = None  # lot R3 § 4 : puissance du GE saisie (dernier recours, tracée)
    puissance_saisie_detail: str | None = None


@dataclass
class Observation:
    start: date
    end: date
    opening_fuel_l: Decimal | None
    closing_fuel_l: Decimal | None
    fuel_deliveries_l: Decimal | None
    fuel_transfer_in_l: Decimal | None
    fuel_transfer_out_l: Decimal | None
    fuel_theft_l: Decimal | None
    fuel_drain_l: Decimal | None
    observation_status: str | None = None
    comment: str | None = None
    justificatif: str | None = None
    import_file: str | None = None
    import_id: int | None = None


@dataclass
class EngineSettings:
    enoc_deliveries_connected: bool = False
    thresholds: dict = field(default_factory=lambda: dict(DEFAULT_THRESHOLDS))
    nominal_power_factor: Decimal = NOMINAL_POWER_FACTOR
    ac_w_to_kw_divisor: Decimal = Decimal("1000")
    # Dernier jour synchronisé depuis Snowflake : au-delà, un jour sans fait = PERIODE_INCOMPLETE.
    data_until: date | None = None
    # Plage de plausibilité de la consommation spécifique (L/kWh) : ~0,25-0,30 à charge correcte,
    # plus élevée à faible charge. Hors plage = alerte (jamais bloquant, jamais corrigé).
    sfc_min_l_kwh: Decimal = Decimal("0.20")
    sfc_max_l_kwh: Decimal = Decimal("0.50")


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _dec(v) -> Decimal | None:
    if v is None:
        return None
    return v if isinstance(v, Decimal) else Decimal(str(v))


def _q(v: Decimal | None, places: str = "0.001") -> Decimal | None:
    return None if v is None else v.quantize(Decimal(places), rounding=ROUND_HALF_UP)


def daterange(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def normalize_label(label: str | None) -> str:
    return " ".join(str(label or "").lower().split())


def is_off_grid(grid_supply: str | None) -> bool | None:
    """GRID_SUPPLY_MODIFIED brut → True (off-grid) / False (réseau) / None (inconnu)."""
    if grid_supply is None or not str(grid_supply).strip():
        return None
    g = str(grid_supply).lower().replace("_", "-").replace(" ", "")
    if "off" in g or g in ("no", "non", "none", "0", "false"):
        return True
    if "on" in g or "grid" in g or g in ("yes", "oui", "1", "true"):
        return False
    return None


def _efficiency_ok(eff: Decimal | None) -> bool:
    return eff is not None and D0 < eff <= Decimal("1")


# ─── Runtime (instruction §4) ────────────────────────────────────────────────

def source_value(source: str, fact: dict | None, ctx: SiteContext) -> tuple[Decimal | None, str | None]:
    """Valeur valide d'une source pour un jour, ou (None, motif). 0 est une valeur valide."""
    if fact is None:
        return None, "aucune donnée Snowflake ce jour"
    if source == RT_DSE:
        v = _dec(fact.get("dse_runtime_h"))
        if v is None:
            return None, "DSE absent ce jour"
        if not (D0 <= v <= RUNTIME_MAX_H):
            return None, f"DSE hors bornes 0-24 h ({v})"
        return v, None
    if source == RT_REDRESSEUR:
        if ctx.off_grid is not True:
            return None, "redresseur réservé aux sites off-grid éligibles"
        slots = fact.get("rectifier_slots")
        active = fact.get("rectifier_active_slots")
        if slots is None or active is None or slots == 0:
            return None, "aucun créneau redresseur ce jour"
        v = Decimal(active) * SLOT_H
        return (v, None) if v <= RUNTIME_MAX_H else (None, f"redresseur hors bornes ({v} h)")
    if source == RT_DAY_DG_ON:
        v = _dec(fact.get("dg_on_runtime_h"))
        if v is None:
            return None, "Day DG On absent ce jour"
        if not (D0 <= v <= RUNTIME_MAX_H):
            return None, f"Day DG On hors bornes 0-24 h ({v})"
        return v, None
    if source == RT_COMPTEUR:
        v = _dec(fact.get("tracker_runtime_h"))
        cov = fact.get("tracker_covered_min")
        if v is None or cov is None:
            return None, "compteur terrain absent ce jour"
        if cov < TRACKER_MIN_COVERAGE_MIN:
            return None, f"compteur terrain discontinu ({cov} min couvertes < {TRACKER_MIN_COVERAGE_MIN})"
        if not (D0 <= v <= RUNTIME_MAX_H):
            return None, f"compteur terrain hors bornes ({v} h)"
        return v, None
    raise ValueError(source)


REDRESSEUR_CONTROLE_DEPUIS = date(2026, 12, 1)     # C9 (version 5 du 29/12/2026) ; novembre 2026, clôturé, garde l'ancienne règle


def redresseur_controle(day: date, fact: dict | None, ctx: SiteContext | None = None) -> bool:
    """C9.2 : le redresseur fonctionne sur secteur comme sur GE ; dès que Day DG On existe ce jour-là, il n'est plus qu'un contrôle.
    D6 (30/12/2026) : jamais mieux qu'un contrôle sur un site que la Base GE dit raccordé au secteur, même si Snowflake le dit hors réseau."""
    if day < REDRESSEUR_CONTROLE_DEPUIS or fact is None:
        return False
    return fact.get("dg_on_runtime_h") is not None or (ctx is not None and is_off_grid(ctx.site_type) is False)


def evaluate_runtime_sources(ctx: SiteContext, facts: dict, days: list[date], data_until: date | None = None) -> dict:
    """
    Disponibilité de chaque source sur la période = jours avec une valeur
    valide (0 compris) / jours de la période — jamais de COALESCE à 0.
    Les jours postérieurs à la dernière donnée Snowflake (`data_until`) ne sont
    pas encore publiés : ils ne comptent pas au dénominateur (sinon, le 11 du
    mois, 10 jours valides / 30 = 33 % et toutes les sources étaient rejetées).
    Retourne {source: {availability, days_valid, exploitable, rejection}}.
    """
    published = [d for d in days if d <= data_until] if data_until is not None else days
    published = published or days
    n = len(published)
    out = {}
    for src in RUNTIME_PRIORITY:
        controle = {d for d in days if src == RT_REDRESSEUR and redresseur_controle(d, facts.get(d), ctx)}
        vals = {d: None if d in controle else source_value(src, facts.get(d), ctx)[0] for d in days}
        valid = sum(1 for d in published if vals[d] is not None)
        n_src = n - sum(1 for d in published if d in controle)      # un jour où elle n'est qu'un contrôle ne baisse pas sa disponibilité
        availability = Decimal(valid) / Decimal(n_src) if n_src else D0
        rejection = None
        if src == RT_REDRESSEUR and ctx.off_grid is not True:
            rejection = (
                "site non off-grid : redresseur non éligible" if ctx.off_grid is False
                else "statut réseau inconnu (GRID_SUPPLY_MODIFIED) : redresseur non éligible"
            )
        elif controle and not n_src:
            rejection = ("site avec secteur (Base GE) : redresseur non éligible" if is_off_grid(ctx.site_type) is False
                         else "contrôle seulement : Day DG On existe chaque jour de la période")
        elif availability < MIN_AVAILABILITY:
            rejection = f"disponibilité {availability * 100:.0f} % < 50 %"
        elif src == RT_DAY_DG_ON:
            # Contrôle de coalescence artificielle à zéro : Day DG On = 0 un
            # jour où une autre source mesure une marche du GE.
            suspect = []
            for d in days:
                v = vals[d]
                if v is not None and v == D0:
                    others = [source_value(o, facts.get(d), ctx)[0] for o in (RT_DSE, RT_REDRESSEUR, RT_COMPTEUR)
                              if o != RT_REDRESSEUR or not redresseur_controle(d, facts.get(d), ctx)]
                    if any(o is not None and o > D0 for o in others):
                        suspect.append(d)
            avant = [d for d in days if d < REDRESSEUR_CONTROLE_DEPUIS]
            if suspect and avant and len(avant) < len(days) and max(suspect) < REDRESSEUR_CONTROLE_DEPUIS:
                vals.update(dict.fromkeys(avant))       # période à cheval sur les deux règles : seuls les jours d'avant sont écartés
            elif suspect:
                rejection = (
                    f"COALESCENCE_ZERO_SUSPECTE : Day DG On = 0 alors qu'une autre source "
                    f"mesure une marche ({len(suspect)} jour(s), ex. {suspect[0].isoformat()})"
                )
        out[src] = {
            "availability": availability,
            "days_valid": valid,
            "exploitable": rejection is None,
            "rejection": rejection,
            "values": vals,
        }
    return out


def select_daily_runtime(day: date, sources_eval: dict) -> tuple[Decimal | None, str | None, list[str]]:
    """Première source exploitable (priorité stricte) ayant une valeur ce jour."""
    motifs = []
    for src in RUNTIME_PRIORITY:
        ev = sources_eval[src]
        if not ev["exploitable"]:
            motifs.append(f"{src} : {ev['rejection']}")
            continue
        v = ev["values"][day]
        if v is None:
            motifs.append(f"{src} : absent ce jour")
            continue
        return v, src, motifs
    return None, None, motifs


# ─── Conversion FuelSiteDailyFacts → cph_power_v2.Sample ────────────────────

def _build_power_samples(site_id: str, facts: dict, kind: str | None) -> list[_PW2.Sample]:
    """
    Construit la liste de _PW2.Sample à partir des faits journaliers de la période.
    Utilisée par la cascade de médianes (§8.3) comme repli quand ge_power() échoue.

    Règles :
    - OUTDOOR : p_dc_kw = p_dc_ge_tracker_kw (si dispo) ou p_dc_rect_active_kw
                efficiency = eff_ge_tracker ou eff_rect_active
    - INDOOR  : p_grid_kw = ac_active_power_avg_w / 1000
    - Les deux champs sont fournis pour INDOOR_SOLAIRE (médiane combinée §8.3).
    - Un fait sans aucune mesure de puissance est silencieusement ignoré.
    - Données d'un autre site : impossible ici, les faits proviennent du même site.
    """
    samples: list[_PW2.Sample] = []
    for d, fact in facts.items():
        if fact is None:
            continue
        p_dc = _dec(fact.get("p_dc_ge_tracker_kw")) or _dec(fact.get("p_dc_rect_active_kw"))
        eff = _dec(fact.get("eff_ge_tracker")) or _dec(fact.get("eff_rect_active"))
        ac_w = _dec(fact.get("ac_active_power_avg_w"))
        p_grid = ac_w / Decimal("1000") if ac_w is not None and ac_w > D0 else None
        if p_dc is None and p_grid is None:
            continue
        samples.append(_PW2.Sample(
            site_id=site_id,
            at=d,
            p_dc_kw=float(p_dc) if p_dc is not None else None,
            efficiency=float(eff) if eff is not None else None,
            p_grid_kw=float(p_grid) if p_grid is not None else None,
        ))
    return samples


def _spec_from_ctx(ctx: SiteContext) -> _PW2.SiteSpec:
    """Traduit SiteContext en _PW2.SiteSpec pour la cascade de médianes."""
    typology = _PW2.OUTDOOR
    if ctx.kind == "INDOOR":
        # Heuristique solaire : non implémentée au niveau SiteContext — traité INDOOR simple.
        typology = _PW2.INDOOR
    nominal_kva_dec = ctx.ge_kva or (ctx.curve.prp_kva if ctx.curve else None)
    nominal = float(nominal_kva_dec) if nominal_kva_dec is not None and nominal_kva_dec > D0 else None
    return _PW2.SiteSpec(site_id=ctx.site_id, typology=typology, nominal_kva=nominal)


# ─── Puissance GE (instruction §5) ───────────────────────────────────────────

def dc_input_during_ge(ctx: SiteContext, fact: dict) -> tuple[Decimal | None, str | None, str | None]:
    """P_DC pendant GE / rendement redresseur (0 < η ≤ 1), sans courant batterie. Retourne (kW, méthode, motif)."""
    if (fact.get("tracker_ge_on_slots") or 0) > 0 and fact.get("p_dc_ge_tracker_kw") is not None:
        p, eff, method = _dec(fact["p_dc_ge_tracker_kw"]), _dec(fact.get("eff_ge_tracker")), "créneaux GE du compteur terrain"
    elif ctx.off_grid is True and fact.get("p_dc_rect_active_kw") is not None:
        p, eff, method = _dec(fact["p_dc_rect_active_kw"]), _dec(fact.get("eff_rect_active")), "créneaux redresseur actif (site off-grid)"
    else:
        return None, None, f"{PR_PDC_GE_INDISPONIBLE} : P_DC absent pendant les créneaux GE (aucun créneau GE identifié)"
    if p < D0:
        return None, method, f"{PR_PDC_NEGATIF} : P_DC négative ({p} kW)"
    if not _efficiency_ok(eff):
        return None, method, f"{MC_RENDEMENT_INVALIDE} : rendement redresseur hors (0 ; 1] ({eff})"
    return p / eff, method, None


def _reason_code(reason: str | None, default: str) -> str:
    for code in (MC_RENDEMENT_INVALIDE, PR_PDC_GE_INDISPONIBLE, PR_PDC_NEGATIF, PR_LOAD_AC_INDISPONIBLE,
                 PR_LOAD_AC_INCOHERENT, PR_LOAD_AC_UNITE_SUSPECTE):
        if reason and reason.startswith(code):
            return code
    return default


def indoor_ac_reference(ctx: SiteContext, facts: dict, start: date, end: date,
                        settings: "EngineSettings | None" = None) -> dict:
    """
    Load AC historique indoor = médiane de (P_AC instrumentée − P_DC entrée redresseur) sur les
    jours du même site où le réseau est présent et le GE absent (60 j d'historique, ≥ 5 jours).
    P_AC = ACT_ACTIVE_POWER_AVG ÷ diviseur (W → kW). Statuts :
      LOAD_AC_QUALIFIE      médiane > 0 ;
      LOAD_AC_MESURE_ZERO   médiane brute ≈ 0 (|écart| ≤ tolérance) : vrai zéro mesuré ;
      LOAD_AC_INCOHERENT    P_AC < P_DC entrée sur la majorité des jours : périmètre du compteur ou unité
                            → NULL (jamais 0 par écrêtage) ;
      LOAD_AC_UNITE_SUSPECTE P_AC brute < 50 alors que P_DC entrée ≥ 0,3 kW : valeur probablement en kW → NULL ;
      LOAD_AC_INDISPONIBLE  pas de jour réseau, jours instrumentés insuffisants → NULL.
    """
    div = (settings.ac_w_to_kw_divisor if settings else Decimal("1000"))
    base = {"p_ac_aux_kw": None, "statut": AC_INDISPONIBLE, "reference_dates": [], "jours_reference": 0,
            "mesures": None, "mediane_ac_brut": None, "mediane_ac_kw": None, "mediane_p_dc_entree_kw": None,
            "mediane_ecart_brut_kw": None, "jours_ecart_negatif": 0, "unite_brute": "W", "diviseur": div,
            "candidats": [], "reason": None}
    if ctx.off_grid is not False:
        base["reason"] = (f"{AC_INDISPONIBLE} : site off-grid, aucun jour réseau présent pour isoler le load AC"
                          if ctx.off_grid else f"{AC_INDISPONIBLE} : statut réseau inconnu, jours de référence non identifiables")
        return base
    rows = []
    for d in daterange(start - timedelta(days=AC_REFERENCE_LOOKBACK_DAYS), end):
        f = facts.get(d)
        if not f:
            continue
        measured = [source_value(s_, f, ctx)[0] for s_ in (RT_DSE, RT_COMPTEUR, RT_DAY_DG_ON)]
        direct_zero = any(v is not None and v == D0 for v in measured[:2])
        any_running = any(v is not None and v > D0 for v in measured)
        if not direct_zero or any_running:
            continue
        ac_raw = _dec(f.get("ac_active_power_avg_w"))
        p_dc = _dec(f.get("p_dc_day_kw"))
        eff = _dec(f.get("eff_day"))
        if ac_raw is None or ac_raw < D0 or p_dc is None or p_dc < D0 or not _efficiency_ok(eff):
            continue
        rows.append({"date": d, "ac_brut": ac_raw, "ac_kw": ac_raw / div, "p_dc_entree_kw": p_dc / eff,
                     "points": f.get("ac_point_count")})
    base["candidats"] = rows
    base["reference_dates"] = [r["date"] for r in rows]
    base["jours_reference"] = len(rows)
    pts = [r["points"] for r in rows if r["points"] is not None]
    base["mesures"] = sum(pts) if pts else None
    if len(rows) < AC_REFERENCE_MIN_DAYS:
        base["reason"] = (f"{AC_INDISPONIBLE} : {len(rows)} jour(s) réseau sans GE instrumenté(s) "
                          f"< {AC_REFERENCE_MIN_DAYS} requis")
        return base
    med = lambda xs: Decimal(str(statistics.median(xs)))  # noqa: E731
    ac_raw_med = med([r["ac_brut"] for r in rows])
    ac_kw_med = med([r["ac_kw"] for r in rows])
    pdc_med = med([r["p_dc_entree_kw"] for r in rows])
    raw_gaps = [r["ac_kw"] - r["p_dc_entree_kw"] for r in rows]
    gap_med = med(raw_gaps)
    base.update(mediane_ac_brut=ac_raw_med, mediane_ac_kw=ac_kw_med, mediane_p_dc_entree_kw=pdc_med,
                mediane_ecart_brut_kw=gap_med, jours_ecart_negatif=sum(1 for g in raw_gaps if g < D0))
    if ac_raw_med < Decimal("50") and pdc_med >= Decimal("0.3"):
        base["statut"] = AC_UNITE_SUSPECTE
        base["reason"] = (f"{AC_UNITE_SUSPECTE} : ACT_ACTIVE_POWER_AVG médian = {_q(ac_raw_med)} (brut) pour "
                          f"{_q(pdc_med)} kW d'entrée DC : la valeur semble déjà en kW (diviseur {div}) — load AC non qualifié")
        return base
    tolerance = max(Decimal("0.1"), pdc_med * Decimal("0.1"))
    if gap_med < -tolerance:
        base["statut"] = AC_INCOHERENT
        base["reason"] = (f"{AC_INCOHERENT} : P_AC instrumentée ({_q(ac_kw_med)} kW médian) < entrée DC "
                          f"({_q(pdc_med)} kW) sur {base['jours_ecart_negatif']}/{len(rows)} jours : "
                          "le compteur AC ne couvre pas tout le site ou l'unité est erronée — pas de 0 par écrêtage")
        return base
    value = med([max(D0, g) for g in raw_gaps])
    base["p_ac_aux_kw"] = value
    base["statut"] = AC_QUALIFIE if value > D0 else AC_MESURE_ZERO
    return base


def _attempt(applicable: bool = True) -> dict:
    return {"tentee": False, "statut": "NON_APPLICABLE" if not applicable else "NON_TENTEE",
            "valeur_kw": None, "code": None, "motif": None, "detail": None}


def ge_power(ctx: SiteContext, fact: dict | None, runtime_h: Decimal, runtime_source: str, ac_ref: dict | None,
             cap_kw: Decimal | None = None) -> dict:
    """
    Chaîne de repli de la puissance GE pour un jour (runtime > 0) :
      1. DIRECT_DSE_PRODUCTION  DG_PRODUCTION_KWH ÷ runtime (énergie du jour ÷ heures de marche) ;
      2. PDC_REDRESSEUR         outdoor : P_DC pendant GE ÷ rendement (sans batterie) ;
      3. INDOOR_PDC_LOAD_AC     indoor : P_DC pendant GE ÷ rendement + load AC historique qualifié.
    Chaque méthode est tentée, retenue ou rejetée avec un code ; une méthode au-delà du plafond
    1,05 × kVA × 0,8 est rejetée et la suivante est tentée. NULL seulement si toutes échouent.
    """
    trace = {PM_DIRECT: _attempt(), PM_PDC: _attempt(ctx.kind == "OUTDOOR"), PM_INDOOR: _attempt(ctx.kind == "INDOOR")}
    raw = {"production_kwh": None, "p_dse_kw": None, "p_dc_kw": None, "rendement": None, "ac_avg_brut": None}
    fact = fact or {}
    raw["production_kwh"] = _dec(fact.get("dg_production_kwh"))
    raw["ac_avg_brut"] = _dec(fact.get("ac_active_power_avg_w"))

    def capped(method: str, p: Decimal) -> bool:
        if cap_kw is not None and p > cap_kw:
            t = trace[method]
            t.update(statut="REJETEE", code=MC_PUISSANCE_HORS_LIMITE, valeur_kw=p,
                     motif=f"{MC_PUISSANCE_HORS_LIMITE} : {_q(p)} kW > 1,05 × kVA × 0,8 = {_q(cap_kw)} kW")
            return True
        return False

    selected = None
    # 1. Production GE / runtime (toute configuration).
    t = trace[PM_DIRECT]
    t["tentee"] = True
    prod = raw["production_kwh"]
    if prod is None:
        t.update(statut="ABSENTE", code=PR_P_DSE_INDISPONIBLE, motif=f"{PR_P_DSE_INDISPONIBLE} : DG_PRODUCTION_KWH absente ce jour")
    elif prod <= D0:
        t.update(statut="REJETEE", code=PR_P_DSE_INCOHERENTE,
                 motif=f"{PR_P_DSE_INCOHERENTE} : production {prod} kWh alors que runtime {_q(runtime_h)} h > 0")
    else:
        p = prod / runtime_h
        raw["p_dse_kw"] = p
        if not capped(PM_DIRECT, p):
            t.update(statut="RETENUE", valeur_kw=p,
                     detail=f"DG_PRODUCTION_KWH {_q(prod)} kWh ÷ runtime {RUNTIME_LABEL_SHORT.get(runtime_source, runtime_source)} {_q(runtime_h)} h")
            selected = (PM_DIRECT, PW_PRODUCTION, p, t["detail"], {})

    # 2 / 3. Méthodes redresseur (configuration connue uniquement).
    if selected is None and ctx.kind in ("OUTDOOR", "INDOOR"):
        method = PM_PDC if ctx.kind == "OUTDOOR" else PM_INDOOR
        t = trace[method]
        t["tentee"] = True
        p_in, how, reason = dc_input_during_ge(ctx, fact) if fact else (None, None, f"{PR_PDC_GE_INDISPONIBLE} : aucune donnée ce jour")
        if fact:
            if how and "compteur" in how:
                raw["p_dc_kw"], raw["rendement"] = _dec(fact.get("p_dc_ge_tracker_kw")), _dec(fact.get("eff_ge_tracker"))
            elif how:
                raw["p_dc_kw"], raw["rendement"] = _dec(fact.get("p_dc_rect_active_kw")), _dec(fact.get("eff_rect_active"))
        if p_in is None:
            t.update(statut="ABSENTE" if _reason_code(reason, PR_PDC_GE_INDISPONIBLE) == PR_PDC_GE_INDISPONIBLE else "REJETEE",
                     code=_reason_code(reason, PR_PDC_GE_INDISPONIBLE), motif=reason)
        elif method == PM_PDC:
            if not capped(method, p_in):
                t.update(statut="RETENUE", valeur_kw=p_in,
                         detail=f"P_DC ÷ rendement sur {how} ; {BATTERIE_NON_INTEGREE}")
                selected = (method, PW_DC_REDRESSEUR, p_in, t["detail"], {"p_dc_input_kw": p_in})
        else:
            if ac_ref is None or ac_ref["p_ac_aux_kw"] is None:
                reason = (ac_ref or {}).get("reason") or f"{AC_INDISPONIBLE} : profil AC non calculé"
                t.update(statut="REJETEE", code=_reason_code(reason, PR_LOAD_AC_INDISPONIBLE), motif=reason)
            else:
                p = p_in + ac_ref["p_ac_aux_kw"]
                if not capped(method, p):
                    detail = (f"P_DC pendant GE {_q(p_in)} kW ({how}) + load AC historique {_q(ac_ref['p_ac_aux_kw'])} kW "
                              f"[{ac_ref['statut']}, médiane de {ac_ref['jours_reference']} jours] ; {BATTERIE_NON_INTEGREE}")
                    t.update(statut="RETENUE", valeur_kw=p, detail=detail)
                    selected = (method, PW_INDOOR, p, detail, {"p_dc_input_kw": p_in, "p_ac_aux_kw": ac_ref["p_ac_aux_kw"]})
    elif selected is None:
        for m in (PM_PDC, PM_INDOOR):
            trace[m].update(code=PR_CONFIGURATION_INCONNUE,
                            motif=f"{PR_CONFIGURATION_INCONNUE} : configuration Indoor/Outdoor inconnue, méthode redresseur non applicable")

    rejections = [t["motif"] for t in trace.values() if t["motif"] and t["statut"] != "RETENUE"]
    codes = [t["code"] for t in trace.values() if t["code"]]
    if selected:
        method, source, p, detail, extra = selected
        return {"p_ge_kw": p, "source": source, "method": method, "detail": detail, "reason": None, "code": None,
                "trace": trace, "raw": raw, "rejection_codes": codes, "rejections": rejections, **extra}
    if MC_PUISSANCE_HORS_LIMITE in codes:
        code = MC_PUISSANCE_HORS_LIMITE
    elif MC_RENDEMENT_INVALIDE in codes:
        code = MC_RENDEMENT_INVALIDE
    elif ctx.kind not in ("OUTDOOR", "INDOOR"):
        code = PR_CONFIGURATION_INCONNUE
    else:
        code = MC_PUISSANCE_INDISPONIBLE
    return {"p_ge_kw": None, "source": None, "method": None, "detail": None, "code": code,
            "reason": f"{code} : " + " ; ".join(rejections) + " ; aucune méthode de puissance applicable",
            "trace": trace, "raw": raw, "rejection_codes": codes, "rejections": rejections}


# ─── CPH (instruction §6) ────────────────────────────────────────────────────

def apply_curve(curve: Curve, p_ge_kw: Decimal, power_factor: Decimal = NOMINAL_POWER_FACTOR) -> dict:
    """
    charge_ge = p_ge_kw / (kVA nominal × 0,8) ; refus si p_ge_kw > 1,05 × kVA × 0,8 ;
    CPH = a·charge² + b·charge + c (charge en fraction, comme les points 50/75/100 % de l'abaque).
    """
    if curve.prp_kva is None or curve.prp_kva <= D0:
        return {"status": DAY_PUISSANCE_ABSENTE, "code": MC_PUISSANCE_NOMINALE_ABSENTE, "charge": None, "cph_l_h": None,
                "extrapolated": False, "reason": f"{MC_PUISSANCE_NOMINALE_ABSENTE} : kVA nominal de la courbe {curve.curve_id} inconnu"}
    p_nom = curve.prp_kva * power_factor
    cap = POWER_CAP_RATIO * p_nom
    if p_ge_kw > cap:
        return {"status": DAY_PUISSANCE_HORS_PLAFOND, "code": MC_PUISSANCE_HORS_LIMITE, "charge": None, "cph_l_h": None,
                "extrapolated": False,
                "reason": f"{MC_PUISSANCE_HORS_LIMITE} : {_q(p_ge_kw)} kW > 1,05 × {curve.prp_kva} kVA × {power_factor} = {_q(cap)} kW"}
    x = p_ge_kw / p_nom
    if x <= D0:
        return {"status": DAY_CPH_HORS_DOMAINE, "code": MC_PUISSANCE_HORS_LIMITE, "charge": x, "cph_l_h": None,
                "extrapolated": False, "reason": f"{MC_PUISSANCE_HORS_LIMITE} : charge nulle ou négative"}
    cph = curve.a * x * x + curve.b * x + curve.c
    if cph <= D0:
        return {"status": DAY_CPH_HORS_DOMAINE, "code": MC_PUISSANCE_HORS_LIMITE, "charge": x, "cph_l_h": None,
                "extrapolated": x < EXTRAPOLATION_BELOW,
                "reason": f"{MC_PUISSANCE_HORS_LIMITE} : CPH ≤ 0 à charge {x * 100:.1f} % (hors domaine de la courbe {curve.curve_id})"}
    return {"status": DAY_CPH_CALCULE, "code": None, "charge": x, "cph_l_h": cph, "extrapolated": x < EXTRAPOLATION_BELOW, "reason": None}


def compute_day(ctx: SiteContext, d: date, fact: dict | None, sources_eval: dict, ac_ref: dict | None,
                power_factor: Decimal = NOMINAL_POWER_FACTOR,
                power_samples: list | None = None,
                period_start: date | None = None,
                period_end: date | None = None) -> dict:
    runtime_h, runtime_source, runtime_motifs = select_daily_runtime(d, sources_eval)
    raw = {src: sources_eval[src]["values"][d] for src in RUNTIME_PRIORITY}
    row = {
        "date": d, "runtime_h": runtime_h, "runtime_source": runtime_source, "runtime_motifs": runtime_motifs,
        "raw": raw,
        "p_ge_kw": None, "power_source": None, "power_detail": None, "p_dc_input_kw": None, "p_ac_aux_kw": None,
        "curve_id": ctx.curve.curve_id if ctx.curve else None,
        "charge": None, "cph_l_h": None, "conso_l": None, "extrapolated": False,
        "status": None, "motif_code": None, "motifs": [],
        "power_method": None, "power_trace": None, "power_raw": None, "power_rejection_codes": [], "power_cap_kw": None,
        # Conso MESURÉE du jour (VW_FUEL_REPORT) — indicateur distinct, jamais mélangé à l'estimation.
        "measured_l": (fact or {}).get("measured_conso_l"),
    }
    if runtime_h is None:
        row["status"] = DAY_RUNTIME_ABSENT
        # Valeur brute présente mais rejetée (bornes, disponibilité < 50 %…) ≠ aucune donnée.
        has_raw = any(v is not None for v in raw.values()) or any(
            (fact or {}).get(k) is not None for k in RAW_RUNTIME_FIELDS)
        row["motif_code"] = MC_RUNTIME_NON_QUALIFIE if has_raw else MC_RUNTIME_INDISPONIBLE
        row["motifs"] = [f"{row['motif_code']} : runtime_ge_h = NULL, aucune source ne passe les contrôles"] + runtime_motifs
        return row
    if runtime_h == D0:
        # GE à l'arrêt mesuré : 0 h × CPH = 0 L, sans puissance ni courbe.
        row["status"] = DAY_GE_ARRET
        row["conso_l"] = D0
        return row

    # ── Puissance GE via cascade de médianes §8.3 ───────────────────────────────
    # C'est LE mécanisme de puissance (§8.2 + §8.3) : médiane du jour (= valeur
    # du jour si elle existe) → du mois civil → de la période sélectionnée →
    # INDISPONIBLE (NULL, jamais 0).  "la puissance GE ne vient JAMAIS de DSE,
    # ni de la production GE" — cph_power_v2.py docstring.

    # Garde de configuration : la cascade ne s'applique qu'aux typologies connues.
    if ctx.kind not in ("OUTDOOR", "INDOOR"):
        row["status"] = DAY_PUISSANCE_ABSENTE
        row["motif_code"] = PR_CONFIGURATION_INCONNUE
        row["motifs"] = [f"{PR_CONFIGURATION_INCONNUE} : configuration Indoor/Outdoor inconnue, méthode §8.3 non applicable"]
        return row

    pw = {"p_ge_kw": None, "source": None, "code": None, "reason": None,
          "rejection_codes": [], "rejections": []}
    if power_samples is not None:
        spec = _spec_from_ctx(ctx)
        p_start = period_start or d
        p_end = period_end or d
        pw2 = _PW2.resolve_power(spec, power_samples, d, p_start, p_end, th=_DAILY_FACTS_THRESHOLDS)
        if pw2.p_ge_kw is not None:
            p_dec = Decimal(str(pw2.p_ge_kw))
            detail = (
                f"Médiane §8.3 ({pw2.source}) · {pw2.n_mesures} mesures"
                f" sur {pw2.jours_distincts} jour(s)"
                + (" · dispersion excessive" if pw2.dispersion_excessive else "")
            )
            row.update(p_ge_kw=p_dec, power_source=pw2.source, power_detail=detail,
                       power_method=pw2.source)
            pw.update(p_ge_kw=p_dec, source=pw2.source)
        elif pw2.motif == "PUISSANCE_AU_DELA_105_PCT" or "PUISSANCE_AU_DELA_105_PCT" in (pw2.rejets or {}):
            pw.update(code=MC_PUISSANCE_HORS_LIMITE,
                      reason=f"{MC_PUISSANCE_HORS_LIMITE} : cascade §8.3 — puissance dépasse 105 % × kVA × 0,8",
                      rejection_codes=[MC_PUISSANCE_HORS_LIMITE])
        elif "RENDEMENT_INVALIDE" in (pw2.rejets or {}) and any(
            s.day == d and s.p_dc_kw is not None and (s.efficiency is None or not (0 < s.efficiency <= 1))
            for s in (power_samples or [])
        ):
            pw.update(code=MC_RENDEMENT_INVALIDE,
                      reason=f"{MC_RENDEMENT_INVALIDE} : cascade §8.3 — rendement redresseur hors (0 ; 1]",
                      rejection_codes=[MC_RENDEMENT_INVALIDE])
        else:
            motif_detail = (" ; ".join(
                f"{t['niveau']} : {t.get('motif', '')}" for t in pw2.tentatives
            ) or pw2.motif or "aucun niveau qualifié")
            pw.update(code=MC_PUISSANCE_INDISPONIBLE,
                      reason=f"{MC_PUISSANCE_INDISPONIBLE} : cascade §8.3 — {motif_detail}",
                      rejection_codes=[MC_PUISSANCE_INDISPONIBLE])
    else:
        pw.update(code=MC_PUISSANCE_INDISPONIBLE,
                  reason=f"{MC_PUISSANCE_INDISPONIBLE} : aucun échantillon fourni à la cascade §8.3")

    # Lot R3 § 4 : aucune puissance mesurée (cascade §8.3) → puissance du GE saisie par l'Energy Desk Manager local, si
    # elle existe. Jamais quand la mesure dépasse le plafond (la mesure reste la référence et le blocage est conservé).
    if pw["p_ge_kw"] is None and pw["code"] == MC_PUISSANCE_INDISPONIBLE and ctx.puissance_saisie_kw is not None:
        detail = f"{PW_SAISIE} : {ctx.puissance_saisie_detail or 'puissance saisie'} (aucune mesure §8.3 ce jour)"
        row.update(p_ge_kw=ctx.puissance_saisie_kw, power_source=PW_SAISIE, power_detail=detail, power_method=PW_SAISIE)
        pw.update(p_ge_kw=ctx.puissance_saisie_kw, source=PW_SAISIE, code=None, reason=None)

    missing = []
    if ctx.curve is None:
        code = ctx.curve_code or MC_MAPPING_A_VALIDER
        missing.append((DAY_COURBE_ABSENTE, code, f"{code} : {ctx.curve_reason or 'aucune courbe CPH applicable'}"))
    if pw["p_ge_kw"] is None:
        status = DAY_PUISSANCE_HORS_PLAFOND if pw["code"] == MC_PUISSANCE_HORS_LIMITE else DAY_PUISSANCE_ABSENTE
        missing.append((status, pw["code"], pw["reason"]))
    if missing:
        row["status"], row["motif_code"] = missing[0][0], missing[0][1]
        row["motifs"] = [m for _, _, m in missing]
        row["power_rejection_codes"] = pw.get("rejection_codes", [])
        return row

    res = apply_curve(ctx.curve, pw["p_ge_kw"], power_factor)
    row.update(charge=res["charge"], extrapolated=res["extrapolated"], status=res["status"], motif_code=res["code"])
    if res["cph_l_h"] is None:
        row["motifs"] = [res["reason"]]
        return row
    row["cph_l_h"] = res["cph_l_h"]
    row["conso_l"] = runtime_h * res["cph_l_h"]
    if res["extrapolated"]:
        row["motifs"] = ["charge < 50 % : estimation mathématique (extrapolation de la parabole)"]
    return row


def site_cph_motif(ctx: SiteContext, day_rows: list[dict], cph_status: str) -> dict | None:
    """Motif précis au niveau site/période quand la conso estimée n'est pas complète."""
    if cph_status == CPH_COMPLET:
        return None
    if ctx.data_issue:
        return {"code": MC_RUNTIME_INDISPONIBLE, "detail": ctx.data_issue, "jours": len(day_rows)}
    if ctx.curve is None:
        return {"code": ctx.curve_code or MC_MAPPING_A_VALIDER, "detail": ctx.curve_reason, "jours": len(day_rows)}
    counts: dict[str, int] = {}
    for r in day_rows:
        if r["motif_code"]:
            counts[r["motif_code"]] = counts.get(r["motif_code"], 0) + 1
    if not counts:
        return None
    code = max(counts, key=counts.get)
    detail = next((m for r in day_rows if r["motif_code"] == code for m in r["motifs"][:1]), None)
    return {"code": code, "detail": detail, "jours": counts[code]}


# ─── Conso estimée (CPH) vs conso mesurée (capteur) ─────────────────────────

C_NON_CALCULEE = "CONSO_ESTIMEE_NON_CALCULEE"
C_MESURE_ABSENTE = "MESURE_ABSENTE"
C_CERTIFIE = "CERTIFIE"           # règle unique (lot R1) : conso mesurée par le capteur vs conso estimée
C_NON_CERTIFIE = "NON_CERTIFIE"


def compare_measured(day_rows: list[dict], settings: EngineSettings) -> dict:
    """
    Écart = conso mesurée − conso estimée, calculé sur les jours COMMUNS (estimation
    calculée ET mesure capteur exploitable) : on ne compare jamais une période
    estimée à une mesure partielle. Seuils identiques au rapprochement stock.
    """
    n = len(day_rows)
    measured = [r["measured_l"] for r in day_rows if r["measured_l"] is not None]
    common = [r for r in day_rows if r["conso_l"] is not None and r["measured_l"] is not None]
    out = {
        "conso_mesuree_l": sum(measured, D0) if measured else None,
        "jours_mesure": len(measured),
        "jours_communs": len(common),
        "conso_estimee_communs_l": None, "conso_mesuree_communs_l": None,
        "ecart_l": None, "ecart_pct": None, "statut": None, "motif": None,
    }
    computed = [r for r in day_rows if r["conso_l"] is not None]
    # Aucun jour avec CPH alors que le GE a tourné (seuls des jours GE à l'arrêt valent 0 L) :
    # la conso estimée n'existe pas, aucun écart n'est calculé. Un GE à l'arrêt sur TOUTE la
    # période (0 L sur chaque jour) reste comparable : c'est un vrai 0.
    no_cph_while_running = all(r["status"] == DAY_GE_ARRET for r in computed) and len(computed) < n
    if not computed or no_cph_while_running:
        out["statut"] = C_NON_CALCULEE
        out["motif"] = "conso estimée non calculée (voir le point bloquant)"
        return out
    if not common:
        out["statut"] = C_MESURE_ABSENTE
        out["motif"] = ("aucune mesure capteur exploitable sur la période (VW_FUEL_REPORT)" if not measured
                        else "aucun jour avec à la fois une conso estimée et une mesure capteur")
        return out
    est = sum((r["conso_l"] for r in common), D0)
    mes = sum((r["measured_l"] for r in common), D0)
    ecart = mes - est
    cert = certifier(est, mes)
    out.update(conso_estimee_communs_l=est, conso_mesuree_communs_l=mes, ecart_l=ecart,
               ecart_pct=(ecart / est * 100) if est > D0 else None,
               statut=C_CERTIFIE if cert["statut"] == CERTIFIE else C_NON_CERTIFIE, certification=cert)
    out["motif"] = (f"comparaison sur {len(common)}/{n} jour(s) communs" if len(common) < n
                    else "comparaison sur tous les jours de la période")
    return out


def specific_consumption(cph_days: list[dict], settings: EngineSettings) -> dict:
    """
    Consommation spécifique (L/kWh) sur les jours avec CPH : énergie GE = Σ P_GE × runtime.
      estimée = Σ conso estimée ÷ énergie  → cohérence courbe / puissance retenue ;
      mesurée = Σ conso mesurée ÷ énergie (jours mesurés) → indicateur terrain (perte, vol, capteur).
    Hors plage [min ; max] = alerte, sans effet sur les valeurs calculées.
    """
    energy = sum((r["p_ge_kw"] * r["runtime_h"] for r in cph_days), D0)
    measured_days = [r for r in cph_days if r["measured_l"] is not None]
    energy_m = sum((r["p_ge_kw"] * r["runtime_h"] for r in measured_days), D0)
    est = sum((r["conso_l"] for r in cph_days), D0) / energy if energy > D0 else None
    mes = sum((r["measured_l"] for r in measured_days), D0) / energy_m if energy_m > D0 else None
    lo, hi = settings.sfc_min_l_kwh, settings.sfc_max_l_kwh
    out_of = (lambda v: None if v is None else not (lo <= v <= hi))
    alerts = []
    if out_of(est):
        alerts.append(f"conso spécifique estimée {est:.2f} L/kWh hors plage [{lo} ; {hi}] : vérifier la courbe ou la puissance retenue")
    if out_of(mes):
        alerts.append(f"conso spécifique mesurée {mes:.2f} L/kWh hors plage [{lo} ; {hi}] : perte, vol ou capteur à contrôler")
    return {
        "energie_ge_kwh": energy if energy > D0 else None,
        "estimee_l_kwh": est, "mesuree_l_kwh": mes,
        "alerte_estimee": out_of(est), "alerte_mesuree": out_of(mes),
        "plage_l_kwh": [lo, hi], "alertes": alerts,
    }


# ─── Rapprochement (instruction §7) ──────────────────────────────────────────

def _thresholds_status(ecart_l: Decimal, conso_th: Decimal, t: dict) -> str:
    """ANCIENNE règle CPH (max(100 L ; 10 %) / max(200 L ; 20 %)) : publiée à côté du nouveau statut pendant un mois (lot R1
    § 1.4), plus utilisée pour le verdict."""
    ok = max(t["seuil_ok_l"], conso_th * t["seuil_ok_pct"] / Decimal("100"))
    aj = max(t["seuil_aj_l"], conso_th * t["seuil_aj_pct"] / Decimal("100"))
    a = abs(ecart_l)
    if a <= ok:
        return R_ANCIEN_OK
    if a <= aj:
        return R_ANCIEN_A_JUSTIFIER
    return R_ANCIEN_A_INVESTIGUER


def reconcile(obs: Observation, day_rows: dict, settings: EngineSettings) -> dict:
    days = list(daterange(obs.start, obs.end))
    computed = [day_rows[d]["conso_l"] for d in days if d in day_rows and day_rows[d]["conso_l"] is not None]
    conso_th = sum(computed, D0) if len(computed) == len(days) else None
    heures = [day_rows[d]["runtime_h"] for d in days if d in day_rows and day_rows[d]["runtime_h"] is not None]
    livraisons_statut = LIVRAISONS_ENOC_RACCORDEES if settings.enoc_deliveries_connected else LIVRAISONS_ENOC_A_CONTROLER
    base = {
        "observation_start": obs.start, "observation_end": obs.end,
        "stock_initial_l": obs.opening_fuel_l, "stock_final_l": obs.closing_fuel_l,
        "livraisons_l": obs.fuel_deliveries_l, "rajouts_l": obs.fuel_transfer_in_l,
        "retraits_l": obs.fuel_transfer_out_l, "vols_l": obs.fuel_theft_l, "vidanges_l": obs.fuel_drain_l,
        "observation_status": obs.observation_status, "import_file": obs.import_file,
        "livraisons_statut": livraisons_statut,
        "conso_theorique_l": conso_th, "jours_conso_calculee": len(computed), "jours_observation": len(days),
        "heures_h": sum(heures, D0) if len(heures) == len(days) else None,
        "conso_stock_l": None, "ecart_l": None, "ecart_pct": None,
    }
    motifs = []
    labels = {
        "stock_initial_l": "stock initial", "stock_final_l": "stock final", "livraisons_l": "livraisons",
        "rajouts_l": "rajouts", "retraits_l": "retraits", "vols_l": "vols", "vidanges_l": "vidanges",
    }
    missing = [lbl for k, lbl in labels.items() if base[k] is None]
    if missing:
        motifs.append(f"donnée(s) absente(s) : {', '.join(missing)}")
    if normalize_label(obs.observation_status).replace("é", "e") not in OBSERVATION_VALIDATED_STATUSES:
        motifs.append(f"observation non validée (statut : {obs.observation_status or 'vide'})")
    if not settings.enoc_deliveries_connected:
        motifs.append("LIVRAISONS_ENOC_A_CONTROLER : livraisons ENOC réelles non raccordées")
    if motifs:
        return {**base, "statut": R_DONNEES_INCOMPLETES, "motifs": motifs}
    if conso_th is None:
        return {**base, "statut": R_CPH_NON_CALCULE, "motifs": [
            f"consommation théorique non qualifiée : {len(computed)}/{len(days)} jour(s) calculé(s)"]}

    conso_stock = (obs.opening_fuel_l + obs.fuel_deliveries_l + obs.fuel_transfer_in_l
                   - obs.fuel_transfer_out_l - obs.fuel_theft_l - obs.fuel_drain_l - obs.closing_fuel_l)
    ecart = conso_stock - conso_th
    ecart_pct = (Decimal("100") * ecart / conso_th) if conso_th != D0 else None
    # Règle unique (lot R1) : conso théorique vs conso du stock (retenue) ; ancienne règle publiée à côté (§ 1.4)
    cert = certifier(conso_th, conso_stock, jour=obs.end)
    statut = R_CERTIFIE if cert["statut"] == CERTIFIE else R_NON_CERTIFIE
    return {**base, "conso_stock_l": conso_stock, "ecart_l": ecart, "ecart_pct": ecart_pct, "statut": statut, "certification": cert,
            "statut_ancien": _thresholds_status(ecart, conso_th, settings.thresholds),
            "motifs": [] if ecart_pct is not None else ["conso théorique = 0 L : écart % non calculable"]}


def rapprochement_calc_status(rec: dict | None) -> str:
    """Statut du calcul de rapprochement, séparé du statut CPH."""
    if rec is None or rec.get("stock_initial_l") is None or rec.get("stock_final_l") is None:
        return SR_STOCK_ABSENT
    if rec["statut"] in (R_CERTIFIE, R_NON_CERTIFIE):
        return SR_CALCULE
    if rec["statut"] == R_CPH_NON_CALCULE:
        return SR_CPH_INCOMPLET
    if rec.get("certification_unique_calculee"):     # écart calculé, mais bilan non certifiable
        return SR_CALCULE
    return SR_MOUVEMENTS_ABSENTS


# ─── Période complète pour un site ───────────────────────────────────────────

def compute_site_period(ctx: SiteContext, facts: dict, start: date, end: date,
                        observations: list[Observation], settings: EngineSettings) -> dict:
    days = list(daterange(start, end))
    sources_eval = evaluate_runtime_sources(ctx, facts, days, settings.data_until)
    ac_ref = indoor_ac_reference(ctx, facts, start, end, settings) if ctx.kind == "INDOOR" else None
    # Cascade de médianes §8.3 : construire le pool de samples une seule fois pour la période.
    power_samples = _build_power_samples(ctx.site_id, facts, ctx.kind)
    day_rows = {
        d: compute_day(ctx, d, facts.get(d), sources_eval, ac_ref, settings.nominal_power_factor,
                       power_samples=power_samples, period_start=start, period_end=end)
        for d in days
    }
    if settings.data_until is not None:
        for d, r in day_rows.items():
            if d > settings.data_until and d not in facts and r["status"] == DAY_RUNTIME_ABSENT:
                r["motif_code"] = MC_PERIODE_INCOMPLETE
                r["motifs"] = [f"{MC_PERIODE_INCOMPLETE} : jour postérieur à la dernière donnée Snowflake "
                               f"({settings.data_until.isoformat()}), runtime non encore disponible"]

    n = len(days)
    rt_days = [r for r in day_rows.values() if r["runtime_h"] is not None]
    conso_days = [r for r in day_rows.values() if r["conso_l"] is not None]
    cph_days = [r for r in day_rows.values() if r["status"] == DAY_CPH_CALCULE]
    runtime_by_src: dict[str, int] = {}
    for r in rt_days:
        runtime_by_src[r["runtime_source"]] = runtime_by_src.get(r["runtime_source"], 0) + 1
    power_by_src: dict[str, int] = {}
    for r in cph_days:
        power_by_src[r["power_source"]] = power_by_src.get(r["power_source"], 0) + 1
    # Méthode de puissance retenue sur tous les jours de marche où une puissance est qualifiée.
    power_by_method: dict[str, int] = {}
    running_days = [r for r in day_rows.values() if r["runtime_h"] is not None and r["runtime_h"] > D0]
    for r in running_days:
        if r["power_method"]:
            power_by_method[r["power_method"]] = power_by_method.get(r["power_method"], 0) + 1
    # Jours non calculés : codes de blocage (chaque méthode échouée compte) et runtime concerné.
    blocked: dict[str, dict] = {}
    for r in day_rows.values():
        if r["conso_l"] is not None:
            continue
        codes = set(r["power_rejection_codes"] or []) if r["status"] in (DAY_PUISSANCE_ABSENTE, DAY_PUISSANCE_HORS_PLAFOND) else set()
        if r["motif_code"]:
            codes.add(r["motif_code"])
        if ctx.curve is None and r["runtime_h"] is not None and r["runtime_h"] > D0:
            # Courbe absente : motif de site, compté même si la puissance manque aussi ce jour-là.
            codes.add(ctx.curve_code or MC_MAPPING_A_VALIDER)
        for c in codes:
            b = blocked.setdefault(c, {"jours": 0, "runtime_h": D0, "mesuree_l": None})
            b["jours"] += 1
            if r["runtime_h"] is not None:
                b["runtime_h"] += r["runtime_h"]
            if r["measured_l"] is not None:
                b["mesuree_l"] = (b["mesuree_l"] or D0) + r["measured_l"]
    status_counts: dict[str, int] = {}
    for r in day_rows.values():
        status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1

    cph_runtime = sum((r["runtime_h"] for r in cph_days), D0)
    cph_conso = sum((r["conso_l"] for r in cph_days), D0)
    conso_sum = sum((r["conso_l"] for r in conso_days), D0)
    if len(conso_days) == n:
        cph_status = CPH_COMPLET
    elif conso_days:
        cph_status = CPH_PARTIEL
    else:
        cph_status = CPH_NON_CALCULE_PERIODE

    motifs: list[str] = [ctx.data_issue] if ctx.data_issue else []
    for st, cnt in sorted(status_counts.items(), key=lambda kv: -kv[1]):
        if st in (DAY_CPH_CALCULE, DAY_GE_ARRET):
            continue
        example = next(r for r in day_rows.values() if r["status"] == st)
        motifs.append(f"{st} ({cnt} j) : {'; '.join(example['motifs'][:2]) or '—'}")

    comparison = compare_measured([day_rows[d] for d in days], settings)
    specific = specific_consumption(cph_days, settings)
    charge_days = [r for r in cph_days if r["charge"] is not None]
    charge_rt = sum((r["runtime_h"] for r in charge_days), D0)
    main_src = max(runtime_by_src.items(), key=lambda kv: kv[1])[0] if runtime_by_src else None

    in_period = [o for o in observations if start <= o.start and o.end <= end]
    reconciliations = [reconcile(o, day_rows, settings) for o in in_period]
    if reconciliations:
        worst = max(reconciliations, key=lambda r: R_SEVERITY[r["statut"]])
        rapprochement_statut, rapprochement_ref = worst["statut"], worst
    else:
        rapprochement_statut, rapprochement_ref = R_DONNEES_INCOMPLETES, None

    statut_cph = (SC_CPH_CALCULE if cph_status == CPH_COMPLET
                  else SC_CPH_PARTIEL if cph_status == CPH_PARTIEL and cph_days else SC_CPH_NON_CALCULE)
    statut_rappro = rapprochement_calc_status(rapprochement_ref)
    return {
        "perimetre": PERIMETRE_GE,
        "statut_cph": statut_cph,
        "statut_rapprochement_calcul": statut_rappro,
        "power_method_days": power_by_method,
        "running_days": len(running_days),
        "blocked_days": blocked,
        "site_id": ctx.site_id, "site_name": ctx.site_name, "country": ctx.country, "zone": ctx.zone,
        "data_id": ctx.data_id, "kind": ctx.kind, "kind_source": ctx.kind_source,
        "grid_supply": ctx.grid_supply, "off_grid": ctx.off_grid, "dg_count": ctx.dg_count,
        "ge_label": ctx.ge_label, "data_issue": ctx.data_issue,
        "facture_avec_ge": ctx.facture_avec_ge, "site_type": ctx.site_type,
        "configuration_fichier": ctx.configuration_fichier,
        "curve": ctx.curve, "curve_reason": ctx.curve_reason,
        "start": start, "end": end, "days": n,
        "runtime_days": len(rt_days),
        "runtime_total_h": sum((r["runtime_h"] for r in rt_days), D0) if rt_days else None,
        "runtime_source_days": runtime_by_src,
        "runtime_source_main": main_src,
        "runtime_source_availability": sources_eval[main_src]["availability"] if main_src else None,
        "sources": {s: {k: v for k, v in ev.items() if k != "values"} for s, ev in sources_eval.items()},
        "power_source_days": power_by_src,
        "power_source_main": max(power_by_src.items(), key=lambda kv: kv[1])[0] if power_by_src else None,
        "p_ge_moy_kw": (sum((r["p_ge_kw"] * r["runtime_h"] for r in cph_days), D0) / cph_runtime) if cph_runtime > D0 else None,
        "ac_reference": ac_ref,
        "cph_days": len(cph_days),
        "cph_moy_l_h": (cph_conso / cph_runtime) if cph_runtime > D0 else None,
        "charge_moy": (sum((r["charge"] * r["runtime_h"] for r in charge_days), D0) / charge_rt) if charge_rt > D0 else None,
        "comparaison": comparison,
        "conso_specifique": specific,
        "correspondance": ctx.match,
        "conso_days": len(conso_days),
        "conso_theorique_l": conso_sum if cph_status == CPH_COMPLET else None,
        # Une somme de seuls jours GE à l'arrêt (0 L) n'est pas une conso estimée partielle : NULL.
        "conso_partielle_l": conso_sum if cph_status == CPH_PARTIEL and cph_days else None,
        "cph_status": cph_status,
        "motif_cph": site_cph_motif(ctx, [day_rows[d] for d in days], cph_status),
        "ge_kva": ctx.ge_kva,
        "day_status_counts": status_counts,
        "extrapolated_days": sum(1 for r in cph_days if r["extrapolated"]),
        "motifs": motifs,
        "reconciliations": reconciliations,
        "rapprochement_statut": rapprochement_statut,
        "rapprochement": rapprochement_ref,
        "daily": [day_rows[d] for d in days],
    }


def out_of_scope_period(ctx: SiteContext, start: date, end: date, code: str, reason: str,
                        settings: EngineSettings) -> dict:
    """
    Site du référentiel sans GE confirmé (DG_COUNT Snowflake ≤ 0 ou absent) : affiché pour que
    tout le parc apparaisse, mais hors calcul carburant — aucune valeur, aucun 0 L, motif explicite.
    Mêmes clés que compute_site_period pour l'API et les exports.
    """
    r = compute_site_period(ctx, {}, start, end, [], settings)
    n = r["days"]
    r.update(
        perimetre=PERIMETRE_SANS_GE, statut_cph=SC_NON_CONCERNE, statut_rapprochement_calcul=None,
        power_method_days={}, running_days=0, blocked_days={}, runtime_source_days={}, runtime_source_main=None,
        runtime_source_availability=None, day_status_counts={}, motifs=[reason], reconciliations=[],
        rapprochement_statut=R_NON_CONCERNE, rapprochement=None, ac_reference=None,
        conso_theorique_l=None, conso_partielle_l=None,
        motif_cph={"code": code, "detail": reason, "jours": n}, daily=[],
    )
    r["comparaison"] = {**r["comparaison"], "statut": C_NON_CONCERNE, "motif": reason}
    return r

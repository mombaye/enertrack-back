# estimation/tasks.py
# Pipeline d'estimation mensuelle de la provision grid — algorithme v1.0
# (dossier « EnerTrack — Améliorations v1.1 », exigences ES-01 à ES-10).
#
# Décision : estimation.algo_v1 (fonctions pures). Ce module rassemble les
# entrées (mesures FMS Snowflake en lecture seule, factures SENELEC, cibles,
# charges), calibre K et S une fois par batch, puis chiffre chaque site avec le
# moteur tarifaire unique billing.senelec_engine.
#
# Correspondance avec l'ancien champ source_utilisee (lu par financial/prediction) :
#   étape 1, 3 → GRID · 2a, 2b → HISTO · 4 → TARGET / THEORIQUE · 0 → HORS_SCOPE · NC → NC
# Supprimé : source « SENELEC » (facture du mois provisionné — circulaire),
# règle des 500 kWh, ACM comme source d'estimation (il ne sert qu'à corroborer).

import calendar
import logging
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from celery import shared_task, chord, group
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, F
from django.utils import timezone

from . import algo_v1
from .models import EstimationBatch, EstimationResult

logger = logging.getLogger(__name__)

D0 = Decimal("0")
CACHE_TTL = 6 * 3600

# 14/12/2026 — un lot ne doit plus pouvoir rester « En cours » indéfiniment :
#  - limites de temps : préparation (lecture FMS groupée) 30 min souples / 40 min dures, un site 2 / 3 min ;
#  - « signe de vie » en cache renouvelé à chaque étape : sans signe de vie depuis HEARTBEAT_TTL, le lot est
#    considéré bloqué (worker redémarré pendant la préparation, tâches perdues) et peut être relancé ou arrêté ;
#  - un lot arrêté n'est plus traité : les tâches déjà en file pour ce lot se terminent sans rien calculer.
LAUNCH_SOFT_S, LAUNCH_HARD_S = 30 * 60, 40 * 60
SITE_SOFT_S, SITE_HARD_S = 120, 180
HEARTBEAT_TTL = 45 * 60
ACTIFS = (EstimationBatch.Status.PENDING, EstimationBatch.Status.RUNNING)


def _hb_key(batch_id: int) -> str:
    return f"estimation:batch:{batch_id}:vivant"


def signe_de_vie(batch_id: int) -> None:
    cache.set(_hb_key(batch_id), timezone.now().isoformat(), timeout=HEARTBEAT_TTL)


def est_bloque(batch: EstimationBatch) -> bool:
    """Lot « En attente » / « En cours » sans aucune activité depuis HEARTBEAT_TTL."""
    if batch.status not in ACTIFS:
        return False
    if cache.get(_hb_key(batch.id)):
        return False
    limite = timezone.now() - timedelta(seconds=HEARTBEAT_TTL)
    return not batch.results.filter(computed_at__gte=limite).exists()


def arreter_batch(batch: EstimationBatch, motif: str) -> bool:
    """Passe un lot actif en « Échoué » (relançable). Les tâches encore en file l'ignoreront."""
    n = EstimationBatch.objects.filter(pk=batch.pk, status__in=ACTIFS).update(
        status=EstimationBatch.Status.FAILED, finished_at=timezone.now())
    cache.delete(_hb_key(batch.pk))
    if n:
        logger.warning("[estimation] batch #%s arrêté : %s", batch.pk, motif)
    return bool(n)

COMPTEUR_PAR_SOURCE = {
    EstimationResult.Source.ACM: "count_acm",
    EstimationResult.Source.GRID: "count_grid",
    EstimationResult.Source.SENELEC: "count_senelec",
    EstimationResult.Source.TARGET: "count_target",
    EstimationResult.Source.HISTO: "count_histo",
    EstimationResult.Source.THEORIQUE: "count_theorique",
    EstimationResult.Source.NC: "count_nc",
    EstimationResult.Source.HORS_SCOPE: "count_hors_scope",
}

SOURCE_PAR_ETAPE = {
    "0": EstimationResult.Source.HORS_SCOPE,
    "1": EstimationResult.Source.GRID,
    "3": EstimationResult.Source.GRID,
    "2a": EstimationResult.Source.HISTO,
    "2b": EstimationResult.Source.HISTO,
    "NC": EstimationResult.Source.NC,
}


# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def _safe_div(a, b) -> Decimal | None:
    try:
        a, b = Decimal(str(a)), Decimal(str(b))
        return None if b == D0 else a / b
    except (InvalidOperation, TypeError):
        return None


def _nb_jours_mois(year: int, month: int) -> int:
    return calendar.monthrange(year, month)[1]


def _periode_mois(year: int, month: int) -> tuple[date, date]:
    nb = _nb_jours_mois(year, month)
    return date(year, month, 1), date(year, month, nb)


def _params(ref_date: date) -> dict:
    from billing.senelec_engine import get_params
    return get_params(ref_date, extra_defaults=algo_v1.DEFAULT_PARAMS_ESTIMATION)


def _cache_key(batch_id: int) -> str:
    return f"estimation:v1:mesures:{batch_id}"


def _jours_facture(inv) -> int | None:
    if inv.get("nb_jour_facturation"):
        return inv["nb_jour_facturation"]
    if inv.get("date_debut_periode") and inv.get("date_fin_periode"):
        return (inv["date_fin_periode"] - inv["date_debut_periode"]).days + 1
    return None


def _factures_site(site, avant: date) -> list[dict]:
    """
    Factures SENELEC du site antérieures au mois estimé (début de période
    avant le 1er du mois), hors factures annulées, plus récente d'abord,
    sans doublon de numéro. Jamais la facture du mois estimé (pas de circularité).
    """
    from billing.models import SonatelInvoice

    rows = (
        SonatelInvoice.objects
        .filter(site=site, date_debut_periode__lt=avant)
        .exclude(payment_status=SonatelInvoice.PaymentStatus.CANCELLED)
        .order_by("-date_fin_periode", "-date_debut_periode")
        .values("numero_facture", "conso_facturee", "nb_jour_facturation", "date_debut_periode",
                "date_fin_periode", "type_de_tarif", "ancien_index_k1", "nouvel_index_k1",
                "ancien_index_k2", "nouvel_index_k2", "puissance_souscrite", "puissance_max_relevee",
                "puissance_transfo")
    )
    vus, out = set(), []
    for r in rows:
        if r["numero_facture"] in vus:
            continue
        vus.add(r["numero_facture"])
        out.append(r)
    return out


def _mois_facture(inv) -> tuple[int, int] | None:
    """Mois d'attribution d'une facture : celui du milieu de sa période."""
    d1, d2 = inv.get("date_debut_periode"), inv.get("date_fin_periode")
    if not d1 or not d2:
        return None
    m = d1 + (d2 - d1) / 2
    return m.year, m.month


def _part_k2(factures: list[dict], params: dict) -> Decimal:
    """ES-09 : part K2 de la dernière facture qui en porte une, sinon 17 %."""
    for f in factures:
        try:
            k1 = Decimal(str(f["nouvel_index_k1"])) - Decimal(str(f["ancien_index_k1"]))
            k2 = Decimal(str(f["nouvel_index_k2"])) - Decimal(str(f["ancien_index_k2"]))
        except (TypeError, InvalidOperation):
            continue
        if k1 > D0 and k2 >= D0 and k1 + k2 > D0:
            return (k2 / (k1 + k2)).quantize(Decimal("0.0001"))
    return Decimal(str(params["PART_K2_DEFAUT"]))


def _fetch_target_conso(site, nb_j: int) -> Decimal | None:
    """
    [FIX B] Source TARGET : GridTargetRule.target_kwh_per_day × nb_j.
    Lookup par (configuration, site_type, load_band) comme dans le fichier client.
    """
    from core.models import GridTargetRule

    rule = GridTargetRule.objects.filter(
        configuration=site.configuration or "",
        site_type=site.site_type or "",
        load_band=site.load_band or "",
        active=True,
    ).first()

    if rule and rule.target_kwh_per_day:
        val = Decimal(str(rule.target_kwh_per_day)) * Decimal(str(nb_j))
        return val if val > D0 else None

    if rule and rule.target_kwh:
        return Decimal(str(rule.target_kwh)) if Decimal(str(rule.target_kwh)) > D0 else None

    return None


def _compute_montant_from_conso(site, conso_kwh: Decimal, nb_jours: int, ref_date: date,
                                part_k2: Decimal | None = None) -> dict:
    """
    Montant HTVA estimé d'une consommation, par le moteur tarifaire unique (ES-08).

    Client spécial : E × (1 − s) en K1 et E × s en K2 (s = part K2, ES-09),
    majoration transformateur si la dernière facture porte une puissance
    transfo (H1 = 24 h × jours), cos φ non appliqué (non mesuré), PS et Pmax
    de la dernière facture. Client général BT : tranches proratisées.
    """
    from billing import senelec_engine as engine
    from billing.models import ContractSiteLink, SonatelInvoice

    link = ContractSiteLink.objects.filter(site=site).first()
    if not link:
        return {"error": "Aucun lien contrat-site trouvé", "unknown_tariff": True}

    inv = (
        SonatelInvoice.objects
        .filter(site=site)
        .exclude(type_de_tarif__isnull=True)
        .order_by("-date_debut_periode")
        .first()
    )
    if not inv:
        return {"error": "Aucune facture de référence", "unknown_tariff": True}

    police = engine.normalize_police(inv.type_de_tarif)
    if not police:
        return {"error": f"Police non reconnue : {inv.type_de_tarif}", "unknown_tariff": True}

    params = engine.get_params(ref_date)
    segment = engine.segment(police, params)
    if segment is None:
        return {"error": f"Type de tarif non pris en charge : {police}", "unknown_tariff": True}
    tarif = engine.charger_tarif(police, ref_date)
    if not tarif:
        return {"error": f"Tarif introuvable pour {police} à {ref_date}", "unknown_tariff": True}

    conso = engine.d(conso_kwh)
    s = engine.d(part_k2) if part_k2 is not None else Decimal(str(algo_v1.DEFAULT_PARAMS_ESTIMATION["PART_K2_DEFAUT"]))
    qte = engine.Quantites(
        police=police, nb_jours=nb_jours,
        conso_k1=conso * (1 - s), conso_k2=conso * s, conso_bt=conso,
        puissance_transfo=inv.puissance_transfo, h1=None,
        ps=engine.d(inv.puissance_souscrite), pmax=engine.d(inv.puissance_max_relevee),
    )
    res = engine.calculer_htva(qte, tarif, params)
    if not res.ok:
        return {"error": res.erreur}

    q = engine.q3
    montant_abonnement = res.prime_fixe + res.montant_redevance + res.montant_tco
    return {
        "montant_estime":     res.htva,
        "montant_nrj":        q(res.montant_nrj),
        "montant_abonnement": q(montant_abonnement),
        "montant_redevance":  q(res.montant_redevance),
        "montant_tco":        q(res.montant_tco),
        "segment":            segment,
        "error":              None,
    }


# ─────────────────────────────────────────────────────────────────────────────
# CALIBRAGE MENSUEL K ET S (ES-06, ES-07)
# ─────────────────────────────────────────────────────────────────────────────

def _paires_calibrage_k(sites, debut: date) -> dict:
    """
    Facture N−1 de chaque site : la dernière facture non nulle terminée avant
    le mois estimé, et pas plus de 62 jours avant. {site_id: (d1, d2, conso, jours)}.
    """
    from billing.models import SonatelInvoice

    rows = (
        SonatelInvoice.objects
        .filter(site__in=sites, date_fin_periode__lt=debut, date_fin_periode__gte=debut - timedelta(days=62),
                conso_facturee__gt=0)
        .exclude(payment_status=SonatelInvoice.PaymentStatus.CANCELLED)
        .order_by("site_id", "-date_fin_periode")
        .values("site__site_id", "date_debut_periode", "date_fin_periode", "conso_facturee", "nb_jour_facturation")
    )
    out = {}
    for r in rows:
        sid = r["site__site_id"]
        if sid in out or not r["date_debut_periode"]:
            continue
        jours = _jours_facture(r)
        if jours:
            out[sid] = (r["date_debut_periode"], r["date_fin_periode"], Decimal(str(r["conso_facturee"])), jours)
    return out


def _periodes_sites(sites, debut: date, nb: int) -> dict:
    """
    ES-13 / C27 : les ``nb`` dernières factures non nulles de chaque site terminées
    avant le mois estimé (au plus 200 jours avant), plus récente d'abord.
    {site_id: [(d1, d2, conso, jours), …]}.
    """
    from billing.models import SonatelInvoice

    out: dict = defaultdict(list)
    vus = set()
    for r in (SonatelInvoice.objects
              .filter(site__in=sites, date_fin_periode__lt=debut, date_fin_periode__gte=debut - timedelta(days=200),
                      conso_facturee__gt=0, date_debut_periode__isnull=False)
              .exclude(payment_status=SonatelInvoice.PaymentStatus.CANCELLED)
              .order_by("site_id", "-date_fin_periode")
              .values("site__site_id", "numero_facture", "date_debut_periode", "date_fin_periode",
                      "conso_facturee", "nb_jour_facturation")):
        sid = r["site__site_id"]
        if (sid, r["numero_facture"]) in vus or len(out[sid]) >= nb:
            continue
        vus.add((sid, r["numero_facture"]))
        jours = _jours_facture(r)
        if jours:
            out[sid].append((r["date_debut_periode"], r["date_fin_periode"], Decimal(str(r["conso_facturee"])), jours))
    return dict(out)


def _k_paires(periodes: list, site_id: str, mesures: dict, params: dict) -> list:
    """[(facture, FMS ramené aux jours facturés)] sur les périodes où la mesure couvre au moins 20 jours."""
    out = []
    for d1, d2, conso, jours in periodes:
        m = mesures.get((site_id, d1, d2)) or {}
        fms, _ = algo_v1.mesure_mensuelle(m.get("grid_kwh"), m.get("grid_jours"), jours, params)
        if fms is not None:
            out.append((conso, fms))
    return out


def _typologie(site) -> str | None:
    return site.installed_typology or site.billing_typology or None


def _loads_site(site, year: int, month: int) -> list:
    """
    Loads disponibles du site (ES-14), en watts :
      PWC / PWM : dernier rapport PWM terminé au plus tard en fin de mois ;
      ANALYSIS_LOAD : load proposé du référentiel ;
      LOAD_M1 : load retenu par l'estimation du mois précédent.
    """
    from pwmreport.models import PwmReport

    fin = _periode_mois(year, month)[1]
    out = []
    rep_pwm = (PwmReport.objects.filter(site__site_id=site.site_id, period_end__lte=fin)   # energy.Site, même site_id
               .order_by("-period_end").values("total_pwc_avg_load_w", "total_pwm_avg_w").first())
    if rep_pwm:
        if rep_pwm["total_pwc_avg_load_w"]:
            out.append(("PWC", rep_pwm["total_pwc_avg_load_w"]))
        if rep_pwm["total_pwm_avg_w"]:
            out.append(("PWM", rep_pwm["total_pwm_avg_w"]))
    if site.analysis_load:
        out.append(("ANALYSIS_LOAD", Decimal(site.analysis_load)))
    py, pm = (year, month - 1) if month > 1 else (year - 1, 12)
    prev = (EstimationResult.objects
            .filter(site=site, batch__year=py, batch__month=pm, load_w__isnull=False)
            .order_by("-batch__created_at").values_list("load_w", flat=True).first())
    if prev:
        out.append(("LOAD_M1", prev))
    return out


def _table_f_depuis_batch(batch) -> dict:
    out = {}
    for cle, (f, n) in (batch.f_facteurs or {}).items():
        src, _, typo = cle.partition("|")
        out[(src, typo or None)] = (Decimal(str(f)), n)
    return out


def calibrer_f_mois(sites, paires_k: dict, year: int, month: int, params: dict) -> dict:
    """ES-14 (D7) : F par source et typologie sur la facture N−1 de chaque site."""
    obs = []
    par_id = {s.site_id: s for s in sites}
    for sid, (_, _, conso, jours) in paires_k.items():
        site = par_id.get(sid)
        if site is None:
            continue
        for src, w in _loads_site(site, year, month):
            obs.append((src, _typologie(site), conso, w, jours))
    return algo_v1.calibrer_f(obs, params)


def calibrer_k_mois(paires_k: dict, mesures: dict, params: dict) -> tuple[Decimal, int, str]:
    """K sur la période exacte de chaque facture N−1 (mesure FMS ramenée aux jours facturés)."""
    couples = []
    for sid, (d1, d2, conso, jours) in paires_k.items():
        m = mesures.get((sid, d1, d2)) or {}
        fms, _ = algo_v1.mesure_mensuelle(m.get("grid_kwh"), m.get("grid_jours"), jours, params)
        if fms is not None:
            couples.append((conso, fms))
    return algo_v1.calibrer_k(couples, params)


def calibrer_s_mois(sites, year: int, month: int, params: dict) -> tuple[Decimal, int, str]:
    """S sur l'année N−1 : mois M face aux 3 mois précédents, sites ayant les 4 factures."""
    from billing.models import SonatelInvoice

    n1 = year - 1
    cibles = [(n1, month)]
    y, m = n1, month
    for _ in range(3):
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
        cibles.append((y, m))
    debut = date(cibles[-1][0], cibles[-1][1], 1) - timedelta(days=31)
    fin = date(n1, month, _nb_jours_mois(n1, month)) + timedelta(days=31)
    journalier = defaultdict(dict)
    for r in (SonatelInvoice.objects
              .filter(site__in=sites, date_debut_periode__gte=debut, date_fin_periode__lte=fin, conso_facturee__gt=0)
              .exclude(payment_status=SonatelInvoice.PaymentStatus.CANCELLED)
              .values("site_id", "conso_facturee", "nb_jour_facturation", "date_debut_periode", "date_fin_periode")):
        mf, jours = _mois_facture(r), _jours_facture(r)
        if mf in cibles and jours:
            journalier[r["site_id"]][mf] = Decimal(str(r["conso_facturee"])) / Decimal(jours)
    donnees = [(j[cibles[0]], [j.get(c) for c in cibles[1:]]) for j in journalier.values() if cibles[0] in j]
    return algo_v1.calibrer_s(donnees, params)


# ─────────────────────────────────────────────────────────────────────────────
# TÂCHE 1 — Estimation d'UN site
# ─────────────────────────────────────────────────────────────────────────────

def _mesure_site(batch, site, debut: date, fin: date, params: dict) -> tuple[dict, list, str | None]:
    """
    Mesures FMS du site pour le mois et paires facture / FMS de ses dernières
    périodes : cache du batch, sinon lecture ponctuelle.
    """
    data = cache.get(_cache_key(batch.id))
    if data is not None and not data.get("erreur"):
        return data["mesures"].get(site.site_id) or {}, data.get("k_paires", {}).get(site.site_id) or [], None
    try:
        from .services.fms_v1 import lire_mesures
        periodes = _periodes_sites([site], debut, int(params["K_SITE_NB_PERIODES"])).get(site.site_id, [])
        mesures = lire_mesures([(site.site_id, debut, fin)] + [(site.site_id, d1, d2) for d1, d2, _, _ in periodes])
        return (mesures.get((site.site_id, debut, fin)) or {},
                _k_paires(periodes, site.site_id, mesures, params), None)
    except Exception as e:   # Snowflake indisponible : le site passe sur l'historique
        return {}, [], f"FMS indisponible : {e}"


def estimer_site(result: EstimationResult) -> EstimationResult:
    """Applique la cascade v1.0 à un résultat et le chiffre (sans sauvegarde)."""
    batch, site = result.batch, result.site
    year, month = batch.year, batch.month
    nb_j = _nb_jours_mois(year, month)
    debut, fin = _periode_mois(year, month)
    params = _params(debut)
    k = batch.k_reseau if batch.k_reseau is not None else Decimal("1.00")
    s = batch.s_saison if batch.s_saison is not None else Decimal("1.00")

    mesure, k_paires, err_fms = _mesure_site(batch, site, debut, fin, params)
    factures = _factures_site(site, debut)
    cible = _fetch_target_conso(site, nb_j)
    entree = algo_v1.EntreeSite(
        nb_jours=nb_j,
        mesure_delta_kwh=mesure.get("grid_kwh"), mesure_jours=mesure.get("grid_jours") or 0,
        acm_delta_kwh=mesure.get("acm_kwh"), acm_jours=mesure.get("acm_jours") or 0,
        factures=[(f["conso_facturee"], _jours_facture(f)) for f in factures],
        cible_kwh=cible,
        charge_w=site.analysis_load,
        k_paires=k_paires,
        loads=_loads_site(site, year, month),
        typologie=_typologie(site),
    )
    sortie = algo_v1.estimer(entree, k, s, params, table_f=_table_f_depuis_batch(batch))

    result.nb_jours_mois = nb_j
    result.etape = sortie.etape
    result.confiance = sortie.confiance
    result.k_utilise = sortie.k_utilise
    result.k_source = sortie.k_source if sortie.etape in ("1", "3") else None
    result.k_periodes = sortie.k_periodes if sortie.etape in ("1", "3") else None
    result.c27_ecart = sortie.c27_ecart.quantize(Decimal("0.0001")) if sortie.c27_ecart is not None else None
    theo = sortie.theo
    result.load_rang, result.load_source, result.load_w = theo.rang, theo.source, theo.load_w
    result.f_utilise = theo.f
    result.s_utilise = s if sortie.etape in ("2a", "2b") else None
    result.mesure_brute_kwh = mesure.get("grid_kwh")
    result.mesure_jours = mesure.get("grid_jours")
    result.grid_disponible = sortie.mesure_kwh is not None
    result.grid_conso_kwh = sortie.mesure_kwh
    result.grid_nb_points = mesure.get("grid_jours")
    result.acm_disponible = sortie.acm_kwh is not None
    result.acm_conso_kwh = sortie.acm_kwh
    result.fiabilite_grid = EstimationResult.FiabiliteGrid.NA
    result.histo_disponible = sortie.histo_kwh is not None
    result.histo_kwh = sortie.histo_kwh
    result.histo_nb_mois = sortie.histo_nb or None
    result.histo_conso_30j = (sortie.histo_kwh * 30 / Decimal(nb_j)) if sortie.histo_kwh is not None else None
    result.target_conso_kwh = cible
    result.theorique_conso_kwh = theo.kwh
    result.conso_estimee_kwh = sortie.kwh
    if sortie.etape == "4":
        result.source_utilisee = (EstimationResult.Source.TARGET if sortie.source_theorique == "TARGET"
                                  else EstimationResult.Source.THEORIQUE)
    else:
        result.source_utilisee = SOURCE_PAR_ETAPE.get(sortie.etape, EstimationResult.Source.NC)
    flags = list(sortie.indicateurs)
    erreurs = [err_fms] if err_fms else []
    if sortie.etape == "NC":
        erreurs.append("Aucune source disponible (mesure FMS, historique facturé, loads, cible) : traitement manuel")

    result.montant_estime = result.montant_nrj = result.montant_abonnement = None
    result.montant_redevance = result.montant_tco = None
    result.part_k2 = None
    if sortie.kwh is not None and sortie.kwh > D0:
        part_k2 = _part_k2(factures, params)
        m = _compute_montant_from_conso(site, sortie.kwh, nb_j, debut, part_k2=part_k2)
        if m.get("error"):
            erreurs.append(f"Montant : {m['error']}")
            if m.get("unknown_tariff"):
                flags.append("UNKNOWN_TARIFF")
        else:
            result.montant_estime = m["montant_estime"]
            result.montant_nrj = m["montant_nrj"]
            result.montant_abonnement = m["montant_abonnement"]
            result.montant_redevance = m["montant_redevance"]
            result.montant_tco = m["montant_tco"]
            if m.get("segment") == "SPECIAL":
                result.part_k2 = part_k2
                flags.append("COSPHI_NOT_MEASURED")
    result.indicateurs = flags
    result.error_message = " · ".join(erreurs) or None
    return result


@shared_task(
    bind=True,
    max_retries=2,
    default_retry_delay=60,
    soft_time_limit=SITE_SOFT_S,
    time_limit=SITE_HARD_S,
    name="estimation.estimate_single_site",
)
def estimate_single_site(self, result_id: int) -> dict:
    try:
        result = EstimationResult.objects.select_related("batch", "site").get(id=result_id)
    except EstimationResult.DoesNotExist:
        logger.error(f"[estimation] EstimationResult #{result_id} introuvable.")
        return {"result_id": result_id, "status": "ERROR"}
    if result.batch.status != EstimationBatch.Status.RUNNING:      # lot arrêté ou relancé : rien à calculer
        return {"result_id": result_id, "status": "SKIPPED"}
    signe_de_vie(result.batch_id)

    try:
        estimer_site(result)
        result.save()
        counter = COMPTEUR_PAR_SOURCE.get(result.source_utilisee)
        if counter:   # progression visible pendant le calcul (recalculée à la finalisation)
            EstimationBatch.objects.filter(pk=result.batch_id).update(**{counter: F(counter) + 1})
        logger.info("[estimation] %s → étape %s (%s) %s kWh %s", result.site.site_id, result.etape,
                    result.confiance or "-", result.conso_estimee_kwh, result.indicateurs)
        return {"result_id": result_id, "source": result.source_utilisee, "etape": result.etape}
    except Exception as exc:
        logger.exception(f"[estimation] Erreur inattendue result #{result_id}: {exc}")
        if self.request.retries < self.max_retries:
            raise self.retry(exc=exc)
        # Plus d'essai : le site reste non calculable, avec l'erreur, et le lot va jusqu'à sa finalisation
        # (une exception ici empêcherait la finalisation de tout le lot).
        EstimationResult.objects.filter(pk=result_id).update(
            source_utilisee=EstimationResult.Source.NC, etape="NC", conso_estimee_kwh=None, montant_estime=None,
            error_message=f"Erreur de calcul : {exc}"[:1000])
        EstimationBatch.objects.filter(pk=result.batch_id).update(count_nc=F("count_nc") + 1)
        return {"result_id": result_id, "status": "ERROR"}


# ─────────────────────────────────────────────────────────────────────────────
# TÂCHE 2 — Finalisation
# ─────────────────────────────────────────────────────────────────────────────

@shared_task(name="estimation.finalize_estimation_batch")
def finalize_estimation_batch(results: list, batch_id: int) -> dict:
    try:
        batch = EstimationBatch.objects.get(id=batch_id)
    except EstimationBatch.DoesNotExist:
        return {"error": "batch_not_found"}
    if batch.status == EstimationBatch.Status.FAILED:              # arrêté entre-temps : il reste « Échoué »
        return {"batch_id": batch_id, "status": batch.status}

    batch.refresh_counters()
    batch.repartition_etapes = {
        (r["etape"] or "NC"): r["n"]
        for r in batch.results.values("etape").annotate(n=Count("id"))
    }
    batch.status      = EstimationBatch.Status.DONE
    batch.finished_at = timezone.now()
    batch.save(update_fields=[
        "status", "finished_at", "total", "count_acm", "count_grid", "count_senelec", "count_target",
        "count_theorique", "count_histo", "count_nc", "count_hors_scope", "repartition_etapes",
    ])
    cache.delete(_cache_key(batch_id))
    cache.delete(_hb_key(batch_id))
    return {"batch_id": batch_id, "status": "DONE", "total": batch.total}


# ─────────────────────────────────────────────────────────────────────────────
# TÂCHE 3 — Orchestrateur
# ─────────────────────────────────────────────────────────────────────────────

def preparer_batch(batch: EstimationBatch, sites) -> None:
    """
    Lit les mesures FMS du mois et des périodes N−1 (une passe groupée,
    lecture seule), calibre K et S, met les mesures en cache pour les tâches
    par site. En cas d'échec Snowflake : K = 1,00, mesures absentes (les sites
    passent sur l'historique), erreur consignée sur le batch.
    """
    from billing.senelec_engine import ENGINE_VERSION

    year, month = batch.year, batch.month
    debut, fin = _periode_mois(year, month)
    params = _params(debut)
    paires_k = _paires_calibrage_k(sites, debut)
    periodes = _periodes_sites(sites, debut, int(params["K_SITE_NB_PERIODES"]))
    demandes = [(s.site_id, debut, fin) for s in sites]
    demandes += [(sid, d1, d2) for sid, (d1, d2, _, _) in paires_k.items()]
    demandes += [(sid, d1, d2) for sid, lst in periodes.items() for d1, d2, _, _ in lst]

    mesures, erreur = {}, ""
    try:
        from .services.fms_v1 import lire_mesures
        mesures = lire_mesures(demandes)
    except Exception as e:
        erreur = f"Lecture FMS en échec : {e}"
        logger.warning("[estimation] batch #%s %s", batch.id, erreur)

    k, k_n, k_orig = calibrer_k_mois(paires_k, mesures, params)
    s, s_n, s_orig = calibrer_s_mois(sites, year, month, params)
    table_f = calibrer_f_mois(sites, paires_k, year, month, params)
    batch.f_facteurs = {f"{src}|{typo or ''}": [str(f), n] for (src, typo), (f, n) in table_f.items()}
    batch.k_reseau, batch.k_nb_sites, batch.k_origine = k, k_n, k_orig
    batch.s_saison, batch.s_nb_sites, batch.s_origine = s, s_n, s_orig
    batch.version_algo, batch.version_moteur = algo_v1.ALGO_VERSION, ENGINE_VERSION
    batch.fms_erreur = erreur
    batch.save(update_fields=["k_reseau", "k_nb_sites", "k_origine", "s_saison", "s_nb_sites", "s_origine",
                              "version_algo", "version_moteur", "fms_erreur", "f_facteurs"])
    cache.set(_cache_key(batch.id), {
        "erreur": erreur,
        "mesures": {sid: v for (sid, d1, d2), v in mesures.items() if d1 == debut and d2 == fin},
        "k_paires": {sid: _k_paires(lst, sid, mesures, params) for sid, lst in periodes.items()},
    }, timeout=CACHE_TTL)
    logger.info("[estimation] batch #%s : K=%s (%s, %d sites) S=%s (%s, %d sites)",
                batch.id, k, k_orig, k_n, s, s_orig, s_n)


@shared_task(name="estimation.launch_estimation_batch", soft_time_limit=LAUNCH_SOFT_S, time_limit=LAUNCH_HARD_S)
def launch_estimation_batch(batch_id: int) -> None:
    # Démarre seulement un lot « En attente » : un lot arrêté entre-temps n'est pas relancé par une tâche restée en file.
    if not EstimationBatch.objects.filter(pk=batch_id, status=EstimationBatch.Status.PENDING).update(
            status=EstimationBatch.Status.RUNNING):
        return
    batch = EstimationBatch.objects.get(id=batch_id)
    signe_de_vie(batch_id)

    try:
        from billing.models import ContractSiteLink

        active_links = ContractSiteLink.objects.filter(
            site__invoice_payment__iexact="Aktivco",
            site__grid_fee=True,
        ).select_related("site")

        # Sites hors périmètre → étape 0, indicateur OUT_OF_SCOPE (jamais absents du résultat)
        hors_scope_links = ContractSiteLink.objects.filter(
            site__invoice_payment__iexact="Aktivco",
            site__grid_fee=False,
        ).select_related("site")

        result_ids = []
        hors_scope = 0
        sites = []

        with transaction.atomic():
            for link in active_links:
                site = link.site
                result, created = EstimationResult.objects.get_or_create(
                    batch=batch,
                    site=site,
                    defaults={
                        "numero_compte_contrat": link.numero_compte_contrat,
                        "source_utilisee":       EstimationResult.Source.NC,
                    },
                )
                if not created:
                    result.source_utilisee   = EstimationResult.Source.NC
                    result.conso_estimee_kwh = None
                    result.montant_estime    = None
                    result.error_message     = None
                    result.etape = result.confiance = None
                    result.indicateurs = []
                    result.save()
                result_ids.append(result.id)
                sites.append(site)

            for link in hors_scope_links:
                EstimationResult.objects.update_or_create(
                    batch=batch,
                    site=link.site,
                    defaults={
                        "numero_compte_contrat": link.numero_compte_contrat,
                        "source_utilisee":       EstimationResult.Source.HORS_SCOPE,
                        "etape":                 "0",
                        "confiance":             None,
                        "indicateurs":           ["OUT_OF_SCOPE"],
                        "conso_estimee_kwh":     Decimal("0"),
                        "montant_estime":        Decimal("0"),
                        "error_message":         "Site hors périmètre (grid_fee=False)",
                    },
                )
                hors_scope += 1

        EstimationBatch.objects.filter(pk=batch_id).update(
            total=len(result_ids) + hors_scope,
            count_acm=0, count_grid=0, count_senelec=0, count_target=0,
            count_theorique=0, count_histo=0, count_nc=0, count_hors_scope=hors_scope,
        )

        if not result_ids:
            batch.status      = EstimationBatch.Status.DONE
            batch.finished_at = timezone.now()
            batch.save(update_fields=["status", "finished_at"])
            cache.delete(_hb_key(batch_id))
            return

        preparer_batch(batch, sites)
        signe_de_vie(batch_id)
        if not EstimationBatch.objects.filter(pk=batch_id, status=EstimationBatch.Status.RUNNING).exists():
            return                                                  # arrêté pendant la préparation

        chord(
            group([estimate_single_site.s(rid) for rid in result_ids]),
            finalize_estimation_batch.s(batch_id),
        ).apply_async()

        logger.info("[estimation] Batch #%d lancé — %d sites en périmètre + %d hors périmètre.",
                    batch_id, len(result_ids), hors_scope)

    except Exception as exc:
        logger.exception(f"[estimation] Erreur critique batch #{batch_id}: {exc}")
        arreter_batch(batch, f"erreur critique : {exc}")
        raise

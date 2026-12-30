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
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from statistics import median

from celery import shared_task, chord, group
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, F, Sum
from django.utils import timezone

from . import algo_v1, algo_v12
from .services.cibles import en_json as cible_en_json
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
    return get_params(ref_date, extra_defaults={**algo_v12.DEFAULT_PARAMS_V12, **algo_v1.DEFAULT_PARAMS_ESTIMATION})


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


def _cible_site(site, year: int, month: int) -> dict:
    """Cible Aktivco du site pour le mois, la même que dans Suivi Conso (services/cibles.py) : {kwh, load_w, origine, motif…}."""
    from .services.cibles import cibles

    return cibles([site], year, month)[site.pk]


def cosphi_estimation(site, ref_date: date, params: dict) -> dict:
    """Taux cos φ (%) appliqué à un montant estimé (A6.3, réponse B5) : barème SENELEC appliqué au cos φ des N dernières
    factures du site avant ``ref_date``. Retourne {taux, source, taux_factures}. taux None = poste cos φ nul.

    Sources : REGLE_AUCUNE, NON_MESURE (aucune facture avec cos φ), MALUS (moyenne ≥ 0, toujours reprise),
    BONUS (moyenne < 0, reprise : règle MOYENNE, ou PRUDENTE avec un bonus sur chacune des N factures),
    BONUS_NON_RETENU (PRUDENTE : moyenne < 0 sans bonus sur chacune des N factures → 0, par prudence)."""
    from billing import senelec_engine as engine
    from billing.models import SonatelInvoice

    regle = str(params.get("COSPHI_ESTIMATION_REGLE") or "PRUDENTE").upper()
    n = int(params.get("COSPHI_ESTIMATION_NB_FACTURES") or 3)
    if regle == "AUCUNE":
        return {"taux": None, "source": "REGLE_AUCUNE", "taux_factures": []}
    valeurs = (SonatelInvoice.objects.filter(site=site, date_debut_periode__lt=ref_date, valeur_cosinus_phi__gt=0)
               .order_by("-date_debut_periode").values_list("valeur_cosinus_phi", flat=True)[:n])
    taux = [t for t, err in (engine.taux_cosphi(v, params) for v in valeurs) if t is not None and err is None]
    if not taux:
        return {"taux": None, "source": "NON_MESURE", "taux_factures": []}
    moyenne = (sum(taux) / Decimal(len(taux))).quantize(Decimal("0.0001"))
    if moyenne >= 0:
        return {"taux": moyenne, "source": "MALUS", "taux_factures": taux}
    if regle == "MOYENNE" or (len(taux) >= n and all(t < 0 for t in taux)):
        return {"taux": moyenne, "source": "BONUS", "taux_factures": taux}
    return {"taux": None, "source": "BONUS_NON_RETENU", "taux_factures": taux}


def _compute_montant_from_conso(site, conso_kwh: Decimal, nb_jours: int, ref_date: date,
                                part_k2: Decimal | None = None) -> dict:
    """
    Montant HTVA estimé d'une consommation, par le moteur tarifaire unique (ES-08).

    Client spécial : E × (1 − s) en K1 et E × s en K2 (s = part K2, ES-09),
    majoration transformateur si la dernière facture porte une puissance
    transfo (H1 = 24 h × jours), PS et Pmax de la dernière facture, cos φ selon
    ``cosphi_estimation`` (A6.3). Client général BT : tranches proratisées.

    Composantes (A6.4, réponse B4) — leur somme est le montant HTVA, chaque poste une seule fois :
    énergie (K1 + K2 + K3, majoration comprise), abonnement (prime fixe × PS + pénalité de dépassement),
    cos φ (bonus < 0 / malus > 0), redevance, TCO.
    """
    from billing import senelec_engine as engine
    from billing.models import ContractSiteLink, SonatelInvoice

    link = ContractSiteLink.objects.filter(site=site).first()
    if not link:
        return {"error": "Aucun lien contrat-site trouvé", "unknown_tariff": True, "motif": "CONTRAT_ABSENT"}

    inv = (
        SonatelInvoice.objects
        .filter(site=site)
        .exclude(type_de_tarif__isnull=True)
        .order_by("-date_debut_periode")
        .first()
    )
    if not inv:
        return {"error": "Aucune facture de référence", "unknown_tariff": True, "motif": "FACTURE_ABSENTE"}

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

    cos = cosphi_estimation(site, ref_date, params) if segment == "SPECIAL" else {"taux": None, "source": "SANS_OBJET_BT", "taux_factures": []}
    conso = engine.d(conso_kwh)
    s = engine.d(part_k2) if part_k2 is not None else Decimal(str(algo_v1.DEFAULT_PARAMS_ESTIMATION["PART_K2_DEFAUT"]))
    qte = engine.Quantites(
        police=police, nb_jours=nb_jours,
        conso_k1=conso * (1 - s), conso_k2=conso * s, conso_bt=conso,
        puissance_transfo=inv.puissance_transfo, h1=None,
        ps=engine.d(inv.puissance_souscrite), pmax=engine.d(inv.puissance_max_relevee),
        taux_cosphi_impose=cos["taux"] if cos["taux"] is not None else engine.D0,
    )
    res = engine.calculer_htva(qte, tarif, params)
    if not res.ok:
        return {"error": res.erreur}

    q = engine.q3
    return {
        "decomposition":      _decomposition(qte, tarif, res, cos["taux"], s if segment == "SPECIAL" else None),
        "montant_estime":     res.htva,
        "montant_nrj":        q(res.montant_k1 + res.montant_k2 + res.montant_k3),
        "montant_abonnement": q(res.prime_fixe + res.penalite),
        "montant_cosphi":     q(res.montant_cosphi),
        "taux_cosphi":        cos["taux"],
        "cosphi_source":      cos["source"],
        "montant_redevance":  q(res.montant_redevance),
        "montant_tco":        q(res.montant_tco),
        "segment":            segment,
        "error":              None,
    }


def _decomposition(qte, tarif, res, taux_cosphi, part_k2) -> dict:
    """
    Décomposition composante par composante (spécification v1.2.1 § 4.1, maquette 6 bis). Client spécial : T1 = K1,
    T2 = K2, pertes transformateur (Ma) à part. BT : trois paliers. TTC = HT × 1,18, sous réserve de la décision D2.
    ``majoration_reactive`` : le barème cos φ de SENELEC la porte déjà (malus), pas de poste distinct → null.
    """
    def n(v, nd=3):
        return None if v is None else float(round(v, nd))

    if res.segment == "GENERAL":
        t1, t2, t3 = res.tranches[:3]
        kwh, pu = (t1, t2, t3), (tarif.k1, tarif.k2, tarif.k3 if tarif.k3 is not None else tarif.k2)
        ma1 = ma2 = None
    else:
        kwh, pu = (qte.conso_k1, qte.conso_k2, None), (tarif.k1, tarif.k2, None)
        ma1, ma2 = res.majoration_k1_kwh, res.majoration_kwh - res.majoration_k1_kwh
    return {
        "police": qte.police, "segment": res.segment, "part_k2": n(part_k2, 4),
        "kwh_t1": n(kwh[0]), "kwh_t2": n(kwh[1]), "kwh_t3": n(kwh[2]),
        "pu_t1": n(pu[0]), "pu_t2": n(pu[1]), "pu_t3": n(pu[2]),
        "montant_t1": n(res.montant_k1), "montant_t2": n(res.montant_k2),
        "montant_t3": n(res.montant_k3) if res.segment == "GENERAL" else None,
        "ma_k1_kwh": n(ma1), "ma_k2_kwh": n(ma2),
        "montant_prime_fixe": n(res.prime_fixe), "taux_cosphi": n(taux_cosphi, 4), "majoration_reactive": None,
        "puissance_reelle_kw": n(qte.pmax) if qte.pmax else None, "penalite_depassement": n(res.penalite),
        "montant_ttc": n(res.htva * Decimal("1.18"), 0),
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


def _k_paires_dates(periodes: list, site_id: str, mesures: dict, params: dict) -> list:
    """[(facture, FMS ramené aux jours facturés, début, fin)] sur les périodes où la mesure couvre ≥ 20 jours."""
    out = []
    for d1, d2, conso, jours in periodes:
        m = mesures.get((site_id, d1, d2)) or {}
        fms, _ = algo_v1.mesure_mensuelle(m.get("grid_kwh"), m.get("grid_jours"), jours, params)
        if fms is not None:
            out.append((conso, fms, d1.isoformat(), d2.isoformat()))
    return out


def _k_paires(periodes: list, site_id: str, mesures: dict, params: dict) -> list:
    """[(facture, FMS ramené aux jours facturés)] sur les périodes où la mesure couvre au moins 20 jours."""
    return [(c, f) for c, f, _, _ in _k_paires_dates(periodes, site_id, mesures, params)]


def _typologie(site) -> str | None:
    return site.installed_typology or site.billing_typology or None


def _loads_site(site, year: int, month: int, load_dc=None) -> list:
    """
    Loads disponibles du site (ES-14), en watts :
      LOAD_DC : ``load_dc``, load moyen du mois lu sur Snowflake (AVERAGE_LOAD) ;
      PWC / PWM : dernier rapport PWM importé terminé au plus tard en fin de mois (repli si Snowflake n'a rien) ;
      ANALYSIS_LOAD : load proposé du référentiel ;
      LOAD_M1 : load retenu par l'estimation du mois précédent.
    """
    from pwmreport.models import PwmReport

    fin = _periode_mois(year, month)[1]
    out = [("LOAD_DC", load_dc)] if load_dc else []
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


def calibrer_f_mois(sites, paires_k: dict, year: int, month: int, params: dict, loads: dict | None = None) -> dict:
    """ES-14 (D7) : F par source et typologie sur la facture N−1 de chaque site."""
    obs = []
    par_id = {s.site_id: s for s in sites}
    for sid, (_, _, conso, jours) in paires_k.items():
        site = par_id.get(sid)
        if site is None:
            continue
        for src, w in _loads_site(site, year, month, (loads or {}).get(sid)):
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


def calibrer_s_mois(sites, year: int, month: int, params: dict) -> dict:
    """
    S sur l'année N−1 : mois M face aux 3 mois précédents, sites ayant les 4 factures (A3 : médiane des
    rapports par site ; un site dont une des 4 factures dépasse 5 × la médiane des 4 est écarté, A2).
    Retourne le détail de algo_v1.calibrer_s_detail complété de la période (« AAAA-MM / AAAA-MM→AAAA-MM »).
    """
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
    ratio = Decimal(str(params["HISTO_SUSPECT_RATIO"]))
    donnees = []
    for j in journalier.values():
        if cibles[0] not in j:
            continue
        valeurs = [j.get(c) for c in cibles]
        connues = [v for v in valeurs if v is not None]
        if len(connues) == 4 and max(connues) > ratio * Decimal(str(median(connues))):
            continue                                            # historique aberrant : hors calcul de S
        donnees.append((j[cibles[0]], [j.get(c) for c in cibles[1:]]))
    d = algo_v1.calibrer_s_detail(donnees, params)
    d["periode"] = f"{cibles[0][0]}-{cibles[0][1]:02d} / {cibles[-1][0]}-{cibles[-1][1]:02d}→{cibles[1][0]}-{cibles[1][1]:02d}"
    return d


# ─────────────────────────────────────────────────────────────────────────────
# TÂCHE 1 — Estimation d'UN site
# ─────────────────────────────────────────────────────────────────────────────

def _mesure_site(batch, site, debut: date, fin: date, params: dict, data: dict | None = None) -> dict:
    """
    Mesures FMS du site pour le mois, paires facture / compteur de ses dernières périodes (grid et AC) et load DC du mois :
    ``data`` (lire_groupe) ou cache du batch, sinon lecture ponctuelle. {"mesure", "k_paires", "acm_paires", "load", "erreur"}.
    """
    from .services.nouveau_calcul import paires_acm

    data, sid = data or cache.get(_cache_key(batch.id)), site.site_id
    if data is not None and not data.get("erreur"):
        return {"mesure": data["mesures"].get(sid) or {}, "k_paires": data.get("k_paires", {}).get(sid) or [],
                "acm_paires": data.get("acm_paires", {}).get(sid) or [], "load": data.get("loads", {}).get(sid), "erreur": None}
    try:
        from .services.fms_v1 import lire_mesures
        periodes = _periodes_sites([site], debut, int(params["K_SITE_NB_PERIODES"])).get(sid, [])
        mesures = lire_mesures([(sid, debut, fin)] + [(sid, d1, d2) for d1, d2, _, _ in periodes])
    except Exception as e:   # Snowflake indisponible : le site passe sur l'historique
        return {"mesure": {}, "k_paires": [], "acm_paires": [], "load": None, "erreur": f"FMS indisponible : {e}"}
    return {"mesure": mesures.get((sid, debut, fin)) or {}, "k_paires": _k_paires_dates(periodes, sid, mesures, params),
            "acm_paires": paires_acm(periodes, sid, mesures, params), "load": _lire_loads([site], debut, fin)[0].get(sid), "erreur": None}


def _lire_loads(sites, debut: date, fin: date) -> tuple[dict, str]:
    """({site_id: load DC moyen en W}, erreur). Une panne laisse les autres loads (fichier PWM, référentiel, M−1) prendre le relais."""
    try:
        from .services.fms_v1 import lire_loads
        return {sid: w for sid, (w, _) in lire_loads([s.site_id for s in sites], debut, fin).items()}, ""
    except Exception as e:
        logger.warning("[estimation] load DC non lu sur Snowflake : %s", type(e).__name__)
        return {}, f"Load DC non lu sur Snowflake ({type(e).__name__})"


def estimer_site(result: EstimationResult, data: dict | None = None) -> EstimationResult:
    """Applique la cascade v1.0 à un résultat et le chiffre (sans sauvegarde). ``data`` : lectures déjà faites par lire_groupe."""
    batch, site = result.batch, result.site
    year, month = batch.year, batch.month
    nb_j = _nb_jours_mois(year, month)
    debut, fin = _periode_mois(year, month)
    params = _params(debut)
    k = batch.k_reseau if batch.k_reseau is not None else Decimal("1.00")
    s = batch.s_saison if batch.s_saison is not None else Decimal("1.00")

    lu = _mesure_site(batch, site, debut, fin, params, data)
    mesure, k_paires, err_fms = lu["mesure"], lu["k_paires"], lu["erreur"]
    factures = _factures_site(site, debut)
    cible = _cible_site(site, year, month)
    entree = algo_v1.EntreeSite(
        nb_jours=nb_j,
        mesure_delta_kwh=mesure.get("grid_kwh"), mesure_jours=mesure.get("grid_jours") or 0,
        acm_delta_kwh=mesure.get("acm_kwh"), acm_jours=mesure.get("acm_jours") or 0,
        factures=[(f["conso_facturee"], _jours_facture(f)) for f in factures],
        # Load ni importé ni au référentiel (mesuré, dernier connu, facturé) : cible montrée, pas utilisée tant que la règle n'est pas validée.
        cible_kwh=cible["kwh"] if cible["origine"] in ("MOIS", "REFERENTIEL") else None,
        charge_w=site.analysis_load,
        k_paires=[(c, f) for c, f, *_ in k_paires],
        loads=_loads_site(site, year, month, lu["load"]),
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
    result.f_source = theo.f_origine
    result.k_brut = sortie.k_brut
    result.diagnostic = {**_diagnostic(sortie, k_paires, factures, params), "cible": cible_en_json(cible)}
    try:   # nouveau calcul, pour comparaison seulement : la suite ne s'en sert pas
        from .services.nouveau_calcul import calculer_site
        result.diagnostic["v12"] = calculer_site(site, mesure, k_paires, lu["acm_paires"], factures, nb_j, debut, params)
    except Exception:
        logger.exception("[estimation] nouveau calcul en échec pour %s (estimation en vigueur non touchée)", site.site_id)
    result.s_utilise = s if sortie.etape in ("2a", "2b") else None
    result.mesure_brute_kwh = mesure.get("grid_kwh")
    result.mesure_jours = mesure.get("grid_jours")
    result.grid_disponible = sortie.mesure_kwh is not None
    result.grid_conso_kwh = sortie.mesure_kwh
    result.grid_nb_points = mesure.get("grid_jours")
    result.acm_disponible = sortie.acm_kwh is not None
    result.acm_conso_kwh = sortie.acm_kwh
    result.acm_nb_points = mesure.get("acm_jours")
    result.fiabilite_grid = EstimationResult.FiabiliteGrid.NA
    result.histo_disponible = sortie.histo_kwh is not None
    result.histo_kwh = sortie.histo_kwh
    result.histo_nb_mois = sortie.histo_nb or None
    result.histo_conso_30j = (sortie.histo_kwh * 30 / Decimal(nb_j)) if sortie.histo_kwh is not None else None
    result.target_conso_kwh = cible["kwh"]
    result.theorique_conso_kwh = theo.kwh
    result.conso_estimee_kwh = sortie.kwh
    if sortie.etape == "4":
        result.source_utilisee = (EstimationResult.Source.TARGET if sortie.source_theorique == "TARGET"
                                  else EstimationResult.Source.THEORIQUE)
    else:
        result.source_utilisee = SOURCE_PAR_ETAPE.get(sortie.etape, EstimationResult.Source.NC)
    flags = list(sortie.indicateurs)
    erreurs = [err_fms] if err_fms else []
    result.motif_nc = "AUCUNE_SOURCE" if sortie.etape == "NC" else None
    if sortie.etape == "NC":
        erreurs.append("Aucune source disponible (mesure FMS, historique facturé, loads, cible) : traitement manuel")

    result.montant_estime = result.montant_nrj = result.montant_abonnement = None
    result.montant_cosphi = result.taux_cosphi = None
    result.cosphi_source = ""
    result.decomposition = {}
    result.montant_redevance = result.montant_tco = None
    result.part_k2 = None
    if sortie.kwh is not None and sortie.kwh > D0:
        part_k2 = _part_k2(factures, params)
        m = _compute_montant_from_conso(site, sortie.kwh, nb_j, debut, part_k2=part_k2)
        if m.get("error"):
            erreurs.append(f"Montant : {m['error']}")
            result.motif_nc = m.get("motif") or ("TARIF_INCONNU" if m.get("unknown_tariff") else "MONTANT_ERREUR")
            if m.get("unknown_tariff"):
                flags.append("UNKNOWN_TARIFF")
        else:
            result.montant_estime = m["montant_estime"]
            result.montant_nrj = m["montant_nrj"]
            result.montant_abonnement = m["montant_abonnement"]
            result.montant_cosphi = m["montant_cosphi"]
            result.taux_cosphi = m["taux_cosphi"]
            result.cosphi_source = m["cosphi_source"]
            result.decomposition = m["decomposition"]
            if m["cosphi_source"] == "BONUS_NON_RETENU":
                flags.append("COSPHI_BONUS_NON_RETENU")
            elif m["cosphi_source"] in ("BONUS", "MALUS"):
                flags.append("COSPHI_FROM_INVOICES")
            result.montant_redevance = m["montant_redevance"]
            result.montant_tco = m["montant_tco"]
            if m.get("segment") == "SPECIAL":
                result.part_k2 = part_k2
                flags.append("COSPHI_NOT_MEASURED")
    result.indicateurs = flags
    result.error_message = " · ".join(erreurs) or None
    from .services.fiabilite import noter
    noter(result, batch, params)
    return result


def _diagnostic(sortie, k_paires: list, factures: list[dict], params: dict) -> dict:
    """Pièces de l'export (A2, A4, A5) : R, factures suspectes, K brut et F du site avec leurs périodes."""
    def num(v):
        return None if v is None else str(v)

    seuil = Decimal(str(params["K_MIN_KWH"]))
    couples = [(f["conso_facturee"], _jours_facture(f)) for f in factures]
    suspectes = algo_v1.factures_suspectes(couples, params)
    periodes_f = []
    for i, f in enumerate(factures):
        if i in suspectes or f["conso_facturee"] is None or Decimal(str(f["conso_facturee"])) < seuil:
            continue
        if not _jours_facture(f):
            continue
        periodes_f.append([str(f["date_debut_periode"]), str(f["date_fin_periode"])])
        if len(periodes_f) >= int(params["F_SITE_NB_PERIODES"]):
            break
    fs = sortie.f_site or {}
    return {
        "reference_outlier_kwh": num(sortie.reference_outlier_kwh),
        "factures_suspectes": [f["numero_facture"] for i, f in enumerate(factures) if i in suspectes][:12],
        "k_brut": num(sortie.k_brut),
        "k_periodes": [[d1, d2] for *_, d1, d2 in k_paires][: int(params["K_SITE_NB_PERIODES"])],
        "f_site": num(fs.get("f")), "f_site_brut": num(fs.get("brut")), "f_site_n": fs.get("n"),
        "f_site_load": fs.get("source"),
        "f_site_periodes": periodes_f if fs.get("n") else [],
    }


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
    batch.rapport = rapport_batch(batch)
    batch.statut_provision = (EstimationBatch.Provision.A_VALIDER if batch.s_hors_bornes and not batch.s_valide_le
                              else EstimationBatch.Provision.CALCULE)
    batch.status      = EstimationBatch.Status.DONE
    batch.finished_at = timezone.now()
    batch.save(update_fields=[
        "status", "finished_at", "total", "count_acm", "count_grid", "count_senelec", "count_target",
        "count_theorique", "count_histo", "count_nc", "count_hors_scope", "repartition_etapes", "rapport",
        "statut_provision",
    ])
    if batch.lance_auto:
        from .services.batch_auto import envoyer_rapport
        envoyer_rapport(batch)
    cache.delete(_cache_key(batch_id))
    cache.delete(_hb_key(batch_id))
    return {"batch_id": batch_id, "status": "DONE", "total": batch.total}


# ─────────────────────────────────────────────────────────────────────────────
# A1 — Périmètre du batch et rapport de complétude
# ─────────────────────────────────────────────────────────────────────────────

def _mois_precedent(year: int, month: int) -> tuple[int, int]:
    return (year, month - 1) if month > 1 else (year - 1, 12)


# Sources du fichier Provisions qui ne sont pas du périmètre EnerTrack (note du 22/12, B1) : sites off-grid / hors
# scope, sans réseau, fournisseurs tiers (étape 5 non implémentée). Comparaison insensible à la casse, par fragment.
SOURCES_PROVISION_HORS_PERIMETRE = ("hors scope", "off-grid", "no grid", "fournisseurs tiers")


def _provision_gm(year: int, month: int):
    """
    Lignes de la provision du Grid Manager qui comptent pour le périmètre (A1) : conso > 0 et source hors de
    SOURCES_PROVISION_HORS_PERIMETRE. Mesuré en prod le 24/12 sur octobre : 3 430 lignes dont 1 414
    « Hors Scope / Off-grid / Sntl » à 0 kWh, qui faisaient entrer 1 261 sites à tort.
    Retourne (queryset retenu, {source: nb lignes écartées}).
    """
    from django.db.models import Count, Q
    from .models import ExternalEstimationUpload

    tout = ExternalEstimationUpload.objects.filter(year=year, month=month)
    hors = Q()
    for frag in SOURCES_PROVISION_HORS_PERIMETRE:
        hors |= Q(source_raw__icontains=frag)
    retenu = tout.filter(conso_kwh__gt=0).exclude(hors)
    ecartes = {r["source_raw"] or "n.d.": r["n"]
               for r in tout.exclude(pk__in=retenu.values("pk")).values("source_raw").annotate(n=Count("id"))}
    return retenu, ecartes


def perimetre_batch(year: int, month: int) -> dict:
    """
    A1.3 : sites à estimer = sites IN_SCOPE (redevance grid, payés par Aktivco ou déclarés IN_SCOPE — un site
    IN_SCOPE sans redevance grid, souvent off-grid, n'est pas ajouté par ce seul critère),
    plus tout site ayant une facture SENELEC dans les 6 derniers mois, plus tout site présent dans le lot du mois
    précédent (note v2 du 23/12 : sites réellement provisionnés, conso > 0), plus — tant qu'il est encore importé,
    pendant la transition B6 — tout site de la provision du Grid Manager du mois précédent (fichier Provisions importé ; lignes à conso > 0 hors sources off-grid,
    no grid et fournisseurs tiers, voir _provision_gm). Les sites déclarés hors périmètre
    (grid_fee = False) restent à l'étape 0 ; ceux qui ont pourtant une facture ou une provision sont listés
    pour le Grid Manager (B1).
    Retourne {"sites": {pk: (site, motif)}, "hors": {pk: site}, "hors_signales": [...], "inconnus": [...],
              "provision_gm_mois": "AAAA-MM", "provision_gm_nb": n}.
    """
    from billing.models import SonatelInvoice
    from core.models import Site
    from django.db.models import Q

    debut = date(year, month, 1)
    y6, m6 = year, month
    for _ in range(6):
        y6, m6 = _mois_precedent(y6, m6)
    debut_6m = date(y6, m6, 1)

    hors = {s.pk: s for s in Site.objects.filter(invoice_payment__iexact="Aktivco", grid_fee=False)}
    sites: dict = {}
    for s in Site.objects.filter(
            Q(invoice_payment__iexact="Aktivco") | Q(scope_status="IN_SCOPE"), grid_fee=True).exclude(pk__in=hors):
        sites[s.pk] = (s, "IN_SCOPE")

    factures = set(SonatelInvoice.objects
                   .filter(site__isnull=False, date_fin_periode__gte=debut_6m, date_debut_periode__lt=debut)
                   .exclude(payment_status=SonatelInvoice.PaymentStatus.CANCELLED)
                   .values_list("site_id", flat=True).distinct())
    py, pm = _mois_precedent(year, month)
    provision, ecartes = _provision_gm(py, pm)
    prov_ids = set(provision.filter(site__isnull=False).values_list("site_id", flat=True))
    inconnus = sorted(set(provision.filter(site__isnull=True).values_list("site_id_raw", flat=True)))

    hors_signales = sorted({hors[pk].site_id for pk in (factures | prov_ids) if pk in hors})
    lot_m1 = set(EstimationResult.objects.filter(batch__year=py, batch__month=pm, conso_estimee_kwh__gt=0)
                 .exclude(site__isnull=True).values_list("site_id", flat=True))
    for motif, ids in (("FACTURE_6M", factures), ("LOT_M1", lot_m1), ("PROVISION_GM", prov_ids)):
        manquants = [pk for pk in ids if pk not in sites and pk not in hors]
        for s in Site.objects.filter(pk__in=manquants):
            sites[s.pk] = (s, motif)
    return {"sites": sites, "hors": hors, "hors_signales": hors_signales, "inconnus": inconnus,
            "provision_gm_mois": f"{py}-{pm:02d}", "provision_gm_nb": provision.count(),
            "provision_gm_ecartees": ecartes,
            "provision_gm_ids": prov_ids}


def rapport_batch(batch: EstimationBatch) -> dict:
    """
    A1.4 / A8 : rapport publié avec le batch — complétude (attendus, estimés, NC par motif), sites de la
    provision du Grid Manager absents, indicateurs (HISTO_OUTLIER, K_CAP…), S brut.
    """
    base = dict(batch.rapport or {})
    res = list(batch.results.values("id", "etape", "indicateurs", "motif_nc", "perimetre", "conso_estimee_kwh",
                                    "montant_estime", "site_id"))
    en_perimetre = [r for r in res if r["etape"] != "0"]
    estimes = [r for r in en_perimetre if r["conso_estimee_kwh"] is not None and r["montant_estime"] is not None]
    ids_estimes = {r["id"] for r in estimes}
    motifs = Counter(r["motif_nc"] or "AUTRE" for r in en_perimetre if r["id"] not in ids_estimes)
    flags = Counter(f for r in res for f in (r["indicateurs"] or []))
    prov_ids = set(base.get("provision_gm_ids") or [])
    absents_gm = sorted(prov_ids - {r["site_id"] for r in res})
    base.pop("provision_gm_ids", None)
    base.update({
        "attendus": len(en_perimetre),
        "estimes": len(estimes),
        "non_estimes": len(en_perimetre) - len(estimes),
        "nc_par_motif": dict(motifs),
        "par_perimetre": dict(Counter(r["perimetre"] or "IN_SCOPE" for r in en_perimetre)),
        "hors_scope": len(res) - len(en_perimetre),
        "provision_gm_absents_sans_motif": len(absents_gm),
        "indicateurs": {k: flags.get(k, 0) for k in
                        ("HISTO_OUTLIER", "FACTURE_SUSPECTE", "K_CAP", "K_SITE_INSTABLE", "THEORETICAL",
                         "F_DEFAULT", "METER_UNDER", "METER_UNDER_PERSISTENT", "METER_OVER", "NO_LOAD_MANUAL",
                         "COSPHI_FROM_INVOICES")},
        "s": {"retenu": str(batch.s_saison) if batch.s_saison is not None else None,
              "brut": str(batch.s_brut) if batch.s_brut is not None else None,
              "nb_sites": batch.s_nb_sites, "periode": batch.s_periode, "hors_bornes": batch.s_hors_bornes,
              "valide": batch.s_valide_le is not None},
        "montants_par_composante": {
            k: float(v or 0) for k, v in batch.results.exclude(etape="0").aggregate(
                energie=Sum("montant_nrj"), abonnement=Sum("montant_abonnement"), cosphi=Sum("montant_cosphi"),
                redevance=Sum("montant_redevance"), tco=Sum("montant_tco"), total=Sum("montant_estime")).items()},
    })
    from .services.fiabilite import synthese
    try:
        f = synthese(batch)
        base["fiabilite"] = {k: f[k] for k in ("indice", "classes", "fourchette")}
    except Exception as e:                                       # le rapport ne doit pas faire échouer le lot
        logger.exception("[estimation] fiabilité du lot %s : %s", batch.label, e)
        base["fiabilite"] = None
    return base


# ─────────────────────────────────────────────────────────────────────────────
# TÂCHE 3 — Orchestrateur
# ─────────────────────────────────────────────────────────────────────────────

def lire_entrees(sites, year: int, month: int, params: dict) -> dict:
    """Une passe groupée, lecture seule : factures de calibrage, mesures FMS du mois et de chaque période facturée."""
    debut, fin = _periode_mois(year, month)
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
    return {"paires_k": paires_k, "periodes": periodes, "mesures": mesures, "erreur": erreur}


def _par_site(lu: dict, loads: dict, debut: date, fin: date, params: dict) -> dict:
    """Lectures de ``lire_entrees`` rangées par site, telles que ``_mesure_site`` les attend."""
    from .services.nouveau_calcul import paires_acm

    periodes, mesures = lu["periodes"], lu["mesures"]
    return {
        "erreur": lu["erreur"],
        "mesures": {sid: v for (sid, d1, d2), v in mesures.items() if d1 == debut and d2 == fin},
        "k_paires": {sid: _k_paires_dates(lst, sid, mesures, params) for sid, lst in periodes.items()},
        "acm_paires": {sid: paires_acm(lst, sid, mesures, params) for sid, lst in periodes.items()},
        "loads": loads,
    }


def lire_groupe(sites, year: int, month: int, params: dict) -> dict:
    """Lectures de quelques sites en une passe, pour les estimer hors du lancement d'un lot (services/sans_source.py)."""
    debut, fin = _periode_mois(year, month)
    lu = lire_entrees(sites, year, month, params)
    return _par_site(lu, {} if lu["erreur"] else _lire_loads(sites, debut, fin)[0], debut, fin, params)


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
    lu = lire_entrees(sites, year, month, params)
    paires_k, mesures, erreur = lu["paires_k"], lu["mesures"], lu["erreur"]
    if erreur:
        logger.warning("[estimation] batch #%s %s", batch.id, erreur)
    loads, err_load = ({}, "") if erreur else _lire_loads(sites, debut, fin)

    k, k_n, k_orig = calibrer_k_mois(paires_k, mesures, params)
    sd = calibrer_s_mois(sites, year, month, params)
    s, s_n, s_orig = sd["s"], sd["n"], sd["origine"]
    batch.s_brut, batch.s_periode, batch.s_hors_bornes = sd["brut"], sd["periode"], sd["hors_bornes"]
    if sd["hors_bornes"]:
        logger.warning("[estimation] batch #%s : S brut %s hors bornes (%d sites) — validation Energy Desk requise",
                       batch.id, sd["brut"], s_n)
    table_f = calibrer_f_mois(sites, paires_k, year, month, params, loads)
    batch.f_facteurs = {f"{src}|{typo or ''}": [str(f), n] for (src, typo), (f, n) in table_f.items()}
    batch.k_reseau, batch.k_nb_sites, batch.k_origine = k, k_n, k_orig
    batch.s_saison, batch.s_nb_sites, batch.s_origine = s, s_n, s_orig
    batch.version_algo, batch.version_moteur = algo_v1.ALGO_VERSION, ENGINE_VERSION
    batch.fms_erreur = erreur
    from .services.nouveau_calcul import factures_m1
    batch.rapport = {**(EstimationBatch.objects.values_list("rapport", flat=True).get(pk=batch.pk) or {}),
                     "loads_snowflake": {"sites": len(loads), "sur": len(sites), "erreur": err_load or None},
                     "factures_m1": factures_m1([s.pk for s in sites], year, month)}
    batch.save(update_fields=["k_reseau", "k_nb_sites", "k_origine", "s_saison", "s_nb_sites", "s_origine",
                              "version_algo", "version_moteur", "fms_erreur", "f_facteurs",
                              "s_brut", "s_periode", "s_hors_bornes", "rapport"])
    cache.set(_cache_key(batch.id), _par_site(lu, loads, debut, fin, params), timeout=CACHE_TTL)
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

        # A1 (22/12/2026) : périmètre élargi — IN_SCOPE, facture SENELEC < 6 mois, provision GM de M−1.
        # Un site sans lien contrat est estimé en kWh et sort sans montant, motif CONTRAT_ABSENT.
        perim = perimetre_batch(batch.year, batch.month)
        contrats = {}
        for pk, num in ContractSiteLink.objects.order_by("pk").values_list("site_id", "numero_compte_contrat"):
            contrats.setdefault(pk, num)

        result_ids = []
        hors_scope = 0
        sites = []

        with transaction.atomic():
            for pk, (site, motif_perim) in perim["sites"].items():
                result, created = EstimationResult.objects.get_or_create(
                    batch=batch,
                    site=site,
                    defaults={
                        "numero_compte_contrat": contrats.get(pk),
                        "source_utilisee":       EstimationResult.Source.NC,
                        "perimetre":             motif_perim,
                    },
                )
                if not created:
                    result.source_utilisee   = EstimationResult.Source.NC
                    result.conso_estimee_kwh = None
                    result.montant_estime    = None
                    result.error_message     = None
                    result.etape = result.confiance = None
                    result.indicateurs = []
                    result.perimetre = motif_perim
                    result.motif_nc = None
                    result.save()
                result_ids.append(result.id)
                sites.append(site)

            for pk, site in perim["hors"].items():
                EstimationResult.objects.update_or_create(
                    batch=batch,
                    site=site,
                    defaults={
                        "numero_compte_contrat": contrats.get(pk),
                        "perimetre":             "HORS_SCOPE",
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

        rapport = {
            "provision_gm_mois": perim["provision_gm_mois"], "provision_gm_nb": perim["provision_gm_nb"],
            "provision_gm_ecartees": perim["provision_gm_ecartees"],
            "provision_gm_ids": sorted(perim["provision_gm_ids"]),
            "sites_inconnus_provision_gm": perim["inconnus"][:500],
            "hors_scope_avec_facture_ou_provision": perim["hors_signales"][:500],
        }
        EstimationBatch.objects.filter(pk=batch_id).update(
            rapport=rapport,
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


# ─────────────────────────────────────────────────────────────────────────────
# A8 — Lancement automatique le 2 du mois et surveillance
# ─────────────────────────────────────────────────────────────────────────────

@shared_task(name="estimation.lancer_batch_mensuel", soft_time_limit=240, time_limit=300)
def lancer_batch_mensuel() -> dict:
    from .services.batch_auto import lancer_batch_mensuel as lancer
    return lancer()


@shared_task(name="estimation.calculer_sans_source", soft_time_limit=540, time_limit=600)
def calculer_sans_source(batch_id: int, user_id: int | None = None) -> dict:
    """Sites « Aucune source disponible » d'un lot terminé : règles en vigueur rejouées, puis proposition (services/sans_source.py)."""
    from django.contrib.auth import get_user_model
    from .services import sans_source
    try:
        return sans_source.calculer(batch_id, get_user_model().objects.filter(pk=user_id).first())
    except Exception:
        logger.exception("[estimation] sites sans source du lot #%s : calcul en échec", batch_id)
        sans_source.echec(batch_id, "Le calcul a échoué : rien n'a été changé.")
        raise


@shared_task(name="estimation.surveiller_batchs_auto", soft_time_limit=240, time_limit=300)
def surveiller_batchs_auto() -> list:
    from .services.batch_auto import surveiller_batchs_auto as surveiller
    return surveiller()

# estimation/services/nouveau_calcul.py
"""
Nouveau calcul (algo_v12) à côté de l'estimation en vigueur : entrées, enregistrement et comparaison.

Le résultat est rangé dans ``EstimationResult.diagnostic["v12"]`` : la consommation retenue, le montant, le score et le circuit de
validation ne changent pas. Une erreur ici ne fait jamais échouer l'estimation d'un site.
"""
from __future__ import annotations

import calendar
import logging
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal

from .. import algo_v1, algo_v12

logger = logging.getLogger(__name__)
D0 = Decimal("0")
ETAPES = ("M2", "M1", "MF", "F")
# Seuils cités par l'écran qui explique les deux calculs : ceux de GridParameter en vigueur, pas des nombres recopiés dans le texte.
SEUILS = {
    "jours_mesure": "ESTIM_COUVERTURE_MIN_JOURS", "histo_nb": "ESTIM_HISTO_NB_MOIS", "histo_ecart": "ESTIM_TOLERANCE_HISTO",
    "acm_ecart": "ESTIM_TOLERANCE_ACM", "k_max": "K_SITE_MAX", "nb_periodes": "V12_NB_PERIODES", "nb_periodes_min": "V12_NB_PERIODES_MIN",
    "rapport": "V12_RATIO_BORNES", "stabilite": "V12_STABILITE", "stabilite_facture": "V12_STABILITE_FACTURE",
    "accord_facture": "V12_ACCORD_FACTURE", "accord_compteurs": "V12_ACCORD_COMPTEURS", "garde": "V12_GARDE_FACTURE", "malus_facture": "V12_MALUS_FACTURE_ANCIENNE",
    "rattrapage": "V12_RATTRAPAGE",
}


def _f(x, n=3):
    return None if x is None else round(float(x), n)


def acm_du_mois(m: dict, nb_jours: int, params: dict):
    """Conso du compteur AC ramenée au mois ; None si moins de 20 jours ou si l'index est revenu en arrière."""
    if m.get("acm_reculs"):
        return None
    return algo_v1.mesure_mensuelle(m.get("acm_kwh"), m.get("acm_jours"), nb_jours, params)[0]


def paires_acm(periodes: list, site_id: str, mesures: dict, params: dict) -> list:
    """[(facture, conso du compteur AC ramenée aux jours facturés)] des périodes facturées, plus récente d'abord."""
    out = []
    for d1, d2, conso, jours in periodes:
        v = acm_du_mois(mesures.get((site_id, d1, d2)) or {}, jours, params)
        if v is not None:
            out.append((conso, v))
    return out


def calculer(mesure: dict, k_paires: list, acm_paires: list, factures: list[dict], nb_jours: int, debut: date, params: dict) -> dict:
    """Entrées de l'estimation d'un site (celles de ``tasks.estimer_site``) → sortie de ``algo_v12.estimer``."""
    from ..tasks import _jours_facture

    return algo_v12.estimer(
        algo_v1.mesure_mensuelle(mesure.get("grid_kwh"), mesure.get("grid_jours"), nb_jours, params)[0],
        acm_du_mois(mesure, nb_jours, params),
        [(c, f) for c, f, *_ in k_paires], acm_paires,
        [{"conso": f["conso_facturee"], "jours": _jours_facture(f), "fin": f["date_fin_periode"], "numero": f["numero_facture"]}
         for f in factures], nb_jours, debut, params)


def en_json(s: dict, montant=None, acm_reculs=None) -> dict:
    """Sortie de ``algo_v12.estimer`` telle qu'elle est enregistrée et servie à l'écran."""
    fac = s["facture"]
    return {
        "version": s["version"], "kwh": _f(s["kwh"]), "etape": s["etape"], "score": s["score"], "motif": s["motif"], "montant": _f(montant),
        "compteurs": {nom: {"mesure": _f(c["mesure"]), "k": _f(c["k"], 4), "n": c["n"], "ecart": _f(c["ecart"], 4),
                            "corrigee": _f(c["corrigee"])} for nom, c in s["compteurs"].items()},
        "acm_reculs": acm_reculs,
        "facture": None if fac is None else {"kwh": _f(fac["kwh"]), "numero": fac["numero"], "fin": str(fac["fin"]) if fac["fin"] else None,
                                             "nb": fac["nb"], "ecart": _f(fac["ecart"], 4), "recente": fac["recente"],
                                             "rattrapage": fac["rattrapage"], "moyenne": _f(fac["moyenne"])},
    }


def calculer_site(site, mesure: dict, k_paires: list, acm_paires: list, factures: list[dict], nb_jours: int, debut: date,
                  params: dict) -> dict:
    """Nouveau calcul d'un site, chiffré avec le moteur tarifaire de l'estimation en vigueur."""
    from ..tasks import _compute_montant_from_conso, _part_k2

    s = calculer(mesure, k_paires, acm_paires, factures, nb_jours, debut, params)
    montant = None
    if s["kwh"]:
        montant = _compute_montant_from_conso(site, s["kwh"], nb_jours, debut, part_k2=_part_k2(factures, params)).get("montant_estime")
    return en_json(s, montant, mesure.get("acm_reculs"))


# ─────────────────────────────────────────────────────────────────────────────
# Factures du mois précédent : la condition qui pèse le plus sur la justesse
# ─────────────────────────────────────────────────────────────────────────────

def factures_m1(site_pks, year: int, month: int) -> dict:
    """Sites qui ont, ou n'ont pas, leur facture du mois précédent (milieu de période dans ce mois)."""
    from billing.models import SonatelInvoice

    from ..tasks import _mois_facture, _mois_precedent

    site_pks = set(site_pks)
    py, pm = _mois_precedent(year, month)
    d1, d2 = date(py, pm, 1), date(py, pm, calendar.monthrange(py, pm)[1])
    avec = {f["site_id"] for f in SonatelInvoice.objects
            .filter(site__in=site_pks, conso_facturee__gt=0, date_fin_periode__gte=d1, date_debut_periode__lte=d2)
            .exclude(payment_status=SonatelInvoice.PaymentStatus.CANCELLED)
            .values("site_id", "date_debut_periode", "date_fin_periode") if _mois_facture(f) == (py, pm)}
    return {"mois": f"{py}-{pm:02d}", "sites": len(site_pks), "avec": len(avec), "sans": len(site_pks - avec)}


# ─────────────────────────────────────────────────────────────────────────────
# Comparaison d'un lot
# ─────────────────────────────────────────────────────────────────────────────

def raison_revue(r, v: dict) -> str | None:
    """Pourquoi le site mérite une action, du plus au moins grave. None : rien à signaler."""
    flags = set(r.indicateurs or [])
    grid, acm = (v.get("compteurs") or {}).get("grid") or {}, (v.get("compteurs") or {}).get("acm") or {}
    if v.get("etape") in ("M1", "M2"):
        return None
    if not v.get("facture"):
        return "SANS_FACTURE"
    if not v["facture"]["recente"]:
        return "FACTURE_M1_ABSENTE"
    if v.get("acm_reculs"):
        return "INDEX_RECULE"
    if "ZERO_METER" in flags or (grid.get("mesure") == 0 and not acm.get("mesure")):
        return "COMPTEUR_ZERO"
    if grid.get("mesure") is None and acm.get("mesure") is None:
        return "MESURE_PARTIELLE" if (r.mesure_jours or 0) > 0 else "SANS_MESURE"
    if v.get("etape") == "F" and max(grid.get("n") or 0, acm.get("n") or 0) >= 2:
        return "COMPTEUR_INSTABLE"
    return None


def comparer_lot(resultats, factures: dict) -> dict:
    """
    ``resultats`` : EstimationResult du périmètre avec ``diagnostic["v12"]`` ; ``factures`` : sortie de controle._factures_du_mois.
    Chaque calcul est jugé sur les mêmes sites : facture certifiée du mois, estimation actuelle et nouvelle connues.
    """
    from .controle import agreger

    sites, groupes, revue = [], defaultdict(list), Counter()
    tot = {"actuel_kwh": D0, "nouveau_kwh": D0, "actuel_montant": D0, "nouveau_montant": D0}
    n_kwh = n_montant = 0
    poids = pondere = D0
    juges = []
    for r in resultats:
        v = (r.diagnostic or {}).get("v12")
        if not v:
            continue
        nouveau = None if v["kwh"] is None else Decimal(str(v["kwh"]))
        actuel, montant = r.conso_estimee_kwh, None if v.get("montant") is None else Decimal(str(v["montant"]))
        if nouveau is not None and actuel is not None:
            n_kwh += 1
            tot["actuel_kwh"] += actuel
            tot["nouveau_kwh"] += nouveau
        if montant is not None and r.montant_estime is not None:
            n_montant += 1
            tot["actuel_montant"] += r.montant_estime
            tot["nouveau_montant"] += montant
        if montant is not None and v["score"] is not None:
            poids += montant
            pondere += montant * v["score"]
        f = factures.get(r.site_id)
        fac = f["kwh"] if f and f["nb"] else None
        juge = None
        if fac and nouveau is not None and actuel is not None:
            juge = ({"estime": actuel, "facture": fac}, {"estime": nouveau, "facture": fac})
            juges.append(juge)
        raison = raison_revue(r, v)
        if raison:
            revue[raison] += 1
        groupes[v["etape"] or "NC"].append((v, juge, montant))
        sites.append({
            "site_id": r.site.site_id if r.site else None, "site_name": r.site.name if r.site else None, "etape_actuelle": r.etape,
            "actuel_kwh": _f(actuel, 1), "nouveau_kwh": _f(nouveau, 1), "etape": v["etape"], "score": v["score"],
            "ecart": _f(nouveau / actuel - 1, 4) if nouveau is not None and actuel else None,
            "facture_kwh": _f(fac, 1),
            "ecart_actuel": _f(actuel / fac - 1, 4) if juge else None, "ecart_nouveau": _f(nouveau / fac - 1, 4) if juge else None,
            "a_revoir": raison, "detail": v,
        })
    sites.sort(key=lambda x: (-abs(x["ecart"] or 0), x["site_id"] or ""))
    par_etape = [{
        "etape": e, "sites": len(g), "montant": _f(sum((m for _, _, m in g if m is not None), D0), 0),
        "score_moyen": _f(sum(v["score"] for v, _, _ in g if v["score"] is not None) / max(1, sum(v["score"] is not None for v, _, _ in g)), 1)
        if e != "NC" else None,
        "actuel": agreger([j[0] for _, j, _ in g if j]), "nouveau": agreger([j[1] for _, j, _ in g if j]),
    } for e, g in ((e, groupes[e]) for e in (*ETAPES, "NC") if groupes.get(e))]
    return {
        "disponible": bool(sites), "version": algo_v12.VERSION, "nb_sites": len(sites),
        "totaux": {**{k: _f(x, 0) for k, x in tot.items()}, "sites_kwh": n_kwh, "sites_montant": n_montant},
        "score_attendu": _f(pondere / poids, 1) if poids > D0 else None,
        "factures": {"actuel": agreger([a for a, _ in juges]), "nouveau": agreger([b for _, b in juges])},
        "par_etape": par_etape, "a_revoir": dict(revue.most_common()), "sites": sites,
    }


def seuils(params: dict) -> dict:
    return {k: [float(x) for x in params[p]] if isinstance(params[p], (list, tuple)) else float(params[p]) for k, p in SEUILS.items()}


def justesse_par_mois(nb_mois: int = 12) -> list[dict]:
    """
    Les deux calculs face aux factures certifiées, pour les derniers mois estimés (onglet « Méthode calcul conso »), plus ancien
    d'abord. Mêmes sites pour les deux ; ``version_actuelle`` vide = lot d'avant l'algorithme v1 ; sans facture : parts None.
    """
    from ..models import EstimationBatch
    from .controle import _factures_du_mois, agreger

    out = []
    for b in EstimationBatch.objects.filter(status=EstimationBatch.Status.DONE).order_by("-year", "-month")[:nb_mois]:      # un lot par mois
        lignes = [(s, a, Decimal(str(n)), v) for s, a, n, v in b.results.exclude(etape="0")
                  .filter(site__isnull=False, conso_estimee_kwh__isnull=False)
                  .values_list("site_id", "conso_estimee_kwh", "diagnostic__v12__kwh", "diagnostic__v12__version") if n is not None]
        if not lignes:
            continue
        fac = _factures_du_mois([l[0] for l in lignes], b.year, b.month)
        juges = [(a, n, fac[s]["kwh"]) for s, a, n, _ in lignes if s in fac and fac[s]["nb"]]
        out.append({
            "year": b.year, "month": b.month, "version_actuelle": b.version_algo, "version_nouvelle": lignes[0][3],
            "actuel": agreger([{"estime": a, "facture": f} for a, _, f in juges]),
            "nouveau": agreger([{"estime": n, "facture": f} for _, n, f in juges]),
        })
    return out[::-1]


def comparaison(batch) -> dict:
    from ..tasks import _params
    from .controle import _factures_du_mois

    res = list(batch.results.exclude(etape="0").select_related("site"))
    factures = _factures_du_mois([r.site for r in res if r.site_id], batch.year, batch.month)
    rapport = batch.rapport or {}
    return {"batch_id": batch.id, "label": batch.label, "factures_m1": rapport.get("factures_m1"),
            "seuils": seuils(_params(date(batch.year, batch.month, 1))), **comparer_lot(res, factures)}

# estimation/services/cibles.py
"""
Cible de consommation d'un site pour un mois : catalogue « Redevance et Cible Aktivco » (FinancialFeeRule), la même que dans
Suivi Conso. Avant le 30/12/2026 l'estimation cherchait dans GridTargetRule (par bande de load), où aucun site ne correspondait :
aucune cible sur 9 954 résultats de juillet à novembre 2026.

Ordre : règle déjà retenue par l'Évaluation financière du mois (celle qu'affiche Suivi Conso), sinon catalogue avec le load du mois,
sinon le load du référentiel (même ordre que l'Évaluation), sinon le dernier load connu avant le mois (12 mois au plus). Ce dernier
cas est montré et signalé, mais l'estimation ne s'en sert pas tant que la règle n'est pas validée (tasks.estimer_site).
Lecture seule. Une cible absente a toujours un motif.
"""
from __future__ import annotations

import calendar
from bisect import bisect_left
from collections import Counter, defaultdict
from decimal import Decimal

Q3 = Decimal("0.001")
LOAD_MAX_MOIS = 12


def _kwh(par_jour, fixe, nb_j: int):
    v = Decimal(str(par_jour)) * nb_j if par_jour is not None else Decimal(str(fixe)) if fixe is not None else None
    return v.quantize(Q3) if v is not None and v > 0 else None


def _loads(pks: list, year: int, month: int) -> dict:
    """{pk: (load W, "AAAA-MM")} : load du mois, sinon le plus récent des 12 mois d'avant."""
    from financial.models import SiteMonthlyLoad

    rang = year * 12 + month
    out: dict = {}
    for pk, y, m, w in (SiteMonthlyLoad.objects.filter(site_id__in=pks, year__gte=year - 1, year__lte=year, load_w__gt=0)
                        .values_list("site_id", "year", "month", "load_w")):
        r = y * 12 + m
        if rang - LOAD_MAX_MOIS <= r <= rang and (pk not in out or r > out[pk][0]):
            out[pk] = (r, w, f"{y}-{m:02d}")
    return {pk: (w, mois) for pk, (_, w, mois) in out.items()}


def cibles(sites, year: int, month: int) -> dict:
    """
    {pk du site: {"kwh", "load_w", "origine", "load_mois", "typologie", "configuration", "motif", "load_catalogue"}}.
    origine : MOIS, REFERENTIEL ou DERNIER_CONNU. motif (cible absente) : SANS_LOAD, SANS_TYPOLOGIE, SANS_CONFIGURATION,
    HORS_CATALOGUE.
    """
    from financial.models import FinancialEvaluation, FinancialFeeRule
    from financial.views import _norm_config

    sites, nb_j, du_mois = list(sites), calendar.monthrange(year, month)[1], f"{year}-{month:02d}"
    pks = [s.pk for s in sites]
    evalue = {e["site_id"]: e for e in FinancialEvaluation.objects.filter(site_id__in=pks, year=year, month=month, fee_rule__isnull=False)
              .values("site_id", "load_w", "typology", "configuration", "fee_rule__cible_kwh_j", "fee_rule__cible_kwh")}
    loads = _loads(pks, year, month)
    infos = {}
    for s in sites:
        w, mois = loads.get(s.pk, (None, None))
        origine = "MOIS" if mois == du_mois else None
        if origine is None and s.analysis_load:
            w, mois, origine = s.analysis_load, None, "REFERENTIEL"
        elif origine is None and w:
            origine = "DERNIER_CONNU"
        infos[s.pk] = {"kwh": None, "load_w": w, "origine": origine, "load_mois": mois,
                       "typologie": s.billing_typology or s.installed_typology or s.ordered_typology or None,
                       "configuration": _norm_config(s.site_type) or None, "motif": None, "load_catalogue": None}

    catalogue: dict = defaultdict(list)
    for t, c, w, kj, k in (FinancialFeeRule.objects.filter(typology__in={i["typologie"] for i in infos.values() if i["typologie"]})
                           .order_by("load_w").values_list("typology", "configuration", "load_w", "cible_kwh_j", "cible_kwh")):
        catalogue[(t, c)].append((w, kj, k))

    for pk, i in infos.items():
        e = evalue.get(pk)
        if e is not None:
            if e["load_w"] != i["load_w"] or i["origine"] == "DERNIER_CONNU":   # load du calcul financier, remplacé depuis
                i.update(load_w=e["load_w"], origine="MOIS", load_mois=du_mois)
            i.update(typologie=e["typology"], configuration=e["configuration"], kwh=_kwh(e["fee_rule__cible_kwh_j"], e["fee_rule__cible_kwh"], nb_j))
        elif not i["load_w"]:
            i["motif"] = "SANS_LOAD"
        elif not i["typologie"]:
            i["motif"] = "SANS_TYPOLOGIE"
        elif not i["configuration"]:
            i["motif"] = "SANS_CONFIGURATION"
        else:                                                    # load exact, sinon le supérieur le plus proche (_get_fee_rule)
            regles = catalogue.get((i["typologie"], i["configuration"]), [])
            n = bisect_left(regles, i["load_w"], key=lambda r: r[0])
            if n < len(regles):
                i.update(kwh=_kwh(regles[n][1], regles[n][2], nb_j), load_catalogue=regles[n][0])
        if i["kwh"] is None and i["motif"] is None:
            i["motif"] = "HORS_CATALOGUE"
    return infos


def en_json(i: dict) -> dict:
    return {**i, "kwh": None if i["kwh"] is None else float(i["kwh"])}


def sources_lot(batch) -> dict:
    """
    Pour chaque source : sites du périmètre qui ont la donnée, et sites estimés avec. La cible est relue dans le catalogue, donc
    exacte aussi pour les lots calculés avant la correction ; les autres comptes viennent des résultats enregistrés.
    Les lots d'avant l'algorithme v1 (janvier à juin 2026) n'ont gardé que la source utilisée : les compteurs et la facture relus par
    comparer_nouveau_calcul complètent leurs comptes, et le théorique, jamais calculé, vaut None (« n.d. »), pas 0.
    """
    from django.db.models import Count, Q

    from core.models import Site

    perimetre = batch.results.exclude(source_utilisee="HORS_SCOPE").exclude(etape="0")
    oui = lambda **k: Count("id", filter=Q(**k))  # noqa: E731
    relu = lambda champ, cle: Count("id", filter=Q(**{champ: True}) | Q(**{f"diagnostic__v12__{cle}__gte": 0}))  # noqa: E731
    n = perimetre.aggregate(
        sites=Count("id"), acm=relu("acm_disponible", "compteurs__acm__mesure"), grid=relu("grid_disponible", "compteurs__grid__mesure"),
        histo=relu("histo_disponible", "facture__nb"), avec_etape=oui(etape__isnull=False),
        theorique=Count("id", filter=Q(theorique_conso_kwh__gt=0) & ~Q(load_source="TARGET")), acm_utilise=oui(source_utilisee="ACM"), acm_confirme=oui(etape="3"),
        acm_theorique=oui(etape="4", load_source="ACM"), grid_utilise=oui(source_utilisee="GRID"),
        histo_utilise=oui(source_utilisee="HISTO"), theorique_utilise=oui(source_utilisee="THEORIQUE"),
        cible_utilise=oui(source_utilisee="TARGET"), nc=oui(source_utilisee="NC"))
    lues = cibles(Site.objects.filter(pk__in=perimetre.values("site_id")), batch.year, batch.month).values()
    return {
        "sites": n["sites"],
        "acm": {"donnees": n["acm"], "utilises": n["acm_utilise"], "confirme": n["acm_confirme"], "theorique": n["acm_theorique"]},
        "grid": {"donnees": n["grid"], "utilises": n["grid_utilise"]},
        "historique": {"donnees": n["histo"], "utilises": n["histo_utilise"]},
        "theorique": {"donnees": n["theorique"] if n["avec_etape"] or not n["sites"] else None, "utilises": n["theorique_utilise"]},
        "cible": {"donnees": sum(c["kwh"] is not None for c in lues), "utilises": n["cible_utilise"],
                  "origines": dict(Counter(c["origine"] for c in lues if c["kwh"] is not None)),
                  "motifs": dict(Counter(c["motif"] for c in lues if c["motif"]))},
        "nc": n["nc"],
    }

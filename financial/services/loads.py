"""
Load d'un site pour un mois, avec son origine (30/12/2026).

Le load du mois vient d'un fichier importé à la main : tant qu'il manque, la redevance, la marge et la target du site étaient vides.

Ordre : load importé du mois, load du référentiel (les deux « confirmés », comme avant), sinon dernier load importé (12 mois au plus),
sinon load mesuré, sinon puissance facturée par Aktivco. Les trois derniers sont provisoires et toujours signalés.

Le load mesuré est celui que la partie Fuel lit chaque jour (FuelSiteDailyFacts.load_dc_w, AVERAGE_LOAD de Snowflake), en moyenne du
mois, au palier de 500 W au-dessus. Il passe après le dernier load importé depuis le contrôle en production du 30/12/2026
(comparer_loads_fuel, octobre 2026, 1 926 sites) : écart de redevance par site de 14,1 % (total −9,5 %) pour le load mesuré, contre 4,5 %
(total +0,1 %) pour le dernier load importé. Les loads mesurés des fichiers de mai et juin, eux, étaient justes à 86–89 %.
Lecture en base seulement : aucune connexion à Snowflake, et rien n'est écrit dans les loads importés.
"""
from __future__ import annotations

import calendar
from datetime import date
from decimal import ROUND_CEILING, Decimal

PALIER_W = 500
LOAD_MAX_MOIS = 12
JOURS_MIN = 10                                      # jours mesurés dans le mois ; en dessous, la moyenne ne dit pas assez du mois

MOIS, REFERENTIEL, MESURE, DERNIER_CONNU, FACTURE = "MOIS", "REFERENTIEL", "MESURE", "DERNIER_CONNU", "FACTURE"
CONFIRMES, PROVISOIRES = (MOIS, REFERENTIEL), (MESURE, DERNIER_CONNU, FACTURE)


def palier(w) -> int | None:
    """Load mesuré (W) → palier de 500 W au-dessus ; absent ou nul → None."""
    if w is None or w <= 0:
        return None
    return int((Decimal(str(w)) / PALIER_W).to_integral_value(rounding=ROUND_CEILING)) * PALIER_W


def loads_importes(pks, year: int, month: int) -> tuple[dict, dict]:
    """({pk: load du mois}, {pk: (dernier load des 12 mois d'avant, "AAAA-MM")})."""
    from financial.models import SiteMonthlyLoad

    rang, du_mois, avant = year * 12 + month, {}, {}
    for pk, y, m, w in (SiteMonthlyLoad.objects.filter(site_id__in=pks, year__gte=year - 1, year__lte=year, load_w__gt=0)
                        .order_by("year", "month").values_list("site_id", "year", "month", "load_w")):
        r = y * 12 + m
        if r == rang:
            du_mois[pk] = w
        elif rang - LOAD_MAX_MOIS <= r < rang:
            avant[pk] = (w, f"{y}-{m:02d}")
    return du_mois, avant


def loads_mesures(codes, year: int, month: int) -> dict:
    """{CODE DU SITE: (load DC moyen en W, jours mesurés)} du mois, lu dans les données journalières du Fuel. Un code rattaché à deux
    identifiants Snowflake est ambigu : absent."""
    from django.db.models import Avg, Count

    from fuel_tracking.models import FuelSiteDailyFacts

    codes = {c for c in codes if c}
    d1, d2 = date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])
    lus = (FuelSiteDailyFacts.objects.filter(site_id__in=codes | {c.strip().upper() for c in codes}, date__gte=d1, date__lte=d2, load_dc_w__gt=0)
           .values("site_id").annotate(w=Avg("load_dc_w"), jours=Count("date", distinct=True), ids=Count("data_id", distinct=True)))
    return {x["site_id"].strip().upper(): (x["w"], x["jours"]) for x in lus if x["ids"] == 1}


def mesure_retenue(mesure) -> int | None:
    """Palier du load mesuré, ou None si le mois est trop peu mesuré."""
    return palier(mesure[0]) if mesure and mesure[1] >= JOURS_MIN else None


def loads_du_mois(sites, year: int, month: int) -> dict:
    """{pk: {"w", "origine", "mois", "jours"}} ; site sans aucun load : absent. `mois` : d'où vient la valeur, None pour le référentiel."""
    from financial.services.facture_aktivco import factures_du_mois

    sites, ici = list(sites), f"{year}-{month:02d}"
    importes, avant = loads_importes([s.pk for s in sites], year, month)
    reste = [s for s in sites if s.pk not in importes and not s.analysis_load and s.pk not in avant]
    mesures = loads_mesures([s.site_id for s in reste], year, month) if reste else {}
    out = {}
    for s in sites:
        if s.pk in importes:
            out[s.pk] = {"w": importes[s.pk], "origine": MOIS, "mois": ici, "jours": None}
        elif s.analysis_load:
            out[s.pk] = {"w": s.analysis_load, "origine": REFERENTIEL, "mois": None, "jours": None}
        elif s.pk in avant:
            out[s.pk] = {"w": avant[s.pk][0], "origine": DERNIER_CONNU, "mois": avant[s.pk][1], "jours": None}
        else:
            m = mesures.get(s.site_id.strip().upper())
            w = mesure_retenue(m)
            if w:
                out[s.pk] = {"w": w, "origine": MESURE, "mois": ici, "jours": m[1]}
    reste = [s for s in reste if s.pk not in out]
    if reste:
        factures = factures_du_mois(year, month, [s.site_id for s in reste])
        for s in reste:
            f = factures["sites"].get(s.site_id.strip().upper())
            if f and f["load_w"]:
                out[s.pk] = {"w": f["load_w"], "origine": FACTURE, "mois": factures["date_facture"].strftime("%Y-%m"), "jours": None}
    return out


def avertissement(load: dict | None) -> str | None:
    """Phrase affichée quand le load n'est pas confirmé ; None sinon."""
    if not load or load["origine"] in CONFIRMES:
        return None
    if load["origine"] == MESURE:
        return f"Aucun load importé sur {LOAD_MAX_MOIS} mois : load mesuré sur {load['jours']} jours."
    m = f"{load['mois'][5:7]}/{load['mois'][:4]}"
    return (f"Load du mois pas encore importé : dernier load importé ({m})." if load["origine"] == DERNIER_CONNU
            else f"Aucun load importé ni mesuré : puissance facturée par Aktivco ({m}).")

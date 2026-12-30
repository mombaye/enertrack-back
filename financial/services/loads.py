"""
Load d'un site pour un mois, avec son origine (30/12/2026).

Le load du mois vient d'un fichier importé à la main : tant qu'il manque, la redevance, la marge et la target du site étaient vides.
La partie Fuel lit pourtant chaque jour le load DC mesuré sur le site (FuelSiteDailyFacts.load_dc_w, AVERAGE_LOAD de Snowflake).
Contrôle sur les fichiers de 2026 (1 836 sites) : le load aligné du Grid est la moyenne mesurée du même mois, arrondie au palier de
500 W au-dessus (89 % d'égalité exacte en mai, 86 % en juin ; écart de redevance par site : 1,8 % et 2,5 %, total à 0,1 % près).

Ordre : load importé du mois, load du référentiel (les deux « confirmés », comme avant), sinon load mesuré, sinon dernier load importé
(12 mois au plus), sinon puissance facturée par Aktivco. Les trois derniers sont provisoires et toujours signalés.
Lecture en base seulement : aucune connexion à Snowflake, et rien n'est écrit dans les loads importés.
"""
from __future__ import annotations

import calendar
from datetime import date
from decimal import ROUND_CEILING, Decimal

PALIER_W = 500
LOAD_MAX_MOIS = 12
JOURS_MIN = 10                                      # jours mesurés dans le mois ; en dessous, la moyenne ne dit pas assez du mois
GARDE = (Decimal("0.7"), Decimal("1.5"))            # mesure trop loin du dernier load importé : capteur douteux, écartée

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


def mesure_retenue(mesure, dernier) -> int | None:
    """Palier du load mesuré, ou None si le mois est trop peu mesuré ou si la valeur s'écarte trop du dernier load importé."""
    w = palier(mesure[0]) if mesure and mesure[1] >= JOURS_MIN else None
    if w and dernier and not GARDE[0] <= Decimal(w) / Decimal(dernier) <= GARDE[1]:
        return None
    return w


def loads_du_mois(sites, year: int, month: int) -> dict:
    """{pk: {"w", "origine", "mois", "jours"}} ; site sans aucun load : absent. `mois` : d'où vient la valeur, None pour le référentiel."""
    from financial.services.facture_aktivco import factures_du_mois

    sites, ici = list(sites), f"{year}-{month:02d}"
    importes, avant = loads_importes([s.pk for s in sites], year, month)
    reste = [s for s in sites if s.pk not in importes and not s.analysis_load]
    mesures = loads_mesures([s.site_id for s in reste], year, month) if reste else {}
    out = {}
    for s in sites:
        if s.pk in importes:
            out[s.pk] = {"w": importes[s.pk], "origine": MOIS, "mois": ici, "jours": None}
        elif s.analysis_load:
            out[s.pk] = {"w": s.analysis_load, "origine": REFERENTIEL, "mois": None, "jours": None}
        else:
            m, d = mesures.get(s.site_id.strip().upper()), avant.get(s.pk)
            w = mesure_retenue(m, d and d[0])
            if w:
                out[s.pk] = {"w": w, "origine": MESURE, "mois": ici, "jours": m[1]}
            elif d:
                out[s.pk] = {"w": d[0], "origine": DERNIER_CONNU, "mois": d[1], "jours": None}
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
        return f"Load du mois pas encore importé : load mesuré sur {load['jours']} jours."
    m = f"{load['mois'][5:7]}/{load['mois'][:4]}"
    return (f"Load du mois pas encore importé : dernier load importé ({m})." if load["origine"] == DERNIER_CONNU
            else f"Aucun load importé ni mesuré : puissance facturée par Aktivco ({m}).")

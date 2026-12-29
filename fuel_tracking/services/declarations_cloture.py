"""Vols, vidanges et écarts de stock d'une clôture (P1-8, P1-15) : liste par site, « saisi par » et « validé par » séparés, et
comparaison du total ENOC avec la ligne de la clôture Excel. Plus : novembre clôturé et « Calcul EnerTrack (test) », site par site.

La validation passe par les actions existantes du registre (stock/mouvements/<id>/valider|rejeter/), réservées au Fuel Manager,
à l'Energy Desk Manager local et à l'admin."""
from __future__ import annotations

import hashlib
from datetime import date

from django.utils import timezone

from fuel_tracking.services import chaines_stock as cs

LIGNE_EXCEL = {"ECART": "ecart_theorique_l", "VOL": "vol_probable_l"}
STATUTS = {"DECLARED": "à instruire", "VALIDATED": "validé", "REJECTED": "rejeté", "CLOSED": "validé"}


def _nom(u):
    return (u.get_full_name() or u.username) if u else None


def liste(mois: str, user=None) -> dict:
    from fuel_tracking import droits_fuel as DF
    from fuel_tracking.models import DemarrageChaineStock as Dem, FuelMovement as MV, LigneFinanceCloture as LC
    from fuel_tracking.services import chaine_comptable as CC
    from fuel_tracking.services import declarations_pertes_enoc as DP

    a, m = CC._am(mois)
    dems = dict(Dem.objects.values_list("site_id", "site_name"))
    qs = (MV.objects.filter(source_type="ENOC", source_event_id__startswith=DP.PREFIXE, movement_datetime__year=a, movement_datetime__month=m)
          .select_related("validated_by", "import_row").order_by("site_id", "source_event_id"))
    lignes = []
    for x in qs:
        brut = (x.import_row.raw_payload if x.import_row_id else None) or {}
        ecart = x.raw_operation_type == "ecart_stock"
        annule = x.status == "REJECTED" and x.validated_by_id is None
        det = DP._jour(brut.get("detection_date"))
        lignes.append({
            "id": x.pk, "code": x.ticket_reference, "site_id": x.site_id, "site_name": dems.get(x.site_id), "famille": "ECART" if ecart else "VOL",
            "cle_nature": "ECART" if ecart else ("VOL" if x.movement_type == "THEFT" else "VIDANGE"),
            "nature": DP.NATURES.get(x.raw_operation_type, x.raw_operation_type), "litres": float(x.quantity_l),
            "statut": x.status, "statut_libelle": "annulé dans ENOC" if annule else ("écart d'inventaire" if ecart and x.status == "DECLARED"
                                                                                   else STATUTS.get(x.status, x.status)),
            "compte": bool(x.retained_in_stock) and x.status != "REJECTED", "doublon": x.quality_status == DP.DOUBLON,
            "detecte_le": det.isoformat() if det else None, "saisi_par": x.source_user, "fichier": brut.get("import_file"),
            "valide_par": _nom(x.validated_by), "decide_le": timezone.localtime(x.validated_at).date().isoformat() if x.validated_at else None,
            "motif": x.validation_reason or None, "commentaire": x.comment,
            "decidable": not ecart and x.status == "DECLARED" and bool(x.retained_in_stock)})
    excel = {x.cle: float(x.valeur_l) for x in LC.objects.filter(mois=mois)}
    familles = []
    for f, lib in (("VOL", "Vols et vidanges (à instruire)"), ("ECART", "Écarts d'inventaire")):
        l_ = [x for x in lignes if x["famille"] == f and x["compte"]]
        s = round(sum(x["litres"] for x in l_), 1)
        e = excel.get(LIGNE_EXCEL[f])
        familles.append({"famille": f, "libelle": lib, "declarations": len(l_), "sites": len({x["site_id"] for x in l_}), "litres": s,
                         "cloture_excel_l": e, "ecart_l": None if e is None else round(e - s, 1),
                         "valides_l": round(sum(x["litres"] for x in l_ if x["statut"] in ("VALIDATED", "CLOSED")), 1)})
    # A3 : trois natures distinctes ; vols + vidanges = la famille « à instruire », mêmes litres que ci-dessus
    natures = []
    for cle, lib in (("VOL", "Vols"), ("VIDANGE", "Vidanges et fuites"), ("ECART", "Écarts d'inventaire")):
        l_ = [x for x in lignes if x["cle_nature"] == cle and x["compte"]]
        natures.append({"nature": cle, "libelle": lib, "declarations": len(l_), "sites": len({x["site_id"] for x in l_}),
                        "litres": round(sum(x["litres"] for x in l_), 1),
                        "valides_l": round(sum(x["litres"] for x in l_ if x["statut"] in ("VALIDATED", "CLOSED")), 1)})
    return {"mois": mois, "familles": familles, "natures": natures, "mode": "strict" if DF.mode_strict() else "transition", "valideur": _nom(user), "total": len(lignes), "lignes": lignes, "peut_valider": bool(user and DF.peut(user, DF.VALIDER_QUANTITE)),
            "gele": mois <= (CC.mois_demarrage() or "") or CC.L_fige(mois),
            "note": "Un vol n'est une perte qu'une fois validé. Validé après le gel du mois, il passe en régularisation dans le mois ouvert. "
                    "Un écart d'inventaire n'est ni une conso, ni une perte."}


def calcul_test(page: int = 1, limite: int = 50, tri: str = "ecart") -> dict:
    """P1-1, 1 bis : mois de démarrage clôturé (import figé) et recalcul d'EnerTrack sans le fichier, site par site."""
    from django.core.cache import cache

    from fuel_tracking.services import chaine_comptable as CC

    mois = CC.mois_demarrage()
    if mois is None:
        return {"mois": None, "lignes": [], "total": 0, "detail": "Aucune clôture importée."}
    from fuel_tracking.views_comparison import _data_version

    cle = "fuel-calcul-test-v1:" + hashlib.sha1(repr((mois, _data_version(), CC.version_ecran())).encode()).hexdigest()
    try:
        r = cache.get(cle)
    except Exception:  # noqa: BLE001
        r = None
    if r is None:
        r = _calcul_test(mois)
        try:
            cache.set(cle, r, 6 * 3600)
        except Exception:  # noqa: BLE001
            pass
    ls = r["lignes"]
    if tri == "site":
        ls = sorted(ls, key=lambda x: x["site_id"])
    return {**r, "total": len(ls), "page": page, "limite": limite, "lignes": ls[(page - 1) * limite:page * limite]}


def _calcul_test(mois: str) -> dict:
    from fuel_tracking.models import DemarrageChaineStock as Dem
    from fuel_tracking.services import chaine_comptable as CC
    from fuel_tracking.services import stock_initial_sources as S
    from fuel_tracking.views_comparison import _cached_build

    a, m = CC._am(mois)
    d0, d1 = date(a, m, 1), cs.dernier_jour(a, m)
    rows = {str(r["site_id"]).upper(): r for r in S.enriched_copy(_cached_build(d0, d1, {"date_debut": d0.isoformat(), "date_fin": d1.isoformat()})["rows"])}
    f = lambda v: None if v is None else round(float(v), 1)  # noqa: E731
    lignes = []
    for d in Dem.objects.all():
        r = rows.get(d.site_id)
        if CC.sans_cuve(d) and r is None:
            continue
        st = f(((r or {}).get("estimation_stock") or {}).get("stock_fin_mois_l"))
        co = f(((r or {}).get("analyse_variation") or {}).get("variation_l"))
        cs_, cc = f(d.stock_fige_l), f(d.conso_finance_l)
        lignes.append({"site_id": d.site_id, "site_name": d.site_name, "region": d.region, "stock_cloture_l": cs_, "stock_calcul_l": st,
                       "ecart_stock_l": None if st is None else round(st - cs_, 1), "conso_cloture_l": cc, "conso_calcul_l": co,
                       "ecart_conso_l": None if co is None or cc is None else round(co - cc, 1),
                       "motif": None if co is not None else ("site absent du tableau" if r is None else
                                                             (r.get("analyse_variation") or {}).get("variation_motif"))})
    lignes.sort(key=lambda x: -max(abs(x["ecart_conso_l"] or 0), abs(x["ecart_stock_l"] or 0)))
    s = lambda k, l_: round(sum(x[k] for x in l_ if x[k] is not None), 1)  # noqa: E731
    cs2 = [x for x in lignes if x["ecart_conso_l"] is not None]
    st2 = [x for x in lignes if x["ecart_stock_l"] is not None]
    return {"mois": mois, "libelle": "Calcul EnerTrack (test)", "lignes": lignes,
            "resume": {"sites": len(lignes), "conso": {"sites": len(cs2), "cloture_l": s("conso_cloture_l", cs2), "calcul_l": s("conso_calcul_l", cs2),
                                                       "dans_seuil": sum(1 for x in cs2 if abs(x["ecart_conso_l"]) <= max(50, .05 * abs(x["conso_cloture_l"])))},
                       "stock": {"sites": len(st2), "cloture_l": s("stock_cloture_l", st2), "calcul_l": s("stock_calcul_l", st2),
                                 "dans_seuil": sum(1 for x in st2 if abs(x["ecart_stock_l"]) <= max(50, .05 * abs(x["stock_cloture_l"])))}},
            "note": "Recalcul sans le fichier de clôture : il mesure la fiabilité du moteur et peut encore bouger. Il ne remplace jamais "
                    "le mois clôturé, ni le stock de départ du mois suivant."}

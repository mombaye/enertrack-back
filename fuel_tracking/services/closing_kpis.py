# fuel_tracking/services/closing_kpis.py
"""
KPI de synthèse du fichier Closing (en-tête de la feuille « Synthese conso fuel ») — mêmes indicateurs, même vocabulaire.

  - mois de RÉFÉRENCE (FUEL_CLOSING_REFERENCE_PERIODS, ex. septembre 2026) : valeurs LUES dans le fichier, telles quelles
    (enregistrées à l'import dans le résumé du lot : summary["stocks_closing"]["kpis_closing"]) ;
  - autres mois (octobre 2026 …) : valeurs CALCULÉES par EnerTrack à partir des bilans de stock enregistrés, avec les formules
    du fichier (vérifiées sur le Closing de septembre 2026) :
      Quantité laissée dans les cuves (début / fin)  = Σ stock initial / Σ stock final            (AT12 / CJ12)
      Quantité commandée et livrée entre les relevés = Σ livraisons (Eydon + Carte Total)          (BH+BJ+BK+BL+BM)
      Autre quantité (rajouts / retraits)            = Σ (rajouts − retraits ± ponctions)          (BG12)
      Quantité consommée entre les dates de relevés  = Σ variation de stock                        (EK12)
      Quantité perdue                                = Σ vols + Σ vidanges                         (CA12 + CB12)
      Conso moyenne / jour                           = moyenne des L/jour par site                  (ER12)
      Estimation conso du mois                       = Σ L/jour × nb jours du mois (nb jours entre relevés si le relevé
                                                       initial est après le 10 du mois)               (EZ12)
      Estimation conso du mois précédent             = Σ L/jour du mois précédent × nb jours du mois (FC12)
      Estimation stock fin de mois                   = Σ max(0 ; stock final − L/jour × jours jusqu'à la fin du mois) (CL12)
      Estimation livraison du mois                   = Σ livraisons + Σ rajouts / retraits          (EZ11)
      PROJECTION du mois suivant                     = Σ L/jour × nb jours du mois qui suit la période (méthode du fichier :
                                                       c'est ainsi que le mois suivant calcule « l'estimation du mois précédent »)
Les commandes Aktivco (commandé / non livré) et le stock d'appoint ne sont pas dans les bilans : « non disponible » (jamais 0).
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta

SHEET = "Synthese conso fuel"

# clé → (début du libellé en minuscules, côté de la valeur, rang de l'occurrence, ordre des occurrences)
SPEC = {
    "nb_sites_ge": ("nbre de site avec ge", -1, 0, "col"),
    "stock_initial_l": ("quantité laissée dans les cuves", -1, 0, "col"),
    "stock_final_l": ("quantité laissée dans les cuves", -1, 1, "col"),
    "appoint_initial_l": ("quantité laissée stock d", -1, 0, "col"),
    "appoint_final_l": ("quantité laissée stock d", -1, 1, "col"),
    "commande_mois_suivant_l": ("qtité commandée", -1, 0, "row"),
    "commande_non_livree_l": ("qtité commandée", -1, 0, "row"),
    "livree_l": ("quantité commandée et livrée entre", -1, 0, "row"),
    "autre_l": ("autre quantité livrée", -1, 0, "row"),
    "conso_moyenne_jour_l": ("conso moyenne / jour", -1, 0, "row"),
    "conso_releves_l": ("quantité consommée entre les dates", -1, 0, "row"),
    "perdue_l": ("quantité perdue", -1, 0, "row"),
    "check_l": ("check", -1, 0, "row"),
    "nb_sites": ("nbre de site", -1, 1, "col"),
    "nb_jours": ("nbre de jour", 1, 0, "row"),
    "ecart_theorique_l": ("ecart conso théorique", 1, 0, "row"),
    "vol_probable_l": ("probable quantité volée", 1, 0, "row"),
    "estimation_conso_mois_l": ("estimation conso fuel", 1, 0, "row"),
    "estimation_conso_prec_l": ("estimation conso fuel", 1, 1, "row"),
    "estimation_stock_fin_l": ("estimation stock fin", 1, 0, "row"),
    "estimation_stock_fin_prec_l": ("estimation stock fin", 1, 1, "row"),
    "estimation_livraison_l": ("estimation livraison fuel", 1, 0, "row"),
}
MOIS = ["JANVIER", "FÉVRIER", "MARS", "AVRIL", "MAI", "JUIN", "JUILLET", "AOÛT", "SEPTEMBRE", "OCTOBRE", "NOVEMBRE", "DÉCEMBRE"]


def _norm(v) -> str:
    return " ".join(str(v or "").replace("\n", " ").split()).strip()


def parse_kpis(rows) -> dict:
    """Bloc de KPI de l'en-tête du Closing (14 premières lignes) : {clé: {"libelle", "valeur"}}. Lecture seule, valeurs telles quelles."""
    grid = []
    for n, row in enumerate(rows):
        if n > 14:
            break
        grid.append(list(row or []))
    hits: dict[str, list[tuple[int, int, str]]] = {}
    for r, row in enumerate(grid):
        for c, v in enumerate(row):
            if not isinstance(v, str):
                continue
            low = _norm(v).lower()
            for key, (prefix, _side, _rank, _order) in SPEC.items():
                if low.startswith(prefix) and not (key == "nb_sites" and low != "nbre de site"):
                    if key.startswith("commande") and ("non-livrée" in low) != (key == "commande_non_livree_l"):
                        continue
                    if key == "check_l" and low != "check":
                        continue
                    hits.setdefault(key, []).append((r, c, _norm(v)))
    out = {}
    for key, (prefix, side, rank, order) in SPEC.items():
        occ = sorted(hits.get(key, []), key=(lambda x: (x[1], x[0])) if order == "col" else (lambda x: (x[0], x[1])))
        seen, uniq = set(), []
        for r, c, label in occ:
            k = c if order == "col" else r
            if k not in seen:
                seen.add(k)
                uniq.append((r, c, label))
        if key == "nb_sites":   # « Nbre de site » seul (pas « … avec GE »)
            uniq = [x for x in uniq if x[2].lower() == "nbre de site"]
            rank = 0
        if len(uniq) <= rank:
            continue
        r, c, label = uniq[rank]
        row = grid[r]
        v = row[c + side] if 0 <= c + side < len(row) else None
        out[key] = {"libelle": label, "valeur": float(v) if isinstance(v, (int, float)) else None}
    return out


def _month_bounds(month: str) -> tuple[date, date]:
    y, m = int(month[:4]), int(month[5:7])
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def _prev_month(first: date) -> str:
    return (first - timedelta(days=1)).strftime("%Y-%m")


def _next_month(last: date) -> str:
    return (last + timedelta(days=1)).strftime("%Y-%m")


def _balances(d_from: date, d_to: date) -> list:
    """Bilans enregistrés pour la période EXACTE [d_from ; d_to] (mêmes bilans que le tableau)."""
    from fuel_tracking.models import FuelStockBalance as B

    return list(B.objects.filter(observation_start__date=d_from, observation_end__date=d_to).only(
        "site_id", "variation_stock_l", "stock_initial_l", "stock_final_l", "livraisons_externes_l", "carte_total_l", "rajouts_l",
        "retraits_l", "transferts_entrants_l", "transferts_sortants_l", "vols_l", "vidanges_l", "date_stock_initial", "date_stock_final"))


def _f(v):
    return None if v is None else float(v)


def _daily(b) -> tuple[float | None, int | None]:
    """(L/jour, nb jours entre relevés) d'un bilan : variation / jours entre le relevé initial et le relevé final (EQ, ER du fichier)."""
    if b.variation_stock_l is None or not b.date_stock_initial or not b.date_stock_final:
        return None, None
    days = (b.date_stock_final.date() - b.date_stock_initial.date()).days
    if days <= 0:
        return None, None
    return float(b.variation_stock_l) / days, days


def _perimeter(month: str) -> set[str] | None:
    """Périmètre des KPI : sites avec GE selon Snowflake (voir conso_comparison.perimeter_sites)."""
    from fuel_tracking.services.conso_comparison import perimeter_sites

    return perimeter_sites(month) or None


def _label(d_from: date, d_to: date) -> str:
    """« OCTOBRE 2026 » pour un mois civil complet, sinon « du 01/10/2026 au 15/10/2026 »."""
    first, last = _month_bounds(d_from.strftime("%Y-%m"))
    if d_from == first and d_to == last:
        return f"{MOIS[first.month - 1]} {first.year}"
    return f"du {d_from:%d/%m/%Y} au {d_to:%d/%m/%Y}"


def _previous_period(d_from: date, d_to: date) -> tuple[date, date]:
    """Mois précédent pour un mois complet ; sinon période de même durée juste avant."""
    first, last = _month_bounds(d_from.strftime("%Y-%m"))
    if d_from == first and d_to == last:
        return _month_bounds(_prev_month(first))
    n = (d_to - d_from).days + 1
    return d_from - timedelta(days=n), d_from - timedelta(days=1)


def computed_kpis(d_from: date, d_to: date, sites: set[str] | None = None) -> dict:
    """KPI de la période calculés par EnerTrack (bilans enregistrés), mêmes définitions que le fichier Closing.
    `sites` (identifiants en majuscules) : restreint aux sites affichés (filtres de l'écran)."""
    n_days = (d_to - d_from).days + 1
    base = _perimeter(d_from.strftime("%Y-%m"))
    if sites is not None:
        base = (base & sites) if base is not None else set(sites)
    keep = lambda b: base is None or b.site_id.upper() in base  # noqa: E731
    rows = [b for b in _balances(d_from, d_to) if keep(b)]
    p_from, p_to = _previous_period(d_from, d_to)
    prev = {b.site_id: b for b in _balances(p_from, p_to) if keep(b)}
    calc = [b for b in rows if b.variation_stock_l is not None]
    S = lambda f, xs=calc: round(sum(f(b) or 0 for b in xs), 1) if xs else None  # noqa: E731
    stock_ini, stock_fin = S(lambda b: _f(b.stock_initial_l)), S(lambda b: _f(b.stock_final_l))
    livree = S(lambda b: (_f(b.livraisons_externes_l) or 0) + (_f(b.carte_total_l) or 0))
    autre = S(lambda b: (_f(b.rajouts_l) or 0) - (_f(b.retraits_l) or 0) + (_f(b.transferts_entrants_l) or 0) - (_f(b.transferts_sortants_l) or 0))
    vols, vid = S(lambda b: _f(b.vols_l)), S(lambda b: _f(b.vidanges_l))
    conso = S(lambda b: _f(b.variation_stock_l))
    perdue = None if vols is None else round((vols or 0) + (vid or 0), 1)
    check = None if conso is None else round(stock_ini + livree + autre - stock_fin - conso - perdue, 1)
    daily = [(b, *_daily(b)) for b in calc]
    rates = [d for _b, d, _n in daily if d is not None]
    est_mois = est_stock = 0.0
    for b, d, n in daily:
        if d is None:
            continue
        late_start = b.date_stock_initial.date() > d_from - timedelta(days=1) + timedelta(days=10)
        est_mois += d * (n if late_start else n_days)
        gap = (d_to - b.date_stock_final.date()).days
        est_stock += max(0.0, float(b.stock_final_l) - max(0, gap) * d) if b.stock_final_l is not None else 0.0
    est_prec = est_stock_prec = 0.0
    for b in calc:
        pb = prev.get(b.site_id)
        d = _daily(pb)[0] if pb is not None else None
        if d is None:
            continue
        est_prec += d * n_days
        if b.stock_initial_l is not None and b.date_stock_initial:
            gap = (p_to - b.date_stock_initial.date()).days
            est_stock_prec += max(0.0, float(b.stock_initial_l) - max(0, gap) * d)
    nxt_first, nxt_last = _month_bounds(_next_month(d_to))
    projection = sum(rates) * ((nxt_last - nxt_first).days + 1) if rates else None
    M, P = _label(d_from, d_to), _label(p_from, p_to)
    N = f"{MOIS[nxt_first.month - 1]} {nxt_first.year}"
    v = lambda label, val: {"libelle": label, "valeur": None if val is None else round(val, 3)}  # noqa: E731
    # Nombres de sites = sites du TABLEAU (périmètre affiché, filtres de l'écran appliqués), jamais tout l'inventaire (08/12/2026)
    inv = _snowflake_inventory(base, {b.site_id.upper() for b in rows})
    if inv and base is not None:
        from fuel_tracking.services.conso_comparison import base_ge_sites

        inv["ge_ids"] = (inv["ge_ids"] | base_ge_sites()) & base    # GE selon Snowflake ou déclaré dans le fichier Base GE
        inv["avec_ge"], inv["avec_ge_et_bilan"] = len(inv["ge_ids"]), len(inv["ge_ids"] & {b.site_id.upper() for b in rows})
    n_sites = len(base) if base is not None else (inv["sites"] if inv else len(rows))
    from fuel_tracking.services.base_ge import latest_site_count

    n_sites = (latest_site_count() or (n_sites,))[0]   # nombre de sites du fichier Base GE en vigueur (08/12/2026)
    out = {
        "nb_sites_ge": v("Nbre de site avec GE", inv["avec_ge"] if inv else len(rows)),
        "stock_initial_l": v(f"Quantité laissée dans les cuves aux dates de relevés de début ({P})", stock_ini),
        "stock_final_l": v(f"Quantité laissée dans les cuves aux dates de relevés de {M}", stock_fin),
        "appoint_initial_l": v("Quantité laissée stock d'appoint (début)", None),
        "appoint_final_l": v(f"Quantité laissée stock d'appoint {M}", None),
        "commande_mois_suivant_l": v(f"Qtité Commandée pour Conso {N} chez Fournisseur Aktivco", None),
        "commande_non_livree_l": v(f"Qtité Commandée pour Conso {N} mais non-livrée chez Fournisseur Aktivco", None),
        "livree_l": v("Quantité commandée et livrée entre les dates de relevés", livree),
        "autre_l": v("Autre Quantité livrée / rajoutée ou retirée entre les dates de relevés", autre),
        # moyenne des L/jour sur TOUS les sites de la base (0 pour un site sans conso), comme ER12 du fichier
        "conso_moyenne_jour_l": v(f"Conso moyenne / jour {M}", (sum(rates) / max(len(rates), len(base) if base is not None else 0))
                                  if rates else None),
        "conso_releves_l": v("Quantité consommée entre les dates de relevés", conso),
        "perdue_l": v("Quantité perdue", perdue),
        "check_l": v("CHECK", check),
        "nb_sites": v("Nbre de site", n_sites),
        "nb_jours": v("Nbre de jour de la période -->", n_days),
        "ecart_theorique_l": v("Ecart Conso Théorique Vs Conso Variation de Stock", vid),
        "vol_probable_l": v("Probable Quantité volée (Investigations à mener)", vols),
        "estimation_conso_mois_l": v(f"Estimation Conso Fuel {M} Sites ESCO (Litres)", est_mois if rates else None),
        "estimation_conso_prec_l": v(f"Estimation Conso Fuel {P} Sites ESCO (Litres)", est_prec if prev else None),
        "estimation_stock_fin_l": v(f"Estimation Stock fin {M}", est_stock if rates else None),
        "estimation_stock_fin_prec_l": v(f"Estimation Stock fin {P}", est_stock_prec if prev else None),
        "estimation_livraison_l": v(f"Estimation Livraison Fuel {M}", None if livree is None else livree + (autre or 0)),
        "projection_mois_suivant_l": v(f"Projection Conso Fuel {N} Sites ESCO (Litres)", projection),
    }
    # ── Explication de chaque valeur (modal « d'où vient ce chiffre ») : source, opération, composantes chiffrées ──
    n_calc, n_neg = len(calc), sum(1 for b in calc if b.variation_stock_l < 0)
    neg_l = round(sum(float(b.variation_stock_l) for b in calc if b.variation_stock_l < 0), 1)
    S0 = lambda f: S(f) if calc else None  # noqa: E731
    ext, carte = S0(lambda b: _f(b.livraisons_externes_l)), S0(lambda b: _f(b.carte_total_l))
    raj, ret = S0(lambda b: _f(b.rajouts_l)), S0(lambda b: _f(b.retraits_l))
    t_in, t_out = S0(lambda b: _f(b.transferts_entrants_l)), S0(lambda b: _f(b.transferts_sortants_l))
    perim = ("Sites avec groupe électrogène selon l'inventaire Snowflake (SITE_ESCO_CURRENT) + sites qui ont un stock de carburant dans les "
             "fichiers de clôture ; les stocks viennent des fichiers, tout le reste des sources (ENOC, Snowflake)"
             + (", restreints aux sites affichés (filtres de l'écran)" if sites is not None else "") + ".")
    sum_on = f"Somme sur les {n_calc} site(s) dont la consommation est calculée (variations négatives comprises), pour que le CHECK tombe juste."
    stock_src = ("Fichier de clôture (Closing / Output App Fuel) : seule donnée reprise des fichiers"
                 if not _day_ge_app(d_from) else "Stock final du bilan précédent (EnerTrack) / relevés ENOC")
    nd = "Donnée non disponible : elle n'existe dans aucune source du bilan (ni fichier de clôture, ni ENOC). Jamais remplacée par 0."
    D = {
        "nb_sites_ge": ((f"Snowflake — inventaire des sites ESCO ({INVENTORY_VIEW}), synchronisé le {inv['synchro']}." if inv else
                         "Inventaire Snowflake vide : nombre de sites qui ont un bilan sur la période (repli)."),
                        "Nombre de sites du tableau (périmètre affiché) avec au moins un groupe électrogène (Snowflake DG_COUNT ≥ 1 "
                        "ou GE déclaré dans le fichier Base GE).",
                        [("Sites avec GE", inv["avec_ge"] if inv else None), ("dont avec un bilan sur la période", inv["avec_ge_et_bilan"] if inv else len(rows)),
                         ("dont consommation calculée", len({b.site_id.upper() for b in calc} & inv["ge_ids"]) if inv else n_calc)]),
        "stock_initial_l": (f"{stock_src} — stock initial retenu par site.", sum_on + " Σ stock initial.",
                            [("Sites", n_calc), ("Σ stock initial (L)", stock_ini)]),
        "stock_final_l": (f"{stock_src} — stock final retenu par site.", sum_on + " Σ stock final.",
                          [("Sites", n_calc), ("Σ stock final (L)", stock_fin)]),
        "appoint_initial_l": ("Aucune", nd, []), "appoint_final_l": ("Aucune", nd, []),
        "commande_mois_suivant_l": ("Aucune (commandes Aktivco)", nd, []), "commande_non_livree_l": ("Aucune (commandes Aktivco)", nd, []),
        "livree_l": ("ENOC — livraisons qualifiées (camion / Eydon et Carte Total), comptées entre les deux relevés de chaque site.",
                     sum_on + " Σ (livraisons externes + Carte Total).",
                     [("Livraisons externes (L)", ext), ("Carte Total (L)", carte), ("Total (L)", livree)]),
        "autre_l": ("ENOC — rajouts, retraits et ponctions entre sites, comptés entre les deux relevés de chaque site.",
                    sum_on + " Σ (rajouts − retraits + ponctions entrantes − ponctions sortantes).",
                    [("Rajouts (L)", raj), ("Retraits (L)", ret), ("Ponctions entrantes (L)", t_in), ("Ponctions sortantes (L)", t_out), ("Total (L)", autre)]),
        "conso_moyenne_jour_l": ("Bilans de stock de la période.",
                                 "Pour chaque site calculé : consommation ÷ nombre de jours entre ses deux relevés ; puis moyenne sur tous les sites du "
                                 "périmètre (0 pour un site sans consommation calculée), comme dans le fichier Closing.",
                                 [("Σ des L/jour (L/j)", round(sum(rates), 2) if rates else None), ("Sites pris en compte", max(len(rates), len(base) if base is not None else 0))]),
        "conso_releves_l": ("Calcul EnerTrack (stocks des fichiers + mouvements ENOC).",
                            sum_on + " Pour chaque site : stock initial + livraisons + rajouts + ponctions entrantes − retraits − ponctions sortantes "
                                     "− vols − vidanges − stock final.",
                            [("Sites", n_calc), ("dont variations négatives", n_neg), ("Total des variations négatives (L)", neg_l), ("Total (L)", conso)]),
        "perdue_l": ("ENOC — vols et vidanges / fuites déclarés, comptés entre les deux relevés de chaque site.", sum_on + " Σ vols + Σ vidanges.",
                     [("Vols (L)", vols), ("Vidanges / fuites (L)", vid), ("Total (L)", perdue)]),
        "check_l": ("Contrôle de cohérence des valeurs ci-dessus.",
                    "Stock initial + livré + autre quantité − stock final − consommé − perdu. 0 (affiché « - ») = les chiffres sont cohérents entre eux.",
                    [("Stock initial (L)", stock_ini), ("+ Livré (L)", livree), ("+ Autre quantité (L)", autre), ("− Stock final (L)", stock_fin),
                     ("− Consommé (L)", conso), ("− Perdu (L)", perdue), ("= CHECK (L)", check)]),
        "nb_sites": ((f"Snowflake — inventaire des sites ESCO ({INVENTORY_VIEW}), synchronisé le {inv['synchro']}." if inv else
                      "Inventaire Snowflake vide : sites des fichiers de clôture (repli)."),
                     "Nombre de sites du tableau (périmètre de suivi affiché, filtres de l'écran appliqués).",
                     [("Sites du tableau", n_sites), ("dont avec GE", inv["avec_ge"] if inv else None),
                      ("dont connus de l'inventaire Snowflake", inv["sites"] if inv else None)]),
    }
    for key, (src, op, comps) in D.items():
        out[key]["detail"] = {"source": src, "operation": op, "perimetre": perim, "periode": [d_from.isoformat(), d_to.isoformat()],
                              "composantes": [{"libelle": l_, "valeur": v_} for l_, v_ in comps]}
    return out


INVENTORY_VIEW = "DB_GFMS_ANALYTICS_PROD.GOLD.SITE_ESCO_CURRENT"


def _snowflake_inventory(sites: set[str] | None, with_bal: set[str]) -> dict | None:
    """Nombre de sites et de sites avec GE selon l'inventaire Snowflake (copie locale FuelSiteInventory, lecture seule).
    None si l'inventaire n'a jamais été synchronisé."""
    from django.db.models import Max

    from fuel_tracking.models import FuelSiteInventory as INV

    rows = list(INV.objects.values_list("site_id", "dg_count"))
    if not rows:
        return None
    ids = {s.upper() for s, _ in rows if s}
    ge = {s.upper() for s, n in rows if s and (n or 0) >= 1}
    if sites is not None:
        ids, ge = ids & sites, ge & sites
    last = INV.objects.aggregate(v=Max("synced_at"))["v"]
    return {"sites": len(ids), "avec_ge": len(ge), "avec_ge_et_bilan": len(ge & with_bal), "ge_ids": ge,
            "synchro": last.strftime("%d/%m/%Y") if last else "date inconnue"}


def _day_ge_app(d: date) -> bool:
    """Vrai si la période commence au début des stocks calculés par l'application (FUEL_APP_STOCK_START)."""
    from fuel_tracking.services import stock_period_balance as SB

    start = SB.cfg().get("app_stock_start")
    return bool(start) and d >= start


def _file_kpis(month: str) -> dict | None:
    from fuel_tracking.models import FuelImportBatch
    from fuel_tracking.services.stock_period_balance import reference_batches

    for pk in reference_batches(month):
        b = FuelImportBatch.objects.filter(pk=pk).first()
        k = ((b.summary or {}).get("stocks_closing") or {}).get("kpis_closing") if b else None
        if k:
            return {"kpis": k, "fichier": b.file_name}
    return None


def kpis_for_period(d_from: date, d_to: date, sites: set[str] | None = None) -> dict | None:
    """KPI « comme le fichier Closing » pour N'IMPORTE QUELLE période affichée (dynamiques) :
      - mois de référence complet, sans filtre de sites → valeurs de l'en-tête du fichier Closing, telles quelles ;
      - sinon → calculés depuis les bilans de la période exacte (et des seuls sites filtrés)."""
    from fuel_tracking.services import stock_period_balance as SB

    month = d_from.strftime("%Y-%m")
    first, last = _month_bounds(month)
    calc = computed_kpis(d_from, d_to, sites)
    if sites is None and d_from == first and d_to == last and month in (SB.cfg().get("reference_periods") or []):
        f = _file_kpis(month)
        if f:
            kpis = dict(f["kpis"])
            kpis["projection_mois_suivant_l"] = calc["projection_mois_suivant_l"]   # le fichier ne la donne pas : méthode du fichier
            return {"mois": month, "debut": d_from.isoformat(), "fin": d_to.isoformat(), "source": "FICHIER_CLOSING",
                    "fichier": f["fichier"], "kpis": kpis}
    return {"mois": month, "debut": d_from.isoformat(), "fin": d_to.isoformat(), "source": "CALCUL_ENERTRACK", "fichier": None, "kpis": calc}


TABLE_KEYS = ("nb_sites_ge", "stock_initial_l", "appoint_initial_l", "commande_mois_suivant_l", "commande_non_livree_l", "livree_l",
              "autre_l", "conso_moyenne_jour_l", "stock_final_l", "appoint_final_l", "conso_releves_l", "perdue_l", "check_l", "nb_sites")


def table_kpis(rows: list[dict], d_from: date, d_to: date, ref_sites: tuple[int, str] | None = None) -> dict:
    """Synthèse du mois calculée à partir des lignes du tableau Suivi Conso (décision du 25/11/2026) : rien n'est lu dans
    l'en-tête d'un fichier. `rows` = lignes ENRICHIES (stock_initial_sources, ravitaillement, stock_final_sources,
    estimation_theorique), tous les sites du filtre. Chaque somme = total de la colonne correspondante du tableau.
      stock début / fin = Σ « Qtité laissée retenue » ; livré = Σ EYDON + Σ CARTE TOTAL ; autre = Σ Ajout − Σ Retrait ;
      perdu = Σ volé + Σ vidangé / fuite (fichier de clôture, RAV_PERTES_CALCUL) ; consommé = Σ, sur les sites complets (stocks
      début et fin + mouvements ENOC lus + volé / vidangé du fichier renseignés),
      de stock début + livré + ajout − retrait − volé − vidangé − stock fin ; CHECK = stock début + livré + autre − stock fin
      − consommé − perdu (≠ 0 : litres des sites incomplets) ; conso moyenne / jour = moyenne des L/jour des sites complets.
    Addendum v1.1 § 2.2 : les sites sans GE fixe boostés par GE mobile sont hors de ce bilan ; leur conso boost a sa ligne Finance."""
    boostes = [r for r in rows if r.get("boost")]
    rows = [r for r in rows if not r.get("boost")]
    f = lambda v: None if v is None else float(v)  # noqa: E731
    ini = lambda r: f((r.get("stock_initial_sources") or {}).get("retenue_l"))  # noqa: E731
    fin = lambda r: f((r.get("stock_final_sources") or {}).get("retenue_l"))  # noqa: E731
    rav = lambda r, k: f((r.get("ravitaillement") or {}).get(k))  # noqa: E731

    def col(get):
        vals = [x for x in (get(r) for r in rows) if x is not None]
        return (round(sum(vals), 1) if vals else None), len(vals)

    (s_ini, n_ini), (s_fin, n_fin) = col(ini), col(fin)
    (eydon, _), (carte, _) = col(lambda r: rav(r, "eydon_l")), col(lambda r: rav(r, "carte_total_l"))
    (ajout, _), (retrait, _) = col(lambda r: rav(r, "ajout_l")), col(lambda r: rav(r, "retrait_l"))
    from fuel_tracking.services.stock_initial_sources import RAV_PERTES_CALCUL as PERTES

    (vole, _), (fuite, _) = col(lambda r: rav(r, PERTES[0])), col(lambda r: rav(r, PERTES[1]))
    add = lambda *xs: None if all(x is None for x in xs) else round(sum(x or 0 for x in xs), 1)  # noqa: E731
    livree, perdue = add(eydon, carte), add(vole, fuite)
    autre = None if ajout is None and retrait is None else round((ajout or 0) - (retrait or 0), 1)
    conso, rates, n_neg = [], [], 0
    for r in rows:
        a, b, rv = ini(r), fin(r), r.get("ravitaillement") or {}
        if r.get("moteur"):     # moteur unique (P1-11) : conso du bilan
            c = f(r["moteur"].get("conso_l"))
            if c is None:
                continue
            conso.append(c)
            n_neg += c < 0
            nj = (d_to - d_from).days + 1
            rates.append(c / nj)
            continue
        if a is None or b is None or rv.get("source") != "ENOC" or any(rv.get(k) is None for k in PERTES):
            continue
        c = a + sum(rav(r, k) or 0 for k in ("eydon_l", "carte_total_l", "ajout_l")) \
            - sum(rav(r, k) or 0 for k in ("retrait_l", *PERTES)) - b
        conso.append(c)
        n_neg += c < 0
        d0 = (r.get("stock_initial_sources") or {}).get("date")
        d1 = (r.get("stock_final_sources") or {}).get("date")
        days = (date.fromisoformat(d1[:10]) - date.fromisoformat(d0[:10])).days if d0 and d1 else 0
        if days > 0:
            rates.append(c / days)
    s_conso = round(sum(conso), 1) if conso else None
    mu = any(r.get("moteur") for r in rows)
    a_part: dict = {}
    if mu:   # C3 : mêmes sites au début, à la fin, dans les flux et dans la conso ; les autres sortent des deux bornes et sont dits à part
        ok = [r for r in rows if (r.get("moteur") or {}).get("conso_l") is not None and ini(r) is not None and fin(r) is not None]
        ids_ok = {id(r) for r in ok}
        ko = [r for r in rows if id(r) not in ids_ok]
        part = lambda k, ls=ok: sum(rav(r, k) or 0 for r in ls)  # noqa: E731
        reg = lambda k: sum(f(r["moteur"].get(k)) or 0 for r in ok)  # noqa: E731
        ko = [r for r in ko if r.get("moteur") and ini(r) is not None]      # sites suivis, avec un stock de départ, mais non calculables
        a_part = {"sites": len(ko), "stock_initial_l": round(sum(ini(r) or 0 for r in ko), 1),
                  "livree_l": round(part("eydon_l", ko) + part("carte_total_l", ko), 1), "autre_l": round(part("ajout_l", ko) - part("retrait_l", ko), 1)}
        if ok:
            s_ini, n_ini = round(sum(ini(r) for r in ok), 1), len(ok)
            s_fin, n_fin = round(sum(fin(r) for r in ok), 1), len(ok)
            eydon, carte, ajout, retrait = (round(part(k), 1) for k in ("eydon_l", "carte_total_l", "ajout_l", "retrait_l"))
            vole, fuite = round(part(PERTES[0]), 1), round(part(PERTES[1]), 1)
            livree, autre, perdue = round(eydon + carte, 1), round(ajout - retrait, 1), round(vole + fuite, 1)
            s_conso = round(sum(f(r["moteur"]["conso_l"]) for r in ok), 1)
        reg_v = round(reg("regularisation_livraisons_l") - reg("pertes_regularisees_l"), 1)
        inv_v = round(reg("ecart_inventaire_l"), 1)
        # CHECK calculé avec les chiffres affichés, jamais forcé à 0
        check = round(s_ini + livree + autre + reg_v - inv_v - perdue - s_fin - s_conso, 1) if ok else None
    else:
        check = None if None in (s_ini, s_fin, s_conso) else round(s_ini + (livree or 0) + (autre or 0) - s_fin - s_conso - (perdue or 0), 1)
    n_ge = sum(1 for r in rows if str((r.get("estimation_theorique") or {}).get("type_ge") or "").strip())
    M, N = _label(d_from, d_to), f"{MOIS[_month_bounds(_next_month(d_to))[0].month - 1]} {_month_bounds(_next_month(d_to))[0].year}"
    P = _label(*_previous_period(d_from, d_to))
    v = lambda label, val: {"libelle": label, "valeur": None if val is None else round(val, 3)}  # noqa: E731
    out = {
        "nb_sites_ge": v("Nbre de site avec GE", n_ge),
        "stock_initial_l": v(f"Quantité laissée dans les cuves aux dates de relevés de début ({P})", s_ini),
        "appoint_initial_l": v("Quantité laissée stock d'appoint (début)", None),
        "commande_mois_suivant_l": v(f"Qtité Commandée pour Conso {N} chez Fournisseur Aktivco", None),
        "commande_non_livree_l": v(f"Qtité Commandée pour Conso {N} mais non-livrée chez Fournisseur Aktivco", None),
        "livree_l": v("Quantité commandée et livrée entre les dates de relevés", livree),
        "autre_l": v("Autre Quantité livrée / rajoutée ou retirée entre les dates de relevés", autre),
        "conso_moyenne_jour_l": v(f"Conso moyenne / jour {M}", sum(rates) / len(rates) if rates else None),
        "stock_final_l": v(f"Quantité laissée dans les cuves aux dates de relevés de {M}", s_fin),
        "appoint_final_l": v(f"Quantité laissée stock d'appoint {M}", None),
        "conso_releves_l": v("Quantité consommée entre les dates de relevés", s_conso),
        "perdue_l": v("Quantité perdue", perdue),
        "check_l": v("CHECK", check),
        "nb_sites": v("Nbre de site", ref_sites[0] if ref_sites else len(rows)),
    }
    if mu:
        out["stock_initial_l"]["a_part"] = a_part
        out["sites_bilan"] = v("Sites du bilan matière", len(ok))
        out["stock_initial_l"]["libelle"] = f"Stock au {d_from:%d/%m/%Y}, départ des bilans"
        out["stock_final_l"]["libelle"] = f"Stock au {d_to:%d/%m/%Y}"
        out["livree_l"]["libelle"] = "Quantité livrée sur la période"
        out["autre_l"]["libelle"] = "Rajouts et retraits sur la période"
        out["conso_releves_l"]["libelle"] = "Quantité consommée sur la période"
        out["perdue_l"]["libelle"] = "Pertes qualifiées (vols et vidanges validés)"
        if any((r.get("moteur") or {}).get("type") != "ANALYSE" for r in rows):
            out["regularisations_l"] = v("Régularisations du mois précédent (livraisons − pertes)", reg_v)
            for k_, lib_ in (("regularisation_livraisons_l", "Régularisation des livraisons N−1"), ("pertes_regularisees_l", "Pertes régularisées N−1"),
                             ("regularisation_cloture_l", "dont régularisation de la clôture N−1")):
                out[k_] = v(lib_, round(reg(k_), 1))
            out["ecart_inventaire_l"] = v("Écart d'inventaire", inv_v)
    out.update(_finance(rows, d_from, d_to, livree, autre, vole, fuite))
    out.update(_ge_mobiles(boostes, d_from, d_to))
    tab = "Tableau Suivi Conso (valeurs calculées par EnerTrack, telles qu'affichées)"
    nd = "Donnée non disponible : aucune source du programme ne la donne. Jamais remplacée par 0."
    n_c = len(conso)
    D = {
        "nb_sites_ge": (f"{tab} — colonne « Type de GE ».", "Nombre de sites du tableau qui ont un type de GE.",
                        [("Sites du tableau", len(rows)), ("dont avec un type de GE", n_ge)]),
        "stock_initial_l": (f"{tab} — colonne « Qtité laissée retenue » du stock initial (Fuel Sensor FMS si statut de fiabilité déclaré « Oui », sinon relevé ENOC, "
                            "sinon relevé de terrain).",
                            "Somme de la colonne sur les sites renseignés (= total en tête de colonne).",
                            [("Sites renseignés", n_ini), ("Σ stock initial (L)", s_ini)]),
        "stock_final_l": (f"{tab} — colonne « Qtité laissée retenue » du stock final (Fuel Sensor FMS si statut de fiabilité déclaré « Oui », sinon relevé ENOC, "
                          "sinon relevé de terrain).", "Somme de la colonne sur les sites renseignés (= total en tête de colonne).",
                          [("Sites renseignés", n_fin), ("Σ stock final (L)", s_fin)]),
        "appoint_initial_l": ("Aucune", nd, []), "appoint_final_l": ("Aucune", nd, []),
        "commande_mois_suivant_l": ("Aucune (commandes Aktivco)", nd, []), "commande_non_livree_l": ("Aucune (commandes Aktivco)", nd, []),
        "livree_l": (f"{tab} — colonnes « Total Livraison Fuel EYDON » et « CARTE TOTAL » (ENOC).", "Σ EYDON + Σ CARTE TOTAL.",
                     [("EYDON (L)", eydon), ("CARTE TOTAL (L)", carte), ("Total (L)", livree)]),
        "autre_l": (f"{tab} — colonnes « Total Ajout » et « Total Retrait » (ENOC).", "Σ Ajout − Σ Retrait.",
                    [("Ajout (L)", ajout), ("Retrait (L)", retrait), ("Total (L)", autre)]),
        "perdue_l": (f"{tab} — colonnes « Total QTE volée déclarée » et « QTE vidangée / Fuite » (fichier de closing ; ENOC sur une période personnalisée).", "Σ volé + Σ vidangé / fuite.",
                     [("Volé (L)", vole), ("Vidangé / fuite (L)", fuite), ("Total (L)", perdue)]),
        "conso_releves_l": (tab + ".", "Pour chaque site complet (stock initial et final retenus + mouvements ENOC lus + volé / vidangé renseignés) : stock initial + EYDON + CARTE TOTAL + Ajout − Retrait − volé − vidangé − stock final ; puis somme.",
                            [("Sites complets", n_c), ("Sites du tableau", len(rows)), ("dont consommation négative", n_neg), ("Total (L)", s_conso)]),
        "conso_moyenne_jour_l": (tab + ".", "Pour chaque site complet : consommation ÷ jours entre la date du stock initial et celle du stock "
                                 "final ; puis moyenne de ces L/jour.", [("Sites pris en compte", len(rates))]),
        "check_l": ("Contrôle de cohérence des valeurs ci-dessus.",
                    "Stock initial + livré + autre − stock final − consommé − perdu. Différent de 0 : litres des sites qui ont un stock ou "
                    "des mouvements mais pas de consommation calculable (stock initial ou final absent).",
                    [("Stock initial (L)", s_ini), ("+ Livré (L)", livree), ("+ Autre quantité (L)", autre), ("− Stock final (L)", s_fin),
                     ("− Consommé (L)", s_conso), ("− Perdu (L)", perdue), ("= CHECK (L)", check)]),
        "nb_sites": ((f"Fichier Base GE en vigueur ({ref_sites[1]}) — tous ses sites, avec ou sans GE.",
                      "Nombre de sites distincts du fichier Base GE (les filtres de l'écran ne s'appliquent pas à ce nombre).",
                      [("Sites du fichier Base GE", ref_sites[0]), ("dont affichés dans le tableau (sites avec GE)", len(rows))])
                     if ref_sites else (f"{tab}.", "Nombre de sites du tableau (filtres de l'écran appliqués).", [("Sites", len(rows))])),
    }
    perim = "Sites du tableau Suivi Conso (filtres de l'écran appliqués)."
    if mu:
        s_mu = "Chaînes de stock (moteur unique : §§ 3 et 4 pour un mois entier, § 5.2 pour une autre période)"
        n_nc = len(rows) - n_c
        D.update(
            stock_initial_l=(s_mu, "Somme des stocks de départ. Mois entier : stock figé du mois précédent. Autre période : dernier relevé réel, reporté à la date de début.", [("Sites renseignés", n_ini), ("Total (L)", s_ini)]),
            stock_final_l=(s_mu, "Somme des stocks à la date de fin : relevé, relevé reporté ou stock projeté.", [("Sites renseignés", n_fin), ("Total (L)", s_fin)]),
            conso_releves_l=(s_mu, "Stock de départ + entrées − pertes qualifiées − stock de fin, site par site.",
                             [("Sites calculés", n_c), ("dont conso estimée (sans relevé de fin)", sum(1 for r in rows if (r.get("moteur") or {}).get("conso_estimee"))),
                              ("Sites non calculables", n_nc), ("Total (L)", s_conso)]),
            conso_moyenne_jour_l=(s_mu, "Conso de chaque site ÷ jours de la période, puis moyenne.", [("Sites", len(rates))]),
            check_l=("Contrôle de cohérence.", "Départ + entrées − pertes − régularisations − fin − conso, avec les chiffres affichés. Doit valoir 0.",
                     [("Sites", len(ok)), ("= CHECK (L)", check)]))
    for key, (src, op, comps) in D.items():
        out[key]["detail"] = {"source": src, "operation": op, "perimetre": perim, "periode": [d_from.isoformat(), d_to.isoformat()],
                              "composantes": [{"libelle": l_, "valeur": v_} for l_, v_ in comps]}
    return out


FINANCE_KEYS = ("nb_jours", "ecart_theorique_l", "vol_probable_l", "estimation_conso_mois_l", "estimation_conso_prec_l", "savings_l",
                "estimation_stock_fin_l", "estimation_stock_fin_prec_l", "estimation_livraison_l", "ge_mobiles_l")


def _finance(rows: list[dict], d_from: date, d_to: date, livree, autre, vole, fuite=None) -> dict:
    """Tableau envoyé à la Finance (bloc de droite de l'en-tête du fichier Closing), recalculé à partir des colonnes du tableau
    Suivi Conso (aucune valeur lue dans un fichier) :
      Nbre de jour du mois actuel                       = jours du mois de la date de fin ;
      Ecart Conso Théorique Vs Conso Variation de Stock = Σ « QTE vidangée / Fuite / écart de stock » (décision du 03/12/2026, comme
                                                          le fichier Closing : même colonne que la part « vidange » de la Quantité perdue) ;
      Probable Quantité volée                           = Σ « Total QTE volée déclarée » (même colonne que la Quantité perdue) ;
      Estimation Conso Fuel du mois N                   = Σ « Estimation Consommation Mois N » (bloc ANALYSE MENSUELLE) ;
      Estimation Conso Fuel du mois N-1                 = Σ « Équivalent N-1 » (conso du Closing N-1 ramenée aux jours du mois N) ;
      Savings (projeté sur le nombre de jours du mois)  = Estimation N-1 − Estimation N (négatif = surconsommation) ;
      Estimation Stock fin du mois N / N-1              = Σ « Estimation Qté laissée au dernier / au premier jour du mois » ;
      Estimation Livraison Fuel du mois                 = Quantité livrée + Autre quantité (Σ EYDON + CARTE TOTAL + Ajout − Retrait).
    Une somme sans aucun site renseigné → n.d. (jamais 0)."""
    def col(blk, key):
        vals = [float(x) for x in ((r.get(blk) or {}).get(key) for r in rows) if x is not None]
        return (round(sum(vals), 1) if vals else None), len(vals)

    first, last = _month_bounds(d_to.strftime("%Y-%m"))
    nb_j = (last - first).days + 1
    M = f"{MOIS[d_to.month - 1]} {d_to.year}"
    pf, _ = _month_bounds(_prev_month(first))
    P = f"{MOIS[pf.month - 1]} {pf.year}"
    (delta, n_e), (est, n_m), (est_p, n_p) = col("analyse_variation", "delta_l"), col("analyse_mensuelle", "estimation_mois_l"), col("analyse_mensuelle", "equivalent_n1_l")
    ecart = fuite
    (st_fin, n_sf), (st_deb, n_sd) = col("estimation_stock", "stock_fin_mois_l"), col("estimation_stock", "stock_debut_mois_l")
    savings = None if est is None or est_p is None else round(est_p - est, 1)
    livraison = None if livree is None and autre is None else round((livree or 0) + (autre or 0), 1)
    v = lambda label, val: {"libelle": label, "valeur": None if val is None else round(val, 3)}  # noqa: E731
    out = {
        "nb_jours": v("Nbre de jour Mois actuel -->", nb_j),
        "ecart_theorique_l": v("Ecart Conso Théorique Vs Conso Variation de Stock", ecart),
        "vol_probable_l": v("Probable Quantité volée (Investigations à mener)", vole),
        "estimation_conso_mois_l": v(f"Estimation Conso Fuel {M} Sites ESCO (Litres)", est),
        "estimation_conso_prec_l": v(f"Estimation Conso Fuel {P} Sites ESCO (Litres)", est_p),
        "savings_l": v(f"Savings (Projeté sur {nb_j} jours)", savings),
        "estimation_stock_fin_l": v(f"Estimation Stock fin {M}", st_fin),
        "estimation_stock_fin_prec_l": v(f"Estimation Stock fin {P}", st_deb),
        "estimation_livraison_l": v(f"Estimation Livraison Fuel {M}", livraison),
    }
    tab = "Tableau Suivi Conso (valeurs calculées par EnerTrack, telles qu'affichées)"
    n = len(rows)
    D = {
        "nb_jours": ("Calendrier.", f"Nombre de jours du mois {M}.", [("Jours", nb_j)]),
        "ecart_theorique_l": (f"{tab} — colonne « QTE vidangée / Fuite » (écart de stock du fichier de closing ; ENOC sur une période personnalisée).",
                              "Somme de la colonne (= part « vidange / fuite / écart » de la Quantité perdue), comme la case du fichier Closing.",
                              [("Total (L)", ecart), ("Pour information : Σ DELTA théorique − variation (L)", delta), ("sites renseignés pour le DELTA", n_e)]),
        "vol_probable_l": (f"{tab} — colonne « Total QTE volée déclarée ».", "Somme de la colonne (même valeur que la part « volé » de la Quantité perdue).",
                           [("Total (L)", vole)]),
        "estimation_conso_mois_l": (f"{tab} — colonne « Estimation Consommation Mois N » (bloc ANALYSE MENSUELLE).",
                                    "Somme de la colonne : conso moyenne / jour de chaque site × jours du mois.",
                                    [("Sites renseignés", n_m), ("Total (L)", est)]),
        "estimation_conso_prec_l": (f"{tab} — colonne « Équivalent N-1 » (bloc ANALYSE MENSUELLE).",
                                    f"Somme de la colonne : conso du fichier de clôture de {P} de chaque site ramenée aux {nb_j} jours du mois.",
                                    [("Sites renseignés", n_p), ("Total (L)", est_p)]),
        "savings_l": ("Calcul à partir des deux estimations ci-dessus.", f"Estimation {P} − Estimation {M}. Négatif (entre parenthèses) = consommation en hausse.",
                      [(f"Estimation {P} (L)", est_p), (f"− Estimation {M} (L)", est), ("= Savings (L)", savings)]),
        "estimation_stock_fin_l": (f"{tab} — colonne « Estimation Qté laissée au dernier jour du mois » (bloc ESTIMATION STOCK FUEL).",
                                   "Somme de la colonne.", [("Sites renseignés", n_sf), ("Total (L)", st_fin)]),
        "estimation_stock_fin_prec_l": (f"{tab} — colonne « Estimation Qté laissée au premier jour du mois » (bloc ESTIMATION STOCK FUEL) = stock de fin du mois précédent.",
                                        "Somme de la colonne.", [("Sites renseignés", n_sd), ("Total (L)", st_deb)]),
        "estimation_livraison_l": (f"{tab} — colonnes EYDON, CARTE TOTAL, Ajout et Retrait (ENOC).", "Quantité livrée + Autre quantité (Σ EYDON + Σ CARTE TOTAL + Σ Ajout − Σ Retrait).",
                                   [("Livré (L)", livree), ("Autre quantité (L)", autre), ("Total (L)", livraison)]),
    }
    perim = "Sites du tableau Suivi Conso (filtres de l'écran appliqués)."
    for key, (src, op, comps) in D.items():
        out[key]["detail"] = {"source": src, "operation": op, "perimetre": perim, "periode": [d_from.isoformat(), d_to.isoformat()],
                              "composantes": [{"libelle": l_, "valeur": v_} for l_, v_ in comps]}
    return out


def _ge_mobiles(boostes: list[dict], d_from: date, d_to: date) -> dict:
    """Ligne Finance « Consommation GE mobiles — pertes d'exploitation sites solaires défaillants » (addendum v1.1 § 2.5) :
    Σ conso boost des sites sans GE fixe boostés, avec le nombre de sites. Ne s'ajoute PAS à l'estimation conso des sites ESCO.
    Valeur en FCFA : aucun prix du litre dans le programme → n.d. (jamais inventée)."""
    vals = [float(c["conso_boost_l"]) for c in (((r.get("boost") or {}).get("conso")) or {} for r in boostes)
            if c.get("conso_boost_l") is not None]
    total = round(sum(vals), 1) if vals else None
    entre = [float(((r.get("boost") or {}).get("conso") or {}).get("fuel_entre_l") or 0) for r in boostes]
    line = {"libelle": f"Consommation GE mobiles — pertes d'exploitation sites solaires défaillants (L) · {len(boostes)} site{'s' if len(boostes) > 1 else ''}",
            "valeur": total, "sites": len(vals), "valeur_fcfa": None,
            "detail": {"source": "Tableau Suivi Conso — sites sans GE fixe boostés par GE mobile (ENOC : EYDON, CARTE TOTAL, Ajout, Retrait).",
                       "operation": "Σ conso boost = Σ (carburant entré − carburant laissé dans le GE mobile). Carburant laissé non renseigné "
                                    "(pas de suivi des boosts) : compté 0. Présentée à part : ne s'ajoute pas à « Estimation Conso Fuel Sites ESCO ». "
                                    "Valeur FCFA non disponible (aucun prix du litre dans le programme).",
                       "perimetre": "Sites sans GE fixe (Base GE ou clôture) qui ont reçu du carburant sur la période.",
                       "periode": [d_from.isoformat(), d_to.isoformat()],
                       "composantes": [{"libelle": "Sites boostés", "valeur": len(boostes)},
                                       {"libelle": "Σ carburant entré (L)", "valeur": round(sum(entre), 1) if boostes else None},
                                       {"libelle": "Σ carburant laissé (L)", "valeur": None},
                                       {"libelle": "= Conso GE mobiles (L)", "valeur": total}]}}
    return {"ge_mobiles_l": line}


# Synthèse « ANALYSE VARIATION DE STOCK Vs ESTIMATION THÉORIQUE » (décision du 26/11/2026) : groupes de sites exclusifs, dans
# cet ordre (un site n'est compté qu'une fois) : certifiés (Alerte App Fuel = Conforme), en alerte (En écart ou Variation
# négative), sans conso théorique estimée, puis non calculables (conso théorique présente, variation de stock n.d.).
ANALYSE_GROUPES = (
    ("certifies", "Sites certifiés (Alerte App Fuel = Conforme)"),
    ("alerte", "Sites en alerte (En écart ou Variation négative)"),
    ("sans_theorique", "Sites sans conso théorique estimée"),
    ("non_calculables", "Sites sans variation de stock calculable"),
)


def analyse_synthese(rows: list[dict]) -> dict:
    """Lignes ENRICHIES (bloc analyse_variation) → {"groupes": [...], "total": {...}} : pour chaque groupe, nombre de sites et
    Σ conso théorique, Σ variation de stock, Σ DELTA (seulement les sites qui ont la valeur ; aucune valeur → null, jamais 0)."""
    mu_type = next((r["moteur"]["type"] for r in rows if r.get("moteur")), None)

    def th(a: dict):
        """Théorique de l'écart (C8) : heures × CPH ramenées à tous les jours de la période, comme la conso comparée."""
        return a["theorique_comparee_l"] if a.get("theorique_comparee_l") is not None else a.get("conso_theorique_retenue_l")

    def groupe(a: dict) -> str:
        if mu_type:      # § 15.3 : la seule règle qui compte pour la clôture ; analyse : dans / hors seuil, jamais certifié
            st = (a.get("certification") or {}).get("statut")
            if mu_type != "ANALYSE":
                if st in ("CERTIFIE", "NON_CERTIFIE"):
                    return "certifies" if st == "CERTIFIE" else "alerte"
            elif a.get("delta_l") is not None:
                if a.get("non_certifiable"):      # A2 : ni dans le seuil, ni hors seuil
                    return "non_calculables"
                dans = abs(a["delta_l"]) <= max(50.0, 0.05 * abs(th(a) or 0))
                return "certifies" if dans else "alerte"
            return "sans_theorique" if a.get("conso_theorique_retenue_l") is None else "non_calculables"
        if a.get("alerte") == "Conforme":
            return "certifies"
        if a.get("alerte") in ("En écart", "Variation négative"):
            return "alerte"
        if a.get("conso_theorique_retenue_l") is None:
            return "sans_theorique"
        return "non_calculables"

    def somme(items, k):
        vals = [float(a[k]) for a in items if a.get(k) is not None]
        return (round(sum(vals), 1) if vals else None), len(vals)

    def bloc(items):
        (t, nt), (v, nv), (d, nd) = somme(items, "conso_theorique_retenue_l"), somme(items, "variation_l"), somme(items, "delta_l")
        # régularisations d'un mois déjà envoyé : dans la variation, jamais dans l'écart ; données à part pour que la ligne se relise
        reg = sum(float(a["variation_l"]) - (float(th(a)) - float(a["delta_l"])) for a in items
                  if th(a) is not None and all(a.get(k) is not None for k in ("variation_l", "delta_l"))) if mu_type else 0.0
        return {"sites": len(items), "conso_theorique_l": t, "sites_theorique": nt, "variation_l": v, "sites_variation": nv,
                "delta_l": d, "sites_delta": nd, "regularisation_l": round(reg, 1)}

    parts = {k: [] for k, _ in ANALYSE_GROUPES}
    boostes = [r for r in rows if r.get("boost")]
    rows_ge = [r for r in rows if not r.get("boost")]   # addendum v1.1 § 2.2 : sites boostés hors des groupes et du total
    for r in rows_ge:
        a = r.get("analyse_variation") or {}
        parts[groupe(a)].append(a)
    out = []
    libs = dict(ANALYSE_GROUPES)
    if mu_type == "ANALYSE":
        libs.update(certifies="Écart dans le seuil (période d'analyse)", alerte="Écart hors seuil (période d'analyse)",
                    non_calculables="Écart non mesurable, non certifiable, ou stock non calculable")
    elif mu_type:
        libs.update(certifies="Sites certifiés (bilans terrain, § 15.3)", alerte="Sites non certifiés, à qualifier (§ 15.3)",
                    non_calculables="Période ouverte, borne estimée ou non calculable")
    for k, _lib in ANALYSE_GROUPES:
        lib = libs[k]
        g = {"cle": k, "libelle": lib, **bloc(parts[k])}
        if k == "alerte":
            g["dont"] = {"En écart": sum(1 for a in parts[k] if a.get("alerte") == "En écart"),
                         "Variation négative": sum(1 for a in parts[k] if a.get("alerte") == "Variation négative"),
                         "sans conso théorique": sum(1 for a in parts[k] if a.get("conso_theorique_retenue_l") is None)}
        out.append(g)
    # 17/12/2026 : mêmes colonnes par TYPE DE SITE (sites suivis habituellement, sites sans GE boostés par sous-palier)
    from fuel_tracking.services.sites_boostes import SP_AUTRE, SP_GG, SP_PS

    types = [("habituel", "Sites avec GE (suivi habituel)"), (SP_PS, SP_PS), (SP_GG, SP_GG), (SP_AUTRE, SP_AUTRE)]
    par = {k: [] for k, _ in types}
    for r in rows:
        k = (r.get("boost") or {}).get("sous_palier") or "habituel"
        par.setdefault(k, []).append(r.get("analyse_variation") or {})
    par_type = []
    for k, lib in [*types, *((k, k) for k in par if k not in dict(types))]:
        items = par[k]
        if not items and k != "habituel":
            continue
        g = {"cle": k, "libelle": lib, "booste": k != "habituel", **bloc(items)}
        if k != "habituel":
            cb = [float(a["conso_boost_l"]) for a in items if a.get("conso_boost_l") is not None]
            g["conso_boost_l"], g["sites_conso_boost"] = (round(sum(cb), 1) if cb else None), len(cb)
        g["dont"] = {lib_g: n for (kg, lib_g) in (("certifies", "certifiés"), ("alerte", "en alerte"), ("sans_theorique", "sans conso théorique"),
                                                   ("non_calculables", "sans variation"))
                     if (n := sum(1 for a in items if groupe(a) == kg))}
        par_type.append(g)
    tous = [r.get("analyse_variation") or {} for r in rows_ge]
    cb = [float((r.get("analyse_variation") or {})["conso_boost_l"]) for r in boostes
          if (r.get("analyse_variation") or {}).get("conso_boost_l") is not None]
    sites_boostes = {"libelle": "Consommation GE mobiles — pertes d'exploitation sites solaires défaillants", "sites": len(boostes),
                     "conso_boost_l": round(sum(cb), 1) if cb else None,
                     "note": "Hors total de variation et hors des 3 analyses (addendum v1.1 § 2.2)."}
    # 16/12/2026 : la ligne Total additionne la conso théorique de 805 sites et la variation de 315 sites (11/2026) : les deux
    # sommes ne se comparent pas. « Même périmètre » = sites qui ont les deux valeurs (variations négatives comprises).
    deux = [a for a in tous if a.get("conso_theorique_retenue_l") is not None and a.get("variation_l") is not None]
    lib_meme = "Même périmètre : sites avec conso théorique ET variation de stock"
    if mu_type:          # P1-14 : une fin estimée ne mesure rien (conso = théorique), le site n'entre dans aucun ratio ni écart
        deux, lib_meme = [{**a, "conso_theorique_retenue_l": th(a)} for a in tous if th(a) is not None and a.get("variation_l") is not None
                          and a.get("delta_l") is not None], "Même périmètre : sites dont l'écart est mesurable (relevé réel de fin)"
    meme = {"libelle": lib_meme, **bloc(deux)}
    if mu_type and deux:     # conso du mois hors régularisations d'un mois déjà envoyé, la même base que l'écart
        meme["variation_l"] = round(meme["conso_theorique_l"] - meme["delta_l"], 1)
    # moteur unique : conso des sites sans écart mesurable, séparée entre estimée (pas de relevé de fin) et mesurée (écart non calculable)
    hors_ecart = None
    if mu_type:
        sans = [r for r in rows_ge if (a := r.get("analyse_variation") or {}).get("delta_l") is None and a.get("variation_l") is not None
                and groupe(a) != "sans_theorique"]
        est = [r for r in sans if (r.get("moteur") or {}).get("conso_estimee")]
        s_ = lambda xs: round(sum(float(r["analyse_variation"]["variation_l"]) for r in xs), 1)  # noqa: E731
        hors_ecart = {"estimee_l": s_(est), "sites_estimes": len(est), "mesuree_l": round(s_(sans) - s_(est), 1), "sites_mesures": len(sans) - len(est)}
    meme["variation_pct_theorique"] = (round(100 * meme["variation_l"] / meme["conso_theorique_l"], 1)
                                       if deux and meme["conso_theorique_l"] else None)
    from fuel_tracking.services.conso_estimee import synthese as _estimee

    return {"groupes": out, "par_type": par_type, "conso_estimee": _estimee(rows), "total": {"libelle": "Tous les sites du tableau (hors sites boostés)" if boostes else "Tous les sites du tableau", **bloc(tous)},
            "sites_boostes": sites_boostes, "meme_perimetre": meme, "hors_ecart": hors_ecart,
            "comparaison": comparaison_significative([{**a, "variation_l": a["conso_theorique_retenue_l"] - a["delta_l"]} for a in deux] if mu_type else tous)}


def comparaison_significative(items: list[dict]) -> dict:
    """Variation de stock Vs conso théorique sur les sites COHÉRENTS (14/12/2026) : les deux valeurs connues et une variation
    ≥ 0. Une variation négative (stock qui monte sans livraison enregistrée) est physiquement impossible : livraison absente
    d'ENOC ou relevé faux. Gardée dans le total et le groupe « alerte », elle faisait tomber la somme à 57 % de la théorie en
    novembre 2026 (118 % sans elle) : elle est ici comptée à part, à corriger, jamais mélangée à la comparaison.
    Ratio global = Σ variations / Σ théoriques (jamais une moyenne de pourcentages) ; médiane des ratios par site en plus."""
    both = [a for a in items if a.get("conso_theorique_retenue_l") is not None and a.get("variation_l") is not None]
    ok = [a for a in both if float(a["variation_l"]) >= 0]
    neg = [a for a in both if float(a["variation_l"]) < 0]
    st = sum(float(a["conso_theorique_retenue_l"]) for a in ok)
    sv = sum(float(a["variation_l"]) for a in ok)
    ratios = sorted(float(a["variation_l"]) / float(a["conso_theorique_retenue_l"]) for a in ok if float(a["conso_theorique_retenue_l"]) > 0)
    mid = len(ratios) // 2
    mediane = None if not ratios else ratios[mid] if len(ratios) % 2 else (ratios[mid - 1] + ratios[mid]) / 2
    return {"sites": len(ok), "conso_theorique_l": round(st, 1) if ok else None, "variation_l": round(sv, 1) if ok else None,
            "variation_pct_theorique": round(100 * sv / st, 1) if st else None,
            "ratio_median": round(mediane, 2) if mediane is not None else None,
            "negatives": {"sites": len(neg), "variation_l": round(sum(float(a["variation_l"]) for a in neg), 1) if neg else None}}


def backfill_file_kpis() -> int:
    """Closing importés avant le 17/11/2026 : relit la copie d'archive pour enregistrer le bloc de KPI de l'en-tête."""
    from pathlib import Path

    from fuel_tracking.models import FuelImportBatch
    from fuel_tracking.services.stock_import_files import iter_sheets

    done = 0
    for b in FuelImportBatch.objects.filter(source_type="CLOSING"):
        s = b.summary or {}
        st = s.get("stocks_closing") or {}
        if "annulation" in s or st.get("format") == "Output App Fuel" or "kpis_closing" in st:
            continue
        if not b.archive_path or not Path(b.archive_path).is_file():
            continue
        k = {}
        for _n, rows in iter_sheets(Path(b.archive_path).read_bytes(), b.file_name, only={SHEET}):
            k = parse_kpis(rows)
        st["kpis_closing"] = k
        b.summary = {**s, "stocks_closing": st}
        b.save(update_fields=["summary"])
        done += 1
    return done

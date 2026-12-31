"""Toute période sélectionnée (addendum v1.2.1 § 5, lot S6, tests T15 à T18).

* Un mois plein : les deux chaînes du mois (chaine_comptable.resume, certification_terrain) : seul cas exporté.
* Plusieurs mois pleins consécutifs (§ 5.1) : addition des lignes Finance mensuelles, **sans aucun recalcul** ; un mois
  non envoyé est « PROVISOIRE » ; chaîne terrain = liste des bilans mesurés qui touchent la période, avec trois totaux.
* Toute autre période [D1 ; D2] (§ 5.2) : bilan d'analyse, jamais certifié, jamais exporté, jamais enregistré.
  Début = dernière borne terrain certifiée ≤ D1 (ou la borne de démarrage), reportée à D1 (« RELEVÉ REPORTÉ (n j) » : une période
  d'analyse n'écrit jamais « certifié », A1) ;
  fin = recherche du § 3.1 avec J = D2 parmi les données postérieures à D1, reportée à D2 ; sans donnée : « ESTIMÉ », conso
  « estimée = théorique », écart non mesurable (P1-14). Relevé de départ après D1 : le bilan part de ce relevé (P1-12)."""
from __future__ import annotations

from datetime import date, timedelta

from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import regle_certification as RC
from fuel_tracking.services.sites_boostes import pure_solar_sans_ge

MOIS, MOIS_MULTIPLES, ANALYSE = "MOIS", "MOIS_MULTIPLES", "ANALYSE"
CERTIFIE_REPORTE, ESTIME = "CERTIFIE_REPORTE", "ESTIME"
PROVISOIRE = "PROVISOIRE"


def _cc():
    from fuel_tracking.services import chaine_comptable as CC

    return CC


def type_periode(d1: date, d2: date) -> tuple[str, list[str]]:
    """(type, mois couverts). Mois pleins = du 1er d'un mois au dernier jour d'un mois (T18 : 15/11 → 31/12 = analyse). Des mois pleins
    commencés avant le premier mois de la chaîne et finis dedans (novembre → décembre 2026) : analyse aussi, sur tous les écrans."""
    if d2 < d1:
        raise ValueError("début après la fin")
    plein = d1.day == 1 and (d2 + timedelta(days=1)).day == 1
    if not plein:
        return ANALYSE, []
    mois, a, m = [], d1.year, d1.month
    while (a, m) <= (d2.year, d2.month):
        mois.append(f"{a}-{m:02d}")
        a, m = cs.mois_suivant(a, m)
    pm = _cc().premier_mois() if len(mois) > 1 else None
    if pm and mois[0] < pm <= mois[-1]:
        return ANALYSE, []
    return (MOIS if len(mois) == 1 else MOIS_MULTIPLES), mois


# ── § 5.1 : plusieurs mois pleins ───────────────────────────────────────────────────────────────────────────────────────
SOMMES = ("livraisons_l", "rajouts_retraits_l", "pertes_l", "pertes_regularisees_l", "pertes_sites_solaires_l", "conso_courante_l",
          "regularisation_cloture_l", "reclassement_l", "regularisation_livraisons_l", "ecart_inventaire_l", "conso_declaree_l")


def agreger(mois: list[str], site_ids: set[str] | None = None) -> dict:
    """Chaîne comptable : stock au début = SF_c du mois précédant la période (= stock au 1er du premier mois), sommes des
    mois tels qu'envoyés (ou provisoires), stock à la fin = SF_c du dernier mois. Identique à la somme des exports."""
    from fuel_tracking.models import ClotureCarburantMois as C, LigneFinanceSite as L

    CC = _cc()
    qs = L.objects.filter(mois__in=mois)
    if site_ids is not None:
        qs = qs.filter(site_id__in=site_ids)
    envoyes = set(C.objects.filter(mois__in=mois).values_list("mois", flat=True))
    par_site: dict[str, dict] = {}
    for o in qs.order_by("site_id", "mois"):
        x = CC._ligne_db(o)
        p = par_site.setdefault(o.site_id, {"site_id": o.site_id, "site_name": o.site_name, "region": o.region, "mois": {}})
        p["mois"][o.mois] = x
    lignes = []
    for sid, p in sorted(par_site.items()):
        manque = [m for m in mois if m not in p["mois"]]
        prem, der = p["mois"].get(mois[0]), p["mois"].get(mois[-1])
        ligne = {"site_id": sid, "site_name": p["site_name"], "region": p["region"], "mois_manquants": manque,
                 "stock_debut_l": prem.get("stock_debut_l") if prem else None,
                 "stock_fin_l": der.get("stock_fin_l") if der else None,
                 "provisoire": [m for m in mois if m not in envoyes]}
        for k in SOMMES:
            vals = [p["mois"][m].get(k) for m in mois if m in p["mois"]]
            ligne[k] = None if manque or any(v is None for v in vals) else round(sum(vals), 3)
        ligne["statut"] = PROVISOIRE if ligne["provisoire"] else "ENVOYE"
        lignes.append(ligne)
    tot = {}
    for k in ("stock_debut_l", "stock_fin_l", *SOMMES):
        vals = [x[k] for x in lignes]
        tot[k] = None if not vals or any(v is None for v in vals) else round(sum(vals), 1)
    return {"mois": mois, "sites": len(lignes), "totaux": tot, "provisoires": [m for m in mois if m not in envoyes],
            "sites_incomplets": sum(1 for x in lignes if x["conso_declaree_l"] is None), "lignes": lignes}


def terrain(d1: date, d2: date, site_ids: set[str] | None = None, limite: int = 200) -> dict:
    """Bilans mesurés qui touchent [D1 ; D2] : nombre certifiés / à qualifier / ouverts, Σ variations certifiées,
    Σ écarts non expliqués. Aucune nouvelle certification sur la période agrégée."""
    from django.db.models import Q

    from fuel_tracking.models import BilanTerrain
    from fuel_tracking.services import certification_terrain as CT

    qs = (BilanTerrain.objects.select_related("decision_par").filter(debut_jour__lt=d2)
          .filter(Q(fin_jour__gte=d1) | Q(fin_jour__isnull=True)).order_by("site_id", "debut_jour"))
    if site_ids is not None:
        qs = qs.filter(site_id__in=site_ids)
    n = {"certifies": 0, "a_qualifier": 0, "variation_negative": 0, "ouverts": 0, "autres": 0}
    var_cert, ecarts = 0.0, 0.0
    liste = []
    for b in qs:
        st = CT.statut_effectif(b)
        if st in CT.CERTIFIES:
            n["certifies"] += 1
            var_cert += float(b.variation_retenue_l or 0)
        elif st in (cs.A_QUALIFIER, CT.VARIATION_NEGATIVE):
            n["a_qualifier" if st == cs.A_QUALIFIER else "variation_negative"] += 1
            ecarts += float(b.ecart_l or 0)
        elif st == cs.PERIODE_OUVERTE:
            n["ouverts"] += 1
        else:
            n["autres"] += 1
        if len(liste) < limite:
            liste.append(CT.ligne(b))
    return {"compteurs": n, "variations_certifiees_l": round(var_cert, 1), "ecarts_non_expliques_l": round(ecarts, 1),
            "bilans": liste, "total": qs.count()}


# ── § 5.2 : autre période, analyse seulement ────────────────────────────────────────────────────────────────────────────
NON_MESURABLE = "non mesurable"
BORNE_ESTIMEE_ND = "n.d. — borne estimée"      # C8.4


def _borne_certifiee(site_id: str, d1: date, dem, bilans) -> cs.Borne | None:
    """Dernière borne terrain certifiée au plus tard D1 : bornes des bilans certifiés, ou la borne de démarrage (CK/CE)."""
    from fuel_tracking.services import certification_terrain as CT

    CC = _cc()
    cands = []
    if dem is not None and dem.date_releve <= d1:
        cands.append(CC.borne_depart(dem))
    for b in bilans:
        if CT.statut_effectif(b) not in CT.CERTIFIES:
            continue
        if b.debut_jour <= d1:
            cands.append(cs.Borne(b.debut_jour, float(b.debut_stock_l), b.debut_source, b.debut_ref))
        if b.fin_jour and b.fin_jour <= d1 and b.fin_stock_l is not None:
            cands.append(cs.Borne(b.fin_jour, float(b.fin_stock_l), b.fin_source, b.fin_ref))
    return max(cands, key=lambda x: x.jour, default=None)


def _reporter(borne: cs.Borne, cible: date, ctx: cs.Contexte, au: date, bilans=(), recu_l: float = 0.0, projete: bool = False) -> dict:
    """Stock à `cible` depuis une borne réelle : en avant (entrées − pertes − conso estimée) ou en arrière (+ conso − entrées).
    C2 : jamais sous 0 (« cuve vide probable »). C6 : jamais 0 L/j sur un site ravitaillé (`recu_l`, ou reçu pendant le report),
    ni pour projeter la fin de la période (`projete`) d'une cuve qui contient du carburant."""
    if borne.jour == cible:
        return {"valeur_l": borne.stock_l, "jours": 0, "methode": None, "phrase": f"{borne.libelle}"}
    if borne.jour < cible:
        a, b, sens = borne.jour, cible, 1
    else:
        a, b, sens = cible, borne.jour, -1
    ce = cs.conso_estimee(a, b, ctx, bilans, max(recu_l, ctx.recu(a, b) if sens > 0 else 0.0), borne.stock_l if projete and sens > 0 else 0.0, prec=True)
    if ce["litres"] is None:
        return {"valeur_l": None, "jours": (cible - borne.jour).days, "methode": 4, "zero_refuse": bool(ce.get("zero_refuse")),
                "phrase": f"{borne.libelle} : conso {ce['libelle']}" if ce.get("zero_refuse") or ce.get("contredit") else f"{borne.libelle} : conso non estimable entre le {a:%d/%m} et le {b:%d/%m} (ni théorique, ni CPH du mois, ni "
                          "taux d'un bilan mesuré, ni conso du mois précédent)"}
    taux = {"taux_l_j": ce["taux_l_j"], "taux_source": ce["libelle"]}
    e, p = ctx.entrees(a, b), ctx.pertes(a, b, au)
    v = borne.stock_l + sens * (e - p - ce["litres"])
    n = (cible - borne.jour).days
    phrase = (f"{borne.libelle} {'+' if sens > 0 else '−'} {cs._fmt(e)} d'entrées {'−' if sens > 0 else '+'} {cs._fmt(p)} de pertes "
              f"{'−' if sens > 0 else '+'} {cs._fmt(ce['litres'])} de conso estimée ({ce['libelle']}, {cs.taux_txt(ce['taux_l_j'])} L/j × {abs(n)} j) = {cs._fmt(v)} au {cible:%d/%m/%Y}")
    if v < -cs.EPS_L:
        return {"valeur_l": 0.0, "jours": n, "methode": ce["methode"], "cuve_vide": True, **taux,
                "phrase": phrase + " → ramené à 0 : cuve vide probable, relevé à faire"}
    return {"valeur_l": v, "jours": n, "methode": ce["methode"], "phrase": phrase, **taux}


def _theorique(d0: date, d2: date, ctx: cs.Contexte, bilans, recu: float, detail: dict | None) -> tuple[dict, float | None, str]:
    """C8 : (détail heures × CPH affiché, litres comparés à la conso, libellé). Un jour sans heures, ou pas encore reçu : la comparaison ramène
    la théorique à tous les jours de la période, l'affichage garde heures × CPH. Sans heures ni CPH sur la période : cascade du § 6, comparée
    seulement, jamais affichée comme une théorique."""
    if detail is None or detail.get("litres") is None:
        ce = cs.conso_estimee(d0, d2, ctx, bilans, recu, theorique=True)
        if detail is None:       # calcul pur, sans lecture de l'écran
            return {"litres": ce["litres"], "motif": None if ce["litres"] is not None else ce["libelle"]}, ce["litres"], ce["libelle"]
        return detail, ce["litres"], ce["libelle"]
    n, taux = (d2 - d0).days, _cc().taux_theorique(detail)
    plein = detail["jours_vus"] >= n or taux is None
    return detail, detail["litres"] if plein else taux * n, "heures GE retenues × CPH"


def analyser_site(d1: date, d2: date, dep: cs.Borne, donnees, ctx: cs.Contexte, au: date, bilans=(), theorique: dict | None = None) -> dict:
    """Bilan d'analyse d'un site (fonction pure). Départ : la borne reportée à D1 ; relevé de départ postérieur à D1 : le bilan
    part de ce relevé, à sa date (P1-12). Fin : § 3.1 avec J = D2 ; sans donnée : fin ESTIMÉE, donc conso projetée et écart non
    mesurable (P1-14, C8.4). `theorique` : heures × CPH sur ]départ ; D2] (`theorique_hcph`). Jamais certifié."""
    d0 = max(d1, dep.jour)
    recu = ctx.recu(d0, d2)
    deb = _reporter(dep, d0, ctx, au, bilans)
    fin_b, refus = cs.choisir_fin(donnees, d0, d2, ctx.capacite_l) if d2 > d0 else (None, [])
    if fin_b is not None:
        fin = _reporter(fin_b, d2, ctx, au, bilans, projete=True)
        ecart_j = (fin_b.jour - d2).days
        st_fin = cs.RELEVE if ecart_j == 0 else (cs.RELEVE_REPORTE if ecart_j > 0 else cs.ESTIME_PROJETE)
        lib_fin = {cs.RELEVE: "RELEVÉ", cs.RELEVE_REPORTE: f"RELEVÉ REPORTÉ (+{ecart_j} j)", cs.ESTIME_PROJETE: f"ESTIMÉ PROJETÉ (−{-ecart_j} j)"}[st_fin]
        n_fin = abs(ecart_j)
    else:
        fin = _reporter(dep, d2, ctx, au, bilans, recu, projete=True)
        if deb.get("cuve_vide") and fin["valeur_l"] is not None:     # départ ramené à 0 : la fin part de ce même départ
            fin = _reporter(cs.Borne(d0, 0.0, dep.source, dep.ref), d2, ctx, au, bilans, recu, projete=True)
        st_fin, lib_fin, n_fin = ESTIME, "ESTIMÉ", (d2 - dep.jour).days
    e, p = ctx.entrees(d0, d2), ctx.pertes(d0, d2, au)
    det, theo_l, methode = _theorique(d0, d2, ctx, bilans, recu, theorique)
    conso = None if deb["valeur_l"] is None or fin["valeur_l"] is None else deb["valeur_l"] + e - p - fin["valeur_l"]
    negative = conso if conso is not None and conso < -cs.EPS_L else None
    if negative is not None:     # C2 : une conso n'est pas négative ; n.d. avec son motif. Le stock relevé reste affiché, hors totaux (C3)
        conso = None
    nc = sorted({m.ref for m in ctx.mouvements if m.reserve == cs.NON_CONFIRMEE and d0 < m.jour <= d2})
    # C8.4 : une borne estimée est calculée à partir de la théorique ; la comparer à la théorique ne mesure rien
    borne_est = ("aucun relevé réel de fin" if fin_b is None else "cuve vide probable" if deb.get("cuve_vide") or fin.get("cuve_vide")
                 else f"fin projetée depuis le relevé du {fin_b.jour:%d/%m}" if st_fin == cs.ESTIME_PROJETE
                 else "relevé de départ estimé" if dep.estimee else "relevé de fin estimé" if fin_b.estimee else None)
    mesurable = borne_est is None and conso is not None and theo_l is not None
    ecart = conso - theo_l if mesurable else None
    faux = None
    if borne_est is None and conso is not None:
        from fuel_tracking.services.moteur_unique import temps_non_fiable

        faux = temps_non_fiable(det, conso, d0.isoformat(), d2.isoformat())
        if faux:
            det = {**det, "litres": None, "motif": faux, "non_fiable": True}
    # A2 : même règle que le mois entier ; un écart qui repose sur une borne ou une livraison estimée n'est ni dans ni hors seuil
    non_cert = None
    if mesurable:
        non_cert = dep.motif_non_certifiable or fin_b.motif_non_certifiable or (cs.motif_flux(m for m in ctx.mouvements if d0 < m.jour <= d2) or None)
    seuil = None if theo_l is None else ctx.seuil(theo_l, (d2.year, d2.month))
    n = (d0 - dep.jour).days
    reserves = []
    if dep.motif_non_certifiable:
        reserves.append(f"départ : {dep.motif_non_certifiable}")
    if fin_b is not None and fin_b.motif_non_certifiable:
        reserves.append(f"fin : {fin_b.motif_non_certifiable}")
    if nc:
        reserves.append("livraison non confirmée : " + ", ".join(nc))
    alertes = [f"relevé de départ vieux de {n} jours : confiance très faible"] if n > cs.CK_AGE_ALERTE_J else []
    if fin_b is None and n_fin > cs.CK_AGE_ALERTE_J:
        alertes.append(f"fin projetée sur {n_fin} jours : confiance très faible")
    for nom, x in (("début", deb), ("fin", fin)):
        if x["valeur_l"] is not None and (x["valeur_l"] < 0 or (ctx.capacite_l and x["valeur_l"] > ctx.capacite_l)):
            alertes.append(f"stock de {nom} {cs._fmt(x['valeur_l'])} hors des bornes physiques [0 ; {cs._fmt(ctx.capacite_l)}]")
    if faux:
        alertes.append(faux)
    motif = None
    for nom, x in (("début", deb), ("fin", fin)):
        if x.get("cuve_vide"):
            alertes.append(f"stock de {nom} ramené à 0 : cuve vide probable, relevé à faire")
    if negative is not None:
        motif = (f"conso négative ({cs._fmt(negative).replace('-', '−')}) : stock au départ {cs._fmt(deb['valeur_l'])}, entrées nettes {cs._fmt(e)}, stock de fin "
                 f"{cs._fmt(fin['valeur_l'])} ; livraison manquante ou relevé faux à corriger")
        alertes.append(motif)
    elif conso is None:
        motif = deb["phrase"] if deb["valeur_l"] is None else fin["phrase"]
    elif fin_b is None:
        motif = ("aucun relevé de fin : conso estimée, limitée au stock disponible (cuve vide probable), écart non mesurable"
                 if fin.get("cuve_vide") else "aucun relevé de fin : conso projetée"
                 + (f" à {cs.taux_txt(fin['taux_l_j'])} L/j ({fin['taux_source']})" if fin.get("taux_l_j") is not None else "") + ", écart non mesurable")
    elif borne_est:
        motif = f"borne estimée ({borne_est}) : écart non mesurable"
    elif theo_l is None:
        motif = "conso théorique non estimable sur la période"
    base_lib = "ESTIMÉ" if dep.motif_non_certifiable else "RELEVÉ"
    lib_deb = "ESTIMÉ — cuve vide probable" if deb.get("cuve_vide") else (f"{base_lib} REPORTÉ ({n} j)" if n else base_lib)
    depuis_ce = dep.jour > d1
    return {
        "statut": "ANALYSE" if conso is not None else cs.NON_CALCULABLE, "motif": motif, "conso_negative_l": cs._r(negative),
        "non_certifiable": non_cert, "cuve_vide": bool(deb.get("cuve_vide") or fin.get("cuve_vide")),
        "releve_a_faire": bool(deb.get("cuve_vide") or fin.get("cuve_vide") or deb.get("zero_refuse") or fin.get("zero_refuse")), "reserves": reserves, "alertes": alertes,
        "livraison_non_confirmee": bool(nc) or bool(fin_b and not fin_b.confirmee),
        "debut": {"jour": d0.isoformat(), "stock_l": cs._r(deb["valeur_l"]), "borne": dep.libelle,
                  "statut": CERTIFIE_REPORTE if n else cs.CERTIFIE, "confiance": None if deb["valeur_l"] is None else cs.confiance(n), "depuis_releve": depuis_ce,
                  "libelle": lib_deb + (f" · départ au {d0:%d/%m}" if depuis_ce else ""), "phrase": deb["phrase"]},
        "fin": {"jour": d2.isoformat(), "stock_l": cs._r(fin["valeur_l"]), "statut": st_fin,
                "libelle": "ESTIMÉ — cuve vide probable" if fin.get("cuve_vide") else lib_fin,
                "confiance": None if fin["valeur_l"] is None else cs.confiance(n_fin, fin["methode"]), "source": cs.LIBELLE_SOURCE.get(fin_b.source, fin_b.source) if fin_b else None,
                "ref": fin_b.ref if fin_b else None, "phrase": fin["phrase"],
                "donnees_refusees": [{**x, "jour": x["jour"].isoformat()} for x in refus]},
        "entrees_l": cs._r(e), "pertes_l": cs._r(p), "conso_l": cs._r(conso),
        "conso_theorique_l": cs._r(det.get("litres")), "conso_theorique_methode": methode, "theorique_detail": det, "theorique_comparee_l": cs._r(theo_l),
        "taux_projection_l_j": round(fin["taux_l_j"], 3) if fin.get("taux_l_j") is not None and st_fin in (ESTIME, cs.ESTIME_PROJETE) else None,
        "taux_projection_source": fin.get("taux_source") if st_fin in (ESTIME, cs.ESTIME_PROJETE) else None,
        "borne_estimee": borne_est is not None, "borne_estimee_motif": borne_est,
        "mesure": None if borne_est or conso is None else {"variation_l": cs._r(conso), "conso_theorique_l": cs._r(theo_l), "debut": d0.isoformat(), "fin": d2.isoformat(),
                                                          "bilans": 1, "non_confirmee": bool(nc) or not fin_b.confirmee},
        "conso_estimee": fin_b is None and conso is not None, "mesurable": mesurable,
        "ecart_l": cs._r(ecart), "seuil_l": cs._r(seuil), "regle": RC.resume(ctx.regle((d2.year, d2.month))) if ctx.regle else None,
        "ecart_libelle": BORNE_ESTIMEE_ND if borne_est and conso is not None else NON_MESURABLE if not mesurable else f"non certifiable ({non_cert})" if non_cert else ("dans le seuil" if abs(ecart) <= seuil else "hors seuil"),
        "livraisons_l": cs._r(sum(m.litres for m in ctx.mouvements if d0 < m.jour <= d2 and m.nature == cs.LIVRAISON)),
        "rajouts_l": cs._r(sum(m.litres for m in ctx.mouvements if d0 < m.jour <= d2 and m.nature == cs.RAJOUT)),
        "retraits_l": cs._r(sum(m.litres for m in ctx.mouvements if d0 < m.jour <= d2 and m.nature == cs.RETRAIT)),
        "vols_l": cs._r(sum(m.litres for m in ctx.mouvements if d0 < m.jour <= d2 and m.nature == cs.VOL and m.qualifiee(au))),
        "vidanges_l": cs._r(sum(m.litres for m in ctx.mouvements if d0 < m.jour <= d2 and m.nature == cs.VIDANGE and m.qualifiee(au))),
        "mouvements": _cc().detail_mouvements(ctx.mouvements, d0, d2),
        "terrain": cs.vue_bornes(dep, fin_b, d2, donnees, ctx.capacite_l, au, _debut_tickets(d1, d2)),
    }


def _debut_tickets(d1: date, d2: date) -> date:
    """Les données ENOC sont lues depuis D1 (deux mois au plus) ; au-delà, dans la fenêtre du relevé de fin seulement."""
    return (d1 if (d2 - d1).days <= 62 else max(d1, d2 - timedelta(days=cs.FENETRE_AVANT_J))) - timedelta(days=1)


def _plan(d1: date, d2: date, site_ids: set[str] | None):
    """(sites du démarrage, départ de chaque site calculable, motif des non calculables, sites sans cuve, bilans en base)."""
    from fuel_tracking.models import BilanTerrain, DemarrageChaineStock as Dem

    CC = _cc()
    dems = {d.site_id: d for d in Dem.objects.all() if site_ids is None or d.site_id in site_ids}
    bt: dict[str, list] = {}
    for b in BilanTerrain.objects.filter(site_id__in=list(dems), debut_jour__lte=d1).order_by("site_id", "debut_jour"):
        bt.setdefault(b.site_id, []).append(b)
    departs, motifs, sans_cuve = {}, {}, []
    for sid, dem in dems.items():
        if CC.sans_cuve(dem):
            sans_cuve.append(sid)
            continue
        dep = _borne_certifiee(sid, d1, dem, bt.get(sid, []))
        if dep is None and dem.date_releve < d2:
            dep = CC.borne_depart(dem)     # relevé de départ après D1 : le bilan part de CE, à sa date (P1-12)
        if dep is None:
            motifs[sid] = f"relevé de départ du {dem.date_releve:%d/%m/%Y}, à la fin de la période ou après"
        else:
            departs[sid] = dep
    return dems, departs, motifs, sorted(sans_cuve), bt


def analyser(d1: date, d2: date, departs: dict, dems: dict, bt: dict, au: date) -> dict[str, dict]:
    """Bilans d'analyse des sites de `departs` (lecture seule des sources)."""
    CC = _cc()
    actifs = set(departs)
    if not actifs:
        return {}
    jdem = cs.dernier_jour(*CC._am(CC.mois_demarrage()))
    t0 = min(departs[s].jour for s in actifs)
    hi = min(d2 + timedelta(days=cs.FENETRE_APRES_J), au)
    lo = _debut_tickets(d1, d2) + timedelta(days=1)
    donnees = CC._donnees_terrain(actifs, lo, hi, au)
    mvts = CC._mouvements(actifs, t0, max(hi, d2), au)
    th = CC._th(actifs, min(t0, d1.replace(day=1)), min(hi, au - timedelta(days=1)))
    cph = CC.cph_mois_sites(th, actifs, min(t0, d1), hi, au)
    caps, taux_prec = CC._capacites(actifs), CC.taux_mois_precedent(CC._mois(d2.year, d2.month), actifs)
    base_ge, solaires = CC.sites_base_ge(), pure_solar_sans_ge()
    theos = _theoriques(d1, d2, departs, au)
    out, regle = {}, RC.lecteur()
    for sid in actifs:
        mv = []
        for m, pk, valide in mvts.get(sid, []):
            if m.nature == cs.ECART_INVENTAIRE or (m.nature in cs.PERTES and not valide):
                continue
            if m.nature in cs.PERTES:
                m = cs.Mouvement(m.jour, m.litres, m.nature, qualifie_le=m.jour, ref=m.ref or str(pk))
            mv.append(CC.marquer_declarees(m, dems[sid], jdem))
        ctx = cs.Contexte(mouvements=mv, th=th.get(sid), capacite_l=caps.get(sid), cph_mois=cph.get(sid, {}), taux_prec=taux_prec.get(sid), regle=regle)
        recu = ctx.recu(max(d1, departs[sid].jour), d2)
        ecarte = CC.motif_ecarte(dems[sid], base_ge, solaires, recu)     # A7, et Pure Solar avec un stock de clôture
        if ecarte:
            out[sid] = {"statut": cs.NON_CALCULABLE, "motif": f"{ecarte}, hors conso", "hors_ge": True,
                        "mouvements": CC.detail_mouvements(mv, d1, d2)}
            continue
        bil = [CC._bilan_engine(b) for b in bt.get(sid, [])]
        for x, b in zip(bil, bt.get(sid, [])):
            x.variation_retenue_l = None if b.variation_retenue_l is None else float(b.variation_retenue_l)
        out[sid] = analyser_site(d1, d2, departs[sid], donnees.get(sid, []), ctx, au, [x for x in bil if x.variation_retenue_l is not None],
                                 theos.get(sid) or {"litres": None, "motif": "heures de marche de la période pas encore reçues"})
    return out


def _theoriques(d1: date, d2: date, departs: dict, au: date) -> dict[str, dict]:
    """C8, C9 : heures × CPH de chaque site sur la même fenêtre que ses stocks, ]départ ; D2], sans les jours pas encore reçus."""
    import logging

    vus = _cc().dernier_jour_recu()
    if vus is None:
        return {}
    hi = min(d2, au - timedelta(days=1), vus)
    try:
        return _cc().theorique_hcph({s: (max(d1, dep.jour) + timedelta(days=1), hi) for s, dep in departs.items()})
    except Exception:  # noqa: BLE001 — théorique n.d. avec son motif, les stocks restent calculés
        logging.getLogger(__name__).exception("Conso théorique de la période illisible (%s → %s)", d1, d2)
        return {}


def analyse(d1: date, d2: date, site_ids: set[str] | None = None, page: int = 1, limite: int = 50,
            au: date | None = None) -> dict:
    """Bilans d'analyse § 5.2 : mêmes valeurs que les indicateurs de la page (moteur unique, P1-11), page par page."""
    from fuel_tracking.services import moteur_unique as MU

    r = MU.calcul(d1, d2, au)
    vals = {s: v for s, v in r["sites"].items() if site_ids is None or s in site_ids}
    ordre = sorted(vals, key=lambda s: (vals[s]["statut"] == cs.NON_CALCULABLE, s))
    lo = (max(page, 1) - 1) * limite
    lignes = [{"site_id": s, "certifiable": False, "exporte": False, **vals[s],
               **({"libelle": "NON CALCULABLE"} if vals[s]["statut"] == cs.NON_CALCULABLE else {})} for s in ordre[lo:lo + limite]]
    nc = [s for s in ordre if vals[s]["statut"] == cs.NON_CALCULABLE]
    sc = [s for s in r["sans_cuve"] if site_ids is None or s in site_ids]
    motifs: dict[str, int] = {}
    for s in nc:
        k = MU.motif_court(vals[s]["motif"])
        motifs[k] = motifs.get(k, 0) + 1
    return {"type": ANALYSE, "debut": d1.isoformat(), "fin": d2.isoformat(),
            "compteurs": {"sites": len(vals) + len(sc), "analyses": len(ordre) - len(nc), "non_calculables": len(nc), "sans_cuve": len(sc),
                          "estimes": sum(1 for v in vals.values() if v.get("conso_estimee")), "motifs": motifs},
            "totaux": MU.totaux(vals.values()), "page": page, "limite": limite, "total": len(ordre), "lignes": lignes,
            "note": "Bilan d'analyse (§ 5.2) : sans certification, jamais envoyé à la Finance, jamais enregistré."}


def periode(d1: date, d2: date, site_ids: set[str] | None = None, page: int = 1, limite: int = 50) -> dict:
    """Réponse de l'API « toute période » : le type décide du calcul (§ 5)."""
    CC = _cc()
    t, mois = type_periode(d1, d2)
    if t == ANALYSE:
        return analyse(d1, d2, site_ids, page, limite)
    pm = CC.premier_mois()
    hors = [m for m in mois if pm is None or m < pm]
    out = {"type": t, "debut": d1.isoformat(), "fin": d2.isoformat(), "mois": mois, "mois_hors_chaine": hors,
           "terrain": terrain(d1, d2, site_ids)}
    dans = [m for m in mois if m not in hors]
    if t == MOIS and dans:
        r = CC.resume(mois[0])
        out["comptable"] = {k: v for k, v in r.items() if k != "lignes"}
    elif dans:
        a = agreger(dans, site_ids)
        lo = (max(page, 1) - 1) * limite
        out["comptable"] = {**{k: v for k, v in a.items() if k != "lignes"}, "lignes": a["lignes"][lo:lo + limite],
                            "page": page, "limite": limite, "total": a["sites"]}
    return out

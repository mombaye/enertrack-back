"""Vue Analyste — onglet « Vue d'ensemble » de la refonte Suivis Consommations (spec v1.0 § 7.1 a, addendum v1.1), décision du
user du 17/12/2026 : structure et libellés de la maquette, valeurs calculées par EnerTrack à partir des lignes ENRICHIES du
tableau (mêmes chiffres que la synthèse et le tableau : aucune nouvelle règle de calcul).

  - bandeau de clôture (4 étapes) : relevés de fin, validation (certifiés / non certifiés), envoi Finance et export ERP (pas
    encore de gel J+5 dans le programme : « à venir », jamais présentés comme faits) ;
  - 6 indicateurs avec un mini-historique de 6 mois (mois déjà calculés sans filtre ; mois jamais calculé = n.d.) ;
  - certification des sites, règle 1 de la spec (|théorique − variation| ≤ max(50 L ; 5 %)) = « Alerte App Fuel » du tableau ;
  - bilan matière (valeurs de la synthèse du mois) et qualité des données.
Sites sans GE fixe boostés (addendum v1.1 § 2.2) : hors de tous ces compteurs. Valeur absente → None (jamais 0)."""
from __future__ import annotations

from datetime import date, timedelta

HIST_KEY = "fuel-vue-ensemble-hist-v1:"
CALCUL_TEST = "Calcul EnerTrack (test)"
CLOTURES = {"conso_variation_l": "conso_declaree_l", "livraisons_l": "livraisons_l", "vol_probable_l": "vol_a_instruire_l",
            "stock_fin_l": "stock_fin_l"}      # chiffres du mois clôturé dans Excel (novembre 2026), verrouillés
INDICATEURS = ("conso_theorique_l", "conso_variation_l", "mesure_theorique_pct", "vol_probable_l", "livraisons_l", "stock_fin_l")


def _f(v):
    return None if v is None else float(v)


def _somme(vals):
    vals = [float(v) for v in vals if v is not None]
    return (round(sum(vals), 1) if vals else None), len(vals)


def _mois(d: date, k: int) -> str:
    y, m = d.year, d.month - k
    while m <= 0:
        y, m = y - 1, m + 12
    return f"{y:04d}-{m:02d}"


def _cloture_excel() -> tuple[str | None, dict, bool]:
    """P1-1 : (mois clôturé dans Excel, ses chiffres reçus par la Finance, en-tête du fichier importé ?). Seul ce novembre-là sert de référence dans les autres
    mois ; un chiffre absent de la clôture reste None, jamais remplacé par le recalcul d'EnerTrack."""
    try:
        from fuel_tracking.services import chaine_comptable as CC

        m = CC.mois_demarrage()
        c = CC.chiffres_ecran(m) if m else None
    except Exception:  # noqa: BLE001 — clôture illisible : l'écran garde le calcul, sans référence
        return None, {}, False
    return (m, {k: c.get(x) for k, x in CLOTURES.items()}, bool(c.get("verrouille"))) if c else (None, {}, False)


def _historique(mois: str, courant: dict, enregistrer: bool, mois_clos: str | None = None, clos: dict | None = None,
                cles_clos: set[str] | None = None) -> dict:
    """Valeurs des 6 indicateurs sur les 6 derniers mois (le mois affiché compris). Les mois déjà affichés sans filtre sont
    mémorisés ; un mois jamais calculé reste None (barre en pointillés à l'écran). Mois clôturé dans Excel : ses chiffres verrouillés."""
    from django.core.cache import cache

    if enregistrer:
        try:
            cache.set(HIST_KEY + mois, courant, None)
        except Exception:  # noqa: BLE001 — historique facultatif
            pass
    d = date.fromisoformat(mois + "-01")
    out = {k: [] for k in INDICATEURS}
    for i in range(5, -1, -1):
        m = _mois(d, i)
        try:
            v = courant if m == mois else cache.get(HIST_KEY + m)
        except Exception:  # noqa: BLE001
            v = None
        if m == mois_clos and m != mois:
            v = {**(v or {}), **(clos or {})}
        # chiffres de la clôture Excel : ses propres valeurs ; mois affiché : seulement les indicateurs qui la lisent vraiment
        cloture = set(CLOTURES) if m != mois else cles_clos or set()
        for k in INDICATEURS:
            x = {"mois": m, "valeur": (v or {}).get(k)}
            if m == mois_clos and k not in cloture and x["valeur"] is not None:     # P1-1 : jamais présenté comme un chiffre de la clôture
                x.update(origine="calcul_test", libelle=CALCUL_TEST)
            out[k].append(x)
    return out


def vue_ensemble(rows: list[dict], synth: dict, analyse: dict, d_from: date, d_to: date, enregistrer: bool = False) -> dict:
    """`rows` = lignes ENRICHIES (tous les sites du filtre) ; `synth` = table_kpis ; `analyse` = analyse_synthese."""
    ge = [r for r in rows if not r.get("boost")]
    av = lambda r: r.get("analyse_variation") or {}  # noqa: E731
    val = lambda k: (synth.get(k) or {}).get("valeur")  # noqa: E731

    # ── Certification : règle UNIQUE du module Fuel (lot R1, addendum PO-1 du 17/12/2026) ──
    from fuel_tracking.services.regle_certification import formule, formule_seuil, regle

    st = lambda r: (av(r).get("certification") or {}).get("statut")  # noqa: E731
    cert = [r for r in ge if st(r) == "CERTIFIE"]
    nonc = [r for r in ge if st(r) == "NON_CERTIFIE"]
    neg = [r for r in nonc if (av(r).get("variation_l") or 0) < 0]
    gf = [r for r in nonc if (av(r).get("certification") or {}).get("garde_fou") and (av(r).get("variation_l") or 0) >= 0]
    rest = [r for r in ge if st(r) not in ("CERTIFIE", "NON_CERTIFIE")]
    sans_theo = [r for r in rest if av(r).get("conso_theorique_retenue_l") is None]
    sans_var = [r for r in rest if av(r).get("conso_theorique_retenue_l") is not None]
    # Migration (§ 1.4) : ancien statut (« Alerte App Fuel » : max(50 L ; 5 %) sans garde-fou) publié à côté pendant un mois
    ancien = lambda r: {"Conforme": "CERTIFIE", "En écart": "NON_CERTIFIE", "Variation négative": "NON_CERTIFIE"}.get(  # noqa: E731
        av(r).get("alerte"), "NON_CALCULABLE")
    change = [r for r in ge if ancien(r) != (st(r) or "NON_CALCULABLE")]
    n = len(ge)
    rg = regle(d_to)
    certification = {
        "sites": n, "certifies": len(cert), "pct_certifies": round(100 * len(cert) / n) if n else None,
        "non_certifies": {"total": len(nonc), "ecart": len(nonc) - len(neg) - len(gf), "variation_negative": len(neg),
                          "garde_fou": len(gf)},
        "non_calculables": {"total": len(rest), "sans_theorique": len(sans_theo), "sans_variation": len(sans_var)},
        "certifies_manuellement": None,   # workflow de certification manuelle : lot à venir
        "regle": formule(rg), "regle_version": rg["version"], "regle_auteur": rg.get("auteur"), "regle_du": rg.get("en_vigueur_du"),
        "ancien_statut": {"regle": "Alerte App Fuel : |théorique − variation| ≤ max(50 L ; 5 %), sans garde-fou",
                          "certifies": sum(1 for r in ge if ancien(r) == "CERTIFIE"),
                          "non_certifies": sum(1 for r in ge if ancien(r) == "NON_CERTIFIE"),
                          "changent_de_statut": len(change), "sites_qui_changent": sorted(str(r.get("site_id") or "") for r in change)[:200]},
    }

    # ── Addendum v1.2.1 § 15.3 (T21) : à partir du démarrage de la chaîne, un seul compteur — celui des bilans terrain ──
    try:
        from fuel_tracking.services import certification_terrain as CT
        from fuel_tracking.services import chaine_comptable as CC
        from fuel_tracking.services import moteur_unique as MU

        pm = CC.premier_mois()
        m_plein = d_from.strftime("%Y-%m") if d_from.day == 1 and (d_to + timedelta(days=1)).day == 1 and d_from.month == d_to.month else None
        if pm and m_plein and m_plein >= pm:
            # filtre actif : mêmes compteurs, sur les seuls sites affichés
            sts = CT.statuts_par_site(m_plein, None if enregistrer else [r.get("site_id") for r in ge])
            if sts:
                k = CT.compteurs(m_plein)
                n_c = sum(1 for x in sts.values() if x["certifie"])
                n_nc = sum(1 for x in sts.values() if x["statut"] in CT.NON_CERTIFIES)
                n_neg = sum(1 for x in sts.values() if x["statut"] == CT.VARIATION_NEGATIVE)      # D3 : même compteur que le filtre, la ligne Total et l'export
                par_st: dict = {}
                for x in sts.values():
                    par_st[x["libelle"]] = par_st.get(x["libelle"], 0) + 1
                # A1 : même périmètre que le reste de la vue ; un site sans bilan terrain sur le mois est dit, jamais retiré en silence
                n_s = max(sum(1 for r in ge if not (r.get("moteur") or {}).get("hors_chaine")), len(sts))
                if n_s > len(sts):
                    par_st[MU.AUTRES_STATUTS[MU.SANS_BILAN]] = n_s - len(sts)
                certification.update(certifies=n_c, sites=n_s, sites_bilans_terrain=len(sts),
                                     pct_certifies=round(100 * n_c / n_s),
                                     non_certifies={"total": n_nc, "ecart": n_nc - n_neg, "variation_negative": n_neg, "garde_fou": 0},
                                     non_calculables={"total": n_s - n_c - n_nc, "sans_theorique": 0, "sans_variation": 0}, par_statut=par_st,
                                     bilans_terrain=k["bilans"], source="bilans terrain (règle unique, addendum v1.2.1)")
    except Exception:  # noqa: BLE001 — compteur indisponible : l'ancien reste affiché
        pass

    # ── P1-11 : même périmètre, mêmes compteurs et motifs que les chaînes de stock ──
    from fuel_tracking.services import moteur_unique as MU

    mu = next((r["moteur"]["type"] for r in ge if r.get("moteur")), None)
    perimetre = None
    if mu:
        perimetre = MU.perimetre(rows, d_from, d_to)
        mots: dict = {}
        for r in ge:
            if av(r).get("variation_l") is None and not (r.get("moteur") or {}).get("hors_chaine"):      # A1 : hors chaîne, dit à part
                k_ = MU.motif_court((r.get("moteur") or {}).get("motif"))
                mots[k_] = mots.get(k_, 0) + 1
        mu_ = lambda r: r.get("moteur") or {}  # noqa: E731
        neg = [r for r in ge if MU.variation_negative(mu_(r))]      # D3 : le statut « variation négative », un seul compteur
        ncf = [r for r in ge if mu_(r).get("mesurable") and mu_(r).get("non_certifiable")]     # A2
        mes = [r for r in ge if mu_(r).get("mesurable") and not mu_(r).get("non_certifiable")]
        dans = sum(1 for r in mes if av(r).get("dans_seuil"))      # D1 : le verdict de la règle, jamais recalculé ici
        rg_u, rg_m = formule_seuil(MU.regle_affichee(ge, d_to)), regle(d_to.replace(day=1))      # D11 : la règle du 1er vaut tout le mois
        certification.update(
            type=mu, motifs_nd=[{"motif": k, "sites": x} for k, x in sorted(mots.items(), key=lambda x: -x[1])],
            regle=f"|écart| ≤ {rg_u}, entre deux relevés réels (§ 15.3)", regle_version="v1.2.1", ancien_statut=None,
            regle_auteur=rg_m.get("auteur"), regle_du=rg_m.get("en_vigueur_du"),
            analyse={"mesurables": len(mes), "dans_seuil": dans, "hors_seuil": len(mes) - dans, "non_certifiables": len(ncf),
                     "non_mesurables": sum(1 for r in ge if (r.get("moteur") or {}).get("conso_estimee")), "non_calculables": sum(mots.values())})
        if mu == "ANALYSE":
            certification.update(certifies=None, pct_certifies=None, non_certifies={"total": 0, "ecart": 0, "variation_negative": 0, "garde_fou": 0},
                                 non_calculables={"total": sum(mots.values()), "sans_theorique": 0, "sans_variation": sum(mots.values())}, motif="période intermédiaire : bilans d'analyse, sans certification (§ 5.2). "
                                 "Choisir un mois entier pour la certification.")

    # ── 6 indicateurs ──
    tot, meme = analyse.get("total") or {}, analyse.get("meme_perimetre") or {}
    n_vols = sum(1 for r in ge if (_f((r.get("ravitaillement") or {}).get("vole_l")) or 0) > 0)
    if mu:                                        # à instruire : sites avec une déclaration pas encore validée
        n_vols = sum(1 for r in ge if (mu_(r).get("vols_a_instruire_l") or 0) > 0)
    liv, n_liv = _somme(_f((r.get("ravitaillement") or {}).get(k)) for r in ge for k in ("eydon_l", "carte_total_l", "ajout_l"))
    sites_liv = sum(1 for r in ge if any((_f((r.get("ravitaillement") or {}).get(k)) or 0) > 0 for k in ("eydon_l", "carte_total_l", "ajout_l")))
    if mu:                                        # mêmes chiffres que les lignes Finance : livraisons seules, rajouts dans le bilan matière
        liv = val("estimation_livraison_l")
        sites_liv = sum(1 for r in ge if any((_f((r.get("ravitaillement") or {}).get(k)) or 0) > 0 for k in ("eydon_l", "carte_total_l")))
    courant = {
        "conso_theorique_l": tot.get("conso_theorique_l"), "conso_variation_l": tot.get("variation_l"),
        "mesure_theorique_pct": meme.get("variation_pct_theorique"), "vol_probable_l": val("vol_probable_l"),
        "livraisons_l": liv, "stock_fin_l": val("estimation_stock_fin_l"),
    }
    chaine_fin = (synth.get("estimation_stock_fin_l") or {}).get("chaine")
    mois = d_to.strftime("%Y-%m")
    mois_plein = d_from.day == 1 and (d_to + timedelta(days=1)).day == 1 and d_from.strftime("%Y-%m") == mois
    mois_clos, clos, verrou = _cloture_excel()
    test = {}                                     # recalcul de novembre, montré à part de la clôture
    if mois_clos == mois and mois_plein and enregistrer:
        test = {k: courant[k] for k, v in clos.items() if k in ("conso_variation_l", "livraisons_l") and (verrou or v is not None)}
        courant.update({k: clos[k] for k in test})
    cles_clos = set(test) | {k for k, x in (("stock_fin_l", "estimation_stock_fin_l"), ("vol_probable_l", "vol_probable_l"))
                             if (synth.get(x) or {}).get("chaine") == "comptable"}
    hist = _historique(mois, courant, enregistrer, mois_clos, clos, cles_clos)
    comparable = enregistrer and mois_plein       # l'historique porte sur tout le parc et sur des mois entiers

    def prec(k):
        if not comparable:
            return None
        if k in test:                             # la clôture d'un mois ne se compare qu'à la clôture du mois d'avant
            return val("estimation_conso_prec_l") if k == "conso_variation_l" else None
        if mu and k == "conso_variation_l":       # même règle que l'économie : une somme partielle ne se compare pas à un mois complet
            return None if val("estimation_conso_mois_l") is None else val("estimation_conso_prec_l")
        if hist[k][-2].get("origine"):            # mois précédent = recalcul de novembre : pas d'écart avec un calcul de test
            return None
        return hist[k][-2]["valeur"]

    diff = lambda k: None if courant[k] is None or prec(k) is None else round(courant[k] - prec(k), 1)  # noqa: E731
    indicateurs = [
        {"cle": "conso_theorique_l", "libelle": "Conso théorique estimée", "valeur": courant["conso_theorique_l"], "unite": "L",
         "sites": tot.get("sites_theorique"), "ecart_mois_precedent": diff("conso_theorique_l"),
         "definition": "Σ CPH × temps de marche GE retenu, sites avec une conso théorique."},
        {"cle": "conso_variation_l", "libelle": "Conso par variation de stock", "valeur": courant["conso_variation_l"], "unite": "L",
         "sites": tot.get("sites_variation"), "ecart_mois_precedent": diff("conso_variation_l"), "chaine": "terrain",
         "definition": "Σ (stock début + livré + autres mouvements − pertes − stock fin) entre les dates de relevés."},
        {"cle": "mesure_theorique_pct", "libelle": "Mesuré / théorique, même périmètre", "valeur": courant["mesure_theorique_pct"], "unite": "%",
         "sites": meme.get("sites"), "ecart_l": meme.get("delta_l"),
         "definition": "Variation de stock ÷ conso théorique sur les seuls sites qui ont les deux valeurs."},
        {"cle": "vol_probable_l", "libelle": "Quantité probablement volée", "valeur": courant["vol_probable_l"], "unite": "L",
         "sites": n_vols, "drill": "voles",
         "definition": "Σ quantités volées déclarées dans ENOC (avant qualification par le validateur : addendum v1.1, lot P à venir)."},
        {"cle": "livraisons_l", "libelle": "Livraisons de la période", "valeur": courant["livraisons_l"], "unite": "L",
         "sites": sites_liv, "definition": "EYDON + cartes TOTAL + ajouts (ponctions reçues), ENOC."},
        {"cle": "stock_fin_l", "libelle": "Stock comptable fin de mois" if chaine_fin == "comptable" else "Stock estimé fin de mois",
         "valeur": courant["stock_fin_l"], "unite": "L", "precedent": val("estimation_stock_fin_prec_l"), "chaine": chaine_fin,
         "definition": ("Σ stock comptable au dernier jour du mois (chaîne comptable, même chiffre que l'export Finance)."
                        if chaine_fin == "comptable" else "Σ « Estimation Qté laissée au dernier jour du mois » (bloc ESTIMATION STOCK FUEL).")},
    ]
    if mu:
        a_ = certification["analyse"]
        nd = " ; ".join(f"{x['sites']} site(s) : {x['motif']}" for x in certification["motifs_nd"]) or None      # tous les motifs : leur somme est le total
        mois_ = mu != "ANALYSE"
        textes = {
            "conso_theorique_l": "Σ heures GE retenues × CPH, du premier au dernier jour reçu de la période.",
            "conso_variation_l": "Σ (stock de départ + entrées − pertes qualifiées − stock de fin), site par site : même calcul que le bloc "
                                 f"« Chaînes de stock ». Dont {a_['non_mesurables']} site(s) estimés faute de relevé de fin (conso estimée).",
            "mesure_theorique_pct": "Conso mesurée ÷ conso théorique, sur les seuls sites dont un relevé réel ferme la période. "
                                    "Une fin estimée ne mesure rien.",
            "vol_probable_l": "Σ vols et vidanges déclarés, à instruire tant qu'ils ne sont pas validés.",
            "livraisons_l": "Livraisons ENOC, à leur date de réalisation (les rajouts sont dans le bilan matière).",
            "stock_fin_l": "Σ stock comptable au dernier jour du mois." if mois_ else "Σ stock à la date de fin : relevé, reporté ou projeté.",
        }
        for i in indicateurs:
            i["definition"] = textes.get(i["cle"], i["definition"])
            if i["cle"] == "conso_variation_l":
                i["libelle"], i["chaine"] = ("Conso déclarée (bilan de stock)", "comptable") if mois_ else ("Conso par variation de stock", "analyse")
                i["motif_nd"], i["sites_nd"] = nd, a_["non_calculables"]
            elif i["cle"] == "stock_fin_l" and not mois_:
                i["libelle"], i["chaine"] = f"Stock au {d_to:%d/%m}", "analyse"
            elif i["cle"] == "vol_probable_l" and (synth.get("vol_probable_l") or {}).get("motif_nd"):
                i["motif_nd"] = synth["vol_probable_l"]["motif_nd"]
            if i["valeur"] is None and not i.get("motif_nd"):
                i["motif_nd"] = nd or "aucune donnée sur la période"
                i["sites_nd"] = a_["non_calculables"] or n
    for i in indicateurs:
        i["historique"] = hist[i["cle"]]
    if mois_clos == mois:                         # P1-1 : ne jamais confondre les deux novembre
        for i in indicateurs:
            if i["cle"] in test:
                i.update(origine="cloture", calcul_test_l=test[i["cle"]], calcul_test_libelle=CALCUL_TEST, sites=None, chaine="comptable",
                         definition=f"Chiffre de la clôture de {mois}, reçu par la Finance, verrouillé. En dessous : {CALCUL_TEST}, le recalcul "
                                    "du même mois par EnerTrack, qui ne remplace jamais la clôture.")
                if i["cle"] == "conso_variation_l":
                    i["libelle"] = "Conso du mois, clôture reçue par la Finance"
                if i["valeur"] is None:
                    i["motif_nd"] = f"chiffre absent de la clôture de {mois} importée"
            elif i["cle"] == "vol_probable_l" and enregistrer and mois_plein and (verrou or clos.get("vol_probable_l") is not None):
                i.update(origine="cloture", sites=None, definition=f"Chiffre de la clôture de {mois}, reçu par la Finance, verrouillé.")
            elif i["cle"] == "stock_fin_l" and mois_plein and chaine_fin == "comptable":     # stock figé de la clôture, même avec un filtre
                i["origine"] = "cloture"
            else:
                i.update(origine="calcul_test", calcul_test_libelle=CALCUL_TEST)

    # ── Bilan matière ──
    ini, livree, autre, fin = val("stock_initial_l"), val("livree_l"), val("autre_l"), val("stock_final_l")
    sorties = None if None in (ini, fin) else round(ini + (livree or 0) + (autre or 0) - fin, 1)
    bilan = {
        "sites_factures": val("nb_sites"), "sites_ge": val("nb_sites_ge"), "conso_moyenne_jour_l": val("conso_moyenne_jour_l"),
        "lignes": [
            {"cle": "stock_initial_l", "libelle": "Stock aux relevés de début", "signe": "", "valeur": ini},
            {"cle": "livree_l", "libelle": "Livré entre les relevés", "signe": "+", "valeur": livree},
            {"cle": "autre_l", "libelle": "Autres mouvements", "signe": "+", "valeur": autre},
            {"cle": "appoint_initial_l", "libelle": "Stock d'appoint", "signe": "+", "valeur": val("appoint_initial_l")},
            {"cle": "stock_final_l", "libelle": "Stock aux relevés de fin", "signe": "−", "valeur": fin},
            {"cle": "sorties_l", "libelle": "Sorties de cuve", "signe": "=", "valeur": sorties, "total": True},
            {"cle": "perdue_l", "libelle": "Vols et vidanges ENOC (avant qualification)", "signe": "−", "valeur": val("perdue_l")},
            {"cle": "conso_releves_l", "libelle": "Consommé (variation, sites complets)", "signe": "=", "valeur": val("conso_releves_l"), "total": True},
            {"cle": "check_l", "libelle": "Écart résiduel (CHECK)", "signe": "", "valeur": val("check_l"), "controle": True},
        ],
        "chaine": "terrain",
        "note": ("Chaîne terrain : stocks aux dates des relevés, pas au 1er ni au dernier jour du mois (ceux-là sont dans les lignes "
                 "Finance, chaîne comptable). Commandes Aktivco du mois suivant (et non livrées) : non disponibles. Les vols et vidanges ENOC sont encore déduits "
                 "tels quels : l'addendum v1.1 les remplacera par les pertes qualifiées par le validateur et l'écart non expliqué (lot P)."),
    }

    if mu:
        bilan["chaine"] = "comptable" if mu != "ANALYSE" else "analyse"
        bilan["note"] = ("Même calcul que les chaînes de stock. Seules les pertes validées sont déduites ; un vol déclaré reste à instruire."
                         + (" Stock de départ : celui envoyé à la Finance." if mu != "ANALYSE" else " Période d'analyse : jamais envoyée à la Finance."))
        # C3 : mêmes postes et même ordre que la carte de la chaîne comptable et l'export Finance, sur les sites calculés
        ap = (synth.get("stock_initial_l") or {}).get("a_part") or {}
        bilan["lignes"] = [
            {"cle": "stock_initial_l", "libelle": f"Stock au {d_from:%d/%m}", "signe": "", "valeur": ini},
            {"cle": "livree_l", "libelle": "Livré", "signe": "+", "valeur": livree},
            {"cle": "autre_l", "libelle": "Rajouts − retraits", "signe": "+", "valeur": autre},
            *([{"cle": "regularisation_livraisons_l", "libelle": "Régularisation des livraisons N−1", "signe": "+",
                "valeur": val("regularisation_livraisons_l")}] if mu != "ANALYSE" else []),
            {"cle": "perdue_l", "libelle": "Pertes qualifiées", "signe": "−", "valeur": val("perdue_l")},
            *([{"cle": "pertes_regularisees_l", "libelle": "Pertes régularisées N−1", "signe": "−", "valeur": val("pertes_regularisees_l")},
               {"cle": "ecart_inventaire_l", "libelle": "Écart d'inventaire", "signe": "−", "valeur": val("ecart_inventaire_l")}] if mu != "ANALYSE" else []),
            {"cle": "stock_final_l", "libelle": f"Stock au {d_to:%d/%m}", "signe": "−", "valeur": fin},
            {"cle": "conso_releves_l", "libelle": "Consommé", "signe": "=", "valeur": val("conso_releves_l"), "total": True},
            {"cle": "check_l", "libelle": "Écart résiduel (CHECK)", "signe": "", "valeur": val("check_l"), "controle": True},
        ]
        bilan["sites_calcules"] = val("sites_bilan")
        if ap.get("sites"):
            bilan["a_part"] = {**ap, "libelle": f"À part, hors bilan : {ap['sites']} site(s) non calculable(s)"}

    if mois_clos == mois:
        bilan["calcul_test_libelle"] = CALCUL_TEST
        bilan["note"] = (f"{CALCUL_TEST} : recalcul du mois par EnerTrack, pour information. La clôture de {mois} reçue par la Finance est dans la "
                         "vue Direction. " + bilan["note"])

    # ── Qualité des données ──
    et = lambda r: r.get("estimation_theorique") or {}  # noqa: E731
    q = lambda lib, k, extra=None: {"libelle": lib, "sites": k, "total": n, "pct": round(100 * k / n) if n else None, **(extra or {})}  # noqa: E731
    qualite = [
        q("Temps de marche disponible", sum(1 for r in ge if et(r).get("tm_retenu_h") is not None)),
        q("Puissance retenue disponible", sum(1 for r in ge if et(r).get("p_retenue_kw") is not None)),
        q("Conso théorique calculée", sum(1 for r in ge if av(r).get("conso_theorique_retenue_l") is not None)),
        q("Variation de stock calculable", sum(1 for r in ge if av(r).get("variation_l") is not None)),
        {"libelle": "Variation négative (livraison absente d'ENOC ?)", "sites": len(neg), "total": n, "pct": None, "drill": "negatives"},
    ]

    # ── Bandeau de clôture ──
    # moteur unique : une fin estimée n'est pas un relevé (P1-14)
    releves = sum(1 for r in ge if (r.get("stock_final_sources") or {}).get("retenue_l") is not None
                  and not (r.get("moteur") or {}).get("conso_estimee"))
    n_p = perimetre["sites"] if perimetre else n       # A1 : même dénominateur partout
    cloture = [
        {"cle": "releves", "libelle": "J+1 · Relevés de stock", "detail": f"{releves} / {n_p} sites relevés", "etat": "fait" if n_p and releves == n_p else "en_cours"},
        {"cle": "validation", "libelle": "Validation Energy Desk",
         "detail": ("période intermédiaire : pas de certification" if certification["certifies"] is None else
                    f"{certification['certifies']} certifiés · {certification['non_certifies']['total']} non certifiés"), "etat": "en_cours"},
        {"cle": "envoi", "libelle": f"J+{_jours_gel()} · Envoi Finance", "detail": "envoi et gel du mois : vue Direction", "etat": "a_venir"},
        {"cle": "erp", "libelle": "Export ERP", "detail": "stock valorisé : prix du litre non disponible", "etat": "a_venir"},
    ]
    return {"mois": mois, "periode": [d_from.isoformat(), d_to.isoformat()], "cloture": cloture, "indicateurs": indicateurs,
            "certification": certification, "bilan": bilan, "qualite": qualite, "perimetre": perimetre,
            "sites_boostes": {"sites": len(rows) - n, "note": "Sites sans GE fixe boostés : hors de ces compteurs (addendum v1.1)."}}


def _jours_gel() -> int:
    from fuel_tracking.services.cloture_mois import jours_gel

    return jours_gel()

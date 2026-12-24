"""Toute période sélectionnée (addendum v1.2.1 § 5, lot S6, tests T15 à T18).

* Un mois plein : les deux chaînes du mois (chaine_comptable.resume, certification_terrain) : seul cas exporté.
* Plusieurs mois pleins consécutifs (§ 5.1) : addition des lignes Finance mensuelles, **sans aucun recalcul** ; un mois
  non envoyé est « PROVISOIRE » ; chaîne terrain = liste des bilans mesurés qui touchent la période, avec trois totaux.
* Toute autre période [D1 ; D2] (§ 5.2) : bilan d'analyse, jamais certifié, jamais exporté, jamais enregistré.
  Début = dernière borne terrain certifiée ≤ D1 (ou la borne de démarrage), reportée à D1 (« CERTIFIÉ REPORTÉ (n j) ») ;
  fin = recherche du § 3.1 avec J = D2 parmi les données postérieures à D1, reportée à D2 ; sans donnée : « ESTIMÉ ».
  Sans borne antérieure : NON CALCULABLE avec son motif (plus jamais « 0 bilan »)."""
from __future__ import annotations

from datetime import date, timedelta

from fuel_tracking.services import chaines_stock as cs

MOIS, MOIS_MULTIPLES, ANALYSE = "MOIS", "MOIS_MULTIPLES", "ANALYSE"
CERTIFIE_REPORTE, ESTIME = "CERTIFIE_REPORTE", "ESTIME"
PROVISOIRE = "PROVISOIRE"


def _cc():
    from fuel_tracking.services import chaine_comptable as CC

    return CC


def type_periode(d1: date, d2: date) -> tuple[str, list[str]]:
    """(type, mois couverts). Mois pleins = du 1er d'un mois au dernier jour d'un mois (T18 : 15/11 → 31/12 = analyse)."""
    if d2 < d1:
        raise ValueError("début après la fin")
    plein = d1.day == 1 and (d2 + timedelta(days=1)).day == 1
    if not plein:
        return ANALYSE, []
    mois, a, m = [], d1.year, d1.month
    while (a, m) <= (d2.year, d2.month):
        mois.append(f"{a}-{m:02d}")
        a, m = cs.mois_suivant(a, m)
    return (MOIS if len(mois) == 1 else MOIS_MULTIPLES), mois


# ── § 5.1 : plusieurs mois pleins ───────────────────────────────────────────────────────────────────────────────────────
SOMMES = ("livraisons_l", "rajouts_retraits_l", "pertes_l", "pertes_regularisees_l", "pertes_sites_solaires_l", "conso_courante_l",
          "regularisation_cloture_l", "reclassement_l", "conso_declaree_l")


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
    n = {"certifies": 0, "a_qualifier": 0, "ouverts": 0, "autres": 0}
    var_cert, ecarts = 0.0, 0.0
    liste = []
    for b in qs:
        st = CT.statut_effectif(b)
        if st in CT.CERTIFIES:
            n["certifies"] += 1
            var_cert += float(b.variation_retenue_l or 0)
        elif st == cs.A_QUALIFIER:
            n["a_qualifier"] += 1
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
def _borne_certifiee(site_id: str, d1: date, dem, bilans) -> cs.Borne | None:
    """Dernière borne terrain certifiée au plus tard D1 : bornes des bilans certifiés, ou la borne de démarrage (CK/CE)."""
    from fuel_tracking.services import certification_terrain as CT

    cands = []
    if dem is not None and dem.date_releve <= d1:
        cands.append(cs.Borne(dem.date_releve, float(dem.stock_releve_l), "CLOTURE_NOV", "colonne CK"))
    for b in bilans:
        if CT.statut_effectif(b) not in CT.CERTIFIES:
            continue
        if b.debut_jour <= d1:
            cands.append(cs.Borne(b.debut_jour, float(b.debut_stock_l), b.debut_source, b.debut_ref))
        if b.fin_jour and b.fin_jour <= d1 and b.fin_stock_l is not None:
            cands.append(cs.Borne(b.fin_jour, float(b.fin_stock_l), b.fin_source, b.fin_ref))
    return max(cands, key=lambda x: x.jour, default=None)


def _reporter(borne: cs.Borne, cible: date, ctx: cs.Contexte, au: date) -> dict:
    """Stock à `cible` depuis une borne réelle : en avant (entrées − pertes − conso estimée) ou en arrière (+ conso − entrées)."""
    if borne.jour == cible:
        return {"valeur_l": borne.stock_l, "jours": 0, "methode": None, "phrase": f"{borne.libelle}"}
    if borne.jour < cible:
        a, b, sens = borne.jour, cible, 1
    else:
        a, b, sens = cible, borne.jour, -1
    ce = cs.conso_estimee(a, b, ctx)
    if ce["litres"] is None:
        return {"valeur_l": None, "jours": (cible - borne.jour).days, "methode": 4,
                "phrase": f"{borne.libelle} : conso non estimable entre le {a:%d/%m} et le {b:%d/%m}"}
    e, p = ctx.entrees(a, b), ctx.pertes(a, b, au)
    v = borne.stock_l + sens * (e - p - ce["litres"])
    n = (cible - borne.jour).days
    phrase = (f"{borne.libelle} {'+' if sens > 0 else '−'} {cs._fmt(e)} d'entrées {'−' if sens > 0 else '+'} {cs._fmt(p)} de pertes "
              f"{'−' if sens > 0 else '+'} {cs._fmt(ce['litres'])} de conso estimée ({ce['libelle']}, {abs(n)} j) = {cs._fmt(v)} au {cible:%d/%m/%Y}")
    return {"valeur_l": v, "jours": n, "methode": ce["methode"], "phrase": phrase}


def analyse(d1: date, d2: date, site_ids: set[str] | None = None, page: int = 1, limite: int = 50,
            au: date | None = None) -> dict:
    """Bilans d'analyse § 5.2 sur une page de sites (données ENOC lues pour ces sites seulement) ; compteurs sur tous."""
    from django.utils import timezone

    from fuel_tracking.models import BilanTerrain, DemarrageChaineStock as Dem

    CC = _cc()
    au = au or timezone.localdate()
    dems = {d.site_id: d for d in Dem.objects.all() if site_ids is None or d.site_id in site_ids}
    bt: dict[str, list] = {}
    for b in BilanTerrain.objects.filter(site_id__in=list(dems), debut_jour__lte=d1).order_by("site_id", "debut_jour"):
        bt.setdefault(b.site_id, []).append(b)
    departs = {sid: _borne_certifiee(sid, d1, dem, bt.get(sid, [])) for sid, dem in dems.items() if not CC.sans_cuve(dem)}
    sans_cuve = sorted(sid for sid, dem in dems.items() if CC.sans_cuve(dem))
    calculables = sorted(s for s, b in departs.items() if b is not None)
    non_calc = sorted(s for s, b in departs.items() if b is None)
    ordre = calculables + non_calc
    lo = (max(page, 1) - 1) * limite
    page_sites = ordre[lo:lo + limite]
    lignes = []
    actifs = {s for s in page_sites if departs.get(s) is not None}
    if actifs:
        t0 = min(departs[s].jour for s in actifs)
        hi = min(d2 + timedelta(days=cs.FENETRE_APRES_J), au)
        donnees = CC._donnees_terrain(actifs, d1, hi)
        mvts = CC._mouvements(actifs, t0, max(hi, d2))
        th = CC._th(actifs, t0, min(hi, au - timedelta(days=1)))
        caps = CC._capacites(actifs)
    for sid in page_sites:
        dem, dep = dems[sid], departs.get(sid)
        base = {"site_id": sid, "site_name": dem.site_name, "region": dem.region, "certifiable": False, "exporte": False}
        if dep is None:
            lignes.append({**base, "statut": cs.NON_CALCULABLE, "libelle": "NON CALCULABLE",
                           "motif": f"aucun stock certifié avant le {d1:%d/%m/%Y}"})
            continue
        mv = [m for m, _pk, valide in mvts.get(sid, []) if m.nature not in cs.PERTES or valide]
        mv = [cs.Mouvement(m.jour, m.litres, m.nature, qualifie_le=m.jour if m.nature in cs.PERTES else None, ref=m.ref) for m in mv]
        ctx = cs.Contexte(mouvements=mv, th=th.get(sid), capacite_l=caps.get(sid))
        deb = _reporter(dep, d1, ctx, au)
        fin_b, refus = cs.choisir_fin([d for d in donnees.get(sid, []) if d.jour > d1], d1, d2, ctx.capacite_l)
        if fin_b is not None:
            fin = _reporter(fin_b, d2, ctx, au)
            st_fin = cs.RELEVE if fin_b.jour == d2 else (cs.RELEVE_REPORTE if fin_b.jour > d2 else cs.ESTIME_PROJETE)
        else:
            fin = _reporter(dep, d2, ctx, au)
            st_fin = ESTIME
        e, p = ctx.entrees(d1, d2), ctx.pertes(d1, d2, au)
        conso = None if deb["valeur_l"] is None or fin["valeur_l"] is None else deb["valeur_l"] + e - p - fin["valeur_l"]
        n = deb["jours"]
        lignes.append({**base, "statut": "ANALYSE",
                       "debut": {"jour": d1.isoformat(), "stock_l": cs._r(deb["valeur_l"]), "borne": dep.libelle,
                                 "statut": CERTIFIE_REPORTE if n else cs.CERTIFIE,
                                 "libelle": f"CERTIFIÉ REPORTÉ ({n} j)" if n else "CERTIFIÉ", "phrase": deb["phrase"]},
                       "fin": {"jour": d2.isoformat(), "stock_l": cs._r(fin["valeur_l"]), "statut": st_fin,
                               "libelle": {cs.RELEVE: "RELEVÉ", cs.RELEVE_REPORTE: f"RELEVÉ REPORTÉ ({fin['jours']} j)",
                                           cs.ESTIME_PROJETE: f"RELEVÉ REPORTÉ ({fin['jours']} j)", ESTIME: "ESTIMÉ"}[st_fin],
                               "phrase": fin["phrase"],
                               "donnees_refusees": [{**x, "jour": x["jour"].isoformat()} for x in refus]},
                       "entrees_l": cs._r(e), "pertes_l": cs._r(p), "conso_l": cs._r(conso),
                       "conso_theorique_l": cs._r(ctx.th_periode(d1, d2))})
    return {"type": ANALYSE, "debut": d1.isoformat(), "fin": d2.isoformat(),
            "compteurs": {"sites": len(dems), "analyses": len(calculables), "non_calculables": len(non_calc), "sans_cuve": len(sans_cuve)},
            "page": page, "limite": limite, "total": len(ordre), "lignes": lignes,
            "note": "Bilan d'analyse (§ 5.2) : jamais certifié, jamais envoyé à la Finance, jamais enregistré."}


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

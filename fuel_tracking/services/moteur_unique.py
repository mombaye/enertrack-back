"""Un seul moteur de calcul sur toute la page Suivi Conso (P1-11, demande du Fuel Manager du 28/12/2026).

Pour toute période qui se termine après le mois de démarrage (novembre 2026), les indicateurs du haut, le bilan matière, la
certification, la synthèse, l'inventaire et le tableau Finance lisent le MÊME calcul, site par site :
* mois entier(s) de la chaîne : lignes Finance (§ 4) et certification des bilans terrain (§ 3) ;
* toute autre période : bilan d'analyse (§ 5.2, `periode_chaines.analyser`), jamais certifié.

L'ancienne règle (« relevés de la veille du début et du dernier jour, sinon n.d. ») n'est plus utilisée que pour les mois
antérieurs et pour novembre 2026, où elle s'affiche comme « Calcul EnerTrack (test) » à côté du mois clôturé.
Aucune valeur n'est inventée : un site sans valeur garde son motif."""
from __future__ import annotations

import hashlib
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, timedelta

from fuel_tracking.services import chaines_stock as cs

logger = logging.getLogger(__name__)
CACHE = "fuel-moteur-unique-v10:"
TTL = 6 * 3600
REGULARISEE = "régularisée"          # statut d'une perte validée après l'envoi de son mois (chaine_comptable)
SOURCE_THEO = "Chaînes de stock (heures GE × CPH)"
_SUSPENDU: ContextVar[bool] = ContextVar("fuel_moteur_unique_suspendu", default=False)


@contextmanager
def sans_moteur():
    """Tableau enrichi sans le moteur unique : utilisé par le moteur lui-même pour lire la conso théorique de l'écran."""
    t = _SUSPENDU.set(True)
    try:
        yield
    finally:
        _SUSPENDU.reset(t)


def concerne(d2: date | None) -> bool:
    """La période relève du moteur unique si elle finit après le mois de démarrage de la chaîne."""
    from fuel_tracking.services import chaine_comptable as CC

    if d2 is None:
        return False
    try:
        dem = CC.mois_demarrage()
    except Exception:  # noqa: BLE001 — table absente
        return False
    return bool(dem) and d2 > cs.dernier_jour(*CC._am(dem))


def _version() -> str:
    from django.db.models import Count, Max

    from fuel_tracking.models import BilanTerrain, DemarrageChaineStock as Dem, FuelEnocQualifiedMovement as EQ, FuelMovement as MV
    from fuel_tracking.services.chaine_comptable import version_ecran
    from fuel_tracking.views_comparison import _data_version

    x = [_data_version(), version_ecran(), EQ.objects.aggregate(n=Count("id"), m=Max("updated_at")),
         MV.objects.filter(movement_type__in=("THEFT", "DRAIN")).aggregate(n=Count("id"), m=Max("updated_at")),
         BilanTerrain.objects.aggregate(n=Count("id"), m=Max("calcule_le")), BilanTerrain.objects.aggregate(d=Max("decision_le")),
         Dem.objects.aggregate(n=Count("id"), m=Max("mis_a_jour_le"))]
    return repr(x)


def calcul(d1: date, d2: date, au: date | None = None) -> dict:
    """{"type", "mois", "sites": {site: valeurs}, "sans_cuve": [...]}, en cache tant que les données ne changent pas."""
    from django.core.cache import cache
    from django.utils import timezone

    au = au or timezone.localdate()
    cle = CACHE + hashlib.sha1(repr((d1, d2, au, _version())).encode()).hexdigest()
    try:
        hit = cache.get(cle)
    except Exception:  # noqa: BLE001 — cache en panne : calcul direct
        hit = None
    if hit is not None:
        return hit
    out = _calculer(d1, d2, au)
    try:
        cache.set(cle, out, TTL)
    except Exception:  # noqa: BLE001
        pass
    return out


def _calculer(d1: date, d2: date, au: date) -> dict:
    from fuel_tracking.services import chaine_comptable as CC
    from fuel_tracking.services import periode_chaines as PC

    t, mois = PC.type_periode(d1, d2)
    pm = CC.premier_mois()
    if t != PC.ANALYSE and pm and mois[0] >= pm:
        return _mois_entiers(t, mois, d1, d2)
    dems, departs, motifs, sans_cuve, bt = PC._plan(d1, d2, None)
    vals = PC.analyser(d1, d2, departs, dems, bt, au)
    for s, m in motifs.items():
        vals[s] = {"statut": cs.NON_CALCULABLE, "motif": m}
    for s, v in vals.items():
        v.update(site_name=dems[s].site_name, region=dems[s].region)
    return {"type": PC.ANALYSE, "mois": [], "sites": vals, "sans_cuve": sans_cuve}


def _mois_entiers(t: str, mois: list[str], d1: date, d2: date) -> dict:
    """Mois entier(s) : lignes Finance (stock au 1er figé, flux, conso déclarée, stock au dernier jour) + certification terrain."""
    from fuel_tracking.services import certification_terrain as CT
    from fuel_tracking.services import chaine_comptable as CC

    par: dict[str, list[dict]] = {}
    mvts: dict[str, list[dict]] = {}
    for m in mois:
        ls = CC.resume(m)["lignes"]
        if not ls and CC.mois_calculable(m)[0]:
            ls = CC.calculer_mois(m, persister=False)["lignes"]   # calcul de la nuit pas encore passé
        for x in ls:
            par.setdefault(x["site_id"], []).append(x)
            # la ligne d'un mois garde les mouvements jusqu'à J+5, repris par celle du mois suivant : chacun n'est compté que dans son mois
            mvts.setdefault(x["site_id"], []).extend(y for y in x.get("mouvements") or [] if y["jour"][:7] == m or y["jour"][:7] not in mois
                                                     or str(y["statut"]).startswith(REGULARISEE))
    certs = [CT.statuts_par_site(m) for m in mois]
    prec_l = _conso_mois_precedent(mois[0]) if len(mois) == 1 else {}
    vals, sans_cuve = {}, []
    for s, ls in par.items():
        a, z = ls[0], ls[-1]
        if z.get("statut_stock") == cs.PAS_DE_BILAN:
            sans_cuve.append(s)
            continue
        som = lambda k: None if len(ls) < len(mois) or any(x.get(k) is None for x in ls) else round(sum(x[k] for x in ls), 3)  # noqa: E731
        mv = mvts[s]
        # une perte régularisée est déjà dans `pertes_regularisees_l`, même quand sa date tombe dans la période
        dans = [m for m in mv if d1.isoformat() <= m["jour"] <= d2.isoformat() and m["statut"] != "déclarée en novembre"
                and not str(m["statut"]).startswith(REGULARISEE)]
        lit = lambda n: round(sum(abs(m["litres"]) for m in dans if m["nature"] == n), 3)  # noqa: E731
        cert = [c.get(s) for c in certs]
        st = next((c["statut"] for c in cert if c and not c["certifie"]), None) or (cert[-1] or {}).get("statut") if all(cert) else None
        conso, theo, fin = som("conso_declaree_l"), som("conso_theorique_mois_l"), z.get("stock_fin_l")
        estime = z.get("statut_stock") == cs.ESTIME_PROJETE and not (z.get("passage") or {}).get("bilans")
        ferme = st in CT.CERTIFIES or st in (cs.A_QUALIFIER, cs.A_VALIDER_RESERVE, CT.NON_CERTIFIE, CT.A_RECERTIFIER, cs.NON_CERTIFIABLE)
        if len(mois) > 1 and (cert[-1] or {}).get("statut") == cs.PERIODE_OUVERTE:
            ferme = False                    # le dernier mois finit sur une estimation : rien n'est mesuré jusqu'à la fin de la période
        v = {"statut": "MOIS" if conso is not None else cs.NON_CALCULABLE, "site_name": z.get("site_name"), "region": z.get("region"),
             "debut": {"jour": d1.isoformat(), "stock_l": a.get("stock_debut_l"), "libelle": "STOCK FIGÉ AU 1ER", "statut": "FIGE",
                       "phrase": "stock comptable figé du mois précédent, reçu par la Finance"},
             "fin": {"jour": d2.isoformat(), "stock_l": fin, "libelle": z.get("libelle_statut"), "statut": z.get("statut_stock"),
                     "confiance": z.get("confiance"), "phrase": z.get("phrase"), "source": "chaîne comptable"},
             "livraisons_l": som("livraisons_l"), "rajouts_l": lit(cs.RAJOUT), "retraits_l": lit(cs.RETRAIT),
             "vols_l": lit(cs.VOL), "vidanges_l": lit(cs.VIDANGE), "pertes_l": som("pertes_l"),
             "pertes_regularisees_l": som("pertes_regularisees_l"), "ecart_inventaire_l": som("ecart_inventaire_l"),
             "regularisation_livraisons_l": som("regularisation_livraisons_l"), "conso_l": conso, "conso_theorique_l": theo,
             "conso_theorique_methode": z.get("conso_theorique_methode"), "conso_estimee": estime and not ferme,
             "mesurable": ferme and conso is not None and theo is not None, "certification": st,
             "certification_libelle": CT.LIBELLES.get(st, st), "certifie": st in CT.CERTIFIES, "alertes": z.get("alertes") or [],
             "bilan_terrain": next((c["bilan"] for c in cert if c and c["statut"] == st and c.get("bilan")), None),
             "livraison_non_confirmee": any(x.get("livraison_non_confirmee") for x in ls), "mouvements": mv, "motif": None,
             "conso_prec_l": prec_l.get(s), "regularisation_cloture_l": som("regularisation_cloture_l"),
             "non_certifiable": "borne ou livraison estimée" if st == cs.NON_CERTIFIABLE else None, "conso_negative_l": z.get("conso_negative_l"),
             "cuve_vide": bool(z.get("cuve_vide")), "releve_a_faire": bool(z.get("releve_a_faire")), "hors_ge": bool(z.get("hors_ge"))}
        if conso is None:
            v["motif"] = z.get("phrase") or "stock au dernier jour non calculable"
        elif theo is None and not v["conso_estimee"]:
            v["motif"] = "conso théorique absente sur tout ou partie de la période : écart non calculable"
        elif not ferme:
            # relevé de fin reçu, mais pas de conso théorique : la cause est celle du bilan, la période n'est plus ouverte
            v["motif"] = (st == cs.NON_CALCULABLE and next((c["motif"] for c in cert if c and c["statut"] == st and c["motif"]), None)) or (
                "période ouverte : conso estimée, non certifiable, écart non mesurable")
        # L'écart mesure le mois : une régularisation d'un mois déjà envoyé est dans la conso déclarée, jamais dans l'écart
        v["conso_comparee_l"] = conso
        if conso is not None:
            hors = _part_anterieure(ls, d1)
            if hors is not None:
                v["conso_comparee_l"] = round(conso - hors, 3)
            elif v["mesurable"]:
                v["mesurable"] = False
                v["motif"] = f"part de la régularisation antérieure au {d1:%d/%m/%Y} inconnue : écart non calculable sur ces mois, à lire mois par mois"
        v["ecart_l"] = round(v["conso_comparee_l"] - theo, 3) if v["mesurable"] else None
        vals[s] = v
    return {"type": t, "mois": mois, "sites": vals, "sans_cuve": sorted(sans_cuve)}


def _part_anterieure(ls: list[dict], d1: date) -> float | None:
    """Litres de la conso déclarée qui concernent un jour AVANT la période : jamais dans l'écart. Une régularisation sur un mois de la
    période (décembre régularisé en janvier, vue décembre-janvier) y reste. None : part inconnue (bilan terrain ouvert depuis avant la
    période et fermé dans un mois suivant : sa régularisation mêle les deux)."""
    a, suite = ls[0], ls[1:]
    if a.get("conso_courante_l") is None:
        return 0.0
    if a.get("stock_recalcule_prec_l") is None and any(abs(x.get("regularisation_cloture_l") or 0) > 0.5 for x in suite):
        return None
    hors, veille = a["conso_declaree_l"] - a["conso_courante_l"], (d1 - timedelta(days=1)).isoformat()
    refs = {e["ref"]: e["jour"] for x in ls for e in x.get("entrees_comptees") or []}
    # bilan à cheval sur le début de la période : son stock de la veille est un prorata. Un mouvement de ce bilan corrigé après l'envoi
    # change ce prorata : la part d'avant la période, figée à l'envoi, n'est plus connue
    cheval = [b for b in (a.get("passage") or {}).get("bilans") or [] if b["debut"] < veille < b["fin"]]
    if cheval:
        jours = [c.get("jour") or refs.get(c["ref"]) for x in suite for c in x.get("corrections_livraisons") or []]
        jours += [m["jour"] for x in suite for m in x.get("mouvements") or [] if str(m["statut"]).startswith(REGULARISEE)]
        if any(j is None or b["debut"] < j <= b["fin"] for j in jours for b in cheval):
            return None
    for x in suite:
        # livraison annulée après coup : sans date, elle est de la période si un de ses mois l'avait comptée
        hors += sum(c["litres"] for c in x.get("corrections_livraisons") or [] if (c["jour"] <= veille if c.get("jour") else c["ref"] not in refs))
        hors -= sum(abs(m["litres"]) for m in x.get("mouvements") or [] if str(m["statut"]).startswith(REGULARISEE) and m["jour"] <= veille)
    return hors


def _conso_mois_precedent(mois: str) -> dict[str, float]:
    """Conso du mois précédent par site : clôture de novembre (colonne FB) pour le premier mois, chaîne comptable ensuite."""
    from fuel_tracking.models import DemarrageChaineStock as Dem, LigneFinanceSite as L
    from fuel_tracking.services import chaine_comptable as CC

    p = CC._mois(*cs.mois_precedent(*CC._am(mois)))
    qs = (Dem.objects.filter(mois_cloture=p).values_list("site_id", "conso_finance_l") if p == CC.mois_demarrage()
          else L.objects.filter(mois=p).values_list("site_id", "conso_declaree_l"))
    return {s: float(v) for s, v in qs if v is not None}


def motif_court(motif: str | None) -> str:
    """Motif regroupé (sans les valeurs propres au site), pour compter les sites par cause."""
    m = motif or "motif non précisé"
    for cle, lib in (("conso négative", "conso négative : livraison manquante ou relevé faux à corriger"),
                     ("sans GE ni cuve (S5)", "livraison sur un site sans GE ni cuve (S5)"),
                     ("alors que le site a reçu", "conso non estimable : 0 L/j sur un site ravitaillé, relevé à faire"),
                     ("voit le GE tourner", "conso non estimable : GE en marche mais 0 L calculé (CPH ou heures à vérifier)"),
                     ("non estimable", "conso non estimable (ni théorique, ni CPH, ni taux d'un bilan mesuré)"), ("relevé de départ du", "relevé de départ après la période"),
                     ("non figé", "stock au 1er non figé (site absent de la clôture de novembre)"), ("aucun relevé réel", "aucun relevé réel")):
        if cle in m:
            return lib
    return m if len(m) < 80 else m[:77] + "…"


def totaux(vals) -> dict:
    vals = list(vals)

    def som(k, items=vals):
        v = [x[k] for x in items if x.get(k) is not None]
        return (round(sum(v), 1) if v else None), len(v)

    mes = [x for x in vals if x.get("conso_l") is not None and not x.get("conso_estimee")]
    est = [x for x in vals if x.get("conso_l") is not None and x.get("conso_estimee")]
    ecarts = [x for x in vals if x.get("mesurable") and x.get("ecart_l") is not None and not x.get("non_certifiable")]
    dans = sum(1 for x in ecarts if abs(x["ecart_l"]) <= max(cs.SEUIL_FIXE_L, cs.SEUIL_PCT / 100 * abs(x.get("conso_theorique_l") or 0)))
    return {"conso_l": som("conso_l")[0], "sites_conso": som("conso_l")[1], "conso_mesuree_l": som("conso_l", mes)[0], "sites_mesures": len(mes),
            "conso_estimee_l": som("conso_l", est)[0], "sites_estimes": len(est), "conso_theorique_l": som("conso_theorique_l")[0],
            "ecart_l": som("ecart_l", ecarts)[0], "sites_ecart": len(ecarts), "sites_dans_seuil": dans, "sites_hors_seuil": len(ecarts) - dans,
            "sites_non_certifiables": sum(1 for x in vals if x.get("mesurable") and x.get("non_certifiable")),
            "non_calculables": sum(1 for x in vals if x.get("conso_l") is None)}


def perimetre(rows: list[dict], d1: date, d2: date) -> dict:
    """Un seul périmètre par période, avec le détail des exclusions (écrans à aligner)."""
    r = calcul(d1, d2)
    vals, sc = r["sites"], set(r["sans_cuve"])
    ids = [str(x.get("site_id") or "").upper() for x in rows if not x.get("boost")]
    calc = [s for s in ids if s in vals and vals[s].get("conso_l") is not None]
    motifs: dict[str, list[str]] = {}
    for s in ids:
        if s in vals and vals[s].get("conso_l") is None:
            k = motif_court(vals[s].get("motif"))
        elif s not in vals:
            k = "sans cuve (clôture de novembre)" if s in sc else "absent de la clôture de novembre (import S5)"
        else:
            continue
        motifs.setdefault(k, []).append(s)
    hors = sum(1 for x in rows if x.get("hors_tableau"))
    return {"sites": len(ids), "calcules": len(calc), "exclus": [{"motif": k, "sites": len(l_), "ids": sorted(l_)[:20]} for k, l_ in sorted(motifs.items(), key=lambda x: -len(x[1]))],
            "hors_tableau": hors, "hors_tableau_note": "sites ajoutés depuis la clôture de novembre (GE mobiles, sites boostés ou sortis du parc) : "
                                                       "comptés dans les totaux",
            "sites_boostes": sum(1 for x in rows if x.get("boost")), "chaine": len(vals), "sans_cuve": len(sc), "type": r["type"]}


def appliquer(rows: list[dict], d1: date | None, d2: date | None) -> bool:
    """Remplace, dans chaque ligne enrichie, les stocks, les flux et la conso théorique par ceux du moteur unique. Renvoie False
    (rien n'est changé) quand la période relève encore de l'ancien calcul (novembre 2026 et avant)."""
    if _SUSPENDU.get() or d1 is None or not concerne(d2):
        return False
    try:
        r = calcul(d1, d2)
        panne = None
    except Exception as e:  # noqa: BLE001 — sources illisibles : n.d. avec le motif, jamais un second calcul
        logger.exception("Moteur unique indisponible (%s → %s)", d1, d2)
        r, panne = {"sites": {}, "sans_cuve": [], "type": None}, f"calcul des chaînes de stock indisponible ({e.__class__.__name__})"
    sc = set(r["sans_cuve"])
    from fuel_tracking.services import chaine_comptable as CC

    vols = CC.vols_declares(d1, d2)["par_site"]        # déclarés, pas encore validés : la liste « à instruire » dit les mêmes litres que le total
    for row in rows:
        if row.get("boost"):
            continue
        s = str(row.get("site_id") or "").upper()
        v = r["sites"].get(s)
        if v is None:
            v = {"statut": cs.NON_CALCULABLE, "motif": panne or ("site sans cuve dans la clôture de novembre" if s in sc else
                                                                 "site absent de la clôture de novembre (import S5) : aucun stock de départ")}
        row["moteur"] = {k: v.get(k) for k in ("statut", "motif", "conso_l", "conso_theorique_l", "conso_estimee", "mesurable", "ecart_l", "conso_comparee_l", "certification",
                                               "certification_libelle", "certifie", "reserves", "alertes", "livraison_non_confirmee",
                                               "pertes_regularisees_l", "ecart_inventaire_l", "regularisation_livraisons_l", "mouvements",
                                               "conso_prec_l", "regularisation_cloture_l", "non_certifiable", "conso_negative_l", "cuve_vide",
                                               "releve_a_faire", "hors_ge", "bilan_terrain")}
        row["moteur"].update(type=r["type"], vols_a_instruire_l=vols.get(s))
        deb, fin = v.get("debut") or {}, v.get("fin") or {}
        for bloc, x in (("stock_initial_sources", deb), ("stock_final_sources", fin)):
            b = row.setdefault(bloc, {})
            b.update(date=x.get("jour") or b.get("date"), retenue_l=x.get("stock_l"), statut=x.get("libelle"), confiance=x.get("confiance"),
                     source=(x.get("libelle") or None) if x.get("stock_l") is not None else None, phrase=x.get("phrase"),
                     retenue_motif=None if x.get("stock_l") is not None else v.get("motif"), hors_capacite_motifs=None, date_decalee=None)
        rv = row.setdefault("ravitaillement", {})
        if v.get("livraisons_l") is not None:
            carte = rv.get("carte_total_l")
            liv = v["livraisons_l"]
            # total du moteur ; la part Carte Total lue à côté est gardée si elle tient dans ce total
            carte = min(float(carte), liv) if carte is not None else 0.0
            rv.update(eydon_l=round(liv - carte, 3), carte_total_l=round(carte, 3), ajout_l=v.get("rajouts_l"), retrait_l=v.get("retraits_l"),
                      vole_l=v.get("vols_l"), fuite_l=v.get("vidanges_l"), vole_retenu_l=v.get("vols_l"), vidange_retenu_l=v.get("vidanges_l"),
                      source="ENOC", pertes_source="pertes qualifiées (validées)", debut=deb.get("jour"), fin=fin.get("jour"))
        else:
            for k in ("eydon_l", "carte_total_l", "ajout_l", "retrait_l", "vole_l", "fuite_l", "vole_retenu_l", "vidange_retenu_l"):
                rv[k] = None
        e = row.setdefault("estimation_theorique", {})
        if v.get("conso_theorique_l") is not None:
            e.update(conso_retenue_l=v["conso_theorique_l"], conso_retenue_source=SOURCE_THEO, conso_retenue_motif=None)
        else:
            e.update(conso_retenue_l=None, conso_retenue_source=None, conso_retenue_motif=v.get("motif") or "conso théorique n.d.")
        row["conso_estimee"] = None
    return True


def lignes_hors_tableau(rows: list[dict], d1: date, d2: date) -> list[dict]:
    """Sites suivis par la chaîne de stock mais absents des totaux du tableau (GE mobiles, sites sortis du parc, sites sans GE fixe
    dépannés par GE mobile qui ont pourtant un stock dans la clôture) : sans filtre, ils comptent dans les totaux, pour que le
    stock au 1er et la conso soient les mêmes dans toutes les vues (T14, T15, T20)."""
    from fuel_tracking.services import stock_initial_sources as S

    if not concerne(d2):
        return []
    try:
        r = calcul(d1, d2)
    except Exception:  # noqa: BLE001 — déjà signalé dans les lignes du tableau
        return []
    ids = {str(x.get("site_id") or "").upper() for x in rows if not x.get("boost")}
    out = [{"site_id": s, "site_name": v.get("site_name"), "zone": v.get("region"), "hors_tableau": True, "stock": {},
            "periode": {"debut": d1.isoformat(), "fin": d2.isoformat()}} for s, v in sorted(r["sites"].items()) if s not in ids]
    appliquer(out, d1, d2)
    for x in out:
        x["analyse_variation"] = S.stock_vs_theoretical(x)
        x["estimation_stock"] = estimation_stock(x, {})
        x["analyse_mensuelle"] = {}
    return out


def periode_des_lignes(rows: list[dict]) -> tuple[date | None, date | None]:
    """Période affichée (identique pour toutes les lignes du tableau)."""
    for r in rows:
        p = r.get("periode") or {}
        if p.get("debut") and p.get("fin"):
            return tuple(x if isinstance(x, date) else date.fromisoformat(str(x)[:10]) for x in (p["debut"], p["fin"]))
    return None, None


def seuil_unique(theorique) -> float:
    return max(cs.SEUIL_FIXE_L, cs.SEUIL_PCT / 100 * abs(float(theorique or 0)))


def motif_bilan(mu: dict) -> str | None:
    """Site non certifié dont l'écart DU MOIS tient dans le seuil : c'est le bilan terrain, plus long que le mois, qui le dépasse."""
    b = mu.get("bilan_terrain")
    if mu.get("type") not in ("MOIS", "MOIS_MULTIPLES") or mu.get("certifie") or not b or mu.get("ecart_l") is None:
        return None
    if abs(mu["ecart_l"]) > seuil_unique(mu.get("conso_theorique_l")) or abs(b["ecart_l"]) <= b["seuil_l"]:
        return None
    deb, fin = (date.fromisoformat(b[k]) for k in ("debut", "fin"))
    return f"le bilan terrain du {deb:%d/%m} au {fin:%d/%m} dépasse son seuil ({cs._fmt(abs(b['ecart_l']))} > {cs._fmt(b['seuil_l'])}) : à qualifier"


def motif_non_certifie(mu: dict) -> str:
    """Pourquoi un site du mois n'est pas certifié. « Écart hors seuil » seulement quand c'est la vraie raison."""
    from fuel_tracking.services import certification_terrain as CT

    return (motif_bilan(mu) or mu.get("motif")
            or {cs.A_VALIDER_RESERVE: "relevé converti en litres avec réserve : à valider",
                CT.A_RECERTIFIER: "chiffres changés depuis la décision : à recertifier",
                CT.NON_CERTIFIE: "bilan refusé ou contesté par le validateur"}.get(mu.get("certification"))
            or "écart hors seuil, à qualifier")


def certification(row: dict) -> dict:
    """Certification de la ligne : celle des bilans terrain (mois entier) ; une période d'analyse n'est jamais certifiée."""
    mu = row["moteur"]
    base = {"regle_version": "v1.2.1", "regle": "|écart| ≤ max(50 L ; 5 %), entre deux relevés réels (§ 15.3)", "ecart_l": mu.get("ecart_l"),
            "seuil_l": None, "ratio": None, "garde_fou": False, "statut_terrain": mu.get("certification")}
    if mu["type"] in ("MOIS", "MOIS_MULTIPLES") and mu.get("certification"):
        if mu["certifie"]:
            return {**base, "statut": "CERTIFIE", "libelle": mu["certification_libelle"], "motif": None}
        if mu["certification"] in (cs.PERIODE_OUVERTE, cs.NON_CALCULABLE, cs.NON_CERTIFIABLE):
            return {**base, "statut": "NON_CALCULABLE", "libelle": mu["certification_libelle"], "motif": mu.get("motif") or mu["certification_libelle"]}
        return {**base, "statut": "NON_CERTIFIE", "libelle": mu["certification_libelle"], "motif": motif_non_certifie(mu)}
    if mu.get("non_certifiable") and mu.get("conso_l") is not None:     # A2 : dit « non certifiable », hors des compteurs dans / hors seuil
        return {**base, "statut": "NON_CALCULABLE", "libelle": "Non certifiable", "motif": mu["non_certifiable"]}
    return {**base, "statut": "NON_CALCULABLE", "libelle": "Non calculable" if mu.get("conso_l") is None else "Sans objet",
            "motif": mu.get("motif") if mu.get("conso_l") is None else "période d'analyse (§ 5.2), pour information ; choisir un mois entier"}


MOTIF_PAS_DE_PROJECTION = "la période n'est pas un mois entier : aucune conso du mois n'en est déduite (taux × jours) ; choisir un mois entier"


def analyse_mensuelle(row: dict, am: dict) -> dict:
    """Mois entier : la conso du mois est la conso déclarée (bilan de stock) et N−1 celle du mois précédent, sans « taux × jours »
    (P1-2). Autre période : aucune projection au mois, n.d. avec son motif ; la moyenne journalière de la période reste affichée."""
    mu = row["moteur"]
    if mu["type"] != "MOIS":
        m_ = MOTIF_PAS_DE_PROJECTION if mu["type"] else (mu.get("motif") or "calcul des chaînes de stock indisponible")     # panne : sa vraie cause
        return {**am, "estimation_mois_l": None, "equivalent_n1_l": None, "equivalent_n1_motif": m_, "delta_l": None, "delta_motif": m_,
                "tolerance_l": None, "seuil_alerte_l": None, "tolerance_formule": None, "alerte": None, "alerte_motif": m_, "alerte_detail": m_,
                "estimation_mois_motif": m_}
    est, n1 = mu.get("conso_l"), mu.get("conso_prec_l")
    delta = None if est is None or n1 is None else round(est - n1, 3)
    from fuel_tracking.services import stock_initial_sources as S

    _code, mini, pct = S.seuil_mensuel(am.get("seuil_code"))
    tol = None if n1 is None else round(max(mini, pct * abs(n1)), 3)
    dm = None if delta is not None else (f"conso du mois n.d. ({mu.get('motif')})" if est is None else "conso du mois précédent n.d. pour ce site")
    al, am_, ad = S.monthly_alert(delta, est, n1, am.get("mois_n_libelle"), am.get("mois_n1_libelle"), est,
                                  tol if tol is not None else S.SEUIL_ALERTE_MENSUELLE_L, None)
    return {**am, "estimation_mois_l": est, "conso_n1_l": n1, "equivalent_n1_l": n1, "delta_l": delta, "delta_motif": dm,
            "equivalent_n1_motif": None if n1 is not None else "conso du mois précédent absente de la clôture pour ce site",
            "fichier_n1": None, "periode_n1": None, "tolerance_l": tol, "seuil_alerte_l": tol, "tolerance_formule": None,
            "alerte": al, "alerte_motif": am_ or dm, "alerte_detail": ad or (f"Calcul impossible : {dm}." if dm else None),
            "conso_moyenne_l_j": None if est is None or not am.get("jours_mois_n") else round(est / am["jours_mois_n"], 3),
            "conso_moyenne_motif": None if est is not None else mu.get("motif"), "nb_jours": am.get("jours_mois_n")}


def estimation_stock(row: dict, es: dict) -> dict:
    """Stock au début et à la fin de la période : ceux du moteur, jamais une seconde projection."""
    out = dict(es)
    for cle, bloc in (("stock_debut", "stock_initial_sources"), ("stock_fin", "stock_final_sources")):
        b = row.get(bloc) or {}
        v = b.get("retenue_l")
        out.update({f"{cle}_mois_l": v, f"{cle}_motif": None if v is not None else b.get("retenue_motif"), f"{cle}_calcul": b.get("phrase"),
                    f"{cle}_jours": 0 if v is not None else None, f"{cle}_taux_l_j": None, f"{cle}_plancher": False,
                    f"{cle}_releve_l": v, f"{cle}_date_releve": b.get("date"), f"{cle}_date_estimee": b.get("date"), f"{cle}_taux_lib": None})
    return out


def chiffres_analyse(d1: date, d2: date, site_ids: set[str] | None = None) -> dict:
    """Totaux d'une période intermédiaire pour le tableau Finance de l'écran (information, jamais envoyé)."""
    r = calcul(d1, d2)
    vals = [v for s, v in r["sites"].items() if site_ids is None or s in site_ids]
    som = lambda g: (lambda x: round(sum(x), 1) if x else None)([y for y in (g(v) for v in vals) if y is not None])  # noqa: E731
    return {"conso_l": som(lambda v: v.get("conso_l")), "livraisons_l": som(lambda v: v.get("livraisons_l")),
            "stock_debut_l": som(lambda v: (v.get("debut") or {}).get("stock_l")), "stock_fin_l": som(lambda v: (v.get("fin") or {}).get("stock_l")),
            "sites": len(vals), "non_calculables": sum(1 for v in vals if v.get("conso_l") is None),
            "estimes": sum(1 for v in vals if v.get("conso_estimee"))}

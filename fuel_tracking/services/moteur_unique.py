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
CACHE = "fuel-moteur-unique-v14:"
TTL = 6 * 3600
REGULARISEE = "régularisée"          # statut d'une perte validée après l'envoi de son mois (chaine_comptable)
SOURCE_THEO = "Heures GE retenues × CPH"
BORNE_ESTIMEE = "borne estimée"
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
        return _mois_entiers(t, mois, d1, d2, au)
    dems, departs, motifs, sans_cuve, bt = PC._plan(d1, d2, None)
    vals = PC.analyser(d1, d2, departs, dems, bt, au)
    for s, m in motifs.items():
        vals[s] = {"statut": cs.NON_CALCULABLE, "motif": m}
    for s, v in vals.items():
        v.update(site_name=dems[s].site_name, region=dems[s].region)
    return {"type": PC.ANALYSE, "mois": [], "sites": vals, "sans_cuve": sans_cuve}


def _theoriques(mois: list[str], par: dict[str, dict[str, dict]], au: date) -> dict[str, dict]:
    """C8 : heures retenues × CPH de chaque site sur les mois demandés. Mois envoyé : celle gardée à l'envoi, qui ne bouge plus."""
    from fuel_tracking.services import chaine_comptable as CC

    dets: dict[str, list[dict]] = {}
    for m in mois:
        gardees = {s: x[m].get("theorique_hcph") for s, x in par.items() if m in x} if CC.L_fige(m) else {}
        vivantes = CC.theorique_mois(*CC._am(m), {s for s in par if not gardees.get(s)}, au)
        for s in par:
            d = gardees.get(s) or vivantes.get(s)
            dets.setdefault(s, []).append(d or {"litres": None, "motif": "heures de marche du mois pas encore reçues"})
    return {s: ds[0] if len(ds) == 1 else fusion_theorique(ds) for s, ds in dets.items()}


def fusion_theorique(ds: list[dict]) -> dict:
    """Théorique de plusieurs mois : somme des mois, chacun avec ses heures et son CPH ; CPH affichée = litres ÷ heures."""
    manque = next((d.get("motif") or "conso théorique n.d." for d in ds if d.get("litres") is None), None)
    if manque:
        return {"litres": None, "motif": manque, "heures": None, "cph_l_h": None}
    lit, h = round(sum(d["litres"] for d in ds), 2), round(sum(d["heures"] or 0 for d in ds), 2)
    return {"litres": lit, "heures": h, "cph_l_h": round(lit / h, 3) if h else ds[-1].get("cph_l_h"), "source": " ; ".join(dict.fromkeys(d["source"] for d in ds if d.get("source"))),
            "jours": sum(d["jours"] for d in ds), "jours_vus": sum(d["jours_vus"] for d in ds), "du": ds[0]["du"], "au": ds[-1]["au"], "motif": None,
            "reserve": next((d["reserve"] for d in ds if d.get("reserve")), None), "alerte": next((d["alerte"] for d in ds if d.get("alerte")), None),
            "arret_confirme": all(d.get("arret_confirme") for d in ds)}


def temps_non_fiable(detail: dict | None, baisse: float | None, du: str, au: str) -> str | None:
    """C9.2 : GE dit à l'arrêt (moins de 1 h lue) alors que la cuve a baissé entre deux relevés réels, au-delà de l'incertitude d'un relevé (50 L)."""
    h = (detail or {}).get("heures") or 0
    if not detail or detail.get("litres") is None or h >= cs.MARCHE_MIN_H or baisse is None or baisse <= cs.SEUIL_FIXE_L:
        return None
    j = lambda x: f"{x[8:10]}/{x[5:7]}"  # noqa: E731
    return f"temps de marche non fiable : {f'{h:.1f}'.replace('.', ',') if h else 0} h lue ({detail.get('source') or 'source n.d.'}), alors que la cuve a baissé de {cs._fmt(baisse)} entre les relevés du {j(du)} et du {j(au)}"


def _debut_fige(d1: date, ligne: dict) -> dict:
    return {"jour": d1.isoformat(), "stock_l": ligne.get("stock_debut_l"), "libelle": "STOCK FIGÉ AU 1ER", "statut": "FIGE",
            "phrase": "stock comptable figé du mois précédent, reçu par la Finance"}


def _mois_bloque(t: str, mois: list[str], d1: date, motif: str, du_mois: dict[str, dict[str, dict]], mvts: dict[str, list[dict]]) -> dict:
    """Un mois demandé n'est pas encore calculable (mois précédent pas envoyé à la Finance) : tous les sites de la clôture restent dans la
    chaîne, n.d. avec ce motif. Seul un site absent de la clôture de novembre est « hors chaîne »."""
    from fuel_tracking.models import DemarrageChaineStock as Dem
    from fuel_tracking.services import chaine_comptable as CC

    vals, sans_cuve = {}, []
    for d in Dem.objects.all():
        s = d.site_id
        if CC.sans_cuve(d):
            sans_cuve.append(s)
            continue
        a = (du_mois.get(s) or {}).get(mois[0])       # premier mois déjà calculé (décembre et janvier) : son stock au 1er reste connu
        vals[s] = {"statut": cs.NON_CALCULABLE, "motif": motif, "mois_bloque": True, "site_name": d.site_name, "region": d.region,
                   "debut": _debut_fige(d1, a) if a else None, "mouvements": mvts.get(s, [])}
    return {"type": t, "mois": mois, "sites": vals, "sans_cuve": sorted(sans_cuve)}


def _mois_entiers(t: str, mois: list[str], d1: date, d2: date, au: date) -> dict:
    """Mois entier(s) : lignes Finance (stock au 1er figé, flux, conso déclarée, stock au dernier jour) + certification terrain."""
    from fuel_tracking.services import certification_terrain as CT
    from fuel_tracking.services import chaine_comptable as CC

    par: dict[str, list[dict]] = {}
    du_mois: dict[str, dict[str, dict]] = {}
    mvts: dict[str, list[dict]] = {}
    bloque = None
    for m in mois:
        ls = CC.resume(m)["lignes"]
        if not ls:
            ok, motif = CC.mois_calculable(m)
            if ok:
                ls = CC.calculer_mois(m, persister=False)["lignes"]   # calcul de la nuit pas encore passé
            else:
                bloque = bloque or motif
        for x in ls:
            par.setdefault(x["site_id"], []).append(x)
            du_mois.setdefault(x["site_id"], {})[m] = x
            # la ligne d'un mois garde les mouvements jusqu'à J+5, repris par celle du mois suivant : chacun n'est compté que dans son mois
            mvts.setdefault(x["site_id"], []).extend(y for y in x.get("mouvements") or [] if y["jour"][:7] == m or y["jour"][:7] not in mois
                                                     or str(y["statut"]).startswith(REGULARISEE))
    if bloque:
        return _mois_bloque(t, mois, d1, bloque, du_mois, mvts)
    certs = [CT.statuts_par_site(m) for m in mois]
    prec_l = _conso_mois_precedent(mois[0]) if len(mois) == 1 else {}
    vals, sans_cuve = {}, []
    details = _theoriques(mois, du_mois, au)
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
        st = next((c["statut_bilan"] for c in cert if c and not c["certifie"]), None) or (cert[-1] or {}).get("statut") if all(cert) else None
        # D3 : `st` dit si les relevés ferment la période ; `affiche` est le statut des écrans, le même pour la colonne, le filtre et la Direction
        affiche = CT.VARIATION_NEGATIVE if any(c and c["statut"] == CT.VARIATION_NEGATIVE for c in cert) else st
        conso, theo, fin = som("conso_declaree_l"), som("conso_theorique_mois_l"), z.get("stock_fin_l")
        estime = z.get("statut_stock") == cs.ESTIME_PROJETE and not (z.get("passage") or {}).get("bilans")
        ferme = bilan_ferme(st)
        if len(mois) > 1 and (cert[-1] or {}).get("statut_bilan") == cs.PERIODE_OUVERTE:
            ferme = False                    # le dernier mois finit sur une estimation : rien n'est mesuré jusqu'à la fin de la période
        # C8.2, C8.4 : ce qui est mesuré, c'est la variation entre deux relevés réels ; sans elle, une borne au moins est estimée
        mesure = (cert[-1] or {}).get("mesure") if len(mois) == 1 else _mesures([(c or {}).get("mesure") for c in cert])
        if len(mois) > 1 and not ferme:
            mesure = None
        # certification lue sans ses bilans (« mesure » absente) : son statut fermé suffit
        borne_est = mesure is None and conso is not None and not (ferme and "mesure" not in (cert[-1] or {}))
        det = dict(details.get(s) or {})
        faux = temps_non_fiable(det, mesure["variation_l"], mesure["debut"], mesure["fin"]) if mesure else None
        if faux:
            det.update(litres=None, motif=faux, non_fiable=True)
        v = {"statut": "MOIS" if conso is not None else cs.NON_CALCULABLE, "site_name": z.get("site_name"), "region": z.get("region"),
             "debut": _debut_fige(d1, a),
             "fin": {"jour": d2.isoformat(), "stock_l": fin, "libelle": z.get("libelle_statut"), "statut": z.get("statut_stock"),
                     "confiance": z.get("confiance"), "phrase": z.get("phrase"), "source": "chaîne comptable"},
             "livraisons_l": som("livraisons_l"), "rajouts_l": lit(cs.RAJOUT), "retraits_l": lit(cs.RETRAIT),
             "vols_l": lit(cs.VOL), "vidanges_l": lit(cs.VIDANGE), "pertes_l": som("pertes_l"),
             "pertes_regularisees_l": som("pertes_regularisees_l"), "ecart_inventaire_l": som("ecart_inventaire_l"),
             "regularisation_livraisons_l": som("regularisation_livraisons_l"), "conso_l": conso, "conso_theorique_l": det.get("litres"),
             "theorique_detail": det or None, "theorique_comparee_l": theo, "conso_theorique_methode": z.get("conso_theorique_methode"),
             "taux_projection_l_j": z.get("taux_projection_l_j"), "taux_projection_source": z.get("taux_projection_source"),
             # C10 : « Conforme » ou « En écart » seulement sur une conso mesurée, bilan terrain certifié ou à qualifier
             "conso_mesuree": conso is not None and not borne_est and st != cs.NON_CERTIFIABLE and ferme, "terrain": _terrain(ls),
             "borne_estimee": borne_est, "borne_estimee_motif": None, "mesure": mesure, "conso_estimee": estime and not ferme,
             "mesurable": ferme and conso is not None and theo is not None and not borne_est, "certification": affiche, "statut_bilan": st, "regle": z.get("regle"),
             "certification_libelle": CT.LIBELLES.get(affiche, affiche), "certifie": affiche in CT.CERTIFIES, "alertes": z.get("alertes") or [],
             "bilan_terrain": next((c["bilan"] for c in cert if c and c["statut_bilan"] == st and c.get("bilan")), None),
             "livraison_non_confirmee": any(x.get("livraison_non_confirmee") for x in ls), "mouvements": mv, "motif": None,
             "conso_prec_l": prec_l.get(s), "regularisation_cloture_l": som("regularisation_cloture_l"),
             "non_certifiable": None if st != cs.NON_CERTIFIABLE or borne_est else cs.SANS_QUANTITE if any(
                 c and c["statut_bilan"] == st and c.get("motif") == cs.SANS_QUANTITE for c in cert) else cs.NON_CONFIRMEE, "conso_negative_l": z.get("conso_negative_l"),
             "cuve_vide": bool(z.get("cuve_vide")), "releve_a_faire": bool(z.get("releve_a_faire")), "hors_ge": bool(z.get("hors_ge"))}
        if conso is None:
            v["motif"] = z.get("phrase") or "stock au dernier jour non calculable"
        elif theo is None and not v["conso_estimee"] and not borne_est:
            v["motif"] = "conso théorique absente sur tout ou partie de la période : écart non calculable"
        elif not ferme:
            # relevé de fin reçu, mais pas de conso théorique : la cause est celle du bilan, la période n'est plus ouverte
            v["motif"] = (st == cs.NON_CALCULABLE and next((c["motif"] for c in cert if c and c["statut_bilan"] == st and c["motif"]), None)) or (
                "période ouverte : conso estimée, non certifiable, écart non mesurable")
        if borne_est:
            v["borne_estimee_motif"] = ("relevé de départ ou de fin estimé" if st == cs.NON_CERTIFIABLE else "aucun relevé réel ne ferme la période" if st in (None, cs.PERIODE_OUVERTE)
                                        else (cert[-1] or {}).get("motif") or "aucun relevé réel de fin")
            v["motif"] = v["motif"] or f"borne estimée : {v['borne_estimee_motif']}"
        if faux:
            v["alertes"] = [*v["alertes"], faux]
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


def bilan_ferme(statut: str | None) -> bool:
    """Statut d'un bilan fermé par un relevé (certifié, à qualifier…), par opposition à une période ouverte ou un bilan non calculable."""
    from fuel_tracking.services import certification_terrain as CT

    return statut in CT.CERTIFIES or statut in (cs.A_QUALIFIER, cs.A_VALIDER_RESERVE, CT.NON_CERTIFIE, CT.A_RECERTIFIER, cs.NON_CERTIFIABLE)


def _terrain(ls: list[dict]) -> dict:
    """C7 : première borne du premier mois, dernière borne du dernier mois, tickets refusés de tous les mois."""
    ts = [x.get("terrain") for x in ls]
    if any(not t for t in ts):
        m = "mois calculé avant la version 5 du 29/12/2026 : relancer le calcul du mois"
        return {"initial": cs.bloc_vide(m), "final": cs.bloc_vide(m), "tickets_refuses": {"motif_nd": m}}
    if len(ts) == 1:
        return ts[0]
    tr = [t["tickets_refuses"] for t in ts]
    vus = {(y["ref"], y["jour"]): y for t in tr for y in t.get("liste") or []}      # un ticket de J + 1 à J + 5 est lu par deux mois
    return {"initial": ts[0]["initial"], "final": ts[-1]["final"], "dernier": ts[-1].get("dernier"),
            "tickets_refuses": next((t for t in tr if t.get("motif_nd")), None) or cs.refus_en_texte([vus[k] for k in sorted(vus, key=lambda k: (k[1], k[0] or ""))])}


def _mesures(ms: list[dict | None]) -> dict | None:
    """Variation mesurée de plusieurs mois : somme de leurs bilans ; un bilan à cheval sur deux mois n'est compté qu'une fois."""
    if not ms or any(m is None for m in ms):
        return None
    vus = {(m["debut"], m["fin"]): m for m in ms}
    ms = [m for k, m in sorted(vus.items())]
    if any(a["fin"] > b["debut"] for a, b in zip(ms, ms[1:])):       # bilans qui se recouvrent : la somme compterait des jours deux fois
        return None
    theo = None if any(m["conso_theorique_l"] is None for m in ms) else round(sum(m["conso_theorique_l"] for m in ms), 3)
    parts = [p for m in ms for p in m.get("parts") or [{k: m[k] for k in ("variation_l", "conso_theorique_l")}]]
    return {"parts": parts, "variation_l": round(sum(m["variation_l"] for m in ms), 3), "conso_theorique_l": theo, "debut": ms[0]["debut"], "fin": ms[-1]["fin"],
            "bilans": sum(m["bilans"] for m in ms), "non_confirmee": any(m["non_confirmee"] for m in ms)}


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
                     ("alors que la cuve contient", "conso non estimable : 0 L/j avec du carburant en cuve, relevé à faire"),
                     ("voit le GE tourner", "conso non estimable : GE en marche mais 0 L calculé (CPH ou heures à vérifier)"),
                     ("non estimable", "conso non estimable (ni théorique, ni CPH, ni taux d'un bilan mesuré, ni conso du mois précédent)"), ("relevé de départ du", "relevé de départ après la période"),
                     ("non figé", "stock au 1er non figé (site absent de la clôture de novembre)"), ("aucun relevé réel", "aucun relevé réel")):
        if cle in m:
            return lib
    return m if len(m) < 80 else m[:77] + "…"


RELEVER = "Relever la cuve en fin de mois (du dernier jour à J+5)"
# Motif regroupé → (titre court, quoi faire) : tableau « Sites sans conso » de la vue d'ensemble
MOTIFS_CLAIRS = (
    ("conso négative", "Conso négative", "Corriger dans ENOC la livraison manquante ou le relevé faux"),
    ("sans GE ni cuve", "Site livré, mais sans GE ni cuve", "Vérifier la livraison dans ENOC ; si le site a un GE, l'ajouter à la Base GE et à la Base cuves"),
    ("0 L/j sur un site ravitaillé", "0 L/j calculé, mais le site a été ravitaillé", f"{RELEVER} ; vérifier les heures de marche ou le CPH du GE"),
    ("0 L/j avec du carburant", "0 L/j calculé, mais la cuve contient du carburant", f"{RELEVER} : le relevé dira si le GE a tourné"),
    ("GE en marche mais 0 L", "Le GE tourne, mais 0 L calculé", "Compléter le CPH du GE (type et puissance), ou vérifier ses heures de marche"),
    ("conso non estimable", "Ni heures, ni CPH, ni conso du mois précédent", f"{RELEVER}, ou compléter les heures de marche et le CPH"),
    ("relevé de départ après", "Premier relevé du site après la période", "Choisir une période qui va au-delà de ce relevé"),
    ("non figé", "Site absent de la clôture de novembre", "Ajouter le site et son stock au fichier de clôture"),
    ("aucun relevé réel", "Aucun relevé réel de la cuve", RELEVER),
)


def motif_clair(motif: str) -> dict:
    """Titre court et action d'un motif regroupé ; motif inconnu : gardé tel quel, sans inventer d'action."""
    return next(({"titre": t, "a_faire": a} for cle, t, a in MOTIFS_CLAIRS if cle in motif), {"titre": motif, "a_faire": None})


def theo_comparee(x: dict) -> float | None:
    """Théorique qui sert à l'écart et au seuil : heures × CPH ramenées à tous les jours de la période, comme la conso comparée."""
    return x.get("theorique_comparee_l") if x.get("theorique_comparee_l") is not None else x.get("conso_theorique_l")


def totaux(vals) -> dict:
    vals = list(vals)

    def som(k, items=vals):
        v = [x[k] for x in items if x.get(k) is not None]
        return (round(sum(v), 1) if v else None), len(v)

    mes = [x for x in vals if x.get("conso_l") is not None and not x.get("conso_estimee")]
    est = [x for x in vals if x.get("conso_l") is not None and x.get("conso_estimee")]
    ecarts = [x for x in vals if x.get("mesurable") and x.get("ecart_l") is not None and not x.get("non_certifiable")]
    dans = sum(1 for x in ecarts if abs(x["ecart_l"]) <= seuil_unique(theo_comparee(x), x))
    return {"conso_l": som("conso_l")[0], "sites_conso": som("conso_l")[1], "conso_mesuree_l": som("conso_l", mes)[0], "sites_mesures": len(mes),
            "conso_estimee_l": som("conso_l", est)[0], "sites_estimes": len(est), "conso_theorique_l": som("conso_theorique_l")[0],
            "ecart_l": som("ecart_l", ecarts)[0], "sites_ecart": len(ecarts), "sites_dans_seuil": dans, "sites_hors_seuil": len(ecarts) - dans,
            "sites_non_certifiables": sum(1 for x in vals if x.get("mesurable") and x.get("non_certifiable")),
            "non_calculables": sum(1 for x in vals if x.get("conso_l") is None)}


def perimetre(rows: list[dict], d1: date, d2: date) -> dict:
    """A1 (version 5) : un seul périmètre par période, celui de la chaîne comptable, avec le détail des exclusions. Les sites du tableau que la
    chaîne ne suit pas (sans cuve, absents de la clôture de novembre) sont dits à part."""
    r = calcul(d1, d2)
    vals, sc = r["sites"], set(r["sans_cuve"])
    ids = [str(x.get("site_id") or "").upper() for x in rows if not x.get("boost")]
    calc = [s for s in ids if s in vals and vals[s].get("conso_l") is not None]
    motifs: dict[str, list[str]] = {}
    hc: dict[str, list[str]] = {}
    for s in ids:
        if s not in vals:
            hc.setdefault("sans cuve (clôture de novembre)" if s in sc else "absent de la clôture de novembre (import S5)", []).append(s)
        elif vals[s].get("conso_l") is None:
            motifs.setdefault(motif_court(vals[s].get("motif")), []).append(s)
    dits = lambda d: [{"motif": k, "sites": len(l_), "ids": sorted(l_), **motif_clair(k)} for k, l_ in sorted(d.items(), key=lambda x: -len(x[1]))]  # noqa: E731
    hors = sum(1 for x in rows if x.get("hors_tableau"))
    n_hc = sum(len(x) for x in hc.values())
    return {"sites": len(ids) - n_hc, "calcules": len(calc), "exclus": dits(motifs), "hors_chaine": {"sites": n_hc, "motifs": dits(hc)},
            "hors_ge": _hors_ge(d1, d2, ids) if r["type"] == "MOIS" else None,
            "hors_tableau": hors, "hors_tableau_note": "sites ajoutés depuis la clôture de novembre (GE mobiles, sites boostés ou sortis du parc) : "
                                                       "comptés dans les totaux",
            "hors_tableau_ids": sorted(str(x.get("site_id")) for x in rows if x.get("hors_tableau"))[:50],
            "sites_boostes": sum(1 for x in rows if x.get("boost")), "chaine": len(vals), "sans_cuve": len(sc), "type": r["type"]}


def _hors_ge(d1: date, d2: date, ids: list[str]) -> dict:
    """A7 : même chiffre que la vue Direction et l'export, sur les sites affichés."""
    from fuel_tracking.services import chaine_comptable as CC

    return CC.livraisons_hors_ge([d1.strftime("%Y-%m")], set(ids))


def _refs_carte(refs: set[str]) -> set[str]:
    """Demandes ENOC de type « Carte Total » parmi `refs`."""
    from django.db.models import Q

    from fuel_tracking.models import FuelEnocQualifiedMovement as Q_

    if not refs:
        return set()
    qs = Q_.objects.filter(type_family="TOTAL_CARD").filter(Q(enoc_reference__in=refs) | Q(enoc_request_id__in=refs))
    return {str(a or b) for a, b in qs.values_list("enoc_reference", "enoc_request_id")}


def _livraisons(v: dict, type_: str | None, d1: date, d2: date) -> list[dict]:
    """Livraisons comptées dans la période : mois entier du 1er au dernier jour, analyse après le relevé de départ."""
    deb = (v.get("debut") or {}).get("jour") or d1.isoformat()
    lo = d1.isoformat() if type_ in ("MOIS", "MOIS_MULTIPLES") else None
    return [m for m in v.get("mouvements") or [] if m["nature"] == cs.LIVRAISON and (m["jour"] >= lo if lo else m["jour"] > deb) and m["jour"] <= d2.isoformat()
            and m["statut"] != "déclarée en novembre" and not str(m["statut"]).startswith(REGULARISEE)]


def carburant_boost(sites: set[str], d1: date, d2: date) -> dict[str, dict]:
    """Site boosté → {"mouvements": flux comptés, "non_comptes": [{ref, litres, motif}]}, du 1er au dernier jour affiché. Mêmes règles de tickets que
    les chaînes de stock (31/12/2026) : avant, la ligne GE mobiles gardait la fenêtre d'un ancien bilan et perdait les ponctions sans site d'origine."""
    from django.utils import timezone

    from fuel_tracking.services import chaine_comptable as CC
    from fuel_tracking.services.enoc_canonical import CAUSE_LABEL

    if not sites:
        return {}
    mois = d2.strftime("%Y-%m")
    gel = CC.gel_de(mois) if CC.L_fige(mois) else max(timezone.localdate(), CC.gel_de(mois))
    mvts = CC._mouvements(sites, d1, d2, gel)
    out = {s: {"mouvements": [mo for mo, _pk, _v in mvts.get(s, ()) if mo.nature in (cs.LIVRAISON, cs.RAJOUT, cs.RETRAIT)], "non_comptes": []} for s in sites}
    refs = {s: {mo.ref for mo in v["mouvements"]} for s, v in out.items()}
    for s, m, t in CC.tickets_enoc(sites):
        brut = " ".join(str(m["raw_status"] or "").lower().split())
        q, j = t.realise_l or t.approuve_l, t.realise_le or t.valide_le
        if (s not in out or t.ref in refs[s] or not q or not any(x and d1 <= x <= d2 for x in (j, t.valide_le))
                or brut not in CC.TICKET_TERMINE | CC.TICKET_VALIDE):
            continue
        mv, _do, motif = cs.lire_ticket(t, gel, CC.age_max_ticket())
        if not d1 <= j <= d2:
            motif = f"réalisé le {j:%d/%m/%Y}, hors de la période"
        elif t.realise_l == 0:
            motif = "0 L réalisé dans ENOC (quantité approuvée affichée)"
        elif mv is not None:
            motif = "doublon probable d'une livraison clôturée" if t.ref else "ticket sans numéro de demande"
        elif t.statut == "AUTRE":
            motif = CAUSE_LABEL.get(m["non_integration_cause"] or "", motif)
        out[s]["non_comptes"].append({"ref": t.ref or None, "litres": round(abs(float(q)), 3), "motif": motif})
    return out


def poser_boosts(rows: list[dict], d1: date, d2: date) -> None:
    """Colonnes de ravitaillement et conso boost des sites boostés, sur la période affichée."""
    from fuel_tracking.services.sites_boostes import analyse

    lus = carburant_boost({str(r.get("site_id") or "").upper() for r in rows}, d1, d2)
    cartes = _refs_carte({mo.ref for v in lus.values() for mo in v["mouvements"] if mo.nature == cs.LIVRAISON and mo.ref})
    for r in rows:
        v = lus[str(r.get("site_id") or "").upper()]
        som = lambda ok, xs=v["mouvements"]: round(sum(mo.litres for mo in xs if ok(mo)), 3)  # noqa: E731
        rv, valides = r.setdefault("ravitaillement", {}), [mo for mo in v["mouvements"] if mo.nature == cs.LIVRAISON and not mo.confirmee]
        for k in ("dont_validees_non_cloturees_l", "nb_validees_non_cloturees", "validees_doublons_ecartees_l", "validees_doublons_refs"):
            rv.pop(k, None)
        if valides:
            rv.update(dont_validees_non_cloturees_l=round(sum(mo.litres for mo in valides), 3), nb_validees_non_cloturees=len(valides))
        rv.update(carte_total_l=som(lambda mo: mo.nature == cs.LIVRAISON and mo.ref in cartes), source="ENOC", nb_mouvements_enoc=len(v["mouvements"]),
                  eydon_l=som(lambda mo: mo.nature == cs.LIVRAISON and mo.ref not in cartes), ajout_l=som(lambda mo: mo.nature == cs.RAJOUT),
                  retrait_l=som(lambda mo: mo.nature == cs.RETRAIT), debut=d1.isoformat(), fin=d2.isoformat())
        r["boost"]["tickets_non_comptes"] = v["non_comptes"]
        r["analyse_variation"] = analyse(r)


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
    from fuel_tracking.services.lecture_tableau import fin_de_periode

    vols = CC.vols_declares(d1, d2)["par_site"]        # déclarés, pas encore validés : la liste « à instruire » dit les mêmes litres que le total
    cartes = _refs_carte({m["ref"] for v in r["sites"].values() for m in v.get("mouvements") or [] if m["nature"] == cs.LIVRAISON and m["ref"]})
    poser_boosts([x for x in rows if x.get("boost")], d1, d2)
    for row in rows:
        if row.get("boost"):
            row.setdefault("stock", {})["action"] = AUCUNE_ACTION       # sans GE fixe : hors du bilan, rien à relever ni à qualifier
            row["fin_periode"] = fin_de_periode(row, d2)
            continue
        s = str(row.get("site_id") or "").upper()
        v = r["sites"].get(s)
        if v is None:
            v = {"statut": cs.NON_CALCULABLE, "motif": panne or ("site sans cuve dans la clôture de novembre" if s in sc else
                                                                 "site absent de la clôture de novembre (import S5) : aucun stock de départ")}
        row["moteur"] = {k: v.get(k) for k in ("statut", "motif", "conso_l", "conso_theorique_l", "conso_estimee", "mesurable", "ecart_l", "conso_comparee_l", "certification", "statut_bilan", "regle",
                                               "certification_libelle", "certifie", "reserves", "alertes", "livraison_non_confirmee",
                                               "pertes_regularisees_l", "ecart_inventaire_l", "regularisation_livraisons_l", "mouvements",
                                               "conso_prec_l", "regularisation_cloture_l", "non_certifiable", "conso_negative_l", "cuve_vide",
                                               "releve_a_faire", "hors_ge", "bilan_terrain", "theorique_detail", "theorique_comparee_l",
                                               "taux_projection_l_j", "taux_projection_source", "borne_estimee", "borne_estimee_motif", "mesure",
                                               "conso_mesuree", "mois_bloque")}
        t_ = v.get("terrain") or {}
        row["stock_initial_terrain"] = dict(t_.get("initial") or cs.bloc_vide(v.get("motif")))
        row["stock_final_terrain"] = dict(t_.get("final") or cs.bloc_vide(v.get("motif")))
        # § 3.4 : dernier relevé réel connu, même quand il ne ferme pas le mois ; pour information, aucun calcul ne le lit
        row["dernier_releve"] = dict(t_.get("dernier") or {"date": None, "quantite_l": None, "source": None, "remarque": None, "motif": (
            "dernier relevé pas encore calculé : relancer le calcul du mois" if (t_.get("initial") or {}).get("date") else (t_.get("initial") or {}).get("motif") or v.get("motif"))})
        row["tickets_refuses"] = t_.get("tickets_refuses") or {"motif_nd": v.get("motif")}
        row["moteur"].update(type=r["type"], vols_a_instruire_l=vols.get(s), hors_chaine=panne is None and s not in r["sites"])
        deb, fin = v.get("debut") or {}, v.get("fin") or {}
        row["fin_periode"] = fin_de_periode(row, d2, sans_stock=deb.get("stock_l") is None, indisponible=panne or (v.get("motif") if v.get("mois_bloque") else None))
        for bloc, x in (("stock_initial_sources", deb), ("stock_final_sources", fin)):
            b = row.setdefault(bloc, {})
            b.update(date=x.get("jour") or b.get("date"), retenue_l=x.get("stock_l"), statut=x.get("libelle"), confiance=x.get("confiance"),
                     source=(x.get("libelle") or None) if x.get("stock_l") is not None else None, phrase=x.get("phrase"),
                     retenue_motif=None if x.get("stock_l") is not None else v.get("motif"), hors_capacite_motifs=None, date_decalee=None)
        rv = row.setdefault("ravitaillement", {})
        if v.get("livraisons_l") is not None:
            liv = v["livraisons_l"]
            # C11 : EYDON = livraisons par camion, Carte Total = demandes ENOC de type Carte Total, sur les seules livraisons comptées
            carte = min(sum(m["litres"] for m in _livraisons(v, r["type"], d1, d2) if m["ref"] in cartes), liv)
            rv.update(corrections_refueling=None, nb_mouvements_enoc=len(v.get("mouvements") or []),
                      eydon_l=round(liv - carte, 3), carte_total_l=round(carte, 3), ajout_l=v.get("rajouts_l"), retrait_l=v.get("retraits_l"),
                      vole_l=v.get("vols_l"), fuite_l=v.get("vidanges_l"), vole_retenu_l=v.get("vols_l"), vidange_retenu_l=v.get("vidanges_l"),
                      source="ENOC", pertes_source="pertes qualifiées (validées)", debut=deb.get("jour"), fin=fin.get("jour"))
        else:
            for k in ("eydon_l", "carte_total_l", "ajout_l", "retrait_l", "vole_l", "fuite_l", "vole_retenu_l", "vidange_retenu_l"):
                rv[k] = None
        e = row.setdefault("estimation_theorique", {})
        poser_theorique(e, v.get("theorique_detail"), v.get("motif"))
        row["conso_estimee"] = None
        row.setdefault("stock", {})["action"] = action(row["moteur"], d1, d2)
    return True


AUCUNE_ACTION = "Aucune action"


def action(mu: dict, d1: date, d2: date) -> str:
    """Colonne « Action » : une phrase par site, la plus urgente d'abord, tirée du statut du moteur et jamais de l'ancien bilan."""
    from django.utils import timezone

    from fuel_tracking.services import certification_terrain as CT
    from fuel_tracking.services import chaine_comptable as CC

    L_ = lambda x: cs._fmt(round(abs(x)))  # noqa: E731
    mois, cert, motif = mu.get("type") in ("MOIS", "MOIS_MULTIPLES"), mu.get("certification"), str(mu.get("motif") or "motif non précisé").rstrip(".")
    a_traiter = cert in (cs.A_QUALIFIER, cs.A_VALIDER_RESERVE, CT.A_RECERTIFIER, CT.NON_CERTIFIE)      # bilan déjà fermé : c'est lui qui attend
    if mu.get("conso_negative_l") is not None:
        return f"Conso négative (−{L_(mu['conso_negative_l'])}) à corriger : livraison manquante dans ENOC ou relevé faux"
    if cert == CT.VARIATION_NEGATIVE:
        return f"Variation de stock négative ({L_((mu.get('mesure') or {}).get('variation_l') or 0)} de trop en cuve) à corriger : livraison manquante dans ENOC ou relevé faux"
    if mu.get("mois_bloque"):
        return f"En attente : {motif}"
    if mu.get("conso_l") is None:
        if motif.startswith(CC.MOTIF_GE_MOBILE):
            return AUCUNE_ACTION
        return f"Livraison à vérifier : {motif}" if mu.get("hors_ge") else f"Donnée manquante : {motif}"
    if mu.get("livraison_non_confirmee"):
        return _livraison_a_confirmer(mu, d1, d2)
    if mu.get("certifie"):
        return AUCUNE_ACTION
    if mois and cert == cs.NON_CERTIFIABLE and mu.get("borne_estimee"):
        return "Relevé réel à faire : le relevé de départ ou de fin est estimé"
    if mois and not a_traiter and (mu.get("borne_estimee") or mu.get("releve_a_faire") or cert == cs.PERIODE_OUVERTE):
        fin = d2 + timedelta(days=cs.FENETRE_APRES_J)
        if timezone.localdate() > fin:
            return f"Relevé réel à faire : aucun reçu entre le {d2:%d/%m/%Y} et le {fin:%d/%m/%Y}"
        return f"Relevé de fin à faire entre le {d2:%d/%m/%Y} et le {fin:%d/%m/%Y}"
    if mu.get("releve_a_faire") and not a_traiter:
        return "Relevé à faire : cuve vide probable" if mu.get("cuve_vide") else "Relevé à faire : conso à 0 L refusée"
    if a_traiter and cert != cs.A_QUALIFIER:
        return {cs.A_VALIDER_RESERVE: "Réserve à valider : relevé converti en litres avec réserve",
                CT.A_RECERTIFIER: "Bilan à recertifier : chiffres changés depuis la décision",
                CT.NON_CERTIFIE: "Bilan refusé ou contesté : corriger la donnée en cause"}[cert]
    if (mu.get("theorique_detail") or {}).get("non_fiable"):      # théorique n.d. à l'écran : l'écart ne se qualifie pas, l'heure se corrige
        return "Temps de marche à vérifier : " + str(mu["theorique_detail"].get("motif") or motif).removeprefix("temps de marche non fiable : ")
    e, b = mu.get("ecart_l"), mu.get("bilan_terrain")
    if cert == cs.A_QUALIFIER and b and (e is None or motif_bilan(mu)):
        deb, fin = (date.fromisoformat(b[k]) for k in ("debut", "fin"))
        return f"Écart de {L_(b['ecart_l'])} à qualifier sur le bilan terrain du {deb:%d/%m/%Y} au {fin:%d/%m/%Y}"
    if cert == cs.A_QUALIFIER or (not mois and mu.get("mesurable") and e is not None and abs(e) > seuil_unique(theo_comparee(mu), mu)):
        fait = "à qualifier" if mois else "à vérifier"
        return f"Écart {fait}" if e is None else f"Écart {fait} : {L_(e)} consommés de {'plus' if e > 0 else 'moins'} que la conso théorique"
    if mois and cert == cs.NON_CERTIFIABLE and mu.get("non_certifiable"):      # livraison entre la fin du mois et le relevé de fin
        return _livraison_a_confirmer(mu, d1, d2 + timedelta(days=cs.FENETRE_APRES_J))
    if theo_comparee(mu) is None or (mois and cert == cs.NON_CALCULABLE):      # théorique connue sur le mois, pas sur le bilan terrain
        return f"Donnée manquante : {motif}"
    return AUCUNE_ACTION


def _livraison_a_confirmer(mu: dict, d1: date, d2: date) -> str:
    refs = list(dict.fromkeys(str(m["ref"]) for m in mu.get("mouvements") or []
                              if m.get("ref") and m["statut"] == cs.NON_CONFIRMEE and d1.isoformat() <= m["jour"] <= d2.isoformat()))
    return "Livraison à confirmer dans ENOC" + (f" : {', '.join(refs[:3])}{'…' if len(refs) > 3 else ''}" if refs else "")


def statuts_bilan(rows: list[dict], d1: date, d2: date) -> dict[str, str]:
    """{site: code du statut affiché dans la colonne Statut}, sans enrichir le tableau : sert au filtre « Statut du bilan » et à ses compteurs."""
    from fuel_tracking.services import certification_terrain as CT

    xs = [{"site_id": r["site_id"], "boost": r.get("boost")} for r in rows]
    appliquer(xs, d1, d2)
    return {x["site_id"]: certification(x)["code"] if x.get("moteur") else BOOSTE for x in xs}


def statuts_hors_tableau(rows: list[dict], d1: date, d2: date) -> dict[str, list[str]]:
    """D4 : sites de la chaîne sans ligne dans le tableau, par statut. La vue Direction et l'export les comptent : le filtre doit les dire."""
    try:
        r = calcul(d1, d2)
    except Exception:  # noqa: BLE001 — déjà signalé dans les lignes du tableau
        return {}
    ids = {str(x.get("site_id") or "").upper() for x in rows if not x.get("boost")}
    out: dict[str, list[str]] = {}
    for s, v in sorted(r["sites"].items()):
        if s not in ids:
            out.setdefault(certification({"moteur": {**v, "type": r["type"]}})["code"], []).append(s)
    return out


SANS_OBJET, BOOSTE, SANS_BILAN, HORS_SUIVI, CONSO_ND = "SANS_OBJET", "BOOSTE", "SANS_BILAN", "HORS_SUIVI", "CONSO_ND"
CONSO_NON_CALCULABLE = "Conso non calculable"      # D4 : chaîne comptable ; « Bilan terrain non calculable » = certification
AUTRES_STATUTS = {SANS_BILAN: "Sans bilan terrain sur le mois", CONSO_ND: CONSO_NON_CALCULABLE, HORS_SUIVI: "Hors suivi (sans cuve ou absent de la clôture)",
                  BOOSTE: "Site boosté, hors bilan", SANS_OBJET: "Sans objet"}


def libelles_statuts() -> dict[str, str]:
    """Statuts proposés par le filtre, dans l'ordre d'affichage."""
    from fuel_tracking.services import certification_terrain as CT

    return {**CT.LIBELLES, **AUTRES_STATUTS}


def variation_negative(mu: dict | None) -> bool:
    """D3 : la seule définition d'un « site en variation négative » : mois, le statut du bilan ; période d'analyse, une conso négative (n.d.)."""
    from fuel_tracking.services import certification_terrain as CT

    if not mu:
        return False
    return mu.get("certification") == CT.VARIATION_NEGATIVE if mu.get("type") in ("MOIS", "MOIS_MULTIPLES") else mu.get("conso_negative_l") is not None


def motif_negatif(mu: dict) -> str:
    v = mu.get("conso_negative_l") if mu.get("conso_negative_l") is not None else (mu.get("mesure") or {}).get("variation_l")
    fait = "conso négative" if mu.get("conso_negative_l") is not None else "variation de stock négative"
    return (f"{fait} ({cs._fmt(abs(v))} de plus en cuve que les entrées enregistrées)" if v is not None else fait) \
        + " : livraison absente d'ENOC ou relevé faux"


def kpis_target(rows: list[dict], motif: str | None = None) -> dict:
    """« Consommation face au target » du Dashboard : conso déclarée et target de l'analyse « Vs TARGET », additionnés par la même fonction que
    la ligne Total, sur les sites qui ont les deux. C10 : `sites_non_mesures` dit combien n'ont pas de conso mesurée (aucun verdict)."""
    from collections import Counter

    from fuel_tracking.services import stock_initial_sources as S

    at = lambda r: r.get("analyse_target") or {}  # noqa: E731
    tab = [r for r in rows if not r.get("boost")]
    avec = [r for r in tab if at(r).get("target_mois_l") is not None]
    comp = [r for r in avec if at(r).get("delta_l") is not None]
    t = {k: x["total"] for k, x in S.totals(comp, enriched=True)["analyse_target"].items()}
    ecart, tgt = None if t["delta_l"] is None else round(-t["delta_l"], 2), t["target_mois_l"]
    pas_un_mois = any((r.get("moteur") or {}).get("type") in ("ANALYSE", "MOIS_MULTIPLES") for r in tab)
    if not comp and motif is None:
        causes = Counter(at(r).get("delta_motif") or "motif non précisé" for r in tab)
        motif = MOTIF_PAS_DE_PROJECTION if pas_un_mois else causes.most_common(1)[0][0] if causes else "aucun site dans le tableau avec ces filtres"
    som = lambda xs, k: round(sum(at(r)[k] for r in xs), 1) if xs else None  # noqa: E731
    return {"total_periode_l": None if pas_un_mois else som(avec, "target_mois_l"), "sites_avec_target": len(avec), "sites_sans_target": len(tab) - len(avec),
            "target_moyen_site_l": round(tgt / len(comp), 1) if comp else None,
            "variation_moyenne_site_l": round(t["estimation_mois_l"] / len(comp), 1) if comp else None, "sites_comparables": len(comp),
            "ecart_global_l": ecart, "ecart_global_pct": round(ecart / tgt * 100, 1) if comp and tgt else None,
            "couverture_pct": round(len(avec) / len(tab) * 100, 1) if tab else None,
            "sites_non_mesures": sum(1 for r in comp if non_mesuree(r.get("moteur"))), "motif_nd": None if comp else motif}


def poser_theorique(e: dict, d: dict | None, motif: str | None) -> None:
    """C8.1 : la ligne du tableau montre les heures, le CPH et les litres du moteur : heures × CPH = litres, partout les mêmes."""
    if not d:
        e.update(conso_retenue_l=None, conso_retenue_source=None, conso_retenue_motif=motif or "conso théorique n.d.",
                 conso_theorique_l=None, conso_theorique_motif=motif or "conso théorique n.d.")
        return
    if d.get("heures") is not None:
        e.update(tm_retenu_h=d["heures"], tm_source=d.get("source"))
    if d.get("cph_l_h") is not None:
        e["cph_l_h"] = d["cph_l_h"]
    if d.get("du"):
        e.update(tm_fenetre_debut=d["du"], tm_fenetre_fin=d["au"])
    ok = d.get("litres") is not None
    e.update(conso_theorique_l=d.get("litres"), conso_theorique_motif=d.get("motif"), conso_retenue_l=d.get("litres"),
             conso_retenue_source=SOURCE_THEO if ok else None, conso_retenue_motif=None if ok else d.get("motif") or motif or "conso théorique n.d.")
    if d.get("non_fiable"):
        e.update(tm_non_fiable=True, tm_non_fiable_motif=d.get("motif"))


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


def totaux_lignes(full: list[dict], hors: list[dict]) -> list[dict]:
    """C11 : la ligne Total est la somme des lignes affichées ; les sites hors tableau et les sites boostés ont chacun la leur, et « Ensemble du
    parc » donne les totaux de l'export Finance. Un site boosté suivi par la chaîne ne compte qu'une fois, par sa ligne hors tableau."""
    from fuel_tracking.services import stock_initial_sources as S

    tab, boost = [x for x in full if not x.get("boost")], [x for x in full if x.get("boost")]
    out = []

    def ligne(cle, lib, xs, note=None):
        out.append({"cle": cle, "libelle": f"{lib} ({len(xs)})", "sites": len(xs), "note": note, "totaux": S.totals(xs, enriched=True)})

    if tab or not boost:
        ligne("tableau", "Total", tab, "somme des lignes affichées, avec les filtres en cours")
    if boost:
        ligne("boostes", "Sites boostés, hors bilan", boost, "sites sans GE fixe : aucun stock suivi, donc hors du bilan matière")
    if hors:
        ligne("hors_tableau", "Sites hors tableau", hors, "sites suivis par la chaîne de stock mais absents de la Base GE (GE mobiles, sites boostés ou sortis du parc)")
        ligne("ensemble", "Ensemble du parc", tab + hors, "Total + sites hors tableau : mêmes totaux que l'export Finance")
    return out


def periode_des_lignes(rows: list[dict]) -> tuple[date | None, date | None]:
    """Période affichée (identique pour toutes les lignes du tableau)."""
    for r in rows:
        p = r.get("periode") or {}
        if p.get("debut") and p.get("fin"):
            return tuple(x if isinstance(x, date) else date.fromisoformat(str(x)[:10]) for x in (p["debut"], p["fin"]))
    return None, None


def regle_affichee(rows: list[dict], d2: date) -> dict:
    """Règle de certification de la période : celle qui a servi au calcul enregistré, sinon celle en vigueur le 1er du mois."""
    from fuel_tracking.services import regle_certification as RC

    return next((r["moteur"]["regle"] for r in rows if (r.get("moteur") or {}).get("regle")), None) or RC.resume(RC.regle_du_mois(d2.year, d2.month))


def seuil_unique(theorique, mu: dict | None = None) -> float:
    """Seuil de certification, avec la règle qui a servi au calcul de la ligne (`mu["regle"]`) ; sans elle, max(50 L ; 5 %)."""
    return cs.seuil_litres(theorique, (mu or {}).get("regle"))


def motif_bilan(mu: dict) -> str | None:
    """Site non certifié dont l'écart DU MOIS tient dans le seuil : c'est le bilan terrain, plus long que le mois, qui le dépasse."""
    b = mu.get("bilan_terrain")
    if mu.get("type") not in ("MOIS", "MOIS_MULTIPLES") or mu.get("certifie") or not b or mu.get("ecart_l") is None:
        return None
    if abs(mu["ecart_l"]) > seuil_unique(theo_comparee(mu), mu) or abs(b["ecart_l"]) <= b["seuil_l"]:
        return None
    deb, fin = (date.fromisoformat(b[k]) for k in ("debut", "fin"))
    return f"le bilan terrain du {deb:%d/%m} au {fin:%d/%m} dépasse son seuil ({cs._fmt(abs(b['ecart_l']))} > {cs._fmt(b['seuil_l'])}) : à qualifier"


def motif_non_certifie(mu: dict) -> str:
    """Pourquoi un site du mois n'est pas certifié. « Écart hors seuil » seulement quand c'est la vraie raison."""
    from fuel_tracking.services import certification_terrain as CT

    return (motif_negatif(mu) if mu.get("certification") == CT.VARIATION_NEGATIVE else None) or (motif_bilan(mu) or mu.get("motif")
            or {cs.A_VALIDER_RESERVE: "relevé converti en litres avec réserve : à valider",
                CT.A_RECERTIFIER: "chiffres changés depuis la décision : à recertifier",
                CT.NON_CERTIFIE: "bilan refusé ou contesté par le validateur"}.get(mu.get("certification"))
            or "écart hors seuil, à qualifier")


def certification(row: dict) -> dict:
    """Certification de la ligne : celle des bilans terrain (mois entier) ; une période d'analyse n'est jamais certifiée."""
    from fuel_tracking.services.regle_certification import formule_seuil

    mu = row["moteur"]
    base = {"code": mu.get("certification"), "regle_version": "v1.2.1", "regle": f"|écart| ≤ {formule_seuil(mu.get('regle'))}, entre deux relevés réels (§ 15.3)", "ecart_l": mu.get("ecart_l"),
            "seuil_l": None, "ratio": None, "garde_fou": False, "statut_terrain": mu.get("certification")}
    if mu["type"] in ("MOIS", "MOIS_MULTIPLES") and mu.get("certification"):
        if mu["certifie"]:
            return {**base, "statut": "CERTIFIE", "libelle": mu["certification_libelle"], "motif": None}
        if mu["certification"] in (cs.PERIODE_OUVERTE, cs.NON_CALCULABLE, cs.NON_CERTIFIABLE):
            return {**base, "statut": "NON_CALCULABLE", "libelle": mu["certification_libelle"], "motif": mu.get("motif") or mu["certification_libelle"]}
        return {**base, "statut": "NON_CERTIFIE", "libelle": mu["certification_libelle"], "motif": motif_non_certifie(mu)}
    if mu.get("non_certifiable") and mu.get("conso_l") is not None:     # A2 : dit « non certifiable », hors des compteurs dans / hors seuil
        return {**base, "statut": "NON_CALCULABLE", "code": cs.NON_CERTIFIABLE, "libelle": "Non certifiable", "motif": mu["non_certifiable"]}
    # D4 : pas de statut de bilan ; dit lequel des cas, jamais « non calculable » pour tous
    code, m_ = SANS_OBJET, "période d'analyse (§ 5.2), pour information ; choisir un mois entier"
    if mu.get("hors_chaine"):
        code, m_ = HORS_SUIVI, mu.get("motif")
    elif mu["type"] in ("MOIS", "MOIS_MULTIPLES") and not mu.get("mois_bloque"):
        code, m_ = SANS_BILAN, mu.get("motif") or "aucun bilan entre deux relevés réels ne touche ce mois"
    elif mu.get("conso_l") is None:
        code, m_ = CONSO_ND, mu.get("motif")
    return {**base, "statut": "NON_CALCULABLE", "code": code, "libelle": AUTRES_STATUTS[code], "motif": m_}


ND_NON_MESUREE = "conso non mesurée"


def non_mesuree(mu: dict | None) -> str | None:
    """C10 : mois entier dont la conso n'est pas mesurée entre deux relevés réels : aucun verdict face au mois précédent ni au target."""
    if not mu or mu.get("type") != "MOIS" or mu.get("conso_mesuree"):
        return None
    m = mu.get("non_certifiable") or mu.get("motif") or mu.get("certification_libelle") or "aucun relevé réel de fin"
    return f"Conso non mesurée : {str(m).rstrip('.')}. Aucun verdict tant qu'aucun relevé réel ne ferme le mois."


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
                                  tol if tol is not None else S.SEUIL_ALERTE_MENSUELLE_L, S._seuil_formule(mini, pct, n1) if tol is not None else None)
    nm = non_mesuree(mu)
    if nm:
        al, am_, ad = None, nm, nm
    return {**am, "estimation_mois_l": est, "conso_n1_l": n1, "equivalent_n1_l": n1, "delta_l": delta, "delta_motif": dm,
            "equivalent_n1_motif": None if n1 is not None else "conso du mois précédent absente de la clôture pour ce site",
            "fichier_n1": None, "periode_n1": None, "tolerance_l": tol, "seuil_alerte_l": tol,
            "tolerance_formule": None if tol is None else f"{S._seuil_formule(mini, pct, n1)} = {S._l0(tol)}",
            "alerte_nd": ND_NON_MESUREE if nm else None, "alerte": al, "alerte_motif": am_ or dm, "alerte_detail": ad or (f"Calcul impossible : {dm}." if dm else None),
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
                    f"{cle}_releve_l": v, f"{cle}_date_releve": b.get("date"), f"{cle}_date_estimee": b.get("date"), f"{cle}_taux_lib": None,
                    f"{cle}_statut": b.get("statut"), f"{cle}_confiance": b.get("confiance")})
    mu = row.get("moteur") or {}
    if out.get("stock_fin_mois_l") is not None and mu.get("taux_projection_l_j") is not None:
        out.update(stock_fin_taux_l_j=mu["taux_projection_l_j"], stock_fin_taux_lib=mu.get("taux_projection_source"))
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

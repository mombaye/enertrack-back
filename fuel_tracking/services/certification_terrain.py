"""Règle de certification unique (addendum v1.2.1 § 15.3, décision de l'Energy Desk du 23/12/2026), sur les bilans terrain.

1. Qualité des données : seul un bilan de relevé réel à relevé réel est certifiable ; période ouverte ou borne projetée :
   jamais certifiable, même pour un administrateur (T24). Relevé réel mais conversion en litres incertaine : au mieux
   « certifié avec réserve », par le validateur, avec un commentaire.
2. Verdict automatique : |écart| ≤ max(50 L ; 5 %) → certifié sans clic ; au-delà → « à qualifier ».
3. Validateur (Fuel Manager ou Energy Desk Manager local ; admin) : seulement sur « à qualifier » et « avec réserve » :
   - « à qualifier » : le bouton Certifier reste inactif tant que l'écart n'est pas qualifié : vol / vidange validés dans
     ENOC, ou action QUALIFIER (vol, vidange, fuite → litres en pertes qualifiées ; erreur de relevé → sans perte) ;
     il peut refuser avec un motif (reste non certifié) ;
   - « avec réserve » : certifier avec réserve (commentaire obligatoire) ou refuser ;
   - un bilan certifié automatiquement peut être contesté, motif obligatoire.
4. A_RECERTIFIER : une décision prise sur des chiffres qui ont changé depuis (livraison saisie en retard, relevé corrigé)
   ne vaut plus ; le bilan repasse « à recertifier ». Si le mois est gelé, l'effet Finance passe en régularisation (R6).
5. Un seul compteur : les mêmes statuts servent à tous les écrans (T21)."""
from __future__ import annotations

from django.utils import timezone

from fuel_tracking.services import chaines_stock as cs

CERTIFIE_AVEC_RESERVE = "CERTIFIE_AVEC_RESERVE"
NON_CERTIFIE = "NON_CERTIFIE"
A_RECERTIFIER = "A_RECERTIFIER"
VARIATION_NEGATIVE = "VARIATION_NEGATIVE"      # D3 (30/12/2026) : la cuve aurait gagné du carburant ; jamais « à qualifier », partout le même compteur
REFUSE, CONTESTE, QUALIFIE = "REFUSE", "CONTESTE", "QUALIFIE"
NATURES_ECART = {"VOL": "Vol", "VIDANGE": "Vidange", "FUITE": "Fuite", "ERREUR_RELEVE": "Erreur de relevé"}
NATURES_PERTE = ("VOL", "VIDANGE", "FUITE")   # litres comptés en pertes qualifiées ; erreur de relevé : aucune perte
FERMES_A_LA_DECISION = (cs.PERIODE_OUVERTE, cs.NON_CALCULABLE, cs.NON_CERTIFIABLE)   # jamais certifiables, même par un administrateur
CERTIFIES = (cs.CERTIFIE, cs.CERTIFIE_ECART_QUALIFIE, CERTIFIE_AVEC_RESERVE)
LIBELLES = {
    cs.CERTIFIE: "Certifié", cs.CERTIFIE_ECART_QUALIFIE: "Certifié, écart qualifié", CERTIFIE_AVEC_RESERVE: "Certifié avec réserve",
    cs.A_QUALIFIER: "À qualifier", cs.A_VALIDER_RESERVE: "Avec réserve, à valider", NON_CERTIFIE: "Non certifié",
    VARIATION_NEGATIVE: "Non certifié · variation négative",
    A_RECERTIFIER: "À recertifier", cs.NON_CERTIFIABLE: "Non certifiable", cs.PERIODE_OUVERTE: "Période ouverte",
    cs.NON_CALCULABLE: "Bilan terrain non calculable",      # D4 : à ne pas confondre avec « Conso non calculable » (chaîne comptable)
}
NON_CERTIFIES = (cs.A_QUALIFIER, cs.A_VALIDER_RESERVE, NON_CERTIFIE, A_RECERTIFIER, VARIATION_NEGATIVE)      # bilan fermé ou conso impossible : à traiter
A_TRAITER = (VARIATION_NEGATIVE, cs.A_QUALIFIER, cs.A_VALIDER_RESERVE, A_RECERTIFIER)      # attendent une décision du validateur


class DecisionRefusee(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def empreinte(b) -> dict:
    f = lambda v: None if v is None else round(float(v), 1)  # noqa: E731
    return {"fin_jour": b.fin_jour.isoformat() if b.fin_jour else None, "fin_stock_l": f(b.fin_stock_l),
            "variation_retenue_l": f(b.variation_retenue_l), "conso_theorique_l": f(b.conso_theorique_l), "statut_auto": b.statut}


def statut_effectif(b) -> str:
    if b.statut in FERMES_A_LA_DECISION:
        return b.statut
    if b.decision == QUALIFIE:
        if b.qualification_nature in NATURES_PERTE:
            # les litres qualifiés sont des pertes du bilan : le verdict recalculé dit si l'écart restant est dans le seuil
            return cs.CERTIFIE_ECART_QUALIFIE if b.statut in (cs.CERTIFIE, cs.CERTIFIE_ECART_QUALIFIE) else b.statut
        return cs.CERTIFIE_ECART_QUALIFIE if (b.decision_empreinte or {}) == empreinte(b) else A_RECERTIFIER
    if b.decision:
        if (b.decision_empreinte or {}) != empreinte(b):
            return A_RECERTIFIER
        return CERTIFIE_AVEC_RESERVE if b.decision == CERTIFIE_AVEC_RESERVE else NON_CERTIFIE
    if b.statut == cs.A_QUALIFIER and b.variation_retenue_l is not None and float(b.variation_retenue_l) < -cs.EPS_L:
        return VARIATION_NEGATIVE
    return b.statut


def peut_valider(user) -> bool:
    from fuel_tracking import droits_fuel as DF

    return DF.peut(user, DF.CERTIFIER) or getattr(user, "role_fuel", "") == DF.FUEL_MANAGER


def actions(b, user=None) -> list[str]:
    """Actions possibles du validateur sur ce bilan (le front n'affiche que celles-ci)."""
    if user is not None and not peut_valider(user):
        return []
    st, auto = statut_effectif(b), b.statut
    if auto in FERMES_A_LA_DECISION:
        return []
    out = []
    if b.decision:
        out.append("ANNULER")
    if auto == cs.A_VALIDER_RESERVE and st != CERTIFIE_AVEC_RESERVE:
        out.append("CERTIFIER_RESERVE")
    if auto == cs.A_QUALIFIER and b.decision != QUALIFIE:
        out.append("QUALIFIER")
    if auto in (cs.A_QUALIFIER, cs.A_VALIDER_RESERVE) and b.decision not in (REFUSE, QUALIFIE):
        out.append("REFUSER")
    if auto in (cs.CERTIFIE, cs.CERTIFIE_ECART_QUALIFIE) and b.decision != CONTESTE:
        out.append("CONTESTER")
    return out


def decider(bilan_id: int, action: str, motif: str, user, nature: str = "", litres=None) -> dict:
    from fuel_tracking.models import BilanTerrain

    if not peut_valider(user):
        raise DecisionRefusee("Réservé au Fuel Manager, à l'Energy Desk Manager local et aux administrateurs.", 403)
    b = BilanTerrain.objects.filter(pk=bilan_id).first()
    if b is None:
        raise DecisionRefusee("Bilan introuvable.", 404)
    action, motif = (action or "").upper(), (motif or "").strip()
    if b.statut in FERMES_A_LA_DECISION:
        raise DecisionRefusee("Bilan non certifiable : une borne n'est pas un relevé réel (période ouverte).")
    if action == "CERTIFIER" and b.statut == cs.A_QUALIFIER:
        raise DecisionRefusee("Écart au-delà du seuil : qualifier l'écart (vol, vidange, fuite, erreur de relevé) avant de certifier.")
    if action not in actions(b):
        raise DecisionRefusee(f"Action « {action} » impossible sur un bilan « {LIBELLES.get(statut_effectif(b), b.statut)} ».")
    if action != "ANNULER" and not motif:
        raise DecisionRefusee("Motif / commentaire obligatoire.", 400)
    q_nature, q_l = "", None
    if action == "QUALIFIER":
        q_nature = (nature or "").upper()
        if q_nature not in NATURES_ECART:
            raise DecisionRefusee("Nature de l'écart obligatoire : vol, vidange, fuite ou erreur de relevé.", 400)
        if q_nature in NATURES_PERTE:
            try:
                q_l = round(float(str(litres).replace(",", ".")), 3)
            except (TypeError, ValueError):
                raise DecisionRefusee("Litres qualifiés obligatoires (nombre positif).", 400) from None
            if q_l <= 0:
                raise DecisionRefusee("Litres qualifiés obligatoires (nombre positif).", 400)
    if action == "ANNULER":
        b.decision, b.decision_motif, b.decision_par, b.decision_le, b.decision_empreinte = "", "", None, None, {}
        b.qualification_nature, b.qualification_l = "", None
    elif action == "QUALIFIER":
        b.decision, b.decision_motif, b.decision_par, b.decision_le = QUALIFIE, motif, user, timezone.now()
        b.qualification_nature, b.qualification_l, b.decision_empreinte = q_nature, q_l, empreinte(b)
    else:
        b.decision = {"CERTIFIER_RESERVE": CERTIFIE_AVEC_RESERVE, "REFUSER": REFUSE, "CONTESTER": CONTESTE}[action]
        b.decision_motif, b.decision_par, b.decision_le, b.decision_empreinte = motif, user, timezone.now(), empreinte(b)
    b.save(update_fields=["decision", "decision_motif", "decision_par", "decision_le", "decision_empreinte",
                          "qualification_nature", "qualification_l"])
    if action in ("QUALIFIER", "ANNULER") and (q_l or b.decision == ""):
        _recalculer_site(b.site_id)   # les pertes qualifiées entrent dans le bilan et dans la chaîne comptable
        b.refresh_from_db()
    return ligne(b, user)


def _recalculer_site(site_id: str) -> None:
    """Recalcul immédiat du site sur le mois ouvert de la chaîne (sinon : au calcul de la nuit)."""
    import logging

    from fuel_tracking.services import chaine_comptable as CC

    try:
        m = CC.mois_ouvert()
        if m and CC.mois_calculable(m)[0]:
            CC.calculer_mois(m, {site_id})
    except CC.SourcesNonLues as e:       # décision enregistrée ; elle entre dans les chiffres au prochain calcul complet
        logging.getLogger(__name__).warning("Site %s pas recalculé après la décision : %s", site_id, e)
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("Recalcul du site %s après qualification impossible", site_id)


def ligne(b, user=None) -> dict:
    st = statut_effectif(b)
    f = lambda v: None if v is None else float(v)  # noqa: E731
    return {"id": b.pk, "site_id": b.site_id, "mois": b.mois,
            "debut": {"jour": b.debut_jour.isoformat(), "stock_l": f(b.debut_stock_l), "source": b.debut_source},
            "fin": ({"jour": b.fin_jour.isoformat(), "stock_l": f(b.fin_stock_l), "source": b.fin_source} if b.fin_jour else None),
            "entrees_l": f(b.entrees_l), "pertes_qualifiees_l": f(b.pertes_qualifiees_l), "variation_brute_l": f(b.variation_brute_l),
            "variation_retenue_l": f(b.variation_retenue_l), "conso_theorique_l": f(b.conso_theorique_l), "ecart_l": f(b.ecart_l),
            "seuil_l": f(b.seuil_l), "statut_auto": b.statut, "statut": st, "libelle": LIBELLES.get(st, st), "motif": b.motif or None,
            "certifie": st in CERTIFIES, "reserve_conversion": b.reserve_conversion, "bornes_figees": b.bornes_figees,
            "donnees_refusees": b.donnees_refusees, "decision": b.decision or None, "decision_motif": b.decision_motif or None,
            "decision_par": (b.decision_par.get_full_name() or b.decision_par.username) if b.decision_par else None,
            "decision_le": b.decision_le, "actions": actions(b, user),
            "qualification": ({"nature": b.qualification_nature, "libelle": NATURES_ECART.get(b.qualification_nature, b.qualification_nature),
                               "litres": f(b.qualification_l)} if b.qualification_nature else None)}


def bilans_du_mois(mois: str, site_id: str | None = None):
    """Bilans qui touchent le mois : début avant la fin du mois et fin après le début du mois (ou ouverts)."""
    from django.db.models import Q

    from fuel_tracking.models import BilanTerrain
    from fuel_tracking.services.chaine_comptable import _am

    a, m = _am(mois)
    j0, j = cs.dernier_jour(*cs.mois_precedent(a, m)), cs.dernier_jour(a, m)
    qs = BilanTerrain.objects.select_related("decision_par").filter(debut_jour__lt=j).filter(Q(fin_jour__gt=j0) | Q(fin_jour__isnull=True))
    if site_id:
        qs = qs.filter(site_id=site_id.upper())
    return qs.order_by("site_id", "debut_jour")


def compteurs(mois: str, filtre=None) -> dict:
    """Le compteur unique (T21) : statuts effectifs des bilans qui touchent le mois, et sites certifiés."""
    from collections import Counter

    qs = bilans_du_mois(mois)
    if filtre is not None:
        qs = qs.filter(site_id__in=[str(s).upper() for s in filtre])
    qs = list(qs)
    # Un bilan dont la fin est estimée ne mesure rien (P1-14) : il compte dans le total des sites, jamais dans les certifiés.
    sites = statuts_par_site(mois, bilans=qs)
    # D4 : un site peut avoir deux bilans dans le mois ; les écrans affichent `statuts` (des sites), jamais `bilans`
    return {"bilans": dict(Counter(statut_effectif(b) for b in qs)), "sites": len(sites), "sites_certifies": sum(x["certifie"] for x in sites.values()),
            "statuts": dict(Counter(x["statut"] for x in sites.values())), "libelles": LIBELLES}


def sites_negatifs(mois: str) -> set[str]:
    """Sites dont la conso déclarée du mois serait négative (elle est n.d.) : la cuve finit plus haut que tout ce qui y est entré."""
    from fuel_tracking.models import LigneFinanceSite

    return {str(s).upper() for s, v in LigneFinanceSite.objects.filter(mois=mois, detail__has_key="conso_negative_l").values_list("site_id", "detail__conso_negative_l")
            if v is not None}


GRAVITE = (A_RECERTIFIER, VARIATION_NEGATIVE, cs.A_QUALIFIER, cs.A_VALIDER_RESERVE, NON_CERTIFIE, cs.NON_CERTIFIABLE, cs.NON_CALCULABLE, cs.PERIODE_OUVERTE)


def statuts_par_site(mois: str, sites=None, bilans: list | None = None) -> dict[str, dict]:
    """Statut de certification de chaque site pour le mois (règle unique) : certifié si tous ses bilans le sont ; sinon le
    statut le plus à traiter. Sert à la page « Bilan de stock par site » (T21 : même compteur que Suivi Conso)."""
    par: dict[str, list[str]] = {}
    ecarts: dict[tuple[str, str], dict] = {}
    motifs: dict[tuple[str, str], str] = {}
    mesures: dict[str, list] = {}
    qs = bilans_du_mois(mois) if bilans is None else bilans
    if sites is not None and bilans is None:
        qs = qs.filter(site_id__in=[str(s).upper() for s in sites])
    negatifs = sites_negatifs(mois)
    for b in qs:
        st = statut_effectif(b)
        par.setdefault(b.site_id, []).append(st)
        if b.fin_jour and b.motif:
            motifs.setdefault((b.site_id, st), b.motif)
        if b.fin_jour and b.variation_retenue_l is not None and (b.motif or "") != BORNE_ESTIMEE:
            mesures.setdefault(b.site_id, []).append(b)
        if b.fin_jour and b.ecart_l is not None and b.seuil_l is not None:
            x = {"debut": b.debut_jour.isoformat(), "fin": b.fin_jour.isoformat(), "ecart_l": float(b.ecart_l), "seuil_l": float(b.seuil_l)}
            v = ecarts.get((b.site_id, st))
            if v is None or abs(x["ecart_l"]) - x["seuil_l"] > abs(v["ecart_l"]) - v["seuil_l"]:
                ecarts[(b.site_id, st)] = x                # le bilan le plus au-delà de son seuil
    out = {}
    for sid, sts in par.items():
        if all(s in CERTIFIES for s in sts):
            st = CERTIFIE_AVEC_RESERVE if CERTIFIE_AVEC_RESERVE in sts else (
                cs.CERTIFIE_ECART_QUALIFIE if cs.CERTIFIE_ECART_QUALIFIE in sts else cs.CERTIFIE)
        else:
            st = next(g for g in GRAVITE + tuple(sts) if g in sts)
        lu, m = st, _mesure(mesures.get(sid))
        # D3 : une seule définition pour tous les écrans. Non certifié, avec une conso déclarée ou une variation mesurée négative.
        if st not in CERTIFIES and (sid in negatifs or (m and m["variation_l"] < -cs.EPS_L)):
            st = VARIATION_NEGATIVE
        # `statut_bilan` : ce que disent les relevés (bilan fermé, ouvert…), avant la lecture du signe
        out[sid] = {"statut": st, "statut_bilan": cs.A_QUALIFIER if lu == VARIATION_NEGATIVE else lu, "libelle": LIBELLES.get(st, st), "certifie": st in CERTIFIES, "bilans": len(sts), "bilan": ecarts.get((sid, lu)),
                    "motif": motifs.get((sid, lu)), "mesure": m}
    return out


BORNE_ESTIMEE = "borne estimée"      # Borne.motif_non_certifiable d'un relevé estimé


def _mesure(bs: list | None) -> dict | None:
    """C8.2 : variation de stock mesurée entre deux relevés réels (bilans fermés du mois, à leurs dates), avec la théorique des mêmes dates.
    Un bilan dont une borne est estimée n'en fait pas partie."""
    if not bs:
        return None
    theo = None if any(b.conso_theorique_l is None for b in bs) else round(sum(float(b.conso_theorique_l) for b in bs), 3)
    var = round(sum(float(b.variation_retenue_l) for b in bs), 3)
    # D1 : plusieurs bilans dans le mois, chacun a son seuil ; le site est dans le seuil si tous le sont
    parts = [{"variation_l": float(b.variation_retenue_l), "conso_theorique_l": None if b.conso_theorique_l is None else float(b.conso_theorique_l)} for b in bs]
    from fuel_tracking.services.lecture_tableau import base_variation

    return {**({"parts": parts} if len(bs) > 1 else {}), **base_variation(bs), "variation_l": var, "conso_theorique_l": theo, "debut": min(b.debut_jour for b in bs).isoformat(), "fin": max(b.fin_jour for b in bs).isoformat(),
            "bilans": len(bs), "non_confirmee": any((b.motif or "") in (cs.NON_CONFIRMEE, cs.SANS_QUANTITE) for b in bs)}


def compteur_du_mois(debut, fin, sites=None) -> dict | None:
    """Compteur unique d'un mois entier, pour les écrans qui avaient le leur (Contrôle CPH, Validation conso) ; None avant la règle
    unique ou hors mois entier : ces écrans gardent alors leur propre compte. `sites` : écran filtré (pays, zone)."""
    if fin is None or debut is None or debut.day != 1 or (debut.year, debut.month) != (fin.year, fin.month) or fin != cs.dernier_jour(fin.year, fin.month):
        return None
    m = mois_regle_unique(fin)
    c = compteurs(m, sites) if m else None
    return {"mois": m, **c} if c and c["sites"] else None      # aucun bilan terrain calculé : pas de compteur, jamais « 0 certifié »


def mois_regle_unique(fin) -> str | None:
    """Mois (AAAA-MM) de la date de fin si la règle unique s'y applique (≥ premier mois de la chaîne), sinon None."""
    from fuel_tracking.services import chaine_comptable as CC

    if fin is None:
        return None
    pm = CC.premier_mois()
    m = fin.strftime("%Y-%m")
    return m if pm and m >= pm else None

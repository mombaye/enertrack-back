"""Onglet « Contrôle des données ENOC » (P1-9, demande du Fuel Manager du 28/12/2026) : la liste des anomalies à corriger dans
ENOC avant la clôture, une ligne par anomalie, exportable vers Excel. Lecture seule : rien n'est corrigé ni inventé ici.

Les motifs de refus des tickets sont ceux du moteur (chaines_stock.lire_ticket et valeur_borne) : ce que la liste montre est
exactement ce que le calcul du mois a écarté."""
from __future__ import annotations

import hashlib
import io
import logging
from datetime import date, datetime, timedelta

from django.utils import timezone

from fuel_tracking.services import chaines_stock as cs

logger = logging.getLogger(__name__)

REFUSE, RECENT, ANCIEN, SANS_REF, PONCTION, COMPTEUR, FUTUR, MUET, NON_INTEGRE = (
    "TICKET_REFUSE", "VALIDE_RECENT", "VALIDE_ANCIEN", "SANS_NUMERO", "PONCTION_SANS_RETRAIT", "COMPTEUR_SUSPECT", "DATE_FUTURE",
    "SANS_DONNEE", "NON_INTEGRE")
CONTREDIT = "ZERO_LITRE_AVEC_CM"
SANS_MOIS = "PERTE_SANS_MOIS"
APRES_CLOTURE = "LIVRAISON_APRES_CLOTURE"
NEGATIF, RELEVE, HORS_GE = "CONSO_NEGATIVE", "RELEVE_A_FAIRE", "LIVRAISON_SANS_GE"
TYPES = {
    NEGATIF: "Stock ou conso négatif : à corriger, envoi bloqué",
    RELEVE: "Relevé à faire : cuve vide probable ou conso non estimable",
    HORS_GE: "Livraison sur un site sans GE ni cuve (S5)",
    REFUSE: "Ticket refusé comme borne (la quantité reste une entrée)",
    RECENT: "Validé non clôturé, ou clôturé sans quantité réalisée : compté, bilan non certifiable",
    ANCIEN: "Validé non clôturé depuis trop longtemps, non compté",
    NON_INTEGRE: "Ticket terminé mais non compté",
    SANS_REF: "Mouvement sans numéro ENOC, non compté",
    SANS_MOIS: "Vol, vidange ou écart de stock sans mois concerné, non compté",
    APRES_CLOTURE: "Livraison de novembre clôturée dans ENOC après le gel : peut manquer aux chiffres reçus par la Finance",
    PONCTION: "Ponction ajoutée sans retrait sur un site source",
    COMPTEUR: "Compteur horaire suspect",
    CONTREDIT: "0 L saisi avec une hauteur de cuve en cm",
    FUTUR: "Date dans le futur",
    MUET: "Site GE sans donnée ENOC depuis J−15",
}
COLONNES = (("type_libelle", "Anomalie"), ("site_id", "Site"), ("site_name", "Nom"), ("region", "Région"), ("ref", "N° de demande"),
            ("jour", "Date"), ("nature", "Type"), ("technicien", "Technicien"), ("avant_l", "Niveau avant (L)"), ("quantite_l", "Quantité (L)"),
            ("apres_l", "Niveau après (L)"), ("valeur", "Autre valeur"), ("motif", "Motif"))
PONCTION_JOURS = 7          # retrait cherché à ± 7 jours sur le site source
COMPTEUR_SITES_MIN = 3      # même valeur relevée sur au moins 3 sites
CACHE = "fuel-controle-enoc-v6:"


def _cc():
    from fuel_tracking.services import chaine_comptable as CC

    return CC


def _gardiens_futurs(sites: set[str], apres: date) -> list[dict]:
    """Relevés de gardien ENOC datés après `apres` (find seulement)."""
    from django.conf import settings

    from fuel_tracking.services.enoc_mongo_service import _connect
    from fuel_tracking.services.stock_initial_sources import _enoc_day, _parse_guard_doc

    lim = apres + timedelta(days=1)
    client = _connect()
    try:
        docs = list(client[settings.ENOC_MONGO_DB_NAME].fuel_level_readings.find({"$or": [
            {"date_releve": {"$gte": lim.isoformat(), "$lt": "2100"}},
            {"date_releve": {"$gte": datetime.combine(lim, datetime.min.time())}}]}))
    finally:
        client.close()
    out = []
    for d in docs:
        s, j = str(d.get("site_id") or "").upper(), _enoc_day(d.get("date_releve"))
        if s in sites and j and j > apres:
            out.append({"site_id": s, "jour": j, "technicien": d.get("submitted_by_name") or d.get("submitted_by"),
                        "litres": _parse_guard_doc(d)["litres"], "ref": str(d.get("code") or "") or None})
    return out


def _apres_cloture(mois: str, dems: dict, tickets: list) -> list[dict]:
    """T34 : premier mois de la chaîne seulement. Livraison du mois clôturé dans l'Excel, faite avant le relevé de départ et clôturée dans
    ENOC après le gel de ce mois (ou après l'import de la clôture, s'il est plus ancien) : le stock de départ en tient déjà compte, mais
    ses litres peuvent manquer aux livraisons et à la conso reçues par la Finance (à vérifier : l'Excel peut déjà l'avoir comptée).
    Signalée, jamais ajoutée au calcul. Une livraison faite après le relevé de départ est déjà dans les mouvements du mois."""
    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ

    CC = _cc()
    dem = CC.mois_demarrage()
    if not dem or not dems or CC._mois(*cs.mois_precedent(*CC._am(mois))) != dem:
        return []
    # l'Excel a pu être arrêté avant son import ici : la plus ancienne des deux dates
    fin_gel = timezone.make_aware(datetime.combine(CC.gel_de(dem) + timedelta(days=1), datetime.min.time()))
    import_le = min([fin_gel, *(d.importe_le for d in dems.values())])
    clos = {ref: q for ref, q in EQ.objects.filter(closed_at__gt=import_le).exclude(enoc_reference__isnull=True)
            .values_list("enoc_reference", "closed_at")}
    out = []
    for site, brut, t in tickets:
        if t.ref not in clos or t.statut != "TERMINEE" or t.type not in ("LIVRAISON", "RAJOUT"):
            continue
        jr = t.realise_le
        q = t.realise_l if t.realise_l is not None else t.approuve_l
        if jr is None or not q or f"{jr:%Y-%m}" != dem or jr > dems[site].date_releve:
            continue
        out.append({"site": site, "jour": jr, "ref": t.ref, "tech": brut["technician_name"], "q": q,
                    "nature": "Carte Total" if brut["type_family"] == "TOTAL_CARD" else "Livraison" if t.type == "LIVRAISON" else "Ponction, ajout",
                    "motif": f"clôturée dans ENOC le {CC._jour(clos[t.ref]):%d/%m/%Y}, après le gel de novembre : le stock n'est pas touché "
                             f"(relevé de départ du {dems[site].date_releve:%d/%m/%Y}). À vérifier : ces litres peuvent manquer aux livraisons de "
                             "novembre (clôture : " + ("livraisons du site n.d.)" if dems[site].livraisons_mois_l is None else
                                                       f"{cs._fmt(float(dems[site].livraisons_mois_l))} livrés sur ce site)")})
    return out


def _compteurs(sites: set[str], d0: date, d1: date, tickets, contredits: list | None = None, avert: list | None = None) -> list[tuple]:
    """(site, jour, valeur, référence, technicien) de chaque compteur horaire saisi dans la période. `contredits` reçoit les relevés
    de gardien à 0 L avec une hauteur en cm (site, jour, cm), lus en même temps."""
    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ
    from fuel_tracking.services import releves_terrain_enoc as TE
    from fuel_tracking.services import stock_initial_sources as SI

    CC = _cc()
    out = []
    qs = (EQ.objects.exclude(execution_state="REJETEE").filter(site_id_resolved__in=list(sites))
          .exclude(generator_hourmeter_before_h__isnull=True, generator_hourmeter_after_h__isnull=True)
          .values_list("site_id_resolved", "actual_operation_at", "accounting_at", "generator_hourmeter_before_h",
                       "generator_hourmeter_after_h", "enoc_reference", "technician_name"))
    for s, reel, compta, av, ap, ref, tech in qs:
        j, v = CC._jour(reel or compta), ap if ap is not None else av
        if j and d0 <= j <= d1 and v is not None:
            out.append((s.upper(), j, float(v), ref, tech))
    for (s, j), r in TE.releves(sites, d0, d1).items():
        if r.get("compteur") is not None:
            out.append((s, j, float(r["compteur"]), r.get("ref"), None))
    try:
        guards, err = SI._guard_readings({(s, j) for s in sites for j in CC._jours(d0, d1)})
    except Exception:  # noqa: BLE001
        guards, err = {}, "illisible"
    if err and avert is not None:        # une panne d'ENOC ne passe jamais pour une absence de relevé
        avert.append("ENOC : relevés de gardien non lus pour le moment. Un site relevé seulement par son gardien peut apparaître à tort sans "
                     "relevé réel, ici et dans le calcul du mois : relancer le calcul quand ENOC répond.")
    for (s, j), g in (guards or {}).items():
        if contredits is not None and (g or {}).get("cm_sans_litres"):
            contredits.append((str(s).upper(), j, float(g["cm_sans_litres"])))
        if (g or {}).get("compteur") is not None:
            out.append((str(s).upper(), j, float(g["compteur"]), "relevé de gardien", None))
    return out


def anomalies(mois: str, au: date | None = None) -> dict:
    """Toutes les anomalies du mois : {"lignes": [...], "avertissements": [...]}. Sans filtre."""
    from fuel_tracking.models import DemarrageChaineStock as Dem, FuelMovement as MV
    from fuel_tracking.services import declarations_pertes_enoc as DP

    CC = _cc()
    a, m = CC._am(mois)
    au = au or timezone.localdate()
    d0, j = date(a, m, 1), cs.dernier_jour(a, m)
    d1 = min(j + timedelta(days=cs.FENETRE_APRES_J), au)
    gel = max(au, CC.gel_de(mois))
    dems = {d.site_id: d for d in Dem.objects.all()}
    ge = {s for s, d in dems.items() if not CC.sans_cuve(d)}
    caps = CC._capacites(ge)
    lignes: list[dict] = []
    avert: list[str] = []
    notes: list[str] = []
    # A5 : même règle de comptage que la vue Direction = les lignes Finance du mois
    finance = CC.resume(mois)["lignes"]
    comptees = {(y["site_id"], x["ref"]) for y in finance for x in CC.mouvements_du_mois(y) if x["statut"] in (cs.NON_CONFIRMEE, cs.SANS_QUANTITE)}
    lo_valide = d0 - timedelta(days=CC.age_max_ticket())     # validée plus tôt : elle relevait déjà de la clôture précédente
    anciens = [0, 0.0]

    def ajouter(typ, site, motif, jour=None, ref=None, tech=None, nature=None, avant=None, q=None, apres=None, valeur=None, compte=None,
                nom=None, region=None):
        d = dems.get(site)
        lignes.append({"type": typ, "type_libelle": TYPES[typ], "site_id": site, "site_name": getattr(d, "site_name", None) or nom,
                       "region": getattr(d, "region", None) or region or None, "ref": ref or None, "jour": jour.isoformat() if jour else None,
                       "nature": nature, "technicien": (str(tech).strip() or None) if tech else None, "avant_l": avant, "quantite_l": q,
                       "apres_l": apres, "valeur": valeur, "motif": motif, "compte": compte})

    rajouts, retraits, tickets = [], [], []
    for site, brut, t in CC.tickets_enoc():
        if site not in dems:
            continue
        tickets.append((site, brut, t))
        nature = {"LIVRAISON": "Livraison", "RAJOUT": "Ponction, ajout", "RETRAIT": "Ponction, retrait"}.get(t.type, t.type)
        if brut["type_family"] == "TOTAL_CARD":
            nature = "Carte Total"
        q = t.realise_l if t.realise_l is not None else t.approuve_l
        avant = t.avant_l if t.avant_l is not None else (0.0 if t.avant_zero else None)
        com = dict(ref=t.ref, tech=brut["technician_name"], nature=nature, avant=avant, q=q, apres=t.apres_l)
        mv, do, motif = cs.lire_ticket(t, gel, CC.age_max_ticket())
        jour = (mv.jour if mv else None) or (do.jour if do else None) or t.realise_le or t.valide_le or t.demande_le
        if jour and jour > au:
            ajouter(FUTUR, site, f"date du {jour:%d/%m/%Y}, après aujourd'hui", jour=jour, **com)
        if t.statut == "VALIDEE":
            v = t.valide_le or t.demande_le
            if v is None or v > d1:
                continue
            if v < lo_valide:
                anciens[0] += 1
                anciens[1] += abs(q or 0)
                continue
            if mv is None and motif and "sans clôture" in motif:
                ajouter(ANCIEN, site, motif, jour=v, compte=False, **com)
            elif mv is not None and ((site, t.ref) in comptees if finance else d0 <= mv.jour <= j):
                ajouter(RECENT, site, f"validé le {v:%d/%m/%Y}, pas encore clôturé : quantité approuvée comptée, bilan non certifiable",
                        jour=v, compte=True, **com)
        elif t.statut == "TERMINEE" and mv is not None and not mv.confirmee and (
                (site, t.ref) in comptees if finance else d0 <= mv.jour <= j):
            ajouter(RECENT, site, "terminé dans ENOC sans quantité réalisée : quantité approuvée comptée, bilan non certifiable",
                    jour=mv.jour, compte=True, **com)
        elif t.statut == "AUTRE" and brut["non_integration_cause"] and t.realise_le and d0 <= t.realise_le <= d1 and t.realise_l:
            ajouter(NON_INTEGRE, site, f"cause : {str(brut['non_integration_cause']).replace('_', ' ').lower()}", jour=t.realise_le,
                    compte=False, **com)
        if jour is None or not (d0 <= jour <= d1):
            continue
        if not t.ref and mv is not None:
            ajouter(SANS_REF, site, "aucun numéro de demande ENOC : le mouvement n'entre pas dans le bilan", jour=jour, compte=False, **com)
            continue
        if do is not None and site in ge:
            v, refus = cs.valeur_borne(do, caps.get(site))
            if v is None and refus:
                ajouter(REFUSE, site, refus, jour=jour, compte=mv is not None, **com)
        if mv is not None and mv.nature == cs.RAJOUT:
            rajouts.append((site, brut, mv, com))
        elif mv is not None and mv.nature == cs.RETRAIT:
            retraits.append([site, mv, False])
    for pk, s, ref, evt, when, q in (DP.filtrer(MV.objects).filter(source_type="ENOC", movement_type__in=list(CC.MOVE_NATURE), site_id__in=list(dems),
                                     retained_in_stock=True, movement_datetime__date__gte=d0, movement_datetime__date__lte=d1)
                                     .exclude(status="REJECTED").values_list("pk", "site_id", "ticket_reference", "source_event_id",
                                                                             "movement_datetime", "quantity_l")):
        if not (ref or evt):
            ajouter(SANS_REF, s, "perte sans numéro ENOC", jour=CC._jour(when), q=None if q is None else float(q), compte=False)

    for x in _apres_cloture(mois, dems, tickets):
        ajouter(APRES_CLOTURE, compte=False, **x)

    # Déclarations saisies à la main dans ENOC, sans le mois concerné : ni comptées, ni oubliées
    if DP.active():
        for s, ref, brut_, q, qui in (MV.objects.filter(source_type="ENOC", source_event_id__startswith=DP.PREFIXE, movement_datetime__isnull=True)
                                      .exclude(status="REJECTED").order_by("site_id", "ticket_reference")
                                      .values_list("site_id", "ticket_reference", "raw_operation_type", "quantity_l", "source_user")):
            ajouter(SANS_MOIS, s, "mois concerné absent (ni champ « Mois concerné », ni mois dans le nom du fichier importé) : non compté "
                                  "tant qu'il n'est pas précisé dans ENOC", ref=ref, tech=qui, nature=DP.NATURES.get(brut_, brut_),
                    q=None if q is None else float(q), compte=False)

    # Ponctions : chaque ajout doit avoir un retrait de même quantité sur le site source
    for site, brut, mv, com in rajouts:
        src = (brut["ponction_source_site_resolved"] or "").upper() or None
        tol = max(cs.TICKET_TOLERANCE_L, cs.TICKET_TOLERANCE_PCT / 100 * mv.litres)
        r = next((x for x in retraits if not x[2] and x[0] != site and (src is None or x[0] == src) and abs(x[1].litres - mv.litres) <= tol
                  and abs((x[1].jour - mv.jour).days) <= PONCTION_JOURS), None)
        if r:
            r[2] = True
            continue
        ajouter(PONCTION, site, (f"aucune demande « Ponction retrait » de {cs._fmt(mv.litres)} (± {cs._fmt(tol)}) sur un autre site à ± {PONCTION_JOURS} jours"
                                 if src is None else
                                 f"aucun retrait de {cs._fmt(mv.litres)} (± {cs._fmt(tol)}) sur {src} à ± {PONCTION_JOURS} jours"),
                jour=mv.jour, valeur=f"site source : {src}" if src else None, compte=True, **com)
    ponctions = {"ajoutes_l": round(sum(x[2].litres for x in rajouts), 1), "retires_l": round(sum(x[1].litres for x in retraits), 1)}
    avec_source = round(sum(x[2].litres for x in rajouts if x[1]["ponction_source_site_resolved"]), 1)
    if rajouts and ponctions["retires_l"] < ponctions["ajoutes_l"]:
        notes.append("Un retrait n'est compté que s'il a sa propre demande « Ponction retrait » dans ENOC."
                     + (f" {cs._fmt(avec_source)} ajoutés nomment leur site source sans cette demande." if avec_source else ""))
    if anciens[0]:
        notes.append(f"{anciens[0]} demande(s) validée(s) avant le {lo_valide:%d/%m/%Y} et jamais clôturée(s) ({cs._fmt(anciens[1])}) : elles "
                     "relèvent des mois précédents et ne sont pas dans cette liste.")

    # Lignes Finance du mois : négatifs (C2), relevés à faire (C2, C6), livraisons sans GE ni cuve (A7)
    fin_mois = j
    for x in finance:
        neg = next((x[k] for k in ("conso_negative_l", "conso_declaree_l", "stock_fin_l", "stock_debut_l") if (x.get(k) or 0) < -cs.EPS_L), None)
        if neg is not None:
            ajouter(NEGATIF, x["site_id"], (x.get("phrase") or "valeur négative").split(". ")[0], jour=fin_mois, valeur=cs._fmt(neg).replace("-", "−"), compte=False)
        if x.get("releve_a_faire"):
            ajouter(RELEVE, x["site_id"], next((a_ for a_ in x.get("alertes") or [] if "relevé à faire" in a_), x.get("phrase")), jour=fin_mois,
                    valeur=x.get("libelle_statut"))
        if x.get("hors_ge"):
            for y in x.get("mouvements") or []:
                if (y["litres"] or 0) > 0 and str(y["jour"])[:7] == mois and y["statut"] != "déclarée en novembre":
                    ajouter(HORS_GE, x["site_id"], f"{CC.MOTIF_HORS_GE} : hors conso déclarée, GE mobile ou classement à vérifier",
                            jour=date.fromisoformat(y["jour"]), ref=y["ref"], q=y["litres"], nature="Livraison" if y["nature"] == cs.LIVRAISON else "Ponction, ajout",
                            compte=False)

    # Compteurs horaires
    contredits: list[tuple] = []
    cpt = _compteurs(ge, d0, d1, tickets, contredits, avert) if ge else []
    par_val: dict[float, set] = {}
    par_site: dict[str, list] = {}
    for x in cpt:
        if x[2] > 0:
            par_val.setdefault(x[2], set()).add(x[0])
        par_site.setdefault(x[0], []).append(x)
    for s, jr, v, ref, tech in cpt:
        n = len(par_val.get(v, ()))
        if v > 0 and n >= COMPTEUR_SITES_MIN:
            ajouter(COMPTEUR, s, f"même valeur ({v:g} h) sur {n} sites", jour=jr, ref=ref, tech=tech, nature="Compteur horaire", valeur=f"{v:g} h")
    th = CC._th(set(par_site), d0, min(d1, au - timedelta(days=1))) if par_site else {}
    for s, xs in par_site.items():
        xs = sorted(xs, key=lambda x: x[1])
        for p, x in zip(xs, xs[1:]):
            if x[1] > p[1] and x[2] == p[2] and x[2] > 0:
                t_ = [v for k, v in (th.get(s) or {}).items() if p[1] < k <= x[1] and v is not None]
                if t_ and sum(t_) == 0:
                    continue        # GE à l'arrêt : compteur inchangé normal
                ajouter(COMPTEUR, s, f"compteur inchangé ({x[2]:g} h) depuis le {p[1]:%d/%m/%Y}"
                        + (f", alors que le GE a marché ({cs._fmt(sum(t_))} de conso théorique)" if t_ else ""),
                        jour=x[1], ref=x[3], tech=x[4], nature="Compteur horaire", valeur=f"{x[2]:g} h")

    from fuel_tracking.models import FuelStockObservation as Obs
    from fuel_tracking.services.releves_terrain_enoc import MENTION_0L

    # 0 L contredit par une hauteur de cuve (A10)
    for s, jr, cm in contredits:
        ajouter(CONTREDIT, s, f"{cm:g} cm mesurés mais 0 L saisi : relevé de gardien non retenu", jour=jr, nature="Relevé de gardien",
                valeur=f"{cm:g} cm")
    for s, when, ref, u, cm, est in (Obs.objects.filter(source_type="ENOC_TERRAIN", site_id__in=list(ge), level_raw__endswith=MENTION_0L,
                                                        observation_datetime__date__gte=d0, observation_datetime__date__lte=d1)
                                     .exclude(validation_status="REJECTED")
                                     .values_list("site_id", "observation_datetime", "source_reference", "source_user", "level_value", "estimated_liters")):
        ajouter(CONTREDIT, s, f"{float(cm):g} cm mesurés mais 0 L saisi : "
                + (f"hauteur convertie avec réserve ({cs._fmt(float(est))})" if est is not None else "voir la conversion de la cuve"),
                jour=CC._jour(when), ref=ref, tech=u, nature="Relevé de terrain", valeur=f"{float(cm):g} cm")

    # Dates futures : relevés de terrain (registre) et de gardien (ENOC)
    for s, when, ref, u, lit in (Obs.objects.filter(source_type__in=("ENOC", "ENOC_TERRAIN"), site_id__in=list(dems), observation_datetime__date__gt=au)
                                 .exclude(validation_status="REJECTED")
                                 .values_list("site_id", "observation_datetime", "source_reference", "source_user", "level_liters")):
        jr = CC._jour(when)
        ajouter(FUTUR, s, f"relevé daté du {jr:%d/%m/%Y}, après aujourd'hui", jour=jr, ref=ref, tech=u, nature="Relevé",
                valeur=None if lit is None else f"{float(lit):g} L")
    try:
        for g in _gardiens_futurs(set(dems), au):
            ajouter(FUTUR, g["site_id"], f"relevé de gardien daté du {g['jour']:%d/%m/%Y}, après aujourd'hui", jour=g["jour"], ref=g["ref"],
                    tech=g["technicien"], nature="Relevé de gardien", valeur=None if g["litres"] is None else f"{g['litres']:g} L")
    except Exception as e:  # noqa: BLE001 — ENOC injoignable : dit à l'écran, jamais « aucune anomalie »
        logger.warning("Relevés de gardien futurs non lus : %s", e)
        avert.append("ENOC injoignable : relevés de gardien datés dans le futur non contrôlés.")

    # Sites GE muets depuis J−15 (liste de relance du § 3.4)
    try:
        from fuel_tracking.services import relances_periodes_ouvertes as R

        base_ge, hors = CC.sites_base_ge(), 0      # A5 : le parc GE est celui de la Base GE en vigueur
        for x in R.liste_j_moins_3(mois, au):
            if base_ge and x["site_id"] not in base_ge:
                hors += 1
                continue
            dern = x["dernier_releve"]
            ajouter(MUET, x["site_id"], f"dernier relevé le {date.fromisoformat(dern):%d/%m/%Y}" if dern else "aucun relevé connu depuis 120 jours",
                    jour=date.fromisoformat(dern) if dern else None, valeur=x["source"], nom=x["site_name"], region=x["region"])
        if hors:
            notes.append(f"{hors} site(s) avec cuve dans la clôture de novembre, mais sans GE dans la Base GE en vigueur, sont aussi sans donnée : "
                         "ils restent dans les relances J−3.")
    except Exception:  # noqa: BLE001
        logger.exception("Liste des sites sans donnée ENOC impossible")
        avert.append("Liste des sites sans donnée ENOC non calculée.")
    ordre = list(TYPES)
    lignes.sort(key=lambda x: (ordre.index(x["type"]), x["site_id"], x["jour"] or ""))
    return {"mois": mois, "du": d0.isoformat(), "au": d1.isoformat(), "gel": gel.isoformat(), "lignes": lignes, "avertissements": avert, "notes": notes,
            "ponctions": ponctions}


def _en_cache(mois: str) -> dict:
    from django.core.cache import cache

    from fuel_tracking.services.moteur_unique import _version

    cle = CACHE + hashlib.sha1(repr((mois, timezone.localdate(), _version())).encode()).hexdigest()
    try:
        r = cache.get(cle)
    except Exception:  # noqa: BLE001
        r = None
    if r is None:
        r = anomalies(mois)
        try:
            cache.set(cle, r, 3600)
        except Exception:  # noqa: BLE001
            pass
    return r


def liste(mois: str, typ: str = "", region: str = "", technicien: str = "", q: str = "", page: int = 1, limite: int = 50) -> dict:
    """Anomalies filtrées, page par page, avec le nombre par type (hors filtre de type) et les valeurs des filtres."""
    r = _en_cache(mois)
    toutes = r["lignes"]
    q = q.strip().lower()
    base = [x for x in toutes if (not region or (x["region"] or "") == region) and (not technicien or (x["technicien"] or "") == technicien)
            and (not q or any(q in str(x[k] or "").lower() for k in ("site_id", "site_name", "ref")))]
    par = [{"type": t, "libelle": lib, "nombre": sum(1 for x in base if x["type"] == t), "sites": len({x["site_id"] for x in base if x["type"] == t}),
            "litres": round(sum(abs(x["quantite_l"] or 0) for x in base if x["type"] == t), 1)} for t, lib in TYPES.items()]
    sel = [x for x in base if not typ or x["type"] == typ]
    lo = (page - 1) * limite
    return {**{k: v for k, v in r.items() if k != "lignes"}, "total": len(sel), "page": page, "limite": limite, "par_type": par,
            "regions": sorted({x["region"] for x in toutes if x["region"]}), "techniciens": sorted({x["technicien"] for x in toutes if x["technicien"]}),
            "lignes": sel[lo:lo + limite] if limite else sel}


def excel(r: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "Résumé"
    ws.append([f"Contrôle des données ENOC, {r['mois']} (du {r['du']} au {r['au']})"])
    ws["A1"].font = Font(bold=True, size=12)
    ws.append(["Anomalie", "Lignes", "Sites", "Litres"])
    for x in r["par_type"]:
        ws.append([x["libelle"], x["nombre"], x["sites"], x["litres"] or None])
    ws.append([])
    ws.append(["Ponctions ajoutées (L)", r["ponctions"]["ajoutes_l"]])
    ws.append(["Ponctions retirées (L)", r["ponctions"]["retires_l"]])
    for a in [*r["avertissements"], *(r.get("notes") or [])]:
        ws.append([a])
    ws.column_dimensions["A"].width = 60
    w2 = wb.create_sheet("Anomalies")
    w2.append([lib for _, lib in COLONNES])
    for c in w2[1]:
        c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F3864")
    for x in r["lignes"]:
        # un texte saisi dans ENOC qui commence par = + - @ ne doit jamais devenir une formule Excel
        w2.append([("'" + v if isinstance(v, str) and v[:1] in "=+-@" else v) for v in (x.get(k) for k, _ in COLONNES)])
    for i, (_, lib) in enumerate(COLONNES, 1):
        w2.column_dimensions[w2.cell(1, i).column_letter].width = 60 if lib == "Motif" else max(12, min(42, len(lib) + 6))
    w2.freeze_panes, w2.auto_filter.ref = "A2", w2.dimensions
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

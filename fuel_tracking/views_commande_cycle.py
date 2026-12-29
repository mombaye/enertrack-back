"""Lot R4 (addendum PO-1 § 4, 17/12/2026) : API du cycle de commande en 5 étapes (voir services/commande_cycle.py).

GET  commandes/cycle/?mois=YYYY-MM&statut=&controle=&search=&page=&limit=   (mois en cours par défaut — A8)
POST commandes/cycle/calculer/        {mois}                         étape 1  (Fuel Manager, Energy Desk Manager local) ; 202 si
                                                                     le calcul continue en tâche de fond (« calcul » du GET)
POST commandes/cycle/lignes/<id>/     {quantite_l, justification}    étape 2  (valider une quantité)
POST commandes/cycle/valider-ops/     {mois, justifications_typologie} étape 2 — refusé tant qu'un contrôle n'est pas justifié (A7)
POST commandes/cycle/geler/           {mois}                         étape 3  bon fournisseur, commande gelée — mêmes contrôles qu'à
                                                                     l'étape 2, refaits au gel
GET  commandes/cycle/bon/?mois=                                       étape 3  export CSV du bon (EYDON / cartes TOTAL)
POST commandes/cycle/cloturer/        {mois, note}                   étape 5  rapprochement (Energy Desk Manager local)

Un refus (400) n'enregistre rien. Un nouveau calcul, ou une ligne modifiée, après la validation Ops la remet « à faire ».
"""
from __future__ import annotations

import csv
import io

from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from fuel_tracking import droits_fuel as D
from fuel_tracking.services import commande_cycle as C


def _f(v):
    return None if v is None else float(v)


def _mois(v) -> str:
    v = (v or "").strip()
    if not v:
        return timezone.localdate().strftime("%Y-%m")
    C.mois_bornes(v)   # ValueError si mal formé
    return v


def _etapes(cycle) -> list[dict]:
    e = (cycle.etapes if cycle else {}) or {}
    out = []
    for k in C.ETAPES:
        x = dict(e.get(k) or {"statut": "A_FAIRE"})
        if k == "LIVRAISON" and cycle and cycle.gelee and x.get("statut") == "A_FAIRE":
            x["statut"] = "EN_COURS"   # rapprochement automatique avec les livraisons ENOC dès que la commande est gelée
        out.append({"etape": k, "libelle": C.ETAPE_LIBELLES[k], **x})
    return out


def _sources_cloture(p: dict) -> dict | None:
    """Sites dont la conso ou le stock vient de la clôture reçue par la Finance ; retiré des paramètres rendus (une liste de sites).
    None : commande calculée avant que la source soit notée."""
    s = p.pop("sources_cloture", None)
    if s is None:
        return None
    return {"libelle": C.libelle_cloture(s["mois"]) if s.get("mois") else None, "conso": set(s["conso"]), "stock": set(s["stock"])}


def _source(sources: dict | None, quoi: str, x, connue: bool, calcul: str) -> dict:
    code = None if sources is None or not connue else C.CLOTURE if x.site_id in sources[quoi] else C.CALCUL
    return {f"source_{quoi}": code, f"source_{quoi}_libelle": sources["libelle"] if code == C.CLOTURE else calcul if code else None}


def _ligne(x, livre: dict, p: dict, sources: dict | None = None) -> dict:
    lv = livre.get(x.site_id)
    justifie = bool(x.justification.strip())
    d = {"id": x.id, "site_id": x.site_id, "site_name": x.site_name, "statut_ge": x.statut_ge or None, "typologie": x.typologie or None,
         "statut_calcul": x.statut_calcul, "statut_calcul_libelle": x.get_statut_calcul_display(), "motif_calcul": x.motif_calcul or None,
         "conso_jour_l": _f(x.conso_jour_l), "mois_certifies": x.mois_certifies, "jours_couverts": x.jours_couverts,
         "stock_actuel_l": _f(x.stock_actuel_l), "date_stock": x.date_stock, "capacite_l": _f(x.capacite_l), "marge_l": _f(x.marge_l),
         "besoin_l": _f(x.besoin_l), "stock_final_estime_l": _f(x.stock_final_estime_l), "ref_ops_l": _f(x.ref_ops_l),
         "commande_m1_l": _f(x.commande_m1_l), "quantite_validee_l": _f(x.quantite_validee_l), "controles": x.controles,
         "justification": x.justification or None, "justifie_par": x.justifie_par or None, "justifie_le": x.justifie_le,
         "bloquant": bool(x.controles) and not justifie, "livre_l": lv,
         # colonnes du fichier du Fuel Manager (Suivis commande)
         "batch": x.batch or None, "mois_ref": x.mois_ref or None, "conso_mois_ref_l": _f(x.conso_mois_ref_l),
         "conso_fin_mois_l": _f(x.conso_fin_mois_l), "non_livre_l": _f(x.non_livre_l), "stock_debut_l": _f(x.stock_debut_l),
         "besoin_rationnel_l": _f(x.besoin_rationnel_l), "commande_sans_marge_l": _f(x.commande_sans_marge_l),
         "marge_prevue_l": _f(x.marge_prevue_l), "capacite_exploitable_l": _f(x.capacite_exploitable_l), "plafonne_cuve": x.plafonne_cuve,
         "typologie_resumee": x.typologie_resumee or None, "zone": x.zone or None}
    d.update(_source(sources, "conso", x, x.conso_mois_ref_l is not None, "calcul EnerTrack"))
    d.update(_source(sources, "stock", x, x.date_stock is not None, "calcul EnerTrack, relevé ou ticket ENOC"))
    d["voie"] = C.voie(x.quantite_validee_l, p)   # « Commande Via EYDON » / « Via Carte » du fichier
    d.update(C.rapprochement(x.quantite_validee_l, lv if lv is not None else (0.0 if x.cycle.gelee else None), p))
    return d


def _typologies(cycle, lignes: list[dict], p: dict) -> list[dict]:
    """Contrôle par typologie facturée vs M-1 (cycle M-1, sinon fichier Ops M-1), avec la justification saisie."""
    from fuel_tracking.models import FuelCommandeLigne, FuelSuiviCommandeSite

    m1 = C.mois_precedents(cycle.mois, 1)[0]
    prev = list(FuelCommandeLigne.objects.filter(cycle__mois=m1).values_list("typologie", "quantite_validee_l"))
    if not prev:
        prev = list(FuelSuiviCommandeSite.objects.filter(month_year=m1).values_list("typologie_facturee", "commande_avec_marge_l"))
    m1_typo: dict[str, float] = {}
    for t, v in prev:
        if v is not None:
            m1_typo[t or "—"] = m1_typo.get(t or "—", 0) + float(v)
    typos = C.controles_typologie(lignes, m1_typo, p)
    for t in typos:
        t["justification"] = (cycle.justifications_typologie or {}).get(t["typologie"])
    return typos


def _synthese(cycle, lignes: list[dict]) -> dict:
    """Synthèse Commande du fichier du Fuel Manager (tableau de bord) : par catégorie / batch et par typologie facturée résumée,
    mois vs M-1 (nombre de sites, commande normale, saison hivernale, total, écarts), puis lignes d'ajustement saisies, TOTAL
    COMMANDE et contrôle « Check » (catégories − typologies = 0). Comme dans le fichier, une quantité modifiée à la main par le
    Fuel Manager compte dans les totaux ; sinon c'est la quantité calculée."""
    from fuel_tracking.models import FuelCommandeCycle, FuelCommandeLigne, FuelSuiviCommandeSite

    m1 = C.mois_precedents(cycle.mois, 1)[0]
    prev_cycle = FuelCommandeCycle.objects.filter(mois=m1).first()
    if prev_cycle is not None and prev_cycle.lignes.exists():
        prev = [(b, t, q) for b, t, q in
                FuelCommandeLigne.objects.filter(cycle=prev_cycle).values_list("batch", "typologie_resumee", "quantite_validee_l")]
        source = "cycle"
    else:
        prev = [(b, C.typo_resumee(t), q) for b, t, q in
                FuelSuiviCommandeSite.objects.filter(month_year=m1).values_list("batch", "typo_operations", "commande_avec_marge_l")]
        source = "fichier Ops"

    def bloc(cle, i_prev, ordre=None):
        cour: dict[str, list] = {}
        for x in lignes:
            e = cour.setdefault(cle(x) or "Non classé", [0, 0.0])
            e[0] += 1
            e[1] += (x["quantite_validee_l"] if x["quantite_validee_l"] is not None else x["besoin_l"]) or 0
        avant: dict[str, list] = {}
        for r in prev:
            e = avant.setdefault(r[i_prev] or "Non classé", [0, 0.0])
            e[0] += 1
            e[1] += float(r[2] or 0)
        cles = set(cour) | set(avant)
        rang = {k: i for i, k in enumerate(ordre or [])}
        rows = []
        for k in sorted(cles, key=lambda k: (rang.get(k, 99), -(cour.get(k, [0, 0])[0]), k)):
            n, q = cour.get(k, [0, 0.0])
            np_, qp = avant.get(k, [0, 0.0])
            rows.append(_ligne_synthese(k, n, q, np_, qp))
        n, q = sum(r["nb_sites"] for r in rows), sum(r["total_l"] for r in rows)
        np_, qp = sum(r["nb_sites_prev"] for r in rows), sum(r["total_prev_l"] for r in rows)
        rows.append(_ligne_synthese("TOTAL SITES", n, q, np_, qp, total=True))
        return rows

    aj, aj_prev = cycle.ajustements or {}, (prev_cycle.ajustements if prev_cycle else {}) or {}
    ajust = [{"cle": k, "label": lib, "total_l": aj.get(k), "total_prev_l": aj_prev.get(k)} for k, lib in C.AJUSTEMENTS.items()]
    cat, typ = bloc(lambda x: x["batch"], 0), bloc(lambda x: x["typologie_resumee"], 1, C.ORDRE_TYPO_RESUMEE)
    somme = lambda xs: round(sum(float(v or 0) for v in xs), 1)  # noqa: E731
    total = {"label": "TOTAL COMMANDE", "nb_sites": cat[-1]["nb_sites"], "nb_sites_prev": cat[-1]["nb_sites_prev"],
             "total_l": round(cat[-1]["total_l"] + somme(a["total_l"] for a in ajust), 1),
             "total_prev_l": round(cat[-1]["total_prev_l"] + somme(a["total_prev_l"] for a in ajust), 1)}
    total["ecart_sites"] = total["nb_sites"] - total["nb_sites_prev"]
    total["ecart_qte_l"] = round(total["total_l"] - total["total_prev_l"], 1)
    return {"mois_prev": m1, "source_prev": source, "categorie": cat, "typologie": typ, "ajustements": ajust,
            "total_commande": total, "check_l": round(cat[-1]["total_l"] - typ[-1]["total_l"], 1),
            "check_prev_l": round(cat[-1]["total_prev_l"] - typ[-1]["total_prev_l"], 1)}


def _ligne_synthese(label, n, q, np_, qp, total=False) -> dict:
    # Saison hivernale : pas de stock « saison des pluies » calculé dans la plateforme → None (n.d.), jamais 0 inventé.
    return {"label": label, "is_total_row": total, "nb_sites": n, "commande_normale_l": round(q, 1), "commande_hivernale_l": None,
            "total_l": round(q, 1), "nb_sites_prev": np_, "commande_normale_prev_l": round(qp, 1), "commande_hivernale_prev_l": None,
            "total_prev_l": round(qp, 1), "ecart_sites": n - np_, "ecart_qte_l": round(q - qp, 1)}


def _suivi_livraisons(cycle) -> dict:
    """Suivi des livraisons de la commande M-1 (onglet « Database_cmde » du fichier) : commandé validé vs livré ENOC."""
    from fuel_tracking.models import FuelCommandeLigne, FuelSuiviCommandeSite

    m1 = C.mois_precedents(cycle.mois, 1)[0]
    cmd = {s: float(q) for s, q in FuelCommandeLigne.objects.filter(cycle__mois=m1).values_list("site_id", "quantite_validee_l") if q}
    source = "cycle"
    if not cmd:
        cmd = {s.upper(): float(q) for s, q in FuelSuiviCommandeSite.objects.filter(month_year=m1).values_list("site_id", "commande_avec_marge_l") if q}
        source = "fichier Ops"
    liv = C.livraisons_detail(m1)
    commande = round(sum(cmd.values()), 1)
    livre_cmd = round(sum(min(liv.get(s, {}).get("livre_l", 0.0), q) for s, q in cmd.items()), 1)
    return {"mois": m1, "source_commande": source if cmd else None, "sites_commandes": len(cmd), "commande_l": commande,
            "livre_total_l": round(sum(v["livre_l"] for v in liv.values()), 1), "livre_sur_commande_l": livre_cmd,
            "nb_livraisons": sum(v["nb"] for v in liv.values()), "sites_livres": sum(1 for s in cmd if s in liv),
            "sites_non_livres": sum(1 for s in cmd if s not in liv),
            "taux_realisation_pct": None if not commande else round(100 * livre_cmd / commande, 1),
            "livre_hors_commande_l": round(sum(v["livre_l"] for s, v in liv.items() if s not in cmd), 1)}


def _zones_et_exces(lignes: list[dict]) -> dict:
    """« Zone overview » et « Sites avec stock en excès » du fichier : par zone de livraison, sites à commander et sites dont le
    stock final estimé dépasse 500 L (stock utilisable, candidats à une ponction vers un site de la même zone)."""
    zones: dict[str, dict] = {}
    exces = []
    for x in lignes:
        z = x["zone"] or "Zone inconnue"
        e = zones.setdefault(z, {"zone": z, "sites": 0, "sites_a_commander": 0, "commande_l": 0.0, "sites_exces": 0, "exces_l": 0.0})
        e["sites"] += 1
        if x["besoin_l"]:
            e["sites_a_commander"] += 1
            e["commande_l"] += x["besoin_l"]
        sf = x["stock_final_estime_l"]
        if sf is not None and sf > C.SEUIL_EXCES_L:
            e["sites_exces"] += 1
            e["exces_l"] += sf - C.SEUIL_EXCES_L
            exces.append({"site_id": x["site_id"], "site_name": x["site_name"], "zone": x["zone"], "typologie": x["typologie"],
                          "stock_debut_l": x["stock_debut_l"], "besoin_rationnel_l": x["besoin_rationnel_l"],
                          "stock_final_estime_l": sf, "utilisable_l": round(sf - C.SEUIL_EXCES_L, 1)})
    rows = sorted(zones.values(), key=lambda e: (-e["commande_l"], e["zone"]))
    for e in rows:
        e["commande_l"], e["exces_l"] = round(e["commande_l"], 1), round(e["exces_l"], 1)
    exces.sort(key=lambda e: -e["utilisable_l"])
    return {"seuil_l": C.SEUIL_EXCES_L, "zones": rows, "sites_exces": exces[:200], "nb_sites_exces": len(exces),
            "exces_total_l": round(sum(e["utilisable_l"] for e in exces), 1)}


class CommandeCycleView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.models import FuelCommandeCycle

        q = request.query_params
        try:
            mois = _mois(q.get("mois"))
        except ValueError:
            return Response({"detail": "mois attendu au format AAAA-MM."}, status=400)
        cycle = FuelCommandeCycle.objects.filter(mois=mois).first()
        droits = {"calculer": D.peut(request.user, D.IMPORTER), "valider": D.peut(request.user, D.VALIDER_QUANTITE),
                  "geler": D.peut(request.user, D.ENVOYER_DEMANDE), "cloturer": D.peut(request.user, D.CERTIFIER)}
        base = {"mois": mois, "mois_disponibles": list(FuelCommandeCycle.objects.values_list("mois", flat=True)), "droits": droits,
                "calcul": C.etat_calcul(mois), "parametres_defaut": C.PARAMS_DEFAUT, "a_valider": list(C.A_VALIDER), "controles_libelles": C.CONTROLES}
        if cycle is None:
            return Response({**base, "existe": False, "etapes": _etapes(None)})
        p = {**C.PARAMS_DEFAUT, **(cycle.parametres or {})}
        sources = _sources_cloture(p)
        livre = C.livraisons_enoc(mois) if cycle.gelee else {}
        toutes = [_ligne(x, livre, p, sources) for x in cycle.lignes.all().select_related("cycle")]
        typos = _typologies(cycle, toutes, p)
        lignes = toutes
        if q.get("statut"):
            lignes = [x for x in lignes if x["statut_calcul"] == q["statut"]]
        if q.get("controle") == "BLOQUANT":
            lignes = [x for x in lignes if x["bloquant"]]
        elif q.get("controle"):
            lignes = [x for x in lignes if any(c["code"] == q["controle"] for c in x["controles"])]
        if q.get("ticket") in ("1", "true"):
            lignes = [x for x in lignes if x["ticket"]]
        s = (q.get("search") or "").strip().upper()
        if s:
            lignes = [x for x in lignes if s in x["site_id"] or s in (x["site_name"] or "").upper()]
        lignes.sort(key=lambda x: (not x["bloquant"], -(x["quantite_validee_l"] or 0), x["site_id"]))
        try:
            page, limit = max(1, int(q.get("page", 1))), min(500, max(1, int(q.get("limit", 50))))
        except ValueError:
            page, limit = 1, 50
        tot = lambda k, xs=toutes: round(sum(x[k] or 0 for x in xs), 1)  # noqa: E731
        total_valide = tot("quantite_validee_l")
        par_statut: dict[str, int] = {}
        for x in toutes:
            par_statut[x["statut_calcul"]] = par_statut.get(x["statut_calcul"], 0) + 1
        par_controle: dict[str, int] = {}
        for x in toutes:
            for c in x["controles"]:
                par_controle[c["code"]] = par_controle.get(c["code"], 0) + 1
        both = [x for x in toutes if x["besoin_l"] is not None and x["ref_ops_l"] is not None]
        ref_tot = tot("ref_ops_l", both)
        ecart_bascule = None if not ref_tot else round(abs(tot("besoin_l", both) - ref_tot) / ref_tot, 4)
        kpis = {"sites": len(toutes), "par_statut": par_statut,
                "sans_marge_total_l": tot("commande_sans_marge_l"), "non_livre_total_l": tot("non_livre_l"),
                "stock_debut_total_l": tot("stock_debut_l"), "stock_final_total_l": tot("stock_final_estime_l"),
                "plafonnes_cuve": sum(1 for x in toutes if x["plafonne_cuve"]), "par_controle": par_controle,
                "sites_commandes": sum(1 for x in toutes if x["voie"]),
                "eydon_total_l": tot("quantite_validee_l", [x for x in toutes if x["voie"] == "EYDON"]),
                "carte_total_l": tot("quantite_validee_l", [x for x in toutes if x["voie"] == "CARTE"]),
                "bloquants": sum(1 for x in toutes if x["bloquant"]), "besoin_total_l": tot("besoin_l"), "ref_ops_total_l": tot("ref_ops_l"),
                "quantite_validee_total_l": total_valide,
                # contrôle de bouclage (§ 4.3) : somme des lignes = total affiché
                "bouclage_l": round(total_valide - sum(round(x["quantite_validee_l"] or 0, 1) for x in toutes), 1),
                "livre_total_l": tot("livre_l") if cycle.gelee else None,
                "tickets_rapprochement": sum(1 for x in toutes if x["ticket"]),
                "bascule": {"ecart_pct": None if ecart_bascule is None else round(100 * ecart_bascule, 1),
                            "sites_compares": len(both), "seuil_pct": 100 * p["bascule_ecart_pct"], "mois_requis": p["bascule_mois"],
                            "conforme": None if ecart_bascule is None else ecart_bascule < p["bascule_ecart_pct"]}}
        return Response({**base, "existe": True, "gelee": cycle.gelee, "etapes": _etapes(cycle), "parametres": p,
                         "calcule_le": cycle.calcule_le, "calcule_par": cycle.calcule_par or None, "kpis": kpis,
                         "recalcul_requis": C.recalcul_requis(cycle),
                         "cloture_reference": sources["libelle"] if sources and (sources["conso"] or sources["stock"]) else None,
                         "controles_typologie": typos, "synthese": _synthese(cycle, toutes),
                         "suivi_livraisons": _suivi_livraisons(cycle), "zones": _zones_et_exces(toutes),
                         "ajustements_libelles": C.AJUSTEMENTS, "total": len(lignes),
                         "lignes": lignes[(page - 1) * limit: page * limit], "page": page, "limit": limit})


class CommandeCycleCalculerView(APIView):
    permission_classes = [D.permission(D.IMPORTER)]

    def post(self, request):
        try:
            mois = _mois(request.data.get("mois"))
            if self._en_fond(mois, request.user):
                return Response({"mois": mois, "en_cours": True}, status=202)
            cycle = C.calculer(mois, request.user)
            C.noter_calcul(mois, None)
        except C.CalculIncoherent as e:
            return Response({"detail": f"Défaut de calcul : {e}. Rien n'a été enregistré."}, status=500)
        except ValueError as e:
            return Response({"detail": str(e)}, status=400)
        return Response({"mois": cycle.mois, "lignes": cycle.lignes.count()})


    @staticmethod
    def _en_fond(mois: str, user) -> bool:
        """Vrai si le calcul est lancé (ou déjà en cours) en tâche de fond : des mois de référence restent à calculer."""
        from fuel_tracking.models import FuelCommandeCycle
        from fuel_tracking.tasks import commande_cycle_calculer

        if (C.etat_calcul(mois) or {}).get("statut") == "EN_COURS":
            return True
        if FuelCommandeCycle.objects.filter(mois=mois, gelee=True).exists() or not C.mois_a_preparer(mois):
            return False
        C.noter_calcul(mois, "EN_COURS")
        try:
            commande_cycle_calculer.delay(mois, user.pk)
        except Exception:  # noqa: BLE001 — file d'attente indisponible : calcul direct
            C.noter_calcul(mois, None)
            return False
        return True


class CommandeLigneView(APIView):
    permission_classes = [D.permission(D.VALIDER_QUANTITE)]

    @transaction.atomic
    def post(self, request, pk):
        from decimal import Decimal, InvalidOperation

        from fuel_tracking.models import FuelCommandeCycle

        # cycle verrouillé d'abord : ni gel ni nouveau calcul pendant la saisie
        cyc = FuelCommandeCycle.objects.select_for_update(of=("self",)).filter(lignes__pk=pk).first()
        x = cyc.lignes.filter(pk=pk).first() if cyc else None
        if x is None:
            return Response({"detail": "Ligne introuvable."}, status=404)
        if cyc.gelee:
            return Response({"detail": "Commande gelée : la quantité n'est plus modifiable."}, status=409)
        p = {**C.PARAMS_DEFAUT, **(cyc.parametres or {})}
        q_avant, just_avant = x.quantite_validee_l, x.justification.strip()
        if "quantite_l" in request.data:
            try:
                q = Decimal(str(request.data["quantite_l"]).replace(",", "."))
            except (InvalidOperation, TypeError):
                return Response({"detail": "Quantité (L) attendue."}, status=400)
            if q < 0:
                return Response({"detail": "Quantité négative refusée."}, status=400)
            x.quantite_validee_l = q
        just = (request.data.get("justification") or "").strip()
        x.controles = C.controles_ligne(x.quantite_validee_l, x.besoin_l, x.commande_m1_l, x.conso_connue_3m_l, x.statut_ge, p)
        if x.controles and not just:   # refus : rien n'est enregistré, la quantité en base reste celle d'avant
            return Response({"detail": "Justification obligatoire : " + " ; ".join(c["libelle"] for c in x.controles),
                             "controles": x.controles}, status=400)
        x.justification = just
        x.justifie_par, x.justifie_le = request.user.username, timezone.now()
        x.save(update_fields=["quantite_validee_l", "controles", "justification", "justifie_par", "justifie_le"])
        etape = (cyc.etapes or {}).get("VALIDATION_OPS") or {}
        if x.quantite_validee_l != q_avant:
            C.validation_a_refaire(cyc, request.user.username, f"quantité de {x.site_id} modifiée ({_litres(q_avant)} → {_litres(x.quantite_validee_l)})")
        elif just != just_avant:
            C.validation_a_refaire(cyc, request.user.username, f"justification de {x.site_id} modifiée")
        if etape.get("statut") != "FAIT" and not etape.get("note"):   # une validation « à refaire » le reste, avec son motif
            cyc.etapes = {**(cyc.etapes or {}), "VALIDATION_OPS": {"statut": "EN_COURS", "par": request.user.username, "le": timezone.now().isoformat()}}
        cyc.save(update_fields=["etapes"])
        return Response({"id": x.id, "quantite_validee_l": _f(x.quantite_validee_l), "controles": x.controles})


class CommandeAjustementsView(APIView):
    """POST commandes/cycle/ajustements/ {mois, stock_exces_l, rattrapage_l, plafond_cartes_l, anticipee_l} : lignes d'ajustement
    de la Synthèse Commande (saisie du Fuel Manager). Vide = non renseigné. Refusé si la commande est gelée."""
    permission_classes = [D.permission(D.VALIDER_QUANTITE)]

    def post(self, request):
        cycle = _cycle(request)
        if cycle is None:
            return Response({"detail": "Calculez d'abord le besoin du mois."}, status=404)
        if cycle.gelee:
            return Response({"detail": "Commande gelée : ajustements non modifiables."}, status=409)
        aj = dict(cycle.ajustements or {})
        for k in C.AJUSTEMENTS:
            if k not in request.data:
                continue
            v = request.data.get(k)
            if v in (None, ""):
                aj.pop(k, None)
                continue
            try:
                aj[k] = round(float(str(v).replace(",", ".").replace(" ", "")), 1)
            except ValueError:
                return Response({"detail": f"{C.AJUSTEMENTS[k]} : nombre de litres attendu."}, status=400)
        cycle.ajustements = aj
        cycle.save(update_fields=["ajustements"])
        return Response({"mois": cycle.mois, "ajustements": aj})


def _litres(q) -> str:
    return "n.d." if q is None else f"{q.normalize():f} L"


def _cycle(request, verrou: bool = False):
    from fuel_tracking.models import FuelCommandeCycle

    qs = FuelCommandeCycle.objects.select_for_update() if verrou else FuelCommandeCycle.objects
    return qs.filter(mois=_mois(request.data.get("mois") or request.query_params.get("mois"))).first()


def _marquer(cycle, etape, user, note=""):
    e = cycle.etapes or {}
    e[etape] = {"statut": "FAIT", "par": user.username, "le": timezone.now().isoformat(), **({"note": note} if note else {})}
    cycle.etapes = e


def _refus_blocages(cycle, action: str) -> Response | None:
    """Contrôles bloquants (A7), les mêmes à la validation Ops et au gel : 400 avec les sites et les typologies sans justification."""
    motif = C.recalcul_requis(cycle)
    if motif:
        return Response({"detail": f"{action} : {motif}."}, status=400)
    sites = [x.site_id for x in cycle.lignes.all() if x.controles and not x.justification.strip()]
    p = {**C.PARAMS_DEFAUT, **(cycle.parametres or {})}
    lignes = [{"typologie": t, "quantite_validee_l": _f(q)} for t, q in cycle.lignes.values_list("typologie", "quantite_validee_l")]
    typos = [t["typologie"] for t in _typologies(cycle, lignes, p) if not t["justification"]]
    if not sites and not typos:
        return None
    return Response({"detail": f"{action} : {len(sites)} site(s) et {len(typos)} typologie(s) sans justification.",
                     "sites": sites[:200], "typologies": typos}, status=400)


class CommandeValiderOpsView(APIView):
    permission_classes = [D.permission(D.VALIDER_QUANTITE)]

    @transaction.atomic
    def post(self, request):
        cycle = _cycle(request, verrou=True)
        if cycle is None:
            return Response({"detail": "Aucun cycle pour ce mois : calculer le besoin d'abord."}, status=404)
        if cycle.gelee:
            return Response({"detail": "Commande déjà gelée."}, status=409)
        jt = {**(cycle.justifications_typologie or {}), **{k: v.strip() for k, v in (request.data.get("justifications_typologie") or {}).items() if v and v.strip()}}
        cycle.justifications_typologie = jt
        refus = _refus_blocages(cycle, "Validation Ops bloquée")
        if refus is not None:   # rien n'est enregistré, justifications par typologie comprises
            return refus
        _marquer(cycle, "VALIDATION_OPS", request.user)
        cycle.save(update_fields=["justifications_typologie", "etapes"])
        return Response({"mois": cycle.mois, "etapes": _etapes(cycle)})


class CommandeGelerView(APIView):
    permission_classes = [D.permission(D.ENVOYER_DEMANDE)]

    @transaction.atomic
    def post(self, request):
        cycle = _cycle(request, verrou=True)
        if cycle is None:
            return Response({"detail": "Aucun cycle pour ce mois."}, status=404)
        etape = (cycle.etapes or {}).get("VALIDATION_OPS") or {}
        if etape.get("statut") != "FAIT":
            note = f" ({etape['note']})" if etape.get("note") else ""
            return Response({"detail": f"La validation Ops (étape 2) doit être faite avant le bon fournisseur{note}."}, status=400)
        refus = _refus_blocages(cycle, "Bon fournisseur bloqué")
        if refus is not None:
            return refus
        cycle.gelee = True
        _marquer(cycle, "BON_FOURNISSEUR", request.user)
        cycle.save(update_fields=["gelee", "etapes"])
        return Response({"mois": cycle.mois, "gelee": True, "etapes": _etapes(cycle)})


class CommandeBonView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        cycle = _cycle(request)
        if cycle is None or not cycle.gelee:
            return Response({"detail": "Bon disponible après le gel de la commande (étape 3)."}, status=404)
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(["Mois", "Site", "Nom", "Typologie facturée", "Quantité commandée (L)", "Voie"])
        for x in cycle.lignes.filter(quantite_validee_l__gt=0).order_by("site_id"):
            w.writerow([cycle.mois, x.site_id, x.site_name, x.typologie, f"{x.quantite_validee_l:.0f}",
                        "EYDON (camion)" if C.voie(x.quantite_validee_l) == "EYDON" else "Carte TOTAL"])
        r = HttpResponse("﻿" + buf.getvalue(), content_type="text/csv; charset=utf-8")
        r["Content-Disposition"] = f'attachment; filename="bon_commande_fuel_{cycle.mois}.csv"'
        return r


class CommandeCloturerView(APIView):
    permission_classes = [D.permission(D.CERTIFIER)]

    def post(self, request):
        cycle = _cycle(request)
        if cycle is None or not cycle.gelee:
            return Response({"detail": "Le rapprochement se clôture après le gel de la commande."}, status=400)
        _marquer(cycle, "LIVRAISON", request.user)
        _marquer(cycle, "RAPPROCHEMENT", request.user, (request.data.get("note") or "").strip())
        cycle.save(update_fields=["etapes"])
        return Response({"mois": cycle.mois, "etapes": _etapes(cycle)})

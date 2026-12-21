"""Lot R4 (addendum PO-1 § 4, 17/12/2026) : API du cycle de commande en 5 étapes (voir services/commande_cycle.py).

GET  commandes/cycle/?mois=YYYY-MM&statut=&controle=&search=&page=&limit=   (mois en cours par défaut — A8)
POST commandes/cycle/calculer/        {mois}                         étape 1  (Fuel Manager, Energy Desk Manager local)
POST commandes/cycle/lignes/<id>/     {quantite_l, justification}    étape 2  (valider une quantité)
POST commandes/cycle/valider-ops/     {mois, justifications_typologie} étape 2 — refusé tant qu'un contrôle n'est pas justifié (A7)
POST commandes/cycle/geler/           {mois}                         étape 3  bon fournisseur, commande gelée
GET  commandes/cycle/bon/?mois=                                       étape 3  export CSV du bon (EYDON / cartes TOTAL)
POST commandes/cycle/cloturer/        {mois, note}                   étape 5  rapprochement (Energy Desk Manager local)
"""
from __future__ import annotations

import csv
import io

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


def _ligne(x, livre: dict, p: dict) -> dict:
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
         "marge_prevue_l": _f(x.marge_prevue_l), "capacite_exploitable_l": _f(x.capacite_exploitable_l), "plafonne_cuve": x.plafonne_cuve}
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
    """Synthèse Commande du fichier du Fuel Manager : par catégorie / batch et par typologie facturée, commande calculée (avec
    marge) du mois vs commande M-1 (cycle M-1 validé, sinon fichier Ops M-1), écart sites et quantité. Même forme que la
    synthèse du fichier importé (FuelCommandeSyntheseRow)."""
    from fuel_tracking.models import FuelCommandeLigne, FuelSuiviCommandeSite

    m1 = C.mois_precedents(cycle.mois, 1)[0]
    prev = list(FuelCommandeLigne.objects.filter(cycle__mois=m1).values_list("batch", "typologie", "quantite_validee_l"))
    if not prev:
        prev = list(FuelSuiviCommandeSite.objects.filter(month_year=m1).values_list("batch", "typologie_facturee", "commande_avec_marge_l"))

    def bloc(cle_cour, i_prev):
        cour: dict[str, list] = {}
        for x in lignes:
            e = cour.setdefault(cle_cour(x) or "—", [0, 0.0])
            e[0] += 1
            e[1] += x["besoin_l"] or 0
        avant: dict[str, list] = {}
        for r in prev:
            e = avant.setdefault(r[i_prev] or "—", [0, 0.0])
            e[0] += 1
            e[1] += float(r[2] or 0)
        rows = []
        for k in sorted(set(cour) | set(avant), key=lambda k: (-(cour.get(k, [0, 0])[0]), k)):
            n, q = cour.get(k, [0, 0.0])
            np_, qp = avant.get(k, [0, 0.0])
            rows.append({"label": k, "is_total_row": False, "nb_sites": n, "total_l": round(q, 1), "nb_sites_prev": np_,
                         "total_prev_l": round(qp, 1), "ecart_sites": n - np_, "ecart_qte_l": round(q - qp, 1)})
        n, q = sum(r["nb_sites"] for r in rows), sum(r["total_l"] for r in rows)
        np_, qp = sum(r["nb_sites_prev"] for r in rows), sum(r["total_prev_l"] for r in rows)
        rows.append({"label": "TOTAL SITES", "is_total_row": True, "nb_sites": n, "total_l": round(q, 1), "nb_sites_prev": np_,
                     "total_prev_l": round(qp, 1), "ecart_sites": n - np_, "ecart_qte_l": round(q - qp, 1)})
        return rows

    return {"mois_prev": m1, "source_prev": "cycle" if FuelCommandeLigne.objects.filter(cycle__mois=m1).exists() else "fichier Ops",
            "categorie": bloc(lambda x: x["batch"], 0), "typologie": bloc(lambda x: x["typologie"], 1)}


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
                "parametres_defaut": C.PARAMS_DEFAUT, "a_valider": list(C.A_VALIDER), "controles_libelles": C.CONTROLES}
        if cycle is None:
            return Response({**base, "existe": False, "etapes": _etapes(None)})
        p = {**C.PARAMS_DEFAUT, **(cycle.parametres or {})}
        livre = C.livraisons_enoc(mois) if cycle.gelee else {}
        toutes = [_ligne(x, livre, p) for x in cycle.lignes.all().select_related("cycle")]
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
                         "controles_typologie": typos, "synthese": _synthese(cycle, toutes), "total": len(lignes),
                         "lignes": lignes[(page - 1) * limit: page * limit], "page": page, "limit": limit})


class CommandeCycleCalculerView(APIView):
    permission_classes = [D.permission(D.IMPORTER)]

    def post(self, request):
        try:
            mois = _mois(request.data.get("mois"))
            cycle = C.calculer(mois, request.user)
        except C.CalculIncoherent as e:
            return Response({"detail": f"Défaut de calcul : {e}. Rien n'a été enregistré."}, status=500)
        except ValueError as e:
            return Response({"detail": str(e)}, status=400)
        return Response({"mois": cycle.mois, "lignes": cycle.lignes.count()})


class CommandeLigneView(APIView):
    permission_classes = [D.permission(D.VALIDER_QUANTITE)]

    def post(self, request, pk):
        from decimal import Decimal, InvalidOperation

        from fuel_tracking.models import FuelCommandeLigne

        x = FuelCommandeLigne.objects.select_related("cycle").filter(pk=pk).first()
        if x is None:
            return Response({"detail": "Ligne introuvable."}, status=404)
        if x.cycle.gelee:
            return Response({"detail": "Commande gelée : la quantité n'est plus modifiable."}, status=409)
        p = {**C.PARAMS_DEFAUT, **(x.cycle.parametres or {})}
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
        if x.controles and not just:
            x.save(update_fields=["quantite_validee_l", "controles"])
            return Response({"detail": "Justification obligatoire : " + " ; ".join(c["libelle"] for c in x.controles),
                             "controles": x.controles}, status=400)
        x.justification = just
        x.justifie_par, x.justifie_le = request.user.username, timezone.now()
        x.save(update_fields=["quantite_validee_l", "controles", "justification", "justifie_par", "justifie_le"])
        cyc = x.cycle
        e = cyc.etapes or {}
        if (e.get("VALIDATION_OPS") or {}).get("statut") != "FAIT":
            e["VALIDATION_OPS"] = {"statut": "EN_COURS", "par": request.user.username, "le": timezone.now().isoformat()}
            cyc.etapes = e
            cyc.save(update_fields=["etapes"])
        return Response({"id": x.id, "quantite_validee_l": _f(x.quantite_validee_l), "controles": x.controles})


def _cycle(request):
    from fuel_tracking.models import FuelCommandeCycle

    return FuelCommandeCycle.objects.filter(mois=_mois(request.data.get("mois") or request.query_params.get("mois"))).first()


def _marquer(cycle, etape, user, note=""):
    e = cycle.etapes or {}
    e[etape] = {"statut": "FAIT", "par": user.username, "le": timezone.now().isoformat(), **({"note": note} if note else {})}
    cycle.etapes = e


class CommandeValiderOpsView(APIView):
    permission_classes = [D.permission(D.VALIDER_QUANTITE)]

    def post(self, request):
        cycle = _cycle(request)
        if cycle is None:
            return Response({"detail": "Aucun cycle pour ce mois : calculer le besoin d'abord."}, status=404)
        if cycle.gelee:
            return Response({"detail": "Commande déjà gelée."}, status=409)
        jt = {**(cycle.justifications_typologie or {}), **{k: v.strip() for k, v in (request.data.get("justifications_typologie") or {}).items() if v and v.strip()}}
        cycle.justifications_typologie = jt
        bloquants = [x.site_id for x in cycle.lignes.all() if x.controles and not x.justification.strip()]
        cycle.save(update_fields=["justifications_typologie"])
        p = {**C.PARAMS_DEFAUT, **(cycle.parametres or {})}
        lignes = [{"typologie": t, "quantite_validee_l": _f(q)} for t, q in cycle.lignes.values_list("typologie", "quantite_validee_l")]
        typos = [t["typologie"] for t in _typologies(cycle, lignes, p) if not t["justification"]]
        if bloquants or typos:
            return Response({"detail": f"Validation Ops bloquée : {len(bloquants)} site(s) et {len(typos)} typologie(s) sans justification.",
                             "sites": bloquants[:200], "typologies": typos}, status=400)
        _marquer(cycle, "VALIDATION_OPS", request.user)
        cycle.save(update_fields=["etapes"])
        return Response({"mois": cycle.mois, "etapes": _etapes(cycle)})


class CommandeGelerView(APIView):
    permission_classes = [D.permission(D.ENVOYER_DEMANDE)]

    def post(self, request):
        cycle = _cycle(request)
        if cycle is None:
            return Response({"detail": "Aucun cycle pour ce mois."}, status=404)
        if ((cycle.etapes or {}).get("VALIDATION_OPS") or {}).get("statut") != "FAIT":
            return Response({"detail": "La validation Ops (étape 2) doit être faite avant le bon fournisseur."}, status=400)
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
        w.writerow(["Mois", "Site", "Nom", "Typologie facturée", "Quantité commandée (L)"])
        for x in cycle.lignes.filter(quantite_validee_l__gt=0).order_by("site_id"):
            w.writerow([cycle.mois, x.site_id, x.site_name, x.typologie, f"{x.quantite_validee_l:.0f}"])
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

"""Clôture carburant (vue Direction de Suivis Consommations) :

  GET  /api/fuel-tracking/cloture/?mois=AAAA-MM              état (gelé ?, envoi, export ERP, droits, destinataires configurés)
  POST /api/fuel-tracking/cloture/envoyer/  {mois, justification}  gel du mois + mail Finance
  GET  /api/fuel-tracking/cloture/export-finance/?mois=       Excel envoyé à la Finance (mois gelé)
  GET  /api/fuel-tracking/cloture/export-erp/?mois=           Excel stock valorisé (mois gelé), tracé
"""
from __future__ import annotations

from django.http import HttpResponse
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from fuel_tracking.services import cloture_mois as CL

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _erreur(e: CL.ClotureRefusee):
    return Response({"detail": str(e), **e.extra}, status=e.status)


def _fichier(nom: str, contenu: bytes):
    r = HttpResponse(contenu, content_type=XLSX)
    r["Content-Disposition"] = f'attachment; filename="{nom}"'
    return r


class ClotureEtatView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            return Response(CL.etat(request.query_params.get("mois") or "", request.user))
        except CL.ClotureRefusee as e:
            return _erreur(e)


class ClotureEnvoyerView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def post(self, request):
        try:
            return Response(CL.envoyer(str(request.data.get("mois") or ""), request.user, str(request.data.get("justification") or "")))
        except CL.ClotureRefusee as e:
            return _erreur(e)


class ClotureExportFinanceView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.models import ClotureCarburantMois as C

        c = C.objects.select_related("envoye_par").filter(mois=request.query_params.get("mois") or "").first()
        if c is None:
            return Response({"detail": "Mois non envoyé à la Finance."}, status=404)
        return _fichier(*CL.fichier_finance(c))


class ClotureExportErpView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            return _fichier(*CL.export_erp(request.query_params.get("mois") or "", request.user))
        except CL.ClotureRefusee as e:
            return _erreur(e)


# ─── Chaîne comptable (addendum v1.2.1) ──────────────────────────────────────────────────────────────────────────────
#   GET  /api/fuel-tracking/chaine-comptable/?mois=AAAA-MM[&lignes=0]   lignes Finance du mois (enregistrées), totaux, contrôles
#   POST /api/fuel-tracking/chaine-comptable/recalculer/  {mois}        calcul provisoire (Fuel Manager, ESCO Carburant, admin)
#   POST /api/fuel-tracking/chaine-comptable/commentaire/ {mois, site_id, texte}   commentaire de régularisation (> 50 L)

class ChaineComptableView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.services import chaine_comptable as CC

        mois = request.query_params.get("mois") or CC.mois_ouvert() or ""
        try:
            CC._am(mois)
            r = CC.resume(mois)
        except CC.ChaineIndisponible as e:
            return Response({"detail": str(e)}, status=400)
        ok, motif = CC.mois_calculable(mois)
        r.update(calculable=ok, motif=motif, gele=CL.mois_gele(mois), premier_mois=CC.premier_mois(),
                 peut_recalculer=CL.peut_envoyer(request.user))
        q = request.query_params.get("lignes")
        if q == "0":
            r.pop("lignes", None)
        elif q == "a_commenter":   # régularisations > 50 L : commentaire obligatoire avant l'envoi
            r["lignes"] = [x for x in r["lignes"] if x.get("commentaire_obligatoire")]
        elif q == "periode_ouverte":   # § 3.4 : sites en période ouverte, avec l'estimation pour information
            r["lignes"] = [x for x in r["lignes"] if (x.get("certification") or {}).get("statut") == "PERIODE_OUVERTE"]
        return Response(r)


class ChaineComptableRecalculerView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def post(self, request):
        from fuel_tracking.services import chaine_comptable as CC

        if not CL.peut_envoyer(request.user):
            return Response({"detail": "Réservé au Fuel Manager, au rôle ESCO Carburant et aux administrateurs."}, status=403)
        try:
            r = CC.calculer_mois(str(request.data.get("mois") or ""), persister=True)
        except CC.ChaineIndisponible as e:
            return Response({"detail": str(e)}, status=409)
        r.pop("lignes", None)
        return Response(r)


class ChaineComptableCommentaireView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def post(self, request):
        from fuel_tracking.services import chaine_comptable as CC

        if not CL.peut_envoyer(request.user):
            return Response({"detail": "Réservé au Fuel Manager, au rôle ESCO Carburant et aux administrateurs."}, status=403)
        texte = str(request.data.get("texte") or "").strip()
        if not texte:
            return Response({"detail": "Commentaire vide."}, status=400)
        try:
            CC.commenter(str(request.data.get("mois") or ""), str(request.data.get("site_id") or ""), texte)
        except CC.ChaineIndisponible as e:
            return Response({"detail": str(e)}, status=409)
        return Response({"ok": True})


#   GET  /api/fuel-tracking/bilans-terrain/?mois=AAAA-MM[&site=][&statut=]   bilans terrain qui touchent le mois + compteur unique
#   POST /api/fuel-tracking/bilans-terrain/<id>/decision/ {action, motif}     CERTIFIER_RESERVE | REFUSER | CONTESTER | ANNULER

class BilansTerrainView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.services import certification_terrain as CT
        from fuel_tracking.services import chaine_comptable as CC

        mois = request.query_params.get("mois") or CC.mois_ouvert() or ""
        try:
            qs = CT.bilans_du_mois(mois, request.query_params.get("site") or None)
        except CC.ChaineIndisponible as e:
            return Response({"detail": str(e)}, status=400)
        st = request.query_params.get("statut")
        lignes = [CT.ligne(b, request.user) for b in qs]
        if st:
            lignes = [x for x in lignes if x["statut"] in st.split(",")]
        try:
            limite = max(1, min(int(request.query_params.get("limite") or 200), 1000))
        except ValueError:
            limite = 200
        return Response({"mois": mois, "compteurs": CT.compteurs(mois), "peut_valider": CT.peut_valider(request.user),
                         "libelles": CT.LIBELLES, "total": len(lignes), "bilans": lignes[:limite]})


class BilanTerrainDecisionView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def post(self, request, pk: int):
        from fuel_tracking.services import certification_terrain as CT

        try:
            return Response(CT.decider(pk, str(request.data.get("action") or ""), str(request.data.get("motif") or ""), request.user,
                                       nature=str(request.data.get("nature") or ""), litres=request.data.get("litres")))
        except CT.DecisionRefusee as e:
            return Response({"detail": str(e)}, status=e.status)


#   GET /api/fuel-tracking/chaine-comptable/periode/?debut=&fin=[&site=][&page=][&limite=]   toute période (§ 5, S6)
#   GET /api/fuel-tracking/chaine-comptable/relances/?mois=&etape=j-3|j+5|45j[&format=xlsx]  relances (§ 3.4)
#   GET /api/fuel-tracking/chaine-comptable/journal/?mois=                                     journal estimation − relevé (§ 6)

class ChainesPeriodeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from datetime import date

        from fuel_tracking.services import periode_chaines as PC

        p = request.query_params
        try:
            d1, d2 = date.fromisoformat(str(p.get("debut"))[:10]), date.fromisoformat(str(p.get("fin"))[:10])
            page = max(1, int(p.get("page") or 1))
            limite = max(1, min(int(p.get("limite") or 50), 200))
        except (TypeError, ValueError):
            return Response({"detail": "Période obligatoire : debut et fin (AAAA-MM-JJ)."}, status=400)
        if d2 < d1 or (d2 - d1).days > 400:
            return Response({"detail": "Période invalide (début ≤ fin, 400 jours au plus)."}, status=400)
        site = (p.get("site") or "").strip().upper()
        try:
            return Response(PC.periode(d1, d2, {site} if site else None, page, limite))
        except Exception as e:  # noqa: BLE001 — ENOC / Snowflake injoignables : message clair, jamais de chiffre inventé
            import logging

            logging.getLogger(__name__).exception("Chaînes sur la période %s → %s impossibles", d1, d2)
            return Response({"detail": f"Calcul de la période impossible : {e.__class__.__name__}."}, status=503)


class RelancesPeriodesOuvertesView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.services import chaine_comptable as CC
        from fuel_tracking.services import relances_periodes_ouvertes as R

        mois = request.query_params.get("mois") or CC.mois_ouvert() or ""
        etape = (request.query_params.get("etape") or "j-3").lower().replace(" ", "+")
        if etape not in R.COLONNES:
            return Response({"detail": "etape : j-3, j+5 ou 45j."}, status=400)
        try:
            if etape == "j-3":
                lignes = R.liste_j_moins_3(mois)
            elif etape == "j+5":
                lignes = R.liste_residuelle(mois)
            else:
                lignes = R.lignes_45j(R.periodes_ouvertes_45j(seulement_nouvelles=False))
        except CC.ChaineIndisponible as e:
            return Response({"detail": str(e)}, status=400)
        if request.query_params.get("format") == "xlsx":
            r = HttpResponse(R.excel(etape, mois, lignes), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            r["Content-Disposition"] = f'attachment; filename="enertrack_relance_{etape.replace("+", "plus").replace("-", "moins")}_{mois}.xlsx"'
            return r
        jm3, j, jp5 = R.bornes(mois) if mois else (None, None, None)
        return Response({"mois": mois, "etape": etape, "titre": R.TITRES[etape], "sites": len(lignes), "lignes": lignes,
                         "dates": {"j_moins_3": jm3, "j": j, "j_plus_5": jp5}, "destinataires": len(R.destinataires())})


class JournalEstimationsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.services import chaine_comptable as CC

        return Response(CC.journal_estimations(request.query_params.get("mois") or None))


#   POST /api/fuel-tracking/chaine-comptable/comparaison/  (multipart : mois, fichier[, format=xlsx])  clôture en double (§ 13)

class ComparaisonClotureView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        from fuel_tracking.services import comparaison_cloture as CMP

        if not CL.peut_envoyer(request.user):
            return Response({"detail": "Réservé au Fuel Manager, au rôle ESCO Carburant et aux administrateurs."}, status=403)
        f = request.FILES.get("fichier")
        mois = str(request.data.get("mois") or "")
        if f is None or not mois:
            return Response({"detail": "Fichier de clôture et mois obligatoires."}, status=400)
        if f.size > 60 * 1024 * 1024:
            return Response({"detail": "Fichier trop volumineux (60 Mo au plus)."}, status=400)
        try:
            r = CMP.comparer(mois, f.read(), f.name)
        except CMP.FichierNonReconnu as e:
            return Response({"detail": str(e)}, status=400)
        if str(request.data.get("format") or request.query_params.get("format") or "") == "xlsx":
            resp = HttpResponse(CMP.excel(r), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            resp["Content-Disposition"] = f'attachment; filename="comparaison_cloture_{mois}.xlsx"'
            return resp
        r["lignes"] = [y for y in r["lignes"] if y["resultat"] != CMP.CONCORDANT][:200]
        return Response(r)

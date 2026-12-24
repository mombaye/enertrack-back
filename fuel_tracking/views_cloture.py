"""Clôture carburant (vue Direction de Suivis Consommations) :

  GET  /api/fuel-tracking/cloture/?mois=AAAA-MM              état (gelé ?, envoi, export ERP, droits, destinataires configurés)
  POST /api/fuel-tracking/cloture/envoyer/  {mois, justification}  gel du mois + mail Finance
  GET  /api/fuel-tracking/cloture/export-finance/?mois=       Excel envoyé à la Finance (mois gelé)
  GET  /api/fuel-tracking/cloture/export-erp/?mois=           Excel stock valorisé (mois gelé), tracé
"""
from __future__ import annotations

from django.http import HttpResponse
from rest_framework.parsers import JSONParser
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
            return Response(CT.decider(pk, str(request.data.get("action") or ""), str(request.data.get("motif") or ""), request.user))
        except CT.DecisionRefusee as e:
            return Response({"detail": str(e)}, status=e.status)

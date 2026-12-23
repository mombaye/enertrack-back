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

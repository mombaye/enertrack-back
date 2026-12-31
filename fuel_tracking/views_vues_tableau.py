# fuel_tracking/views_vues_tableau.py
"""
Vues enregistrées du tableau « Sites à traiter » (F11).

  GET    /api/fuel-tracking/consommations/vues/        vues prêtes à l'emploi et vues de l'utilisateur connecté
  POST   /api/fuel-tracking/consommations/vues/        {nom, etat} : enregistre la vue ; un nom déjà pris par l'utilisateur est remplacé
  DELETE /api/fuel-tracking/consommations/vues/<id>/   supprime une de ses vues
Chacun ne voit, ne remplace et ne supprime que ses vues.
"""
from __future__ import annotations

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from fuel_tracking.models import VueTableauFuel
from fuel_tracking.services import vues_tableau as VT


def _sortie(v: VueTableauFuel) -> dict:
    return {"id": v.pk, "nom": v.nom, "etat": v.etat, "modifie_le": v.modifie_le.isoformat()}


class VuesTableauView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response({"pretes": VT.pretes(), "personnelles": [_sortie(v) for v in VueTableauFuel.objects.filter(utilisateur=request.user)]})

    def post(self, request):
        nom = " ".join(str(request.data.get("nom") or "").split())
        if not nom or len(nom) > 80:
            return Response({"detail": "Donnez un nom à la vue (80 caractères au plus)."}, status=400)
        if nom.lower() in {x["nom"].lower() for x in VT.pretes()}:
            return Response({"detail": "Ce nom est celui d'une vue prête à l'emploi : choisissez-en un autre."}, status=400)
        try:
            etat = VT.nettoyer(request.data.get("etat"))
        except VT.VueRefusee as e:
            return Response({"detail": str(e)}, status=400)
        siennes = VueTableauFuel.objects.filter(utilisateur=request.user)
        deja = siennes.filter(nom__iexact=nom).first()
        if deja is None and siennes.count() >= VT.MAX_VUES:
            return Response({"detail": f"{VT.MAX_VUES} vues au plus : supprimez-en une avant d'en ajouter."}, status=400)
        v, cree = VueTableauFuel.objects.update_or_create(utilisateur=request.user, nom=deja.nom if deja else nom, defaults={"etat": etat})
        return Response(_sortie(v), status=201 if cree else 200)


class VueTableauView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, pk: int):
        n, _ = VueTableauFuel.objects.filter(utilisateur=request.user, pk=pk).delete()
        return Response(status=204) if n else Response({"detail": "Vue introuvable."}, status=404)

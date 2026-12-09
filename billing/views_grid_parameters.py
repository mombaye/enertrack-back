# billing/views_grid_parameters.py
"""Lecture seule des paramètres datés GRID (GridParameter) pour la rubrique « Suivi GRID v1.1 ».

La saisie reste dans l'admin Django (ajout d'une ligne datée, jamais de modification).
"""
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import GridParameter

TARIFS, CERTIF, PROVISION, AUTRE = "Tarifs SENELEC", "Seuils de certification", "Provision (estimation)", "Autres"

LIBELLES = {
    "POLICES_CLIENT_SPECIAL": "Polices « client spécial » (MT/HT)",
    "POLICES_CLIENT_GENERAL": "Polices « client général » (BT)",
    "TCO_POLICES": "Polices soumises à la TCO",
    "TCO_TAUX": "Taux de la TCO",
    "TRANCHES_BT_60J": "Tranches BT sur 60 jours",
    "REDEVANCE_MENSUELLE": "Redevance mensuelle par police",
    "BAREME_COSPHI": "Barème cos φ (bonus / pénalité)",
    "PERTES_TRANSFO": "Pertes transformateur par puissance",
    "PENALITE_DEPASSEMENT_COEF": "Coefficient de pénalité de dépassement de PS",
    "PART_K2_DEFAUT": "Part K2 (heures de pointe) par défaut",
    "SEUIL_VARIATION_MONTANT_PCT": "Seuil de variation du montant (CE-08)",
    "SEUIL_CERTIF_MESURE": "Écart de mesure pour certifier (CE-09)",
    "SEUIL_ANALYSE_MESURE": "Écart de mesure pour « Analyses à faire » (CE-09)",
    "SEUIL_INCOHERENCE_RATIOS": "Seuil d'incohérence entre ratios",
    "JOURS_DERNIERE_FACTURE_ANCIENNE": "Jours au-delà desquels la dernière facture est ancienne (CE-19)",
    "CTRL_DUREE_SPECIAL_JOURS": "C04 — durée plausible, client spécial (jours)",
    "CTRL_DUREE_GENERAL_JOURS": "C04 — durée plausible, client général (jours)",
    "CTRL_FACTEUR_CHARGE_BORNES": "C16 — bornes du facteur de charge",
    "C27_SEUIL_SOUS_MESURE": "C27 — seuil de sous-mesure",
    "C27_SEUIL_SUR_MESURE": "C27 — seuil de sur-mesure",
    "ESTIM_COUVERTURE_MIN_JOURS": "Couverture minimale de la mesure (jours)",
    "ESTIM_ZERO_REF_MIN_KWH": "Garde-fou compteur à zéro : référence minimale (kWh)",
    "ESTIM_ZERO_RATIO": "Garde-fou compteur à zéro : ratio",
    "ESTIM_PIC_RATIO": "Garde-fou pic : ratio",
    "ESTIM_PIC_MIN_KWH": "Garde-fou pic : minimum (kWh)",
    "ESTIM_TOLERANCE_HISTO": "Tolérance mesure / historique",
    "ESTIM_TOLERANCE_ACM": "Tolérance mesure / ACM",
    "ESTIM_HISTO_NB_MOIS": "Profondeur de l'historique (mois)",
    "K_BORNES": "Bornes du coefficient K réseau",
    "K_MIN_SITES": "Sites minimum pour calibrer K",
    "K_MIN_KWH": "Conso minimale d'un site pour calibrer K (kWh)",
    "S_BORNES": "Bornes du coefficient saisonnier S",
    "S_MIN_SITES": "Sites minimum pour calibrer S",
    "K_SITE_MAX": "K du site : plafond",
    "K_SITE_RATIO_BORNES": "K du site : ratios facture / FMS retenus",
    "K_SITE_NB_PERIODES": "K du site : nombre de factures",
    "THEO_GAP_SEUIL": "THEO_GAP : écart mesure / théorique",
    "THEO_ACM_PLAUSIBILITE": "ACM plausible face au load (bornes)",
    "F_MIN_SITES": "Facteur F : sites minimum par groupe",
}
POLICES = {"PPP", "DMP", "PMP", "DPP", "MTG", "MTLU", "MTCU", "PGP", "PFP", "DGP", "HTG", "HTS", "EP"}


def categorie(cle: str) -> str:
    if cle in POLICES or cle.startswith(("POLICES_", "TCO_", "TRANCHES_", "REDEVANCE", "BAREME_", "PERTES_",
                                         "PENALITE_", "PART_K2")):
        return TARIFS
    if cle.startswith(("SEUIL_", "JOURS_", "CTRL_", "C27_")):
        return CERTIF
    if cle.startswith(("ESTIM_", "K_", "S_", "THEO_", "F_")):
        return PROVISION
    return AUTRE


class GridParameterListView(APIView):
    """GET /api/sonatel-billing/grid-parameters/[?en_vigueur=1] — toutes les versions, la plus récente d'abord."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        today = timezone.localdate()
        out = []
        for p in GridParameter.objects.order_by("cle", "-date_debut"):
            en_vigueur = p.date_debut <= today and (p.date_fin is None or p.date_fin >= today)
            if request.query_params.get("en_vigueur") in ("1", "true") and not en_vigueur:
                continue
            out.append({"id": p.id, "cle": p.cle, "categorie": categorie(p.cle), "libelle": LIBELLES.get(p.cle, ""),
                        "valeur": p.valeur, "date_debut": p.date_debut, "date_fin": p.date_fin,
                        "en_vigueur": en_vigueur, "source": p.source, "commentaire": p.commentaire,
                        "created_by": p.created_by, "created_at": p.created_at})
        return Response(out)

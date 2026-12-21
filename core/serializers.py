from rest_framework import serializers
from .models import Site, GridTargetRule


class SiteSerializer(serializers.ModelSerializer):
    class Meta:
        model = Site
        fields = "__all__"
        # Lot R2 : le statut GE se modifie uniquement par le référentiel (calcul ou correction manuelle tracée)
        read_only_fields = ("statut_ge", "nb_ge", "statut_ge_source", "statut_ge_motif", "statut_ge_manuel", "statut_ge_mois",
                            "statut_ge_maj_le", "statut_ge_maj_par",
                            # base de sites unique : tenus à jour par la synchro (core.services.referentiel_sites)
                            "tarif_senelec", "tension", "puissance_souscrite_kw", "porteur_facture", "raccordement_grid", "nb_cuves",
                            "capacite_cuves_l", "fuel_sensor", "gardiennage", "referentiel_sources", "referentiel_champs_manuels",
                            "referentiel_origine", "referentiel_a_valider", "referentiel_maj_le")


class GridTargetRuleSerializer(serializers.ModelSerializer):
    class Meta:
        model = GridTargetRule
        fields = "__all__"
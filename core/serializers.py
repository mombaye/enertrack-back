from rest_framework import serializers
from .models import Site, GridTargetRule


class SiteSerializer(serializers.ModelSerializer):
    class Meta:
        model = Site
        fields = "__all__"
        # Lot R2 : le statut GE se modifie uniquement par le référentiel (calcul ou correction manuelle tracée)
        read_only_fields = ("statut_ge", "nb_ge", "statut_ge_source", "statut_ge_motif", "statut_ge_manuel", "statut_ge_mois",
                            "statut_ge_maj_le", "statut_ge_maj_par")


class GridTargetRuleSerializer(serializers.ModelSerializer):
    class Meta:
        model = GridTargetRule
        fields = "__all__"
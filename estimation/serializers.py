# estimation/serializers.py

from rest_framework import serializers
from .models import EstimationBatch, EstimationResult

# Codes de la spécification v1.2.1 (A1.4) pour les motifs internes
CODES_NC = {"CONTRAT_ABSENT": "NO_CONTRACT", "TARIF_INCONNU": "NO_TARIFF", "FACTURE_ABSENTE": "NO_TARIFF",
            "AUCUNE_SOURCE": "NO_DATA", "MONTANT_ERREUR": "OTHER"}


def code_motif_nc(motif):
    return CODES_NC.get(motif, "OTHER") if motif else None


class EstimationBatchSerializer(serializers.ModelSerializer):
    label = serializers.ReadOnlyField()
    bloque = serializers.SerializerMethodField()
    s_valide_par_nom = serializers.SerializerMethodField()

    def get_s_valide_par_nom(self, obj):
        u = obj.s_valide_par
        return (u.get_full_name() or u.email) if u else None

    def get_bloque(self, obj) -> bool:
        """En attente / en cours sans aucune activité depuis 45 min (worker redémarré, tâches perdues)."""
        from .tasks import est_bloque
        return est_bloque(obj)

    class Meta:
        model  = EstimationBatch
        fields = [
            "id", "year", "month", "label", "status", "bloque",
            "created_by", "created_at", "finished_at", "celery_task_id",
            "total", "count_acm", "count_grid", "count_histo",
            "count_nc", "count_hors_scope", "count_senelec", "count_target", "count_theorique",
            # Algorithme v1.0 (dossier v1.1)
            "version_algo", "version_moteur", "k_reseau", "k_nb_sites", "k_origine",
            "s_saison", "s_nb_sites", "s_origine", "fms_erreur", "repartition_etapes", "f_facteurs",
            # Corrections v1.1 (22/12/2026) : S brut, validation, rapport de batch, lancement automatique
            "s_brut", "s_periode", "s_hors_bornes", "s_valide_le", "s_valide_par_nom", "rapport", "lance_auto",
            # A7 : circuit de validation du Grid Manager
            "statut_provision", "provision_validee", "valide_le", "transmis_le",
        ]
        read_only_fields = ["id", "created_at", "finished_at", "celery_task_id",
                            "total", "count_acm", "count_grid", "count_histo",
                            "count_nc", "count_hors_scope", "count_senelec", "count_target", "count_theorique",
                            "version_algo", "version_moteur", "k_reseau", "k_nb_sites", "k_origine",
                            "s_saison", "s_nb_sites", "s_origine", "fms_erreur", "repartition_etapes",
                            "f_facteurs", "s_brut", "s_periode", "s_hors_bornes", "s_valide_le", "rapport",
                            "lance_auto", "statut_provision", "provision_validee", "valide_le", "transmis_le",
                            ]


class EstimationResultSerializer(serializers.ModelSerializer):
    site_id   = serializers.CharField(source="site.site_id",  read_only=True, default=None)
    site_name = serializers.CharField(source="site.name",     read_only=True, default=None)
    motif_nc_code = serializers.SerializerMethodField()
    decision_auteur_nom = serializers.SerializerMethodField()

    def get_motif_nc_code(self, obj):
        return code_motif_nc(obj.motif_nc)

    def get_decision_auteur_nom(self, obj):
        u = obj.decision_auteur
        return (u.get_full_name() or u.email) if u else None

    class Meta:
        model  = EstimationResult
        fields = [
            "id", "batch", "site_id", "site_name", "numero_compte_contrat",
            "source_utilisee",
            # Algorithme v1.0 : étape, confiance, indicateurs, calibrage (ES-05, ES-10)
            "etape", "confiance", "indicateurs", "mesure_brute_kwh", "mesure_jours", "histo_kwh",
            "k_utilise", "s_utilise", "part_k2",
            # v1.1 : K du site, conso théorique hiérarchisée, concordance compteurs (C27)
            "k_source", "k_periodes", "load_rang", "load_source", "load_w", "f_utilise", "c27_ecart",
            # Corrections v1.1 (22/12/2026) : K brut, origine de F, périmètre, motif, diagnostic (R, périodes)
            "k_brut", "f_source", "perimetre", "motif_nc", "diagnostic",
            # FMS
            "acm_disponible", "acm_conso_kwh", "acm_nb_points",
            "grid_disponible", "grid_conso_kwh", "grid_conso_kvah",
            "grid_conso_kvarh", "grid_estimated_kwh", "grid_nb_points",
            "fiabilite_grid", "fiabilite_ratio",
            # Histo
            "histo_disponible", "histo_conso_30j", "histo_nb_mois",
            # Résultat
            "nb_jours_mois", "conso_estimee_kwh", "montant_estime",
            "montant_nrj", "montant_abonnement", "montant_redevance", "montant_tco", "montant_cosphi", "taux_cosphi", "cosphi_source",
            # Target / Théorique (null pour l'instant)
            "target_conso_kwh", "theorique_conso_kwh",
            # A6 / A7 : décomposition, fiabilité, décision du Grid Manager
            "decomposition", "motif_nc_code", "score_fiabilite", "classe_fiabilite", "motifs_fiabilite",
            "decision_gm", "valeur_validee_kwh", "montant_valide", "decision_auteur_nom", "decision_date", "decision_commentaire",
            # Méta
            "error_message", "computed_at",
        ]



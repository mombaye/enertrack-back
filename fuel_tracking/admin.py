from datetime import timedelta

from django.contrib import admin

from fuel_tracking.models import (
    CphCurve,
    CphInventoryMapping,
    CphMappingHistory,
    FuelObservationImport,
    FuelRapprochementThreshold,
)


@admin.register(CphCurve)
class CphCurveAdmin(admin.ModelAdmin):
    list_display = ("curve_id", "manufacturer", "model", "variant", "prp_kva", "prp_kw", "power_factor", "status", "business_approved")
    list_filter = ("status", "business_approved", "manufacturer")
    search_fields = ("curve_id", "manufacturer", "model", "model_key")
    # Seul le cos φ (configurable par type GE) est modifiable ici ; l'activation
    # métier passe par l'API (traçabilité utilisateur + commentaire obligatoire).
    readonly_fields = [f.name for f in CphCurve._meta.fields if f.name not in ("id", "power_factor")]


@admin.register(CphInventoryMapping)
class CphInventoryMappingAdmin(admin.ModelAdmin):
    list_display = ("inventory_label", "inventory_kva", "site_count", "match_status", "match_score", "validated_curve", "validated_by", "matched_at")
    list_filter = ("match_status", "abaque_status")
    search_fields = ("inventory_label",)
    readonly_fields = [f.name for f in CphInventoryMapping._meta.fields if f.name != "id"]


@admin.register(CphMappingHistory)
class CphMappingHistoryAdmin(admin.ModelAdmin):
    list_display = ("changed_at", "inventory_label", "old_status", "new_status", "old_curve_id", "new_curve_id", "score", "changed_by", "rule")
    list_filter = ("new_status",)
    search_fields = ("inventory_label",)
    readonly_fields = [f.name for f in CphMappingHistory._meta.fields if f.name != "id"]


@admin.register(FuelObservationImport)
class FuelObservationImportAdmin(admin.ModelAdmin):
    list_display = ("file_name", "uploaded_by", "uploaded_at", "rule_version", "rows_imported", "rows_rejected")
    readonly_fields = [f.name for f in FuelObservationImport._meta.fields if f.name != "id"]


admin.site.register(FuelRapprochementThreshold)


from .models import RegleCertification  # noqa: E402


@admin.register(RegleCertification)
class RegleCertificationAdmin(admin.ModelAdmin):
    """Règle unique de certification Fuel (lot R1). Une modification = une NOUVELLE version (date d'effet, auteur) : les
    versions passées ne se modifient pas, pour garder la trace de la règle appliquée à chaque mois."""
    list_display = ("version", "en_vigueur_du", "seuil_fixe_l", "seuil_pct", "seuil_additif", "garde_fou_actif", "garde_fou_theo_max_l", "ratio_min",
                    "ratio_max", "auteur", "valide_par", "created_by", "created_at")
    readonly_fields = ("created_at", "created_by")
    AIDE = {
        "seuil_additif": "Coché : seuil = fixe + pourcentage (ex. 50 L + 10 %). Décoché : le plus grand des deux (ex. max(50 L ; 5 %)).",
        "en_vigueur_du": "Mettre le 1er du premier mois concerné (ex. 01/01/2027 : janvier et les mois suivants). Les mois d'avant gardent leur règle.",
    }

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        f = super().formfield_for_dbfield(db_field, request, **kwargs)
        if f is not None and db_field.name in self.AIDE:
            f.help_text = self.AIDE[db_field.name]
        return f

    def get_readonly_fields(self, request, obj=None):
        if obj is not None:   # version enregistrée : figée
            return [f.name for f in self.model._meta.fields]
        return self.readonly_fields

    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = getattr(request.user, "username", "") or ""
        super().save_model(request, obj, form, change)
        if not change:
            from .services import regle_certification as RC

            du = RC.premier_mois(obj.en_vigueur_du)
            avant = RC.regle(du - timedelta(days=1))
            self.message_user(request, f"Règle {RC.formule_seuil(RC.regle(du))}, décidée par {obj.auteur} : appliquée aux mois à partir du {du:%d/%m/%Y}. "
                                       f"Le mois d'avant garde {RC.formule_seuil(avant)} (règle {avant['version']}).")

    def has_delete_permission(self, request, obj=None):
        return False

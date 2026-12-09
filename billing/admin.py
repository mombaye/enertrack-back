from django.contrib import admin

from .models import GridParameter


@admin.register(GridParameter)
class GridParameterAdmin(admin.ModelAdmin):
    """
    Paramètres datés du module GRID (TR-02, TR-07) : on ajoute une nouvelle
    version datée, on ne modifie ni ne supprime jamais une version existante,
    pour que tout calcul passé se rejoue à l'identique.
    """
    list_display = ("cle", "date_debut", "date_fin", "source", "created_by", "created_at")
    list_filter = ("cle",)
    search_fields = ("cle", "source", "commentaire")
    ordering = ("cle", "-date_debut")

    def has_change_permission(self, request, obj=None):
        return obj is None and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        if not change and not obj.created_by:
            obj.created_by = getattr(request.user, "username", "") or ""
        super().save_model(request, obj, form, change)

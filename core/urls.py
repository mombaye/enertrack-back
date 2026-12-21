from django.urls import path, include
from .views import (
    SiteImportView, ping, protected_ping, sync_freshness_view, SiteViewSet, GridTargetRuleViewSet, GridTargetRuleImportView,
    NotificationListView, NotificationMarkReadView, NotificationMarkAllReadView,
)
from rest_framework.routers import DefaultRouter

from .views_base_complete import (
    base_complete_export, base_complete_fiche, base_complete_import, base_complete_sites, base_complete_synthese,
)

router = DefaultRouter()
router.register(r'sites', SiteViewSet)
router.register(r"grid-target-rules", GridTargetRuleViewSet, basename="grid-target-rules")

urlpatterns = [
    path("ping/", ping),
    path("secure-ping/", protected_ping),
    path("sync-freshness/", sync_freshness_view, name="sync-freshness"),
    path("import/", SiteImportView.as_view(), name='site-import'),
    path("grid-target-rules/import/", GridTargetRuleImportView.as_view(), name="grid-target-rule-import"),

    path("notifications/", NotificationListView.as_view(), name="notification-list"),
    path("notifications/mark-all-read/", NotificationMarkAllReadView.as_view(), name="notification-mark-all-read"),
    path("notifications/<int:pk>/read/", NotificationMarkReadView.as_view(), name="notification-mark-read"),

    # Rubrique « Base complète » : base de sites unique GRID + Carburant (lecture seule)
    path("base-complete/sites/", base_complete_sites, name="base-complete-sites"),
    path("base-complete/sites/<str:site_id>/", base_complete_fiche, name="base-complete-fiche"),
    path("base-complete/synthese/", base_complete_synthese, name="base-complete-synthese"),
    path("base-complete/export/", base_complete_export, name="base-complete-export"),
    path("base-complete/import/", base_complete_import, name="base-complete-import"),

    path("", include(router.urls)),
]

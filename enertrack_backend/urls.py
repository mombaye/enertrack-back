from django.contrib import admin
from django.urls import path, include
from rest_framework_simplejwt.views import (
    TokenObtainPairView,
    TokenRefreshView,
)

from users.views import CustomLoginView

urlpatterns = [
    path('admin/', admin.site.urls),
    path('api/core/', include('core.urls')),
    
    # Auth JWT
    path('api/auth/login/', CustomLoginView.as_view(), name='token_obtain_pair'),
    path('api/auth/refresh/', TokenRefreshView.as_view(), name='token_refresh'),

    #Core URLs
    path('api/core/', include('core.urls')),

    # Invoices URLs
    path('api/invoices/', include('invoices.urls')),

    
    # ...
    path('api/', include('energy.urls')),
    path("api/", include("rectifiers.urls")),  # ✅ nouveau
    path("api/", include("powerquality.urls")),   # ✅ nouveau
    path("api/", include("pwmreport.urls")),      # ✅ nouveau
    path("api/", include("billing.urls")),       # ✅ nouveau
    path("api/", include("gridoutages.urls")),       # ✅ nouveau
    path("api/dashboard/", include("dashboard.urls")),   # ← ajouter
    path("api/certification/", include("certification.urls")),
    path("api/", include("users.urls")),
    path("api/estimation/", include("estimation.urls")),  # ✅
    path("api/financial/", include("financial.urls")),
    path("api/bo-analysis/", include("bo_analysis.urls")),
    path("api/", include("prediction.urls")),  # ✅

    path("api/optimization/", include("optimization.urls")),
    path("api/fuel-tracking/", include("fuel_tracking.urls")),
    path("api/pilotage-grid/", include("pilotage_grid.urls")),
    path("api/esco/", include("esco.urls")),   # Pilotage ESCO (MVP0, 21/12/2026)

    
]

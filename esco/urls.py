from django.urls import path

from esco import views as V

urlpatterns = [
    path("accueil/", V.AccueilView.as_view()),
    path("tickets/", V.TicketListView.as_view()),
    path("tickets/synthese/", V.TicketSyntheseView.as_view()),
    path("tickets/<int:pk>/", V.TicketDetailView.as_view()),
    path("tickets/<int:pk>/action/", V.TicketActionView.as_view()),
    path("utilisateurs/", V.UtilisateursView.as_view()),
    path("roles/", V.RolesView.as_view()),
    path("sources/", V.SourcesView.as_view()),
    *[path(f"ecrans/{b}/", V.EcranView.as_view(), {"bloc": b}) for b in ("qualite", "paiements", "conso", "candidats", "historique", "penalites", "referentiel")],
    path("redevance/ecarts/", V.EcartsRedevanceView.as_view()),
]

"""API Pilotage ESCO (MVP0). Lecture : admin / manager / analyst. Actions sur un ticket : admin, manager, ou la personne
qui en est responsable. Validation d'un gain (clôture avec gain) : admin ou manager seulement."""
from django.core.paginator import Paginator
from django.db.models import F, Q
from django.shortcuts import get_object_or_404
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from esco.models import Ticket
from esco.services import accueil as A
from esco.services import colonnes as C
from esco.services import ecrans as ECR
from esco.services import tickets as T

LECTURE = {"admin", "manager", "analyst"}
VALIDATION = {"admin", "manager"}


class PeutLire(BasePermission):
    message = "Accès réservé aux rôles admin, manager et analyst."

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and getattr(request.user, "role", None) in LECTURE)


class AccueilView(APIView):
    permission_classes = [PeutLire]

    def get(self, request):
        try:
            per = ECR.lire_periode(request.query_params.get("periode"))
        except ValueError as e:
            return Response({"detail": str(e)}, status=400)
        return Response(A.accueil(per, getattr(request.user, "pays", None)))


def _filtrer_tickets(request):
    """Filtres communs à la liste, au tableau en colonnes et aux indicateurs (sans le statut)."""
    p = request.query_params
    qs = Ticket.objects.select_related("responsable")
    if p.get("famille"):
        qs = qs.filter(C.famille_q(p["famille"]))
    if p.get("source") in Ticket.Source.values:
        qs = qs.filter(source=p["source"])
    if p.get("role") in Ticket.Role.values:
        qs = qs.filter(responsable_role=p["role"])
    if p.get("mes_tickets") in ("1", "true"):
        qs = qs.filter(responsable=request.user)
    if p.get("q"):
        q = p["q"].strip()
        qs = qs.filter(Q(site_code__icontains=q) | Q(site_nom__icontains=q) | Q(reference__icontains=q) | Q(probleme__icontains=q))
    return qs


class TicketListView(APIView):
    permission_classes = [PeutLire]

    def get(self, request):
        p = request.query_params
        qs = _filtrer_tickets(request)
        statut = (p.get("statut") or "ouverts").upper()
        if statut == "OUVERTS":
            qs = qs.exclude(statut=Ticket.Statut.CLOS)
        elif statut in Ticket.Statut.values:
            qs = qs.filter(statut=statut)
        if p.get("colonne") in dict(C.COLONNES):
            qs = C.par_colonne(_filtrer_tickets(request), p["colonne"])
        else:
            qs = C.annoter(qs)
        if p.get("reclame") in ("1", "true"):   # réclamés à Sénélec, encore ouverts ou déjà clos
            qs = qs.filter(reclame=True)
        tri = {"echeance": F("echeance").asc(nulls_last=True), "recent": F("cree_le").desc()}.get(
            p.get("tri"), F("montant_en_jeu").desc(nulls_last=True))   # tickets non chiffrés après les montants connus
        qs = qs.order_by(tri, "pk")
        try:
            taille = max(1, min(int(p.get("page_size", 50)), 200))
            page = Paginator(qs, taille).get_page(int(p.get("page", 1)))
        except ValueError:
            return Response({"detail": "page / page_size invalides."}, status=400)
        return Response({"count": page.paginator.count, "page": page.number, "pages": page.paginator.num_pages,
                         "results": A.avec_region([A.ticket_json(t) for t in page.object_list]),
                         "roles": [{"valeur": v, "libelle": l} for v, l in Ticket.Role.choices],
                         "sources": [{"valeur": v, "libelle": l} for v, l in Ticket.Source.choices],
                         "familles": [{"valeur": k, "libelle": l} for k, (l, _) in C.FAMILLES.items()]})

    def post(self, request):
        """Ouvrir un ticket à la main : valideur de la source, ou rôle ESCO avec « Édition » sur le module."""
        from esco import droits as D

        source = request.data.get("source")
        if not (D.valide_ticket(request.user, source)
                or D.peut(getattr(request.user, "role_esco", ""), D.MODULE_SOURCE.get(source, ""), D.E)):
            return Response({"detail": "Ouverture réservée à admin / manager ou à un rôle ESCO avec édition sur ce module."}, status=403)
        try:
            t = C.creer_manuel(request.user, request.data)
        except T.ActionRefusee as e:
            return Response({"detail": str(e)}, status=400)
        return Response(A.ticket_json(t), status=201)


class TicketSyntheseView(APIView):
    """Indicateurs et effectifs des 4 colonnes, avec les mêmes filtres que la liste."""
    permission_classes = [PeutLire]

    def get(self, request):
        return Response(ECR.synthese_tickets(_filtrer_tickets(request)))


class EcranView(APIView):
    """Blocs de lecture des écrans GRID (maquette cible)."""
    permission_classes = [PeutLire]

    def get(self, request, bloc):
        p = request.query_params
        try:
            per = ECR.lire_periode(p.get("periode"))
        except ValueError as e:
            return Response({"detail": str(e)}, status=400)
        if bloc == "qualite":
            per = per or A.periode_marge()
            return Response({"periode": per and ECR._per(*per), "lignes": ECR.qualite_donnees(*per) if per else []})
        if bloc == "paiements":
            return Response(ECR.controles_paiements())
        if bloc == "conso":
            return Response(ECR.conso_synthese(per, (p.get("zone") or "").strip().upper()))
        if bloc == "historique":
            site = (p.get("site") or "").strip()
            if not site:
                return Response({"detail": "Paramètre site attendu."}, status=400)
            return Response(ECR.historique_site(site))
        if bloc == "candidats":
            return Response(ECR.candidats_efficacite())
        if bloc == "penalites":
            return Response(ECR.penalites_synthese())
        return Response(ECR.ecarts_referentiel())


class TicketDetailView(APIView):
    permission_classes = [PeutLire]

    def get(self, request, pk):
        t = get_object_or_404(C.annoter(Ticket.objects.select_related("responsable")), pk=pk)
        return Response({**A.ticket_json(t), "evenements": [
            {"action": e.action, "libelle": e.get_action_display(), "detail": e.detail, "avant": e.avant, "apres": e.apres,
             "par": (e.par.get_full_name() or e.par.username) if e.par_id else "Automatique", "le": e.cree_le}
            for e in t.evenements.select_related("par")]})


class TicketActionView(APIView):
    permission_classes = [PeutLire]

    def post(self, request, pk):
        t = get_object_or_404(Ticket, pk=pk)
        action = request.data.get("action")
        from esco.droits import valide_ticket

        valideur = valide_ticket(request.user, t.source)   # admin / manager, ou rôle ESCO « Validation » sur le module
        if not valideur and t.responsable_id != request.user.pk and action not in ("prendre", "commenter"):
            return Response({"detail": "Action réservée aux valideurs (admin / manager ou rôle ESCO avec validation) "
                                       "ou au responsable du ticket."}, status=403)
        if action == "clore" and request.data.get("gain_valide") not in (None, "") and not valideur:
            return Response({"detail": "La validation d'un gain est réservée aux valideurs (admin / manager ou rôle ESCO "
                                       "avec validation sur ce module)."}, status=403)
        try:
            t = T.agir(t, action, request.user, request.data)
        except T.ActionRefusee as e:
            return Response({"detail": str(e)}, status=400)
        return TicketDetailView().get(request, t.pk)


class UtilisateursView(APIView):
    """Liste courte des comptes actifs pour l'affectation d'un ticket."""
    permission_classes = [PeutLire]

    def get(self, request):
        from django.contrib.auth import get_user_model

        return Response([{"id": u.pk, "nom": u.get_full_name() or u.username, "role": u.role, "role_esco": u.role_esco}
                         for u in get_user_model().objects.filter(is_active=True).order_by("first_name", "username")])


class EcartsRedevanceView(APIView):
    permission_classes = [PeutLire]

    def get(self, request):
        from esco.services.redevance import ecarts_grilles

        per = A.periode_marge()
        if not per:
            return Response({"detail": "Aucune évaluation financière sur factures réelles."}, status=404)
        return Response(ecarts_grilles(*per))


class SourcesView(APIView):
    """Sources & synchronisation : fraîcheur de chaque source et journal des imports (lecture seule)."""
    permission_classes = [PeutLire]

    def get(self, request):
        from esco.services.sources import page_sources

        return Response(page_sources())


class RolesView(APIView):
    """Matrice des droits ESCO (maquette) et nombre d'utilisateurs par rôle."""
    permission_classes = [PeutLire]

    def get(self, request):
        from esco.droits import matrice_publique

        return Response({**matrice_publique(), **ECR.activite_comptes()})

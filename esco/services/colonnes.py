"""Tableau « Anomalies & tickets » de la maquette : 4 colonnes, familles de tickets, réclamation à Sénélec, ticket manuel.

| Colonne                | Tickets                                                        |
|------------------------|----------------------------------------------------------------|
| À qualifier            | statut Ouvert                                                  |
| En cours               | statut En cours                                                |
| Réclamé à Sénélec      | ticket ouvert dont la dernière trace de réclamation est « oui » |
| Clos — gain validé     | statut Clos                                                    |

La réclamation est une trace de l'historique du ticket (qui, quand, commentaire) et non un nouveau statut : aucune migration,
et le statut Ouvert / En cours / Clos garde son sens partout ailleurs (alertes mail, accueil, clôture automatique).
"""
from __future__ import annotations

from uuid import uuid4

from django.db.models import BooleanField, OuterRef, Q, Subquery
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, Coalesce
from django.db.models import Value

from esco.models import Ticket, TicketEvenement as E

S = Ticket.Source
RECLAME = "reclame_senelec"          # clé posée dans TicketEvenement.apres
MANUEL = "manuel:"                   # préfixe de cle_source des tickets ouverts par une personne
COLONNES = (("A_QUALIFIER", "À qualifier"), ("EN_COURS", "En cours"), ("RECLAME", "Réclamé à Sénélec"), ("CLOS", "Clos — gain validé"))
FAMILLES = {
    "FACTURATION": ("Facturation", (S.MARGE_NOK, S.CERTIFICATION, S.NON_PARVENUE)),
    "COSPHI_PUISSANCE": ("Cos φ / puissance", (S.PENALITE_COSPHI, S.PENALITE_PUISSANCE, S.TARIF_OPTIMISABLE)),
    "CARBURANT": ("Carburant", (S.FUEL_RUPTURE, S.FUEL_NON_CERTIFIE)),
}
ROLE_PAR_DEFAUT = {S.MARGE_NOK: "GRID_MANAGER", S.CERTIFICATION: "CERTIFICATION", S.NON_PARVENUE: "NRJ_DESK", S.PENALITE_COSPHI: "OM",
                   S.PENALITE_PUISSANCE: "GRID_MANAGER", S.TARIF_OPTIMISABLE: "GRID_MANAGER", S.FUEL_RUPTURE: "CARBURANT",
                   S.FUEL_NON_CERTIFIE: "CARBURANT"}


def annoter(qs):
    """Ajoute t.reclame (bool) : dernière trace de réclamation de chaque ticket."""
    trace = (E.objects.filter(ticket=OuterRef("pk"), apres__has_key=RECLAME).order_by("-cree_le", "-pk")
             .annotate(_v=Cast(KT(f"apres__{RECLAME}"), BooleanField())).values("_v")[:1])
    return qs.annotate(reclame=Coalesce(Subquery(trace), Value(False), output_field=BooleanField()))


def par_colonne(qs, colonne: str):
    qs = annoter(qs)
    if colonne == "CLOS":
        return qs.filter(statut=Ticket.Statut.CLOS)
    ouverts = qs.exclude(statut=Ticket.Statut.CLOS)
    if colonne == "RECLAME":
        return ouverts.filter(reclame=True)
    return ouverts.filter(reclame=False, statut=Ticket.Statut.OUVERT if colonne == "A_QUALIFIER" else Ticket.Statut.EN_COURS)


def famille_q(cle: str) -> Q:
    return Q(source__in=FAMILLES[cle][1]) if cle in FAMILLES else Q()


def creer_manuel(user, d: dict) -> Ticket:
    """Ticket ouvert par une personne depuis un écran. Jamais fermé par la machine (voir synchroniser_source)."""
    from datetime import date, timedelta
    from decimal import Decimal, InvalidOperation

    from django.db import transaction
    from django.utils import timezone

    from core.models import Site
    from esco.services.tickets import ActionRefusee, _delai, _f

    source = d.get("source")
    if source not in S.values:
        raise ActionRefusee("Type de ticket inconnu.")
    probleme = str(d.get("probleme") or "").strip()
    if not probleme:
        raise ActionRefusee("Décrivez le problème.")
    site = Site.objects.filter(site_id__iexact=str(d.get("site_code") or "").strip()).first()
    if site is None:
        raise ActionRefusee("Site inconnu dans Gestion des sites.")
    montant = d.get("montant_en_jeu")
    if montant in (None, ""):
        montant = None
    else:
        try:
            montant = Decimal(str(montant).replace(" ", "").replace(",", "."))
        except InvalidOperation:
            raise ActionRefusee("Montant invalide.")
        if not montant.is_finite() or montant < 0 or montant >= Decimal("1e14"):
            raise ActionRefusee("Montant invalide.")
    role = d.get("responsable_role") or ROLE_PAR_DEFAUT[source]
    if role not in Ticket.Role.values:
        raise ActionRefusee("Rôle inconnu.")
    if d.get("echeance"):
        try:
            echeance = date.fromisoformat(str(d["echeance"]))
        except ValueError:
            raise ActionRefusee("Échéance attendue au format AAAA-MM-JJ.")
    else:
        echeance = timezone.localdate() + timedelta(days=_delai(source))
    periode = str(d.get("periode") or "")[:7]
    with transaction.atomic():
        t = Ticket.objects.create(source=source, cle_source=f"{MANUEL}{uuid4().hex}", site=site, site_code=site.site_id, site_nom=site.name or "",
                                  periode=periode, probleme=probleme, montant_en_jeu=montant,
                                  montant_libelle="Montant saisi à l'ouverture" if montant is not None else "Non chiffré",
                                  responsable_role=role, echeance=echeance, donnees={"manuel": True})
        E.objects.create(ticket=t, action=E.Action.CREATION, par=user, detail=f"Ouvert à la main : {probleme}", apres={"montant_en_jeu": _f(montant)})
    return t

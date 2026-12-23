"""Pilotage ESCO (MVP0, décisions du 21/12/2026) : moteur de tickets « anomalie → ticket ».

Un ticket = une anomalie chiffrée en FCFA, avec un responsable (rôle métier, et une personne si affectée), une échéance, un
statut et, à la clôture, un gain validé. Tout changement est tracé dans TicketEvenement (qui / quand / quoi), jamais effacé.

Sources pilotes (MVP0) : marge GRID négative (Évaluation financière) et factures en anomalie (certification). D'autres
sources (carburant, tarifs, conso) s'ajouteront en MVP1 avec le même modèle.
"""
from django.conf import settings
from django.db import models


class Ticket(models.Model):
    class Source(models.TextChoices):
        MARGE_NOK = "MARGE_NOK", "Marge GRID négative"
        CERTIFICATION = "CERTIFICATION", "Facture en anomalie (certification)"
        # Sources ajoutées le 23/12/2026 (retours CG, validées par le user)
        NON_PARVENUE = "NON_PARVENUE", "Facture non parvenue"
        PENALITE_COSPHI = "PENALITE_COSPHI", "Pénalité cos φ"
        PENALITE_PUISSANCE = "PENALITE_PUISSANCE", "Pénalité de puissance"
        TARIF_OPTIMISABLE = "TARIF_OPTIMISABLE", "Tarif / puissance optimisable"
        FUEL_RUPTURE = "FUEL_RUPTURE", "Carburant : rupture imminente"
        FUEL_NON_CERTIFIE = "FUEL_NON_CERTIFIE", "Carburant : conso non certifiée"

    class Role(models.TextChoices):   # rôles métier de la maquette (matrice des rôles en MVP1)
        DIRECTION = "DIRECTION", "Direction"
        CERTIFICATION = "CERTIFICATION", "Certification"
        NRJ_DESK = "NRJ_DESK", "NRJ Desk"
        GRID_MANAGER = "GRID_MANAGER", "Grid Manager"
        OM = "OM", "O&M"
        CARBURANT = "CARBURANT", "Carburant"
        ADMIN = "ADMIN", "Admin"

    class Statut(models.TextChoices):
        OUVERT = "OUVERT", "Ouvert"
        EN_COURS = "EN_COURS", "En cours"
        CLOS = "CLOS", "Clos"

    class Cloture(models.TextChoices):
        AUTO = "AUTO", "Clos automatiquement (anomalie disparue)"
        RESOLU = "RESOLU", "Résolu"
        SANS_SUITE = "SANS_SUITE", "Classé sans suite"

    reference = models.CharField(max_length=20, unique=True, blank=True)
    source = models.CharField(max_length=20, choices=Source.choices, db_index=True)
    cle_source = models.CharField(max_length=120, help_text="Identifiant de l'anomalie dans sa source (unique par source).")
    site = models.ForeignKey("core.Site", null=True, blank=True, on_delete=models.SET_NULL, related_name="tickets")
    site_code = models.CharField(max_length=64, db_index=True)
    site_nom = models.CharField(max_length=255, blank=True, default="")
    periode = models.CharField(max_length=7, blank=True, default="", help_text="Mois concerné AAAA-MM.")
    probleme = models.TextField()
    montant_en_jeu = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True,
                                         help_text="FCFA en jeu ; null = non chiffré (jamais 0 par défaut).")
    montant_libelle = models.CharField(max_length=120, blank=True, default="", help_text="Ce que représente le montant.")
    responsable_role = models.CharField(max_length=20, choices=Role.choices, db_index=True)
    responsable = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="tickets_esco")
    echeance = models.DateField(null=True, blank=True)
    statut = models.CharField(max_length=10, choices=Statut.choices, default=Statut.OUVERT, db_index=True)
    cloture = models.CharField(max_length=12, choices=Cloture.choices, blank=True, default="")
    gain_valide = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True,
                                      help_text="FCFA récupérés ou économisés, saisis et validés par une personne.")
    gain_valide_par = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                        related_name="+")
    gain_valide_le = models.DateTimeField(null=True, blank=True)
    donnees = models.JSONField(default=dict, blank=True, help_text="Valeurs de la source au moment de la détection.")
    cree_le = models.DateTimeField(auto_now_add=True)
    maj_le = models.DateTimeField(auto_now=True)
    clos_le = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-montant_en_jeu", "-cree_le"]
        constraints = [models.UniqueConstraint(fields=["source", "cle_source"], name="uniq_ticket_source_cle")]
        indexes = [models.Index(fields=["statut", "source"]), models.Index(fields=["responsable_role", "statut"])]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if not self.reference:
            self.reference = f"TK-{self.pk:06d}"
            super().save(update_fields=["reference"])

    def __str__(self):
        return f"{self.reference} {self.site_code} {self.get_source_display()}"


class TicketEvenement(models.Model):
    class Action(models.TextChoices):
        CREATION = "CREATION", "Création"
        MISE_A_JOUR = "MISE_A_JOUR", "Montant mis à jour par la source"
        PRISE_EN_CHARGE = "PRISE_EN_CHARGE", "Pris en charge"
        AFFECTATION = "AFFECTATION", "Affectation"
        ECHEANCE = "ECHEANCE", "Échéance modifiée"
        COMMENTAIRE = "COMMENTAIRE", "Commentaire"
        CLOTURE = "CLOTURE", "Clôture"
        CLOTURE_AUTO = "CLOTURE_AUTO", "Clôture automatique"
        GAIN = "GAIN", "Gain validé"
        REOUVERTURE = "REOUVERTURE", "Réouverture"

    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="evenements")
    action = models.CharField(max_length=20, choices=Action.choices)
    par = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
                            help_text="Null = action automatique.")
    detail = models.TextField(blank=True, default="")
    avant = models.JSONField(null=True, blank=True)
    apres = models.JSONField(null=True, blank=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["cree_le", "pk"]

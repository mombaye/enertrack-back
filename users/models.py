from django.db import models

# Create your models here.
from django.contrib.auth.models import AbstractUser
from django.db import models

class CustomUser(AbstractUser):
    ROLE_CHOICES = (
        ('admin', 'Admin'),
        ('manager', 'Manager'),
        ('analyst', 'Analyst'),
        ('bo', 'Back Office'),
    )

    COUNTRY_CHOICES = (
        ('sen', 'Sénégal'),
        ('civ', 'Côte d’Ivoire'),
        ('cam', 'cameroun'),
        ('td', 'Tchad'),
        ('bfa', 'Burkina Faso'),
    )

    email = models.EmailField(unique=True)
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='analyst')

    # Lot R7 (addendum PO-1, 17/12/2026) : rôle dans le module Fuel, distinct du rôle plateforme ci-dessus (inchangé pour
    # les autres modules). Matrice des droits : fuel_tracking/droits_fuel.py. Vide = pas de rôle Fuel attribué.
    FUEL_ROLE_CHOICES = (
        ('FUEL_MANAGER', 'Fuel Manager'),
        ('ENERGY_DESK_LOCAL', 'Energy Desk Manager local'),
        ('SUPPORT_REGIONAL', 'Support régional Energy Desk'),
        ('OM', 'O&M'),
        ('DIRECTION', 'Direction'),
    )
    role_fuel = models.CharField(max_length=20, choices=FUEL_ROLE_CHOICES, blank=True, default='')
    # Rôle ESCO (matrice de la maquette, validée le 23/12/2026) : sert d'abord à attribuer tickets et alertes mail ;
    # le blocage des écrans viendra page par page. Vide = pas de rôle ESCO (aucun droit modifié). Voir esco/droits.py.
    ESCO_ROLE_CHOICES = (
        ('DIRECTION', 'Direction'),
        ('CERTIFICATION', 'Certification'),
        ('NRJ_DESK', 'NRJ Desk'),
        ('GRID_MANAGER', 'Grid Manager'),
        ('OM', 'O&M'),
        ('CARBURANT', 'Carburant'),
        ('ADMIN', 'Admin plateforme'),
    )
    role_esco = models.CharField(max_length=20, choices=ESCO_ROLE_CHOICES, blank=True, default='')
    pays = models.CharField(max_length=3, choices=COUNTRY_CHOICES, default='sen')

    def __str__(self):
        return self.username

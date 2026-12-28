# Barème de fiabilité A7 (maquette « Estimation des provisions grid » v2 du 24/12/2026) : paramètres datés, modifiables.
from datetime import date

from django.db import migrations

DEBUT = date(2000, 1, 1)
SOURCE = "Maquette Estimation v2 du 24/12/2026, écran 2 ; vérifié sur l'export du lot n° 42 (novembre 2026)"
AUTEUR = "migration estimation/0012"
PARAMS = {
    "FIAB_BASE_ETAPES": {"1": 90, "3": 80, "2a": 60, "2b": 55, "4": 40, "TARGET": 30, "NC": 0},
    "FIAB_AJUSTEMENTS": {"K_SITE_3P": 5, "K_RESEAU": -5, "K_PLAFOND": -15, "C27_PERSISTANT": -10, "COMPTEUR_ZERO": -10,
                         "MESURE_PARTIELLE": -10, "ECART_THEORIQUE": -10, "PIC": -20, "HISTO_COURT": -10,
                         "ECART_HISTO": -15, "HORS_NORME": -25},
    "FIAB_CLASSES": {"A": 85, "B": 70, "C": 50},
    "FIAB_ECART_HISTO": "0.40",
    "FIAB_HORS_NORME_RATIO": "3",
    "FIAB_NB_MOIS_CALIBRATION": 4,
    "FIAB_CALIBRATION_MIN_SITES": 20,
}


def seed(apps, schema_editor):
    GP = apps.get_model("billing", "GridParameter")
    for cle, valeur in PARAMS.items():
        GP.objects.get_or_create(cle=cle, date_debut=DEBUT, defaults={"valeur": valeur, "source": SOURCE, "created_by": AUTEUR})


def unseed(apps, schema_editor):
    apps.get_model("billing", "GridParameter").objects.filter(date_debut=DEBUT, created_by=AUTEUR).delete()


class Migration(migrations.Migration):
    dependencies = [("estimation", "0011_circuit_validation_a7"), ("billing", "0019_pertes_transfo_ha03")]
    operations = [migrations.RunPython(seed, unseed)]

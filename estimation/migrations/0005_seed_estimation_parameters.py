# Paramètres datés de l'algorithme d'estimation v1.0 (dossier Améliorations v1.1).
# K_FORCE et S_FORCE ne sont pas semés : les saisir dans l'admin pour forcer K ou S.
from datetime import date

from django.db import migrations

DEBUT = date(2000, 1, 1)
SOURCE = "Spécification algorithme provision grid v1.0 (valeurs du guide v1.1, 02/12/2026)"
PARAMS = {'ESTIM_COUVERTURE_MIN_JOURS': 20,
 'ESTIM_ZERO_REF_MIN_KWH': 300,
 'ESTIM_ZERO_RATIO': '0.05',
 'ESTIM_PIC_RATIO': '3',
 'ESTIM_PIC_MIN_KWH': 5000,
 'ESTIM_TOLERANCE_HISTO': '0.20',
 'ESTIM_TOLERANCE_ACM': '0.10',
 'ESTIM_HISTO_NB_MOIS': 3,
 'K_BORNES': ['0.95', '1.10'],
 'K_MIN_SITES': 100,
 'K_MIN_KWH': 100,
 'S_BORNES': ['0.90', '1.10'],
 'S_MIN_SITES': 100,
 'PART_K2_DEFAUT': '0.17'}


def seed(apps, schema_editor):
    GridParameter = apps.get_model("billing", "GridParameter")
    for cle, valeur in PARAMS.items():
        GridParameter.objects.get_or_create(
            cle=cle, date_debut=DEBUT,
            defaults={"valeur": valeur, "source": SOURCE, "created_by": "migration estimation/0005"},
        )


def unseed(apps, schema_editor):
    GridParameter = apps.get_model("billing", "GridParameter")
    GridParameter.objects.filter(date_debut=DEBUT, created_by="migration estimation/0005").delete()


class Migration(migrations.Migration):

    dependencies = [
        ("estimation", "0004_algo_v1"),
        ("billing", "0017_seed_grid_parameters"),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]

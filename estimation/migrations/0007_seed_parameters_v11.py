# Paramètres datés v1.1 (K_site, conso théorique, THEO_GAP, C27) et contrôles de certification v1.1.
# Décisions D5 à D8 validées le 09/12/2026.
from datetime import date

from django.db import migrations

DEBUT = date(2000, 1, 1)
SOURCE = "Dossier Améliorations v1.1 (02/12/2026), décisions D5–D8 validées le 09/12/2026"
AUTEUR = "migration estimation/0007"
PARAMS = {
    "K_SITE_MAX": "1.25",
    "K_SITE_RATIO_BORNES": ["0.5", "2"],
    "K_SITE_NB_PERIODES": 3,
    "THEO_GAP_SEUIL": "0.40",
    "THEO_ACM_PLAUSIBILITE": ["0.5", "2.5"],
    "F_MIN_SITES": 30,
    "C27_SEUIL_SOUS_MESURE": "0.15",
    "C27_SEUIL_SUR_MESURE": "0.10",
    "CTRL_DUREE_SPECIAL_JOURS": [20, 70],
    "CTRL_DUREE_GENERAL_JOURS": [45, 100],
    "CTRL_FACTEUR_CHARGE_BORNES": ["0.05", "0.95"],
}


def seed(apps, schema_editor):
    GridParameter = apps.get_model("billing", "GridParameter")
    for cle, valeur in PARAMS.items():
        GridParameter.objects.get_or_create(cle=cle, date_debut=DEBUT,
                                            defaults={"valeur": valeur, "source": SOURCE, "created_by": AUTEUR})


def unseed(apps, schema_editor):
    apps.get_model("billing", "GridParameter").objects.filter(date_debut=DEBUT, created_by=AUTEUR).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("estimation", "0006_algo_v11"),
        ("billing", "0017_seed_grid_parameters"),
    ]

    operations = [migrations.RunPython(seed, unseed)]

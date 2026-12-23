# Paramètres datés des corrections v1.1 (note Energy Desk du 22/12/2026) : modifiables dans les paramètres GRID.
# Seuils A4 (stabilité ±10 %) et A5 (F site 0,5–2,0) validés le 23/12/2026 ; HISTO_OUTLIER en alerte seule (A2.4).
from datetime import date

from django.db import migrations

DEBUT = date(2000, 1, 1)
SOURCE = "Note « Corrections à apporter » v1 du 22/12/2026 (audit du 16/12) ; seuils A4/A5 validés le 23/12/2026"
AUTEUR = "migration estimation/0009"
PARAMS = {
    "HISTO_SUSPECT_RATIO": "5",
    "HISTO_SUSPECT_MIN_FACTURES": 3,
    "HISTO_OUTLIER_RATIO": "3",
    "HISTO_OUTLIER_MIN_KWH": 10000,
    "HISTO_OUTLIER_NB_FACTURES": 6,
    "HISTO_OUTLIER_MODE": "ALERTE",
    "K_SITE_STABILITE": "0.10",
    "K_SITE_STABILITE_NB": 3,
    "F_SITE_BORNES": ["0.5", "2"],
    "F_SITE_NB_PERIODES": 3,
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
        ("estimation", "0008_corrections_v11_1222"),
    ]

    operations = [migrations.RunPython(seed, unseed)]

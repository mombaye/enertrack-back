# Règle cos φ de l'estimation (note grid du 22/12/2026, A6.3 ; réponse B5 proposée le 28/12/2026).
# PRUDENTE : malus toujours repris ; bonus repris seulement s'il figure sur chacune des 3 dernières factures.
# Une autre règle (MOYENNE, AUCUNE) se saisit comme une nouvelle ligne datée, après validation de la Finance.
from datetime import date

from django.db import migrations

PARAMS = {"COSPHI_ESTIMATION_REGLE": "PRUDENTE", "COSPHI_ESTIMATION_NB_FACTURES": 3}
SOURCE = "Réponse B5 proposée le 28/12/2026 (prudence comptable) — à faire valider par la Finance"


def semer(apps, schema_editor):
    GP = apps.get_model("billing", "GridParameter")
    for cle, valeur in PARAMS.items():
        GP.objects.get_or_create(cle=cle, date_debut=date(2000, 1, 1), defaults={"valeur": valeur, "source": SOURCE})


def retirer(apps, schema_editor):
    apps.get_model("billing", "GridParameter").objects.filter(cle__in=PARAMS, date_debut=date(2000, 1, 1)).delete()


class Migration(migrations.Migration):
    dependencies = [("billing", "0017_seed_grid_parameters")]
    operations = [migrations.RunPython(semer, retirer)]

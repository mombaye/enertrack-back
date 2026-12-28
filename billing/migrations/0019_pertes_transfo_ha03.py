# HA-03 (dossier Améliorations, note grid v2 du 22/12/2026, A6.2) : table des pertes transformateur.
# Le palier 315 kVA portait αa = 0,124 ; la série (250 kVA : 0,0130 ; 400 kVA : 0,0115) et le cahier d'exigences donnent
# 0,0124. Les paliers 275, 300, 350 et 375 étaient l'interpolation linéaire de cette valeur fausse : recalculés.
# Nouvelle version datée du 02/01/2000 : l'ancienne ligne (01/01/2000) est gardée, elle ne s'applique plus.
# À confirmer par la table officielle SENELEC (DA-03). Contrôle sur factures : commande verifier_note_grid.
import copy
from datetime import date

from django.db import migrations

DEBUT, AVANT = date(2000, 1, 2), date(2000, 1, 1)
CORRIGES = {"275": "0.0128", "300": "0.0125", "315": "0.0124", "350": "0.0120", "375": "0.0118"}
ERRONES = {"275": "0.0557", "300": "0.0984", "315": "0.124", "350": "0.0777", "375": "0.0446"}
SOURCE = "HA-03 : αa 315 kVA = 0,0124 (0,124 = faute de saisie), paliers voisins réinterpolés. À confirmer SENELEC (DA-03)"


def corriger(apps, schema_editor):
    GP = apps.get_model("billing", "GridParameter")
    ancien = GP.objects.filter(cle="PERTES_TRANSFO", date_debut=AVANT).first()
    if ancien is None:
        return
    valeur = copy.deepcopy(ancien.valeur)
    for kva, aa in CORRIGES.items():
        if kva in valeur and str(valeur[kva][0]) == ERRONES[kva]:      # une valeur déjà corrigée à la main est gardée
            valeur[kva][0] = aa
    GP.objects.get_or_create(cle="PERTES_TRANSFO", date_debut=DEBUT,
                             defaults={"valeur": valeur, "source": SOURCE, "created_by": "migration billing/0019"})


def annuler(apps, schema_editor):
    apps.get_model("billing", "GridParameter").objects.filter(
        cle="PERTES_TRANSFO", date_debut=DEBUT, created_by="migration billing/0019").delete()


class Migration(migrations.Migration):
    dependencies = [("billing", "0018_seed_cosphi_estimation")]
    operations = [migrations.RunPython(corriger, annuler)]

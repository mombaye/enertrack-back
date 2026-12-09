# Données initiales des paramètres GRID (dossier Améliorations v1.1, TR-02 / CE-06).
# Valeurs figées ici (une migration ne dépend pas du code vivant). Une valeur
# ultérieure se saisit comme une nouvelle ligne datée, jamais en modifiant
# celle-ci.
from datetime import date

from django.db import migrations

DEBUT = date(2000, 1, 1)
SOURCE_DEFAUT = "Valeur du code EnerTrack au 09/12/2026 (dossier v1.1) — à confirmer"

PARAMS = {'POLICES_CLIENT_SPECIAL': ['PGP', 'PFP', 'DGP', 'MTCU', 'MTG', 'MTLU', 'HTG', 'HTS', 'EP'],
 'POLICES_CLIENT_GENERAL': ['DPP', 'DMP', 'PPP', 'PMP'],
 'TCO_POLICES': ['PGP', 'PFP', 'DGP', 'DPP', 'DMP', 'PPP', 'PMP'],
 'TCO_TAUX': '0.025',
 'TRANCHES_BT_60J': {'DPP': [150, 100], 'DMP': [50, 250], 'PPP': [50, 450], 'PMP': [100, 400]},
 'REDEVANCE_MENSUELLE': {'DPP': 429,
                         'PPP': 429,
                         'DMP': 1427,
                         'PMP': 1427,
                         'MTG': 15850,
                         'MTLU': 15850,
                         'MTCU': 15850,
                         'PGP': 15850,
                         'PFP': 15850,
                         'DGP': 15850},
 'BAREME_COSPHI': [['1.00', '1.00', '-3.75'],
                   ['0.99', '0.99', '-3.00'],
                   ['0.98', '0.98', '-2.25'],
                   ['0.97', '0.97', '-1.50'],
                   ['0.96', '0.96', '-0.75'],
                   ['0.80', '0.95', '0'],
                   ['0.75', '0.79', '5'],
                   ['0.70', '0.74', '10'],
                   ['0.65', '0.69', '15'],
                   ['0.60', '0.64', '20'],
                   ['0.55', '0.59', '30'],
                   ['0.50', '0.54', '40'],
                   ['0.45', '0.49', '50'],
                   ['0.40', '0.44', '65'],
                   ['0.01', '0.39', '80']],
 'PERTES_TRANSFO': {'25': ['0.028', '0.115'],
                    '50': ['0.022', '0.19'],
                    '75': ['0.0198', '0.255'],
                    '100': ['0.0175', '0.32'],
                    '125': ['0.0163', '0.3783'],
                    '160': ['0.0147', '0.46'],
                    '200': ['0.0143', '0.55'],
                    '225': ['0.0137', '0.6'],
                    '250': ['0.013', '0.65'],
                    '275': ['0.0557', '0.6962'],
                    '300': ['0.0984', '0.7423'],
                    '315': ['0.124', '0.77'],
                    '350': ['0.0777', '0.8359'],
                    '375': ['0.0446', '0.8829'],
                    '400': ['0.0115', '0.93'],
                    '425': ['0.0114', '0.9725'],
                    '450': ['0.0113', '1.015'],
                    '475': ['0.0111', '1.0575'],
                    '500': ['0.0109', '1.1'],
                    '525': ['0.0109', '1.1385'],
                    '550': ['0.0107', '1.1769'],
                    '575': ['0.0106', '1.2154'],
                    '600': ['0.0105', '1.2538'],
                    '625': ['0.0103', '1.2923'],
                    '630': ['0.0103', '1.30'],
                    '650': ['0.0102', '1.3308']},
 'PENALITE_DEPASSEMENT_COEF': '1.5',
 'SEUIL_VARIATION_MONTANT_PCT': '7',
 'SEUIL_CERTIF_MESURE': '0.05',
 'SEUIL_ANALYSE_MESURE': '0.50',
 'SEUIL_INCOHERENCE_RATIOS': '0.50',
 'JOURS_DERNIERE_FACTURE_ANCIENNE': 60}

SOURCES = {'BAREME_COSPHI': 'Mesuré sur 1 808 factures SENELEC importées (taux imprimé / montant énergie), '
                  '09/12/2026',
 'PERTES_TRANSFO': 'Table du moteur de certification ; palier 630 kVA βa = 1,30 vérifié sur 2 '
                   'factures (1,33 auparavant)',
 'REDEVANCE_MENSUELLE': 'Analyse certification v4 (HA-01) ; PMP 1 427/mois vérifié sur 105 '
                        'factures. À confirmer SENELEC (DA-01)',
 'TRANCHES_BT_60J': 'Analyse certification v4, module 14 ; troncature vérifiée sur factures PMP'}


def seed(apps, schema_editor):
    GridParameter = apps.get_model("billing", "GridParameter")
    for cle, valeur in PARAMS.items():
        GridParameter.objects.get_or_create(
            cle=cle, date_debut=DEBUT,
            defaults={"valeur": valeur, "source": SOURCES.get(cle, SOURCE_DEFAUT),
                      "created_by": "migration billing/0017"},
        )


def unseed(apps, schema_editor):
    GridParameter = apps.get_model("billing", "GridParameter")
    GridParameter.objects.filter(date_debut=DEBUT, created_by="migration billing/0017").delete()


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0016_grid_parameter"),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]

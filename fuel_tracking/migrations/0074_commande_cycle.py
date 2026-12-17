import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("fuel_tracking", "0073_genset_puissance_saisie")]

    operations = [
        migrations.CreateModel(
            name="FuelCommandeCycle",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("mois", models.CharField(max_length=7, unique=True)),
                ("etapes", models.JSONField(blank=True, default=dict, help_text="{etape: {statut: A_FAIRE|EN_COURS|FAIT, par, le, note}}")),
                ("gelee", models.BooleanField(default=False, help_text="Vrai après le bon fournisseur : quantités validées non modifiables.")),
                ("parametres", models.JSONField(blank=True, default=dict, help_text="Paramètres du calcul (marge, arrondi, mois d'historique…).")),
                ("justifications_typologie", models.JSONField(blank=True, default=dict)),
                ("calcule_le", models.DateTimeField(blank=True, null=True)),
                ("calcule_par", models.CharField(blank=True, default="", max_length=150)),
            ],
            options={"db_table": "fuel_commande_cycle", "ordering": ["-mois"]},
        ),
        migrations.CreateModel(
            name="FuelCommandeLigne",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("site_id", models.CharField(db_index=True, max_length=64)),
                ("site_name", models.CharField(blank=True, default="", max_length=255)),
                ("statut_ge", models.CharField(blank=True, default="", max_length=16)),
                ("typologie", models.CharField(blank=True, default="", max_length=128)),
                ("statut_calcul", models.CharField(choices=[("CALCULE", "Besoin calculé"), ("RELEVE_REQUIS", "Relevé requis (stock inconnu ou de plus de 30 jours)"), ("ABERRANT", "Conso aberrante, exclue jusqu'à vérification"), ("SANS_HISTORIQUE", "Aucune conso retenue certifiée sur 3 mois")], max_length=20)),
                ("motif_calcul", models.CharField(blank=True, default="", max_length=255)),
                ("conso_3m_l", models.DecimalField(blank=True, decimal_places=3, max_digits=14, null=True)),
                ("jours_couverts", models.IntegerField(blank=True, null=True)),
                ("mois_certifies", models.IntegerField(default=0)),
                ("conso_connue_3m_l", models.DecimalField(blank=True, decimal_places=3, help_text="Conso retenue connue sur 3 mois, certifiée ou non (contrôle « commande sans conso »).", max_digits=14, null=True)),
                ("conso_jour_l", models.DecimalField(blank=True, decimal_places=3, max_digits=12, null=True)),
                ("stock_actuel_l", models.DecimalField(blank=True, decimal_places=3, max_digits=14, null=True)),
                ("date_stock", models.DateField(blank=True, null=True)),
                ("capacite_l", models.DecimalField(blank=True, decimal_places=3, max_digits=14, null=True)),
                ("marge_l", models.DecimalField(blank=True, decimal_places=3, max_digits=14, null=True)),
                ("besoin_l", models.DecimalField(blank=True, decimal_places=3, max_digits=14, null=True)),
                ("stock_final_estime_l", models.DecimalField(blank=True, decimal_places=3, max_digits=14, null=True)),
                ("ref_ops_l", models.DecimalField(blank=True, decimal_places=3, max_digits=14, null=True)),
                ("commande_m1_l", models.DecimalField(blank=True, decimal_places=3, max_digits=14, null=True)),
                ("quantite_validee_l", models.DecimalField(blank=True, decimal_places=3, max_digits=14, null=True)),
                ("controles", models.JSONField(blank=True, default=list, help_text="Contrôles levés : [{code, libelle, detail}]")),
                ("justification", models.TextField(blank=True, default="")),
                ("justifie_par", models.CharField(blank=True, default="", max_length=150)),
                ("justifie_le", models.DateTimeField(blank=True, null=True)),
                ("cycle", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="lignes", to="fuel_tracking.fuelcommandecycle")),
            ],
            options={"db_table": "fuel_commande_ligne", "ordering": ["site_id"]},
        ),
        migrations.AddConstraint(
            model_name="fuelcommandeligne",
            constraint=models.UniqueConstraint(fields=("cycle", "site_id"), name="uniq_fuel_commande_ligne"),
        ),
    ]

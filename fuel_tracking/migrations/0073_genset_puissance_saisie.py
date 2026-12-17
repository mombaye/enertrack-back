from django.db import migrations, models


class Migration(migrations.Migration):
    """Lot R3 § 4 : puissance du GE saisie par l'Energy Desk Manager local quand elle manque (vide partout à la migration)."""

    dependencies = [
        ("fuel_tracking", "0072_referentiel_ge"),
    ]

    operations = [
        migrations.AddField(model_name="fuelgenset", name="puissance_saisie_kw",
                            field=models.DecimalField(blank=True, decimal_places=2, max_digits=8, null=True)),
        migrations.AddField(model_name="fuelgenset", name="puissance_saisie_motif",
                            field=models.CharField(blank=True, default="", max_length=255)),
        migrations.AddField(model_name="fuelgenset", name="puissance_saisie_par",
                            field=models.CharField(blank=True, default="", max_length=150)),
        migrations.AddField(model_name="fuelgenset", name="puissance_saisie_le", field=models.DateTimeField(blank=True, null=True)),
    ]

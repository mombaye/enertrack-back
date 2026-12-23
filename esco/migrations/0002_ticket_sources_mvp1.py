from django.db import migrations, models


class Migration(migrations.Migration):
    """Nouvelles sources de tickets (23/12/2026) : choix seulement, aucune donnée modifiée."""

    dependencies = [
        ("esco", "0001_initial"),
    ]

    operations = [
        migrations.AlterField(
            model_name="ticket",
            name="source",
            field=models.CharField(choices=[
                ("MARGE_NOK", "Marge GRID négative"), ("CERTIFICATION", "Facture en anomalie (certification)"),
                ("NON_PARVENUE", "Facture non parvenue"), ("PENALITE_COSPHI", "Pénalité cos φ"),
                ("PENALITE_PUISSANCE", "Pénalité de puissance"), ("TARIF_OPTIMISABLE", "Tarif / puissance optimisable"),
                ("FUEL_RUPTURE", "Carburant : rupture imminente"), ("FUEL_NON_CERTIFIE", "Carburant : conso non certifiée"),
            ], db_index=True, max_length=20),
        ),
    ]

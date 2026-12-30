# D11 des corrections v6 du 30/12/2026 : le seuil de certification du moteur unique se lit dans la règle datée ; forme « fixe + pourcentage » prête, non activée.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('fuel_tracking', '0083_corrections_cloture_decembre'),
    ]

    operations = [
        migrations.AddField(
            model_name='reglecertification',
            name='seuil_additif',
            field=models.BooleanField(default=False, help_text="Coché : seuil = fixe + pourcentage (ex. 50 L + 10 %), au lieu du plus grand des deux. Prêt depuis le 30/12/2026 ; ne pas activer sans décision de l'Energy Desk."),
        ),
        migrations.AlterField(
            model_name='reglecertification',
            name='en_vigueur_du',
            field=models.DateField(help_text="Règle du mois : celle en vigueur le 1er. Une date en cours de mois vaut à partir du mois suivant."),
        ),
    ]

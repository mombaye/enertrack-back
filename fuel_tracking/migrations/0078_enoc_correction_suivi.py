# Corrections de suivi des tickets ENOC (vue « Suivi refueling », affichage seulement, 22/12/2026).

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('fuel_tracking', '0077_commande_tableau_de_bord_fm'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='FuelEnocCorrection',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('tank_level_before_l', models.DecimalField(blank=True, decimal_places=3, max_digits=14, null=True)),
                ('tank_level_after_l', models.DecimalField(blank=True, decimal_places=3, max_digits=14, null=True)),
                ('tank_level_before_cm', models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True)),
                ('tank_level_after_cm', models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True)),
                ('actual_quantity_l', models.DecimalField(blank=True, decimal_places=3, max_digits=14, null=True)),
                ('generator_hourmeter_before_h', models.DecimalField(blank=True, decimal_places=2, max_digits=14, null=True)),
                ('generator_hourmeter_after_h', models.DecimalField(blank=True, decimal_places=2, max_digits=14, null=True)),
                ('source_level_before_l', models.DecimalField(blank=True, decimal_places=3, max_digits=14, null=True)),
                ('source_level_after_l', models.DecimalField(blank=True, decimal_places=3, max_digits=14, null=True)),
                ('source_level_before_cm', models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True)),
                ('source_level_after_cm', models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True)),
                ('ponction_source_site_id', models.CharField(blank=True, max_length=64, null=True)),
                ('fms_ticket', models.CharField(blank=True, max_length=64, null=True)),
                ('explication', models.TextField(blank=True, null=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('movement', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='correction_suivi', to='fuel_tracking.fuelenocqualifiedmovement')),
                ('updated_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'db_table': 'fuel_enoc_correction',
            },
        ),
    ]

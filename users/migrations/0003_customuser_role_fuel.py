from django.db import migrations, models


class Migration(migrations.Migration):
    """Lot R7 : rôle dans le module Fuel (vide pour tous les comptes existants : aucun droit modifié à la migration)."""

    dependencies = [
        ("users", "0002_alter_customuser_role"),
    ]

    operations = [
        migrations.AddField(
            model_name="customuser",
            name="role_fuel",
            field=models.CharField(blank=True, choices=[("FUEL_MANAGER", "Fuel Manager"), ("ENERGY_DESK_LOCAL", "Energy Desk Manager local"),
                                                        ("SUPPORT_REGIONAL", "Support régional Energy Desk"), ("OM", "O&M"),
                                                        ("DIRECTION", "Direction")], default="", max_length=20),
        ),
    ]

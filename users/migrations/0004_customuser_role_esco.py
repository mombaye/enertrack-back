from django.db import migrations, models


class Migration(migrations.Migration):
    """Rôle ESCO (matrice de la maquette, 23/12/2026) : vide pour tous les comptes existants, aucun droit modifié."""

    dependencies = [
        ("users", "0003_customuser_role_fuel"),
    ]

    operations = [
        migrations.AddField(
            model_name="customuser",
            name="role_esco",
            field=models.CharField(blank=True, choices=[("DIRECTION", "Direction"), ("CERTIFICATION", "Certification"),
                                                        ("NRJ_DESK", "NRJ Desk"), ("GRID_MANAGER", "Grid Manager"), ("OM", "O&M"),
                                                        ("CARBURANT", "Carburant"), ("ADMIN", "Admin plateforme")],
                                   default="", max_length=20),
        ),
    ]

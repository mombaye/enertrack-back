from django.apps import AppConfig


class FuelTrackingConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'fuel_tracking'

    def ready(self):
        # Règle unique de certification (lot R1) : cache vidé à chaque nouvelle version, tous les écrans relisent la règle
        from fuel_tracking.services import regle_certification

        regle_certification._connect()

"""Copie les relevés de terrain ENOC (collection fuel_declarations, lecture seule) dans le registre des relevés de stock
(source ENOC_TERRAIN). Tourne aussi toutes les 15 min (tâche fuel_tracking.sync_releves_terrain_enoc).

    python manage.py sync_releves_terrain_enoc
"""
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Relevés de terrain ENOC → registre des relevés de stock (ENOC en lecture seule)."

    def handle(self, *args, **o):
        from fuel_tracking.services.releves_terrain_enoc import synchroniser

        s = synchroniser()
        self.stdout.write(f"Relevés de terrain ENOC : {s['lus']} lus, {s['crees']} créés, {s['mis_a_jour']} mis à jour, "
                          f"{s['inchanges']} inchangés, {s['annules']} annulés dans ENOC.")

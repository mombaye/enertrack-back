"""Copie les vols, pertes et écarts de stock déclarés dans ENOC (collection fuel_declarations, lecture seule) dans le registre des
mouvements. Tourne aussi toutes les 15 min (tâche fuel_tracking.sync_declarations_pertes_enoc).

    python manage.py sync_declarations_pertes_enoc
"""
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Vols, pertes et écarts déclarés dans ENOC → registre des mouvements (ENOC en lecture seule)."

    def handle(self, *args, **o):
        from fuel_tracking.services.declarations_pertes_enoc import active, synchroniser

        s = synchroniser()
        self.stdout.write(f"Déclarations ENOC (vols, pertes, écarts) : {s['lus']} lues, {s['crees']} créées, {s['mis_a_jour']} mises à jour, "
                          f"{s['inchanges']} inchangées, {s['annules']} annulées dans ENOC.")
        self.stdout.write(f"  À regarder : {s['sans_mois']} sans mois lisible, {s['doublons']} en double, {s['site_inconnu']} site inconnu, "
                          f"{s['invalides']} sans quantité valide.")
        self.stdout.write("  Règle de calcul : " + ("ACTIVE (déduites de la variation de stock)." if active()
                                                    else "DÉSACTIVÉE (montrées, sans effet sur les chiffres)."))

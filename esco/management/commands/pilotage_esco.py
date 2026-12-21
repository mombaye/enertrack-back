"""python manage.py pilotage_esco [--tickets-seuls] [--ecarts-redevance]

Sans option : même traitement que la tâche de nuit (recalcul de la marge GRID M-1 et M, puis tickets).
--tickets-seuls : génère / ferme les tickets sans recalculer la marge.
--ecarts-redevance : liste les écarts entre les deux grilles de redevance (lecture seule).
"""
import json

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Pilotage ESCO : recalcul marge GRID + tickets automatiques"

    def add_arguments(self, parser):
        parser.add_argument("--tickets-seuls", action="store_true")
        parser.add_argument("--ecarts-redevance", action="store_true")

    def handle(self, *args, **o):
        if o["ecarts_redevance"]:
            from esco.services.accueil import periode_marge
            from esco.services.redevance import ecarts_grilles

            per = periode_marge()
            if not per:
                self.stdout.write("Aucune évaluation financière sur factures réelles.")
                return
            r = ecarts_grilles(*per)
            self.stdout.write(f"{r['periode']} : {r['sites_avec_redevance']} sites avec redevance, "
                              f"{r['sans_regle_certification']} sans règle certification, {r['nb_ecarts']} écarts")
            for l in r["ecarts"][:30]:
                self.stdout.write(f"  {l['site_id']:<12} marge {l['redevance_marge']:>12,.0f}  certif "
                                  f"{l['redevance_certification']:>12,.0f}  écart {l['ecart']:>+12,.0f}")
            return
        if o["tickets_seuls"]:
            from esco.services.tickets import generer_tickets

            r = generer_tickets()
        else:
            from esco.tasks import pilotage_esco_nuit

            r = pilotage_esco_nuit()
        self.stdout.write(json.dumps(r, ensure_ascii=False, indent=2, default=str))

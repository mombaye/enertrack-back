"""Run mensuel de validation des consommations fuel (spécification Fuel Manager v1.2).

  python manage.py validation_conso_v12 --mois 2026-11                 # run complet du mois (écrit fuel_validation_*)
  python manage.py validation_conso_v12 --mois 2026-11 --sites DKR_0262 STL_0633
  python manage.py validation_conso_v12 --rejouer 12                   # R-01 / T25 : recalcul depuis l'instantané du run 12
  python manage.py validation_conso_v12 --verrouiller 12               # R-53

Lecture seule sur ENOC / Snowflake ; n'écrit que dans les tables de résultats fuel_validation_*.
"""
import json
from datetime import date

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Validation mensuelle des consommations fuel (spec v1.2)"

    def add_arguments(self, parser):
        parser.add_argument("--mois", help="AAAA-MM")
        parser.add_argument("--sites", nargs="*")
        parser.add_argument("--rejouer", type=int)
        parser.add_argument("--verrouiller", type=int)

    def handle(self, *args, **o):
        from fuel_tracking.models import FuelValidationRun
        from fuel_tracking.services import validation_v12_run as R

        if o.get("rejouer"):
            self.stdout.write(json.dumps(R.replay(FuelValidationRun.objects.get(pk=o["rejouer"])), ensure_ascii=False))
            return
        if o.get("verrouiller"):
            R.lock_run(FuelValidationRun.objects.get(pk=o["verrouiller"]), "commande")
            self.stdout.write(f"run {o['verrouiller']} verrouillé")
            return
        if not o.get("mois"):
            raise CommandError("--mois AAAA-MM requis")
        y, m = map(int, o["mois"].split("-"))
        run = R.run_month(date(y, m, 1), "commande", o.get("sites") or None)
        self.stdout.write(json.dumps({"run_id": run.pk, "duree_s": run.duree_s, **run.resume}, ensure_ascii=False, default=str))

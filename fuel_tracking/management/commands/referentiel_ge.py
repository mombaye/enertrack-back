"""Recalcule le référentiel unique des sites et des GE (lot R2) et la liste « À corriger ».

    docker compose exec web python manage.py referentiel_ge --mois 2026-11
    docker compose exec web python manage.py referentiel_ge --mois 2026-11 --dry-run   # n'écrit rien, affiche le résumé
"""
from django.core.management.base import BaseCommand

from fuel_tracking.services import referentiel_ge as R


class Command(BaseCommand):
    help = "Recalcule le référentiel GE (statut GE des sites, GE, capteurs des cuves) et la liste « À corriger »."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default=None, help="AAAA-MM (défaut : mois précédent)")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **o):
        r = R.calculer(o["mois"], user="commande referentiel_ge", ecrire=not o["dry_run"])
        self.stdout.write(f"Mois {r['mois']} — {r['sites']} sites de Gestion des sites")
        self.stdout.write(f"  Statuts : {r['statuts']} ; non renseignés : {r['non_renseignes']}")
        self.stdout.write(f"  GE : {r['ge']} {r['ge_par_statut']}")
        self.stdout.write(f"  À corriger : {r['a_corriger']}")
        if r.get("hors_gestion_des_sites"):
            self.stdout.write(f"  Vus seulement par Stan / Snowflake / ENOC, absents de Gestion des sites (non listés) : "
                              f"{r['hors_gestion_des_sites']}")
        if r["sources_absentes"]:
            self.stdout.write(self.style.WARNING(f"  Sources non lues : {', '.join(r['sources_absentes'])}"))
        par = {}
        issues = r.get("issues") if o["dry_run"] else (R.dernier_calcul() or {}).get("issues")
        for i in issues or []:
            par[i["code"]] = par.get(i["code"], 0) + 1
        for k, n in sorted(par.items(), key=lambda kv: -kv[1]):   # détail par contrôle, le plus fréquent d'abord
            self.stdout.write(f"    {k} : {n}")
        if o["dry_run"]:
            self.stdout.write(self.style.WARNING("Dry-run : rien n'a été écrit."))

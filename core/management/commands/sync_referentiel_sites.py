"""Base de sites unique GRID + Carburant : réunit dans Gestion des sites ce que la Configuration Fuel et le Pilotage GRID savent.

Sans --appliquer : essai à blanc, rien n'est écrit (affiche ce qui serait créé ou complété). Règles : core/services/referentiel_sites.py.

    python manage.py sync_referentiel_sites [--appliquer] [--exemples 15] [--csv data_imports/referentiel_sites_sync.csv]
"""
import csv
import os

from django.conf import settings
from django.core.management.base import BaseCommand

from core.services.referentiel_sites import synchroniser

LIB = {"_création": "Sites créés", "name": "Nom", "zone": "Zone", "billing_typology": "Typologie facturée",
       "installed_typology": "Typologie installée", "contract_number": "Contrat", "tarif_senelec": "Tarif Senelec",
       "tension": "Tension", "puissance_souscrite_kw": "Puissance souscrite (kW)", "porteur_facture": "Porteur de la facture",
       "raccordement_grid": "Raccordement réseau", "nb_cuves": "Nombre de cuves", "capacite_cuves_l": "Capacité des cuves (L)",
       "fuel_sensor": "Fuel Sensor", "gardiennage": "Gardiennage"}


class Command(BaseCommand):
    help = "Base de sites unique GRID + Carburant (essai à blanc sans --appliquer)."

    def add_arguments(self, p):
        p.add_argument("--appliquer", action="store_true", help="Écrire dans Gestion des sites (sinon essai à blanc).")
        p.add_argument("--forcer", action="store_true", help="Écrire même si plus de 300 sites seraient créés.")
        p.add_argument("--exemples", type=int, default=15)
        p.add_argument("--csv", default="")

    def handle(self, *a, **o):
        w = self.stdout.write
        r = synchroniser(appliquer=o["appliquer"], forcer=o["forcer"])
        w(f"\nBASE DE SITES UNIQUE — {'APPLIQUÉ (lot ' + r['lot'] + ')' if r['applique'] else 'ESSAI À BLANC : rien n’est écrit'}\n")
        if r["bloque"]:
            w("  BLOQUÉ : plus de 300 sites seraient créés — rien n'a été écrit. Vérifier puis relancer avec --forcer.\n")
        w(f"  Sites créés (à valider dans Gestion des sites) : {r['crees']}  {r['crees_par_origine']}")
        w(f"  Sites existants complétés ou mis à jour       : {r['sites_mis_a_jour']}\n")
        w("  Valeurs écrites par champ :")
        for c, n in sorted(r["par_champ"].items(), key=lambda x: -x[1]):
            if c != "_création":
                w(f"    {LIB.get(c, c):<30} {n:>6}")
        w(f"\n  Par source : {r['par_source']}")
        ch = r["changements"]
        if o["exemples"]:
            par = {}
            for x in ch:
                par.setdefault(x[1], []).append(x)
            for c, xs in par.items():
                w(f"\n  Exemples — {LIB.get(c, c)} ({len(xs)}) :")
                for sid, _, av, ap, s in xs[:o["exemples"]]:
                    w(f"    {sid:<10} {av or '(vide)'} → {ap}  [{s}]" if c != "_création" else f"    {sid:<10} {ap}")
        if o["csv"]:
            chemin = o["csv"] if os.path.isabs(o["csv"]) else os.path.join(settings.BASE_DIR, o["csv"])
            os.makedirs(os.path.dirname(chemin) or ".", exist_ok=True)
            with open(chemin, "w", newline="", encoding="utf-8") as f:
                cw = csv.writer(f, delimiter=";")
                cw.writerow(["site", "champ", "avant", "apres", "source"])
                cw.writerows([(sid, LIB.get(c, c), av, ap, s) for sid, c, av, ap, s in ch])
            w(f"\nCSV écrit : {chemin} ({len(ch)} lignes)")
        if not r["applique"]:
            w("\nRien n'a été modifié. Pour écrire : ajouter --appliquer.")

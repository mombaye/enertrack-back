"""Base de sites unique GRID + Carburant : réunit dans Gestion des sites ce que la Configuration Fuel et le Pilotage GRID savent.

Sans --appliquer : essai à blanc, rien n'est écrit (affiche ce qui serait créé ou complété). Règles : core/services/referentiel_sites.py.

    python manage.py sync_referentiel_sites [--appliquer] [--exemples 15] [--csv data_imports/referentiel_sites_sync.csv]

Affiche aussi le fichier Base GE lu (typologie facturée et configuration de tous les sites, 30/12/2026) et l'effet sur les cibles
Aktivco : sites qui en gagnent une, la perdent, changent de cible, ou restent sans cible et pourquoi (--mois : mois des loads).
"""
import csv
import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core.models import Site
from core.services.referentiel_sites import synchroniser
from estimation.services.cibles import cibles

LIB = {"_création": "Sites créés", "name": "Nom", "zone": "Zone", "billing_typology": "Typologie facturée",
       "installed_typology": "Typologie installée", "contract_number": "Contrat", "tarif_senelec": "Tarif Senelec",
       "tension": "Tension", "puissance_souscrite_kw": "Puissance souscrite (kW)", "porteur_facture": "Porteur de la facture",
       "raccordement_grid": "Raccordement réseau", "nb_cuves": "Nombre de cuves", "capacite_cuves_l": "Capacité des cuves (L)",
       "fuel_sensor": "Fuel Sensor", "gardiennage": "Gardiennage", "site_type": "Configuration (Indoor / Outdoor)"}
MOTIFS = {"SANS_LOAD": "load manquant", "SANS_TYPOLOGIE": "typologie manquante", "SANS_CONFIGURATION": "configuration manquante",
          "HORS_CATALOGUE": "absent du catalogue Redevance et Cible"}


def _liste(xs, n):
    xs = sorted(xs)
    return ", ".join(xs[:n]) + (f" … (+{len(xs) - n})" if len(xs) > n else "")


class Command(BaseCommand):
    help = "Base de sites unique GRID + Carburant (essai à blanc sans --appliquer)."

    def add_arguments(self, p):
        p.add_argument("--appliquer", action="store_true", help="Écrire dans Gestion des sites (sinon essai à blanc).")
        p.add_argument("--forcer", action="store_true", help="Écrire même si plus de 300 sites seraient créés.")
        p.add_argument("--exemples", type=int, default=15)
        p.add_argument("--csv", default="")
        p.add_argument("--mois", default="", help="Mois des loads pour l'effet sur les cibles, AAAA-MM (défaut : le mois dernier).")

    def handle(self, *a, **o):
        w = self.stdout.write
        try:
            y, m = (int(x) for x in o["mois"].split("-")) if o["mois"] else self._mois_dernier()
            if not 1 <= m <= 12:
                raise ValueError
        except ValueError:
            raise CommandError("--mois attend AAAA-MM, par exemple 2026-10.")
        sites = list(Site.objects.filter(invoice_payment__iexact="Aktivco", grid_fee=True))   # lus avant toute écriture
        avant = cibles(sites, y, m, evaluations=False)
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
        self._effet(w, sites, avant, ch, y, m, o["exemples"])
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

    @staticmethod
    def _mois_dernier():
        d = timezone.localdate()
        return (d.year, d.month - 1) if d.month > 1 else (d.year - 1, 12)

    @staticmethod
    def _effet(w, sites, avant, changements, y, m, n):
        """Base GE lue et cibles Aktivco avant / après les changements (rien n'est écrit ici)."""
        from fuel_tracking.services.base_ge import latest_inventaire

        base, fichier = latest_inventaire()
        w(f"\n  Fichier Base GE lu : {fichier or 'aucun (à importer dans Configuration)'} — {len(base)} sites avec inventaire")
        nouveau = {(sid.upper(), c): v for sid, c, _, v, _ in changements if c in ("billing_typology", "site_type")}
        for s in sites:
            for c in ("billing_typology", "site_type"):
                if (s.site_id.upper(), c) in nouveau:
                    setattr(s, c, nouveau[(s.site_id.upper(), c)])
        apres = cibles(sites, y, m, evaluations=False)
        nom = {s.pk: s.site_id for s in sites}
        gagne = [nom[k] for k in nom if avant[k]["kwh"] is None and apres[k]["kwh"] is not None]
        perd = [f"{nom[k]} ({apres[k]['typologie']}, {apres[k]['configuration']})" for k in nom
                if avant[k]["kwh"] is not None and apres[k]["kwh"] is None]
        change = [f"{nom[k]} ({avant[k]['kwh']:.0f} → {apres[k]['kwh']:.0f} kWh)" for k in nom
                  if avant[k]["kwh"] is not None and apres[k]["kwh"] is not None and avant[k]["kwh"] != apres[k]["kwh"]]
        w(f"  Effet sur les cibles ({len(sites)} sites Aktivco avec redevance Grid, loads de {y}-{m:02d} ou dernier connu) :")
        w(f"    avec cible : {sum(c['kwh'] is not None for c in avant.values())} → {sum(c['kwh'] is not None for c in apres.values())}")
        for lib, xs in (("gagnent une cible", gagne), ("perdent leur cible", perd), ("cible différente", change)):
            w(f"    {lib} : {len(xs)}" + (f" — {_liste(xs, n)}" if xs and n else ""))
        for motif, lib in MOTIFS.items():
            xs = [nom[k] + (f" ({apres[k]['typologie']}, {apres[k]['configuration']}, {apres[k]['load_w']} W)" if motif == "HORS_CATALOGUE" else "")
                  for k in nom if apres[k]["motif"] == motif]
            if xs:
                w(f"    restent sans cible, {lib} : {len(xs)}" + (f" — {_liste(xs, n)}" if n else ""))
        absents = [s.site_id for s in sites if s.site_id.upper() not in base]
        if base and absents:
            w(f"    absents du fichier Base GE : {len(absents)}" + (f" — {_liste(absents, n)}" if n else ""))

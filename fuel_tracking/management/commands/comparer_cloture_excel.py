"""Clôture en double (addendum v1.2.1 § 13) : export Finance EnerTrack comparé site par site au fichier de clôture Excel.

    python manage.py comparer_cloture_excel --mois 2026-12 --fichier /tmp/cloture_decembre.xlsb [--sortie /tmp/comparaison.xlsx]
    python manage.py comparer_cloture_excel --mois 2026-12 --fichier /tmp/cloture_decembre.xlsb --colonnes   # contrôle des en-têtes

Lecture seule. Code de sortie 0 si tous les sites concordent, 1 sinon."""
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Compare l'export Finance EnerTrack du mois au fichier de clôture Excel, site par site."

    def add_arguments(self, parser):
        parser.add_argument("--mois", required=True, help="AAAA-MM")
        parser.add_argument("--fichier", required=True, help="Fichier de clôture (.xlsx ou .xlsb), onglet « Synthese conso fuel »")
        parser.add_argument("--sortie", default=None, help="Excel du détail à écrire")
        parser.add_argument("--colonnes", action="store_true", help="Affiche seulement les colonnes repérées dans le fichier")
        parser.add_argument("--detail", type=int, default=30, help="Nombre de sites en écart affichés")

    def handle(self, *args, **o):
        import os

        from fuel_tracking.services import comparaison_cloture as CMP

        if not os.path.isfile(o["fichier"]):
            raise CommandError(f"Fichier introuvable : {o['fichier']}. Le chemin est lu dans le conteneur web : copier d'abord le fichier "
                               "de clôture dans le conteneur (docker compose cp <fichier> web:/tmp/) puis passer --fichier /tmp/<fichier>.")
        with open(o["fichier"], "rb") as f:
            contenu = f.read()
        nom = os.path.basename(o["fichier"])
        try:
            if o["colonnes"]:
                fic = CMP.lire(contenu, nom, o["mois"])
                self.stdout.write(f"Feuille « {fic['feuille']} » : {len(fic['lignes'])} site(s), {len(fic['doublons'])} doublon(s)")
                for k, v in fic["colonnes"].items():
                    self.stdout.write(f"  {k:14} → {v or 'ABSENTE'}")
                return
            r = CMP.comparer(o["mois"], contenu, nom)
        except CMP.FichierNonReconnu as e:
            raise CommandError(str(e)) from None
        self.stdout.write(f"Clôture en double {r['mois']} — feuille « {r['feuille']} » — {r['sites']} site(s) comparé(s) ({r['seuil']})")
        for k, lib in CMP.LIBELLES.items():
            self.stdout.write(f"  {lib:32} {r['resultats'].get(k, 0)}")
        self.stdout.write("Totaux (L)            EnerTrack        Excel        Écart")
        for c, lib in CMP.GRANDEURS:
            a, b = r["totaux"][f"{c}_enertrack"], r["totaux"][f"{c}_excel"]
            self.stdout.write(f"  {lib:20} {a:12,.1f} {b:12,.1f} {a - b:12,.1f}".replace(",", " "))
        ecarts = [y for y in r["lignes"] if y["resultat"] != CMP.CONCORDANT]
        if ecarts:
            self.stdout.write(f"Sites à revoir ({min(len(ecarts), o['detail'])} sur {len(ecarts)}) :")
            for y in ecarts[:o["detail"]]:
                d = ", ".join(f"{dict(CMP.GRANDEURS)[k]} {v:+.1f}" for k, v in y["ecarts"].items())
                self.stdout.write(f"  {y['site_id']:10} {y['libelle']:30} {d}" + (f" — {y['piste']}" if y["piste"] else ""))
        if o["sortie"]:
            with open(o["sortie"], "wb") as f:
                f.write(CMP.excel(r))
            self.stdout.write(f"Excel écrit : {o['sortie']}")
        self.stdout.write("CONCORDANCE TOTALE : l'envoi depuis EnerTrack seul est possible." if r["concordance_totale"]
                          else "Pas de concordance totale : comparer les écarts avant l'envoi.")
        if not r["concordance_totale"]:
            raise SystemExit(1)

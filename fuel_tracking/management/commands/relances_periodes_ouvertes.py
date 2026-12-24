"""Relances des périodes ouvertes (addendum v1.2.1 § 3.4).

    python manage.py relances_periodes_ouvertes --mois 2026-12 --etape j-3 [--sortie /tmp/relance.xlsx] [--envoyer]
    python manage.py relances_periodes_ouvertes --mois 2026-12 --etape j+5
    python manage.py relances_periodes_ouvertes --etape 45j

Sans --envoyer : affiche la liste (et écrit l'Excel si --sortie) ; rien n'est envoyé, aucune alerte n'est marquée."""
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Liste de relance J−3, liste résiduelle J+5, périodes ouvertes > 45 jours (addendum v1.2.1 § 3.4)."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default=None, help="AAAA-MM (défaut : premier mois non envoyé)")
        parser.add_argument("--etape", default="j-3", choices=["j-3", "j+5", "45j"])
        parser.add_argument("--sortie", default=None, help="Chemin du fichier Excel à écrire")
        parser.add_argument("--envoyer", action="store_true", help="Envoyer le mail + Excel aux destinataires")

    def handle(self, *args, **o):
        from django.utils import timezone

        from fuel_tracking.services import chaine_comptable as CC
        from fuel_tracking.services import relances_periodes_ouvertes as R

        mois = o["mois"] or CC.mois_ouvert()
        if not mois:
            raise CommandError("Chaîne non démarrée (import S5 absent).")
        etape = o["etape"]
        if etape == "j-3":
            lignes = R.liste_j_moins_3(mois)
        elif etape == "j+5":
            lignes = R.liste_residuelle(mois)
        else:
            qs = list(R.periodes_ouvertes_45j(seulement_nouvelles=False))
            lignes = R.lignes_45j(qs)
        jm3, j, jp5 = R.bornes(mois)
        self.stdout.write(f"{R.TITRES[etape]} — {mois} (J−3 {jm3:%d/%m}, J {j:%d/%m}, J+5 {jp5:%d/%m}) : {len(lignes)} site(s)")
        cols = R.COLONNES[etape][:7]
        for x in lignes[:60]:
            self.stdout.write("  " + " | ".join("n.d." if x.get(k) is None else str(x.get(k)) for k, _ in cols))
        if len(lignes) > 60:
            self.stdout.write(f"  … {len(lignes) - 60} autre(s) dans le fichier Excel")
        if o["sortie"]:
            with open(o["sortie"], "wb") as f:
                f.write(R.excel(etape, mois, lignes))
            self.stdout.write(f"Excel écrit : {o['sortie']}")
        self.stdout.write(f"Destinataires configurés : {len(R.destinataires())}")
        if o["envoyer"]:
            r = R.envoyer(etape, mois, lignes)
            if etape == "45j" and r.get("statut") == "envoye":
                from fuel_tracking.models import BilanTerrain

                BilanTerrain.objects.filter(pk__in=[x["id"] for x in lignes]).update(alerte_45j_le=timezone.now())
            self.stdout.write(f"Envoi : {r}")

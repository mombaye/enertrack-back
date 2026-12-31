"""
Redevances facturées par Aktivco : lit l'onglet « Akt Inv. Senegal » des fichiers déjà importés dans la partie Fuel, puis montre l'écart
avec la redevance de l'Évaluation financière. Fait aussi chaque nuit (esco.pilotage_nuit). Ne change aucun fichier ni aucun calcul.

    python manage.py sync_redevances_facturees [--mois 2026-10,2026-11] [--exemples 10] [--tout]

--tout : relit aussi les fichiers déjà lus.
"""
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from financial.services.facture_aktivco import ecarts_du_mois, synchroniser


def _nb(x) -> str:
    return f"{x:,.0f}".replace(",", " ")


class Command(BaseCommand):
    help = "Lit les redevances facturées par Aktivco (fichiers du Fuel) et les compare à celles d'EnerTrack."

    def add_arguments(self, p):
        p.add_argument("--mois", default="", help="Mois AAAA-MM séparés par des virgules (défaut : les 3 derniers, mois en cours compris).")
        p.add_argument("--exemples", type=int, default=10)
        p.add_argument("--tout", action="store_true")

    def sans_redevance(self, lignes):
        """Sites facturés par Aktivco qui n'ont pas de redevance dans EnerTrack : montant facturé et raison."""
        par: dict[str, list] = {}
        for l in lignes:
            if l["cause"] != "SANS_REDEVANCE":
                continue
            par.setdefault(l["raison"], []).append(l)
        for raison, ls in sorted(par.items(), key=lambda x: -len(x[1])):
            self.stdout.write(f"      sans redevance, {raison} : {len(ls)} sites, {_nb(sum(l['aktivco']['mois_entier'] or 0 for l in ls))} F facturés "
                              f"({', '.join(l['site_id'] for l in ls[:8])}{'…' if len(ls) > 8 else ''})")

    def sans_contrat(self, lignes):
        """Sites évalués sans contrat Senelec : ce que la règle du 31/12/2026 ajoute, et ceux qu'Aktivco ne facture pas pour le Grid."""
        from billing.models import ContractSiteLink

        lies = {s for s in ContractSiteLink.objects.values_list("site__site_id", flat=True)}
        ls = [l for l in lignes if l["evalue"] and l["site_id"] not in lies]
        if not ls:
            return
        self.stdout.write(f"      évalués sans contrat Senelec : {len(ls)} sites, redevance EnerTrack {_nb(sum(l['enertrack']['redevance'] or 0 for l in ls))} F")
        non = [l for l in ls if l["cause"] in ("NON_FACTURE", "ABSENT_FACTURE")]
        if non:
            self.stdout.write(f"         dont non facturés par Aktivco pour le Grid : {len(non)} sites, {_nb(sum(l['enertrack']['redevance'] or 0 for l in non))} F "
                              f"({', '.join(l['site_id'] for l in non[:20])}{'…' if len(non) > 20 else ''})")

    def handle(self, *a, **o):
        from financial.views import EcartsRedevanceView

        auj, w = timezone.localdate(), self.stdout.write
        try:
            mois = [tuple(int(v) for v in x.strip().split("-")) for x in o["mois"].split(",") if x.strip()]
            mois = [(y, m) for y, m in mois if date(y, m, 1)]
        except (TypeError, ValueError):
            raise CommandError("--mois attend AAAA-MM, par exemple 2026-10,2026-11.")
        if not mois:
            r = auj.year * 12 + auj.month - 1
            mois = [((r - k) // 12, (r - k) % 12 + 1) for k in (2, 1, 0)]
        lus = synchroniser(tout=o["tout"])
        w(f"FICHIERS DU FUEL : {len(lus)} lu(s) à ce passage")
        for x in lus:
            w(f"   lot {x['lot']} · {x['fichier']} : " + (x.get("erreur") or (
                f"facture du {x['date_facture']:%d/%m/%Y}, {x['sites']} sites, dont {x['factures_grid']} facturés pour le Grid"
                + ("" if x["montants"] else " (Oui / 0 dans le fichier : montants recalculés avec le catalogue)") if x["sites"]
                else "pas de facture Aktivco dans ce fichier")))
        perdus = [x for x in lus if "chemin" in x]
        if perdus:
            w(f"   {len(perdus)} copie(s) d'archive absente(s) du serveur, par exemple {perdus[-1]['chemin'] or 'chemin inconnu'}")
            w("   Utile seulement pour comparer les mois de ces fichiers : renvoyer le même fichier dans Configuration remet la copie en place.")
        for y, m in mois:
            r = ecarts_du_mois(y, m)
            if r["date_facture"] is None:
                n = r["non_lu"]
                w(f"\n== {r['periode']} : " + (f"facture du {n['date_facture']} présente dans Configuration ({n['fichier']}), mais "
                                              + ("il ne contient pas de colonne Grid" if n["sans_grid"] else "sa partie Grid n'est pas encore lue") if n else "aucune facture Aktivco à cette date dans les fichiers importés"))
                continue
            w(f"\n== {r['periode']} · facture du {r['date_facture']:%d/%m/%Y} ({r['fichier']})")
            if r["montants"] == "CATALOGUE":
                w("   montants facturés recalculés : le fichier dit seulement si le site est facturé ; catalogue Aktivco, typologie, configuration et puissance facturées")
            total = r["redevance_enertrack"] - r["redevance_facturee"]
            w(f"   {r['sites_compares']} sites comparés : EnerTrack {_nb(r['redevance_enertrack'])} F, facturé {_nb(r['redevance_facturee'])} F, "
              f"écart {_nb(total)} F ({_nb(r['ecart_plus'])} en plus, {_nb(r['ecart_moins'])} en moins) sur {r['sites_en_ecart']} sites")
            for k, v in sorted(r["causes"].items(), key=lambda c: -c[1]["sites"]):
                w(f"      {EcartsRedevanceView.LIBELLES[k]:<42} {v['sites']:>5} sites" + (f"  {_nb(v['ecart'])} F" if v["ecart"] else ""))
            self.sans_redevance(r["lignes"])
            self.sans_contrat(r["lignes"])
            w("   origine du load : " + ", ".join(f"{k} {n}" for k, n in sorted(r["loads"].items())) if r["loads"] else "   aucun load")
            for l in [l for l in r["lignes"] if l["ecart"]][:max(0, o["exemples"])]:
                e, f = l["enertrack"], l["aktivco"]
                w(f"      {l['site_id']} {_nb(l['ecart'])} F : {e['typologie']} {e['load_w']} W ({e['load_origine'] or 'MOIS'}) / "
                  f"facturé {f['typologie']} {f['load_w']} W")

"""Valorisation grid (note du 22/12/2026, A6 ; réponse B3) : les kWh facturés d'un mois chiffrés par le moteur EnerTrack
et comparés au montant HT des factures SENELEC.

    python manage.py controle_valorisation_grid --mois 2026-07 [--sortie /tmp/valorisation_juillet.xlsx] [--detail 20]

Lecture seule. Code de sortie 0 si au moins 95 % des factures sont retrouvées à ±2 %, 1 sinon."""
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Chiffre les kWh facturés d'un mois avec la grille EnerTrack et compare au montant HT des factures."

    def add_arguments(self, parser):
        parser.add_argument("--mois", required=True, help="AAAA-MM (mois de début de période des factures)")
        parser.add_argument("--sortie", default=None, help="Excel du détail à écrire")
        parser.add_argument("--detail", type=int, default=15, help="Nombre de factures aux plus gros écarts affichées")

    def handle(self, *args, **o):
        from estimation.services import valorisation as V

        r = V.controler(o["mois"])
        w = self.stdout.write
        w(f"Valorisation {r['mois']} — critère {r['seuil']}")
        w(f"{'Tarif':8} {'Fact.':>6} {'Calc.':>6} {'à ±2 %':>8} {'HT facturé':>14} {'HT moteur':>14} {'Écart':>7} "
          f"{'F/kWh fact.':>11} {'F/kWh mot.':>10} {'cos φ fact.':>12} {'cos φ mot.':>12}")
        nd = lambda v, f="{}": "n.d." if v is None else f.format(v)  # noqa: E731
        for pol, v in list(r["par_police"].items()) + ([("TOTAL", r["total"])] if r["total"] else []):
            w(f"{pol:8} {v['factures']:>6} {v['calculees']:>6} {nd(v['pct_dans_seuil'], '{} %'):>8} {v['ht_facture']:>14,} "
              f"{v['ht_moteur']:>14,} {nd(v['ecart_total_pct'], '{:+} %'):>7} {nd(v['prix_kwh_facture']):>11} "
              f"{nd(v['prix_kwh_moteur']):>10} {v['cosphi_facture']:>12,} {v['cosphi_moteur']:>12,}".replace(",", " "))
        if r["non_calculables"]:
            w("Factures non calculables par le moteur :")
            for k, n in sorted(r["non_calculables"].items(), key=lambda x: -x[1]):
                w(f"  {n:>5}  {k}")
        if r["lignes"] and o["detail"]:
            w(f"Plus gros écarts ({min(o['detail'], len(r['lignes']))}) :")
            for x in r["lignes"][:o["detail"]]:
                w(f"  {x['site']:10} {x['police']:5} {x['facture']:>14} facturé {x['ht_facture']:>12,.0f} moteur {x['ht_moteur']:>12,.0f} "
                  f"({x['ecart_pct']:+.2f} %)".replace(",", " "))
        if o["sortie"]:
            with open(o["sortie"], "wb") as f:
                f.write(V.excel(r))
            w(f"Excel écrit : {o['sortie']}")
        w("ACCEPTÉ : la grille EnerTrack retrouve les factures SENELEC." if r["accepte"]
          else "NON ACCEPTÉ : corriger la grille (TariffRate) ou les paramètres des tarifs en écart, pas le code.")
        if not r["accepte"]:
            raise SystemExit(1)

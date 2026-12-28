"""A9 de la note grid du 22/12/2026 : rejoue les batchs d'estimation d'une suite de mois avec le moteur actuel, puis
donne le pont EnerTrack − Grid Manager de chaque mois (périmètre, volume, valorisation), refermé à 0.

    python manage.py rejouer_batchs_grid --de 2026-07 --a 2026-11 [--sortie /tmp/pont.xlsx]
    python manage.py rejouer_batchs_grid --de 2026-07 --a 2026-11 --sans-rejeu      # pont seul, batchs actuels

Rejouer REMPLACE les résultats des batchs de ces mois (un seul batch tourne à la fois : compter ~15 à 40 min par mois).
Les totaux d'avant le rejeu sont affichés et repris dans l'Excel. À lancer en tâche de fond :
    docker compose exec -d web sh -c "python manage.py rejouer_batchs_grid --de 2026-07 --a 2026-11 --sortie /tmp/pont.xlsx > /tmp/rejeu.log 2>&1"
"""
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Rejoue les batchs grid d'une suite de mois et donne le pont avec la provision du Grid Manager."

    def add_arguments(self, parser):
        parser.add_argument("--de", required=True, help="premier mois AAAA-MM")
        parser.add_argument("--a", required=True, help="dernier mois AAAA-MM")
        parser.add_argument("--sans-rejeu", action="store_true", help="ne relance rien : pont sur les batchs actuels")
        parser.add_argument("--sortie", default=None, help="Excel du pont")
        parser.add_argument("--attente", type=int, default=30, help="secondes entre deux vérifications de fin de batch")

    def handle(self, *args, **o):
        from estimation.services import rejeu as R
        from estimation.views import LotVerrouille

        w = lambda t: (self.stdout.write(t), self.stdout.flush())  # noqa: E731
        mois = R.mois_entre(o["de"], o["a"])
        avant = {}
        for y, m in mois:
            t = R.totaux_batch(y, m)
            avant[f"{y}-{m:02d}"] = t
            w(f"Avant {y}-{m:02d} : " + ("aucun batch" if t is None else
              f"batch #{t['batch_id']} {t['statut']} moteur {t['version_moteur'] or 'n.d.'} · {t['sites']} sites · "
              f"{t['montant']:,.0f} F".replace(",", " ")))
        if not o["sans_rejeu"]:
            for y, m in mois:
                w(f"Rejeu {y}-{m:02d}…")
                try:
                    t = R.rejouer(y, m, attente_s=o["attente"], journal=w)
                except LotVerrouille as e:
                    w(f"  non rejoué : {e}")
                    continue
                w(f"  terminé : {t['sites']} sites · {t['kwh']:,.0f} kWh · {t['montant']:,.0f} F · cos φ "
                  f"{'n.d.' if t['cosphi'] is None else format(t['cosphi'], ',.0f')} F".replace(",", " "))
        w("Pont EnerTrack − Grid Manager (F HT) :")
        w(f"{'Mois':8} {'EnerTrack':>15} {'Grid Manager':>15} {'Écart':>14} {'%':>6} {'Périm. ET':>13} {'Périm. GM':>13} "
          f"{'Volume':>13} {'Valoris.':>13} {'Non chiffré':>12} {'Reste':>6}")
        lignes = []
        for y, m in mois:
            x = R.pont(y, m)
            lignes.append(x)
            if not x["provision_importee"]:
                w(f"{x['mois']:8} provision du Grid Manager non importée : pont n.d.")
                continue
            w((f"{x['mois']:8} {x['enertrack']:>15,.0f} {x['grid_manager']:>15,.0f} {x['ecart']:>14,.0f} "
               f"{'n.d.' if x['ecart_pct'] is None else x['ecart_pct']:>6} {x['perimetre_et_seul']:>13,.0f} {x['perimetre_gm_seul']:>13,.0f} "
               f"{x['volume']:>13,.0f} {x['valorisation']:>13,.0f} {x['non_chiffre']:>12,.0f} {x['reste']:>6}").replace(",", " "))
        if o["sortie"]:
            with open(o["sortie"], "wb") as f:
                f.write(R.excel(lignes, avant))
            w(f"Excel écrit : {o['sortie']}")

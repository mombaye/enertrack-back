"""Calcule la Commande Fuel d'un ou plusieurs mois (comme le bouton « Calculer le besoin ») et affiche le résultat ; avec
--fichier, le compare site par site au fichier « Commande FUEL ESCO SENEGAL » du Fuel Manager, lu sans rien importer.

    docker compose exec -T web python manage.py calculer_commande_fuel --mois 2026-11 --mois 2026-12
    docker compose exec -T web python manage.py calculer_commande_fuel --mois 2026-12 --fichier "data_imports/Commande FUEL ... .xlsb"

Une commande gelée n'est pas recalculée : son contenu est seulement affiché. Lecture seule sur Snowflake et ENOC.
"""
import re
from collections import Counter

from django.core.management.base import BaseCommand, CommandError

SITE_ID = re.compile(r"^[A-Z]{3}_\d{3,4}$")
# colonnes de « Suivis commande » (indices 0-based, identiques dans les fichiers d'août et de décembre 2026)
COL = {"conso": 78, "stock_actuel_l": 29, "non_livre_l": 62, "stock_debut_l": 82, "besoin_rationnel_l": 84, "commande_sans_marge_l": 85, "besoin_l": 87}
LIB = {"stock_actuel_l": "Stock relevé", "non_livre_l": "Commandé non livré", "stock_debut_l": "Stock début livraison",
       "besoin_rationnel_l": "Besoin du mois", "commande_sans_marge_l": "Commande sans marge", "besoin_l": "Commande avec marge"}


def nombre(v) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if x == x else 0.0


class Command(BaseCommand):
    help = "Calcule la Commande Fuel des mois donnés et la compare, si demandé, au fichier du Fuel Manager."

    def add_arguments(self, parser):
        parser.add_argument("--mois", action="append", required=True, help="AAAA-MM, répétable (dans l'ordre : novembre avant décembre).")
        parser.add_argument("--fichier", help="Fichier .xlsb du Fuel Manager à comparer (un seul mois).")
        parser.add_argument("--exemples", type=int, default=15)

    def lire_fichier(self, chemin: str) -> dict[str, dict]:
        import pandas as pd

        df = pd.read_excel(chemin, sheet_name="Suivis commande", engine="pyxlsb", header=None)
        out = {}
        for r in df.itertuples(index=False):
            sid = r[2] if len(r) > 87 else None
            if isinstance(sid, str) and SITE_ID.match(sid.strip()):
                out[sid.strip().upper()] = {k: nombre(r[j]) for k, j in COL.items()}
        return out

    def handle(self, *args, **o):
        from fuel_tracking.models import FuelCommandeCycle
        from fuel_tracking.services import commande_cycle as C

        if o["fichier"] and len(o["mois"]) != 1:
            raise CommandError("--fichier se compare à un seul mois.")
        dire, n0 = self.stdout.write, lambda v: f"{v:,.0f}".replace(",", " ")
        for mois in o["mois"]:
            try:
                C.mois_bornes(mois)
            except ValueError as e:
                raise CommandError(f"mois attendu au format AAAA-MM : {mois}") from e
            dire(f"\n═══ Commande Fuel {mois} ═══")
            try:
                C.calculer(mois)
            except ValueError as e:
                dire(self.style.WARNING(f"  Non recalculée : {e}"))
            cycle = FuelCommandeCycle.objects.filter(mois=mois).first()
            if cycle is None:
                continue
            L = list(cycle.lignes.all())
            tot = lambda k, xs=L: sum(float(getattr(x, k) or 0) for x in xs)  # noqa: E731,B023
            p = cycle.parametres or {}
            dire(f"  Arrêtée au {p.get('date_calcul', 'n.d.')} · conso de référence : "
                 + ", ".join(f"{m or 'aucune'} ({n} sites)" for m, n in Counter(x.mois_ref for x in L).most_common()))
            for st, n in Counter(x.get_statut_calcul_display() for x in L).most_common():
                dire(f"  {n:>5} sites · {st}")
            dire(f"  Commande sans marge {n0(tot('commande_sans_marge_l'))} L · avec marge {n0(tot('besoin_l'))} L "
                 f"sur {sum(1 for x in L if x.besoin_l)} sites · quantité retenue {n0(tot('quantite_validee_l'))} L")
            dire(f"  Stock début livraison {n0(tot('stock_debut_l'))} L · dont commandé non livré {n0(tot('non_livre_l'))} L")
            voies = {v: tot("quantite_validee_l", [x for x in L if C.voie(x.quantite_validee_l) == v]) for v in ("EYDON", "CARTE")}
            dire(f"  EYDON {n0(voies['EYDON'])} L · carte TOTAL {n0(voies['CARTE'])} L")
            sans = [x for x in L if x.statut_calcul != "CALCULE"]
            for x in sorted(sans, key=lambda x: -float(x.commande_m1_l or 0))[:o["exemples"]]:
                dire(f"    {x.site_id} : {x.get_statut_calcul_display()} — {x.motif_calcul}")
            if o["fichier"]:
                self.comparer({x.site_id: x for x in L}, self.lire_fichier(o["fichier"]), o["exemples"], n0)

    def comparer(self, nous: dict, fm: dict, exemples: int, n0) -> None:
        dire = self.stdout.write
        communs = sorted(set(nous) & set(fm))
        dire(f"\n  Comparaison au fichier du Fuel Manager : {len(communs)} sites communs")
        absents = [s for s, x in fm.items() if s not in nous and x["besoin_l"]]
        dire(f"  Commandés dans le fichier et absents chez nous : {len(absents)} ({n0(sum(fm[s]['besoin_l'] for s in absents))} L) {', '.join(absents[:exemples])}")
        for k, lib in LIB.items():
            lus = [(s, getattr(nous[s], k), fm[s][k]) for s in communs]
            calc = [(s, float(v), f) for s, v, f in lus if v is not None]
            ok = sum(1 for _s, v, f in calc if abs(v - f) <= 1)
            dire(f"  {lib:<24} identique sur {ok}/{len(calc)} · nous {n0(sum(v for _s, v, _f in calc))} L · fichier {n0(sum(f for _s, _v, f in calc))} L"
                 f" · non calculé chez nous {len(lus) - len(calc)}")
        ecarts = sorted(((s, float(nous[s].besoin_l or 0), fm[s]["besoin_l"]) for s in communs), key=lambda e: -abs(e[1] - e[2]))
        dire("  Plus gros écarts de commande (nous / fichier) :")
        for s, v, f in ecarts[:exemples]:
            if v == f:
                break
            x, y = nous[s], fm[s]
            dire(f"    {s} : {n0(v)} / {n0(f)} L · conso {n0(float(x.conso_mois_ref_l or 0))} / {n0(y['conso'])} · stock relevé "
                 f"{'n.d.' if x.stock_actuel_l is None else n0(float(x.stock_actuel_l))} / {n0(y['stock_actuel_l'])}"
                 f"{' · ' + x.motif_calcul if x.motif_calcul else ''}")

"""Simulation LECTURE SEULE de la « Variation de stock » du Suivi Carburant > Consommations, étape par étape.

Refait le calcul de l'écran pour un mois en assouplissant UNE règle de plus à chaque étape (seuil de fiabilité Fuel Sensor,
fenêtre du relevé de fin R-08, intervalle R-10), pour voir combien de sites deviennent calculables et si la variation de stock
reste cohérente avec la conso théorique. Rien n'est écrit (ni base, ni Snowflake, ni ENOC) ; les réglages ne sont changés que
le temps du calcul (override_settings) : l'application n'est pas modifiée. Sert à préparer la décision du Fuel Manager.

    python manage.py simuler_variation_stock --mois 2026-11
"""
import calendar
import copy
import statistics
from collections import Counter
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.test import override_settings

from fuel_tracking.services import stock_initial_sources as S
from fuel_tracking.services.closing_kpis import analyse_synthese

# Étapes CUMULATIVES (chaque étape garde les assouplissements des précédentes)
ETAPES = [
    ("E0  Règles actuelles (réglages du serveur : Fuel Sensor, fenêtre du relevé de fin, intervalle)", {}),
    ("E1  Fuel Sensor retenu dès 80 % de fiabilité", {"FUEL_FMS_SEUIL_AUTO_PCT": 80}),
    ("E2  + Fuel Sensor dès 70 %", {"FUEL_FMS_SEUIL_AUTO_PCT": 70}),
    ("E3  + relevé de fin cherché jusqu'au J+5 (relevés faits début du mois suivant)",
     {"FUEL_FMS_SEUIL_AUTO_PCT": 70, "FUEL_PARAM_END_WINDOW": (-15, 5)}),
    ("E4  + intervalle accepté de 7 à 60 j", {"FUEL_FMS_SEUIL_AUTO_PCT": 70, "FUEL_PARAM_END_WINDOW": (-15, 5),
                                               "FUEL_PARAM_INTERVAL_MIN_D": 7, "FUEL_PARAM_INTERVAL_MAX_D": 60}),
]


def court(m):
    m = (m or "").split(" du ")[0].split(" (")[0]
    return m[:80]


def resume(titre, rows):
    av = [r.get("analyse_variation") or {} for r in rows]
    calc = [a for a in av if a.get("variation_l") is not None]
    both = [a for a in calc if a.get("conso_theorique_retenue_l") is not None]
    neg = [a for a in both if a["variation_l"] < 0]
    pos = [a for a in both if a["variation_l"] >= 0]
    st = sum(a["conso_theorique_retenue_l"] for a in both)
    sv = sum(a["variation_l"] for a in both)
    st_p = sum(a["conso_theorique_retenue_l"] for a in pos)
    sv_p = sum(a["variation_l"] for a in pos)
    fin = [(r.get("stock_final_sources") or {}) for r in rows]
    g = {x["cle"]: x["sites"] for x in analyse_synthese(rows)["groupes"]}
    rat = [a["variation_l"] / a["conso_theorique_retenue_l"] for a in pos if a["conso_theorique_retenue_l"] > 0]
    print(f"\n{titre}")
    print(f"  Stock de fin trouvé : {sum(1 for x in fin if x.get('retenue_l') is not None)} sites "
          f"(source : {dict(Counter(x.get('source') for x in fin if x.get('retenue_l') is not None))})")
    print(f"  Variation calculable : {len(calc)} / {len(rows)} sites — conformes {g.get('certifies')}, en alerte {g.get('alerte')}, "
          f"non calculables {g.get('non_calculables')}, sans théorique {g.get('sans_theorique')}")
    if both:
        print(f"  Même périmètre ({len(both)} sites) : Σ théorique {st:,.0f} L | Σ variation {sv:,.0f} L | variation = "
              f"{100 * sv / st:.0f} % de la théorie".replace(",", " ") if st else "")
        print(f"  Sans les {len(neg)} variations négatives ({sum(a['variation_l'] for a in neg):,.0f} L) : Σ théorique {st_p:,.0f} L | "
              f"Σ variation {sv_p:,.0f} L | {100 * sv_p / st_p:.0f} %".replace(",", " ") if st_p else "")
        if rat:
            print(f"  Ratio variation / théorique par site (hors négatives) : médiane {statistics.median(rat):.2f}")
    print("  Principales raisons restantes du « non calculable » :")
    for m, n in Counter(court(a.get("variation_motif")) for a in av if a.get("variation_l") is None).most_common(5):
        print(f"    {n:5d}  {m}")



class Command(BaseCommand):
    help = "Simulation lecture seule de la variation de stock d'un mois, règle par règle (aucune écriture)."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM (défaut 2026-11)")

    def handle(self, *args, **o):
        from fuel_tracking.views_comparison import _cached_build

        try:
            y, m = (int(x) for x in o["mois"].split("-"))
            a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        except ValueError as exc:
            raise CommandError("--mois attendu au format AAAA-MM") from exc
        base = _cached_build(a, b, {"date_debut": a.isoformat(), "date_fin": b.isoformat()})["rows"]
        print(f"Mois {a:%m/%Y} — sites du tableau : {len(base)}")
        for titre, cfg in ETAPES:
            rows = copy.deepcopy(base)
            with override_settings(**cfg):
                S.enrich(rows, fetch=True)   # lectures seules (ENOC / Snowflake), mêmes fonctions que l'écran
            resume(titre, rows)
        print("\nRien n'a été modifié. Envoyer cette sortie pour choisir, avec le Fuel Manager, les assouplissements à appliquer.")

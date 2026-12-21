"""Comparaison LECTURE SEULE « avant / après » de la règle du 21/12/2026 : relevé de terrain ENOC prioritaire pour le stock.

Refait le calcul de l'écran Suivi Conso du mois deux fois, sur les mêmes données : AVANT = FUEL_TERRAIN_ENOC_PRIORITE à 0
(règle précédente), APRÈS = à 1 (relevé de terrain ENOC en premier). Les réglages ne changent que le temps du calcul
(override_settings) ; rien n'est écrit (ni base, ni ENOC, ni Snowflake).

Affiche, pour le mois : stock final trouvé, variation calculable, Σ variation / Σ conso théorique, alertes ; puis site par site
les changements (stock final, variation, écart à la conso théorique). --csv écrit la liste complète des sites changés.

    python manage.py comparer_releves_terrain_enoc --mois 2026-11
    python manage.py comparer_releves_terrain_enoc --mois 2026-11 --csv data_imports/comparaison_terrain_novembre.csv

Mois suivant (décembre) : son stock initial vient du bilan de novembre, déjà recalculé avec la nouvelle règle ; la comparaison
porte alors sur le stock final et la variation du mois avec ce même stock initial.
"""
import calendar
import copy
import csv
from collections import Counter
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.test import override_settings

from fuel_tracking.services import stock_initial_sources as S

TOL = 0.5   # L : écart sous lequel deux valeurs sont jugées identiques


def _v(x):
    return None if x is None else float(x)


def extraire(rows) -> dict:
    """site → valeurs comparées (stock initial / final retenus, variation, conso théorique, écart, alerte)."""
    out = {}
    for r in rows:
        a = r.get("analyse_variation") or {}
        fi, ff = r.get("stock_initial_sources") or {}, r.get("stock_final_sources") or {}
        var, theo = _v(a.get("variation_l")), _v(a.get("conso_theorique_retenue_l"))
        out[r["site_id"]] = {
            "ini_l": _v(fi.get("retenue_l")), "ini_src": fi.get("source"), "ini_date": fi.get("date"),
            "fin_l": _v(ff.get("retenue_l")), "fin_src": ff.get("source"), "fin_date": ff.get("date"),
            "var_l": var, "theo_l": theo, "ecart_l": None if var is None or theo is None else round(var - theo, 1),
            "alerte": a.get("alerte"),
        }
    return out


def resume(x: dict) -> dict:
    v = list(x.values())
    both = [s for s in v if s["var_l"] is not None and s["theo_l"] is not None]
    return {
        "fin": sum(s["fin_l"] is not None for s in v), "var": sum(s["var_l"] is not None for s in v), "both": len(both),
        "neg": sum(s["var_l"] < 0 for s in both), "sv": sum(s["var_l"] for s in both), "st": sum(s["theo_l"] for s in both),
        "alertes": Counter(s["alerte"] or "—" for s in v), "src": Counter(s["fin_src"] for s in v if s["fin_l"] is not None),
    }


def differe(a, b) -> bool:
    return (a is None) != (b is None) or (a is not None and abs(a - b) > TOL)


def changements(av: dict, ap: dict) -> list:
    out = []
    for sid in sorted(set(av) | set(ap)):
        x, y = av.get(sid) or {}, ap.get(sid) or {}
        if any(differe(x.get(k), y.get(k)) for k in ("ini_l", "fin_l", "var_l")) or x.get("fin_date") != y.get("fin_date"):
            out.append((sid, x, y))
    return out


def _l(v):
    return "n.d." if v is None else f"{v:,.0f}".replace(",", " ")


class Command(BaseCommand):
    help = "Comparaison lecture seule avant / après de la priorité aux relevés de terrain ENOC (aucune écriture)."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM (défaut 2026-11)")
        parser.add_argument("--exemples", type=int, default=25, help="Sites changés affichés")
        parser.add_argument("--csv", default=None, help="Chemin d'un CSV avec tous les sites changés")

    def handle(self, *args, **o):
        from fuel_tracking.views_comparison import _cached_build

        try:
            y, m = (int(v) for v in o["mois"].split("-"))
            a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        except ValueError as exc:
            raise CommandError("--mois attendu au format AAAA-MM") from exc
        w = self.stdout.write
        base = _cached_build(a, b, {"date_debut": a.isoformat(), "date_fin": b.isoformat()})["rows"]
        w(f"AVANT / APRÈS — relevé de terrain ENOC prioritaire pour le stock — {a:%m/%Y} — {len(base)} sites du tableau")
        res = {}
        for nom, actif in (("avant", False), ("apres", True)):
            rows = copy.deepcopy(base)
            with override_settings(FUEL_TERRAIN_ENOC_PRIORITE=actif):
                S.enrich(rows, fetch=True)   # mêmes fonctions que l'écran, lectures seules
            res[nom] = extraire(rows)
            del rows
        av, ap = res["avant"], res["apres"]
        ra, rp = resume(av), resume(ap)
        w("\n                                      AVANT        APRÈS")
        for lib, k in (("Stock final trouvé (sites)", "fin"), ("Variation calculable (sites)", "var"),
                       ("Variation + théorique (sites)", "both"), ("  dont variations négatives", "neg")):
            w(f"  {lib:<34}{ra[k]:>8}{rp[k]:>12}   ({rp[k] - ra[k]:+d})")
        for lib, k in (("Σ variation de stock (L)", "sv"), ("Σ conso théorique (L)", "st")):
            w(f"  {lib:<34}{_l(ra[k]):>8}{_l(rp[k]):>12}")
        for lib, r in (("avant", ra), ("après", rp)):
            if r["st"]:
                w(f"  Variation = {100 * r['sv'] / r['st']:.0f} % de la conso théorique ({lib})")
        w(f"  Alertes avant : {dict(ra['alertes'])}")
        w(f"  Alertes après : {dict(rp['alertes'])}")
        w(f"  Source du stock final après : {dict(rp['src'])}")
        w("  (la conso théorique ne dépend pas du niveau de cuve : elle ne change que si le compteur horaire du relevé de terrain sert)")

        ch = changements(av, ap)
        w(f"\nSites changés : {len(ch)}")
        w(f"  {'site':<10} {'stock final avant':>24} → {'après':<34} {'variation':>17} {'théorique':>9} {'écart var − théo':>17}")
        for sid, x, y in ch[: o["exemples"]]:
            fa = f"{_l(x.get('fin_l'))} ({(x.get('fin_date') or '—')[5:10]})"
            fp = f"{_l(y.get('fin_l'))} ({(y.get('fin_date') or '—')[5:10]}, {str(y.get('fin_src') or '—')[:18]})"
            w(f"  {sid:<10} {fa:>24} → {fp:<34} {_l(x.get('var_l')):>7} → {_l(y.get('var_l')):<7} {_l(y.get('theo_l')):>9} "
              f"{_l(x.get('ecart_l')):>7} → {_l(y.get('ecart_l')):<7}")
        if o["csv"]:
            cols = ["ini_l", "ini_src", "ini_date", "fin_l", "fin_src", "fin_date", "var_l", "theo_l", "ecart_l", "alerte"]
            import os

            from django.conf import settings

            chemin = o["csv"] if os.path.isabs(o["csv"]) else os.path.join(settings.BASE_DIR, o["csv"])   # relatif : dossier du projet
            os.makedirs(os.path.dirname(chemin) or ".", exist_ok=True)
            o["csv"] = chemin
            with open(chemin, "w", newline="", encoding="utf-8") as f:
                cw = csv.writer(f, delimiter=";")
                cw.writerow(["site"] + [f"{c}_avant" for c in cols] + [f"{c}_apres" for c in cols])
                for sid, x, y in ch:
                    cw.writerow([sid] + [x.get(c) for c in cols] + [y.get(c) for c in cols])
            w(f"\nCSV écrit : {o['csv']} ({len(ch)} sites)")
        w("\nRien n'a été modifié (lecture seule).")

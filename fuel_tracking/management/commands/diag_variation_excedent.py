"""Diagnostic LECTURE SEULE : pourquoi la variation de stock dépasse la conso théorique sur les sites cohérents (variation ≥ 0
et conso théorique connue), ex. novembre 2026 : 148 % de la théorie, ratio médian 1,66.

Refait le calcul de l'écran, puis pour chaque site cohérent mesure l'excédent (variation − théorique) et ce qui peut l'expliquer :
  - entrées venant de tickets validés jamais clôturés (règle G : quantité approuvée comptée comme livrée) ;
  - dont doublons probables : une livraison clôturée existe sur le même site à ±N jours de la validation ;
  - sinon : autre cause (conso théorique sous-estimée — puissance ou temps de marche — ou relevé de début / fin).
Donne le ratio global avec et sans ces entrées, puis la liste des sites qui pèsent le plus. Rien n'est écrit.

    python manage.py diag_variation_excedent --mois 2026-11 [--jours-doublon 5] [--top 30]
"""
import calendar
import copy
import statistics
from collections import Counter
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.test import override_settings

from fuel_tracking.services import stock_initial_sources as S

VALIDEES = "excédent couvert par des tickets validés non clôturés (quantité approuvée peut-être pas livrée)"
DOUBLON = "dont doublon probable d'une livraison clôturée"
AUTRE = "aucun ticket validé : conso théorique sous-estimée ou relevé de début / fin à vérifier"
PARTIEL = "tickets validés, mais l'excédent les dépasse : cause mixte"
THEO_ZERO = "conso théorique = 0 L alors que le stock a baissé (temps de marche ou puissance à 0 ?)"


def ventiler(sites: list[dict], cle: str) -> list[tuple]:
    """Regroupe les sites cohérents par valeur de `cle` (ex. couple de sources début → fin) : [(valeur, nb, Σthéo, Σvar, %, médiane)],
    du plus gros excédent au plus petit. % et médiane None si la théorique est nulle."""
    g: dict = {}
    for s in sites:
        g.setdefault(s.get(cle) or "n.d.", []).append(s)
    out = []
    for k, lst in g.items():
        t, v = sum(x["theo"] for x in lst), sum(x["var"] for x in lst)
        rs = [x["var"] / x["theo"] for x in lst if x["theo"] > 0]
        out.append((k, len(lst), t, v, round(100 * v / t, 1) if t else None, statistics.median(rs) if rs else None))
    return sorted(out, key=lambda r: r[2] - r[3])


SEUILS_BAISSE = ((0, 3), (12, 3), (24, 3), (48, 3), (24, 2))   # (heures de marche max, variation ≥ k × théorique) simulés
BAISSE_MIN_L = 100   # baisse de stock minimale pour parler de « baisse sans marche GE »


def baisse_sans_marche(s: dict, h_max: float, k: float) -> bool:
    """Site où le GE a (presque) pas tourné — temps de marche retenu ≤ h_max avec un compteur visible — mais où la variation dépasse
    k × la théorique et BAISSE_MIN_L : perte réelle (vol, fuite) ou relevé faux, pas de la consommation."""
    return (s.get("tm_h") is not None and s["tm_h"] <= h_max and s["var"] >= BAISSE_MIN_L and s["var"] >= k * s["theo"])


def simuler_baisses(sites: list[dict]) -> list[tuple]:
    """Pour chaque seuil : (h_max, k, sites écartés, Σ variation écartée, % restant, médiane restante, % day_dg_on restant)."""
    out = []
    for h, k in SEUILS_BAISSE:
        ex = [x for x in sites if baisse_sans_marche(x, h, k)]
        reste = [x for x in sites if not baisse_sans_marche(x, h, k)]
        t, v = sum(x["theo"] for x in reste), sum(x["var"] for x in reste)
        rs = [x["var"] / x["theo"] for x in reste if x["theo"] > 0]
        dg = [x for x in reste if "day_dg_on" in str(x.get("tm"))]
        tdg = sum(x["theo"] for x in dg)
        out.append((h, k, len(ex), sum(x["var"] for x in ex), round(100 * v / t, 1) if t else None,
                    statistics.median(rs) if rs else None, round(100 * sum(x["var"] for x in dg) / tdg, 1) if tdg else None))
    return out


def analyser(sites: list[dict]) -> dict:
    """sites : [{"site", "theo", "var", "validees", "doublons"}] (sites cohérents) → ratios globaux et classement de l'excédent."""
    st = sum(s["theo"] for s in sites)
    sv = sum(s["var"] for s in sites)
    sval = sum(s["validees"] for s in sites)
    sdbl = sum(s["doublons"] for s in sites)
    exc = [s for s in sites if s["var"] > s["theo"]]
    classe = {}
    for s in exc:
        e = s["var"] - s["theo"]
        if s["theo"] <= 0:
            classe[s["site"]] = THEO_ZERO
        elif s["validees"] <= 0:
            classe[s["site"]] = AUTRE
        elif e <= s["validees"] + 1e-6:
            classe[s["site"]] = VALIDEES
        else:
            classe[s["site"]] = PARTIEL
    pct = lambda v: round(100 * v / st, 1) if st else None  # noqa: E731
    return {
        "sites": len(sites), "theo": st, "var": sv, "pct": pct(sv),
        "pct_sans_doublons": pct(sv - sdbl), "pct_sans_validees": pct(sv - sval),
        "validees_l": sval, "doublons_l": sdbl,
        "excedent_l": sum(s["var"] - s["theo"] for s in exc), "sites_excedent": len(exc),
        "excedent_couvert_validees_l": sum(min(s["var"] - s["theo"], s["validees"]) for s in exc),
        "classe": classe,
        "mediane": statistics.median(rs) if (rs := [s["var"] / s["theo"] for s in sites if s["theo"] > 0]) else None,
    }


class Command(BaseCommand):
    help = "Diagnostic lecture seule : d'où vient l'excédent de la variation de stock sur la conso théorique."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM (défaut 2026-11)")
        parser.add_argument("--jours-doublon", type=int, default=5, help="Fenêtre (± jours) d'un doublon probable (défaut 5)")
        parser.add_argument("--top", type=int, default=30, help="Nombre de sites détaillés (défaut 30)")

    def handle(self, *args, **o):
        from fuel_tracking.views_comparison import _cached_build

        try:
            y, m = (int(x) for x in o["mois"].split("-"))
            a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        except ValueError as exc:
            raise CommandError("--mois attendu au format AAAA-MM") from exc
        rows = _cached_build(a, b, {"date_debut": a.isoformat(), "date_fin": b.isoformat()})["rows"]
        S.enrich(rows, fetch=True)   # même calcul que l'écran (lectures seules)
        # doublons probables : entrées recalculées (base de données seulement) avec l'option, sur une copie
        copie = copy.deepcopy(rows)
        with override_settings(FUEL_ENOC_VALIDEES_DOUBLON_JOURS=o["jours_doublon"]):
            S.ravitaillement(copie)
        dbl = {r["site_id"]: (r.get("ravitaillement") or {}) for r in copie}

        sites, par = [], {}
        for r in rows:
            av = r.get("analyse_variation") or {}
            t, v = av.get("conso_theorique_retenue_l"), av.get("variation_l")
            if t is None or v is None or float(v) < 0:
                continue
            rv = r.get("ravitaillement") or {}
            d = dbl.get(r["site_id"]) or {}
            src = lambda b: (b.get("source") or "n.d.").split(" (")[0]  # noqa: E731
            e = r.get("estimation_theorique") or {}
            s = {"site": r["site_id"], "theo": float(t), "var": float(v), "validees": float(rv.get("dont_validees_non_cloturees_l") or 0),
                 "sources": f"{src(r.get('stock_initial_sources') or {})} → {src(r.get('stock_final_sources') or {})}",
                 "tm": e.get("tm_source") or "n.d.",
                 "tm_h": float(e["tm_retenu_h"]) if e.get("tm_retenu_h") is not None else None,
                 "doublons": float(d.get("validees_doublons_ecartees_l") or 0), "refs": d.get("validees_doublons_refs") or []}
            sites.append(s)
            par[r["site_id"]] = r
        x = analyser(sites)
        f = lambda v: f"{v:,.0f}".replace(",", " ")  # noqa: E731
        print(f"Mois {a:%m/%Y} — sites cohérents (variation ≥ 0 et conso théorique connue) : {x['sites']}")
        print(f"  Σ théorique {f(x['theo'])} L | Σ variation {f(x['var'])} L | variation = {x['pct']} % de la théorie "
              f"| ratio médian {x['mediane']:.2f}" if x["mediane"] is not None else "  aucun site cohérent")
        print(f"\nEntrées venant de tickets validés jamais clôturés : {f(x['validees_l'])} L "
              f"(dont doublons probables à ±{o['jours_doublon']} j d'une livraison clôturée : {f(x['doublons_l'])} L)")
        print(f"  Variation / théorique sans les doublons probables      : {x['pct_sans_doublons']} %")
        print(f"  Variation / théorique sans AUCUN ticket validé         : {x['pct_sans_validees']} %")
        print(f"\nExcédent (variation − théorique) : {f(x['excedent_l'])} L sur {x['sites_excedent']} sites, "
              f"dont {f(x['excedent_couvert_validees_l'])} L couverts par des tickets validés non clôturés")
        print("  Sites en excédent, par cause probable :")
        for c, n in Counter(x["classe"].values()).most_common():
            print(f"    {n:5d}  {c}")

        for titre, cle in (("Par couple de sources du stock (début → fin)", "sources"), ("Par source du temps de marche GE", "tm")):
            print(f"\n{titre} :")
            print(f"    {'sites':>5}  {'Σ théo':>8}  {'Σ var':>8}  {'var/théo':>8}  {'médiane':>7}  valeur")
            for k, nb, t, v, p, md in ventiler(sites, cle):
                print(f"    {nb:5d}  {f(t):>8}  {f(v):>8}  {(str(p) + ' %') if p is not None else 'n.d.':>8}  "
                      f"{f'{md:.2f}' if md is not None else 'n.d.':>7}  {k}")

        print(f"\nSimulation (lecture seule) : sites « baisse sans marche GE » mis à part (temps de marche ≤ N h, compteur visible, "
              f"baisse ≥ {BAISSE_MIN_L} L et ≥ k × la théorique) :")
        print(f"    {'≤ h':>4} {'k':>3}  {'écartés':>7}  {'var écartée':>11}  {'var/théo restant':>16}  {'médiane':>7}  day_dg_on restant")
        for h, k, n, ve, p, md, pdg in simuler_baisses(sites):
            print(f"    {h:>4} {k:>3}  {n:>7}  {f(ve) + ' L':>11}  {(str(p) + ' %') if p is not None else 'n.d.':>16}  "
                  f"{f'{md:.2f}' if md is not None else 'n.d.':>7}  {(str(pdg) + ' %') if pdg is not None else 'n.d.'}")
        sv = sum(x["validees"] - x["doublons"] for x in sites if not baisse_sans_marche(x, 24, 3))
        reste = [x for x in sites if not baisse_sans_marche(x, 24, 3)]
        tr = sum(x["theo"] for x in reste)
        if tr:
            print(f"    Seuil 24 h / ×3 ET sans les doublons probables : "
                  f"{round(100 * (sum(x['var'] for x in reste) - sum(x['doublons'] for x in reste)) / tr, 1)} % ; "
                  f"et sans aucun ticket validé : {round(100 * (sum(x['var'] for x in reste) - sum(x['validees'] for x in reste)) / tr, 1)} %"
                  f" (tickets validés restants hors doublons : {f(sv)} L)")

        def detail(s):
            r = par[s["site"]]
            ini, fin = r.get("stock_initial_sources") or {}, r.get("stock_final_sources") or {}
            rv, e = r.get("ravitaillement") or {}, r.get("estimation_theorique") or {}
            entrees = sum(float(rv.get(k) or 0) for k in ("eydon_l", "carte_total_l", "ajout_l")) - float(rv.get("retrait_l") or 0)
            n = lambda v: "n.d." if v is None else f(float(v))  # noqa: E731
            ratio = f"{s['var'] / s['theo']:.1f}×" if s["theo"] > 0 else "théo 0"
            return (f"{s['site']:10s} théo {n(s['theo']):>6} | var {n(s['var']):>6} ({ratio}) | "
                    f"ini {n(ini.get('retenue_l'))} ({(ini.get('source') or 'n.d.')[:22]}) → fin {n(fin.get('retenue_l'))} "
                    f"({(fin.get('source') or 'n.d.')[:22]}) | entrées {f(entrees)} dont validées {f(s['validees'])}"
                    f"{' — doublon ? ' + ', '.join(s['refs']) if s['refs'] else ''} | théo : {e.get('conso_retenue_source') or 'n.d.'}, "
                    f"{n(e.get('tm_retenu_h'))} h ({e.get('tm_source') or 'source n.d.'}) × CPH "
                    f"{e.get('cph_l_h') if e.get('cph_l_h') is not None else 'n.d.'} L/h"
                    + (f" | visibilité : {vis}" if (vis := ", ".join(f"{k[3:-15]} {v:g} %" for k, v in e.items()
                                                                    if k.endswith("_visibilite_pct") and v is not None)) else ""))

        top = sorted((s for s in sites if s["var"] > s["theo"]), key=lambda s: s["theo"] - s["var"])[:o["top"]]
        for c in (VALIDEES, PARTIEL, THEO_ZERO, AUTRE):
            lst = [s for s in top if x["classe"].get(s["site"]) == c]
            if lst:
                print(f"\n  {c} — sites qui pèsent le plus :")
                for s in lst:
                    print("    " + detail(s))
        print("\nRien n'a été modifié.")

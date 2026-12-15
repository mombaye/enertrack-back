"""Comparaison LECTURE SEULE de la « Variation de stock » de deux mois (ex. octobre, mois avec fichier de clôture, et novembre,
mois sans clôture) : d'où vient l'écart entre variation de stock et conso théorique.

Refait le calcul de l'écran (mêmes fonctions que Suivi Carburant > Consommations, réglages du serveur) pour chaque mois, puis :
  1. synthèse par mois (sites calculables, Σ théorique, Σ variation, ratio, intervalle entre relevés) ;
  2. décomposition de la variation (stock initial + entrées − sorties − stock final) ;
  3. ratio selon la source des stocks de début et de fin ;
  4. sites calculables les DEUX mois : ce qui a changé d'un mois à l'autre (stocks, entrées, théorique) ;
  5. entrées ENOC de tous les sites du tableau (hors périmètre calculable) ;
  6. sites dont le ratio a le plus baissé.
Rien n'est écrit (ni base, ni Snowflake, ni ENOC).

    python manage.py comparer_variation_mois --mois 2026-10,2026-11
"""
import calendar
import copy
import gc
import statistics
from collections import Counter, defaultdict
from datetime import date

from django.core.management.base import BaseCommand, CommandError

from fuel_tracking.services import stock_initial_sources as S

ENTREES = ("eydon_l", "carte_total_l", "ajout_l")


def _f(v):
    return None if v is None else float(v)


def _l(v):
    return "n.d." if v is None else f"{v:,.0f} L".replace(",", " ")


def _pct(a, b):
    return f"{100 * a / b:.0f} %" if b else "—"


def _src(s):
    s = s or "n.d."
    return (s.replace("Sociétés de gardiennage (cm converti, estimé avec réserve)", "Gardiennage (cm estimé)")
             .replace("Sociétés de gardiennage", "Gardiennage").replace("Fuel Sensor FMS (Snowflake)", "Fuel Sensor")[:34])


def extraire(mois: str) -> tuple[date, dict]:
    from fuel_tracking.views_comparison import _cached_build

    try:
        y, m = (int(x) for x in mois.split("-"))
        a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
    except ValueError as exc:
        raise CommandError("--mois attendu au format AAAA-MM,AAAA-MM") from exc
    rows = copy.deepcopy(_cached_build(a, b, {"date_debut": a.isoformat(), "date_fin": b.isoformat()})["rows"])
    S.enrich(rows, fetch=True)
    out = {}
    for r in rows:
        i, f = r.get("stock_initial_sources") or {}, r.get("stock_final_sources") or {}
        rv, av = r.get("ravitaillement") or {}, r.get("analyse_variation") or {}
        out[r["site_id"]] = {
            "ini": _f(i.get("retenue_l")), "ini_src": i.get("source"), "ini_date": i.get("date"),
            "fin": _f(f.get("retenue_l")), "fin_src": f.get("source"), "fin_date": f.get("date"),
            "entrees": sum(_f(rv.get(k)) or 0 for k in ENTREES) if rv.get("source") == "ENOC" else None,
            "sorties": sum(_f(rv.get(k)) or 0 for k in ("retrait_l", *S.RAV_PERTES_CALCUL)) if rv.get("source") == "ENOC" else None,
            "var": _f(av.get("variation_l")), "theo": _f(av.get("conso_theorique_retenue_l")), "jours": S._interval_days(r),
            "motif": av.get("variation_motif"),
        }
    del rows
    gc.collect()
    return a, out


class Command(BaseCommand):
    help = "Compare la variation de stock de deux mois (lecture seule) pour expliquer l'écart avec la conso théorique."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-10,2026-11", help="Deux mois AAAA-MM séparés par une virgule")
        parser.add_argument("--top", type=int, default=15, help="Nombre de sites listés en section 6")

    def handle(self, *args, **o):
        ms = [x.strip() for x in o["mois"].split(",") if x.strip()]
        if len(ms) != 2:
            raise CommandError("--mois attend deux mois, ex. 2026-10,2026-11")
        data = []
        for m in ms:
            data.append(extraire(m))
            print(f"(mois {m} calculé : {len(data[-1][1])} sites au tableau)", flush=True)
        (a1, d1), (a2, d2) = data
        n1, n2 = f"{a1:%m/%Y}", f"{a2:%m/%Y}"
        ok = lambda d: {s: x for s, x in d.items() if x["var"] is not None and x["theo"] is not None}  # noqa: E731
        c1, c2 = ok(d1), ok(d2)

        print(f"\nCOMPARAISON DE LA VARIATION DE STOCK — {n1} / {n2} (règles actuelles du serveur)")
        print("\n1. Synthèse (sites avec variation ET conso théorique)")
        print(f"   {'':44}{n1:>14}{n2:>14}")
        for lib, fn in (
            ("sites au tableau", lambda d, c: len(d)),
            ("sites calculables", lambda d, c: len(c)),
            ("Σ conso théorique", lambda d, c: _l(sum(x["theo"] for x in c.values()))),
            ("Σ variation de stock", lambda d, c: _l(sum(x["var"] for x in c.values()))),
            ("variation / théorique", lambda d, c: _pct(sum(x["var"] for x in c.values()), sum(x["theo"] for x in c.values()))),
            ("variations négatives", lambda d, c: sum(1 for x in c.values() if x["var"] < 0)),
            ("ratio médian par site (hors négatives)", lambda d, c: (f"{statistics.median([x['var'] / x['theo'] for x in c.values() if x['var'] >= 0 and x['theo'] > 0]):.2f}"
                                                         if any(x["var"] >= 0 and x["theo"] > 0 for x in c.values()) else "—")),
            ("intervalle médian entre relevés (j)", lambda d, c: (statistics.median([x["jours"] for x in c.values() if x["jours"] is not None])
                                                       if any(x["jours"] is not None for x in c.values()) else "—")),
            ("théorique moyen par site et par jour", lambda d, c: (f"{sum(x['theo'] for x in c.values()) / max(1, sum(x['jours'] or 0 for x in c.values())):.1f} L"
                                                        if c else "—")),
            ("variation moyenne par site et par jour", lambda d, c: (f"{sum(x['var'] for x in c.values()) / max(1, sum(x['jours'] or 0 for x in c.values())):.1f} L"
                                                          if c else "—")),
        ):
            print(f"   {lib:44}{str(fn(d1, c1)):>14}{str(fn(d2, c2)):>14}")

        print("\n2. Décomposition de la variation (sites calculables) : stock initial + entrées − sorties − stock final")
        print(f"   {'':44}{n1:>14}{n2:>14}")
        for lib, k in (("Σ stock initial", "ini"), ("Σ entrées (EYDON + Carte Total + ajout)", "entrees"),
                       ("Σ sorties (retrait, volé, vidangé)", "sorties"), ("Σ stock final", "fin")):
            print(f"   {lib:44}{_l(sum(x[k] or 0 for x in c1.values())):>14}{_l(sum(x[k] or 0 for x in c2.values())):>14}")
        for lib, fn in (("stock initial moyen par site", lambda c: sum(x["ini"] for x in c.values()) / len(c)),
                        ("stock final moyen par site", lambda c: sum(x["fin"] for x in c.values()) / len(c)),
                        ("entrées moyennes par site", lambda c: sum(x["entrees"] or 0 for x in c.values()) / len(c))):
            print(f"   {lib:44}{(_l(fn(c1)) if c1 else '—'):>14}{(_l(fn(c2)) if c2 else '—'):>14}")
        for n, c in ((n1, c1), (n2, c2)):
            sans = sum(1 for x in c.values() if not x["entrees"])
            print(f"   {n} : {sans} site(s) calculable(s) sans aucune entrée ENOC sur la période")

        print("\n3. Ratio variation / théorique selon la source des stocks (sites calculables)")
        for n, c in ((n1, c1), (n2, c2)):
            g = defaultdict(list)
            for x in c.values():
                g[(_src(x["ini_src"]), _src(x["fin_src"]))].append(x)
            print(f"   {n} — début → fin : sites | Σ théorique | Σ variation | ratio | négatives")
            for (si, sf), xs in sorted(g.items(), key=lambda kv: -len(kv[1]))[:10]:
                st, sv = sum(x["theo"] for x in xs), sum(x["var"] for x in xs)
                print(f"      {si:>24} → {sf:<24} {len(xs):4d} | {_l(st):>9} | {_l(sv):>9} | {_pct(sv, st):>5} | "
                      f"{sum(1 for x in xs if x['var'] < 0)}")

        commun = sorted(set(c1) & set(c2))
        print(f"\n4. Sites calculables les deux mois : {len(commun)}")
        if commun:
            print(f"   {'':44}{n1:>14}{n2:>14}{'écart':>12}")
            for lib, k in (("Σ conso théorique", "theo"), ("Σ variation", "var"), ("Σ stock initial", "ini"),
                           ("Σ entrées", "entrees"), ("Σ sorties", "sorties"), ("Σ stock final", "fin")):
                v1, v2 = sum(c1[s][k] or 0 for s in commun), sum(c2[s][k] or 0 for s in commun)
                print(f"   {lib:44}{_l(v1):>14}{_l(v2):>14}{_l(v2 - v1):>12}")
            v1, t1 = sum(c1[s]["var"] for s in commun), sum(c1[s]["theo"] for s in commun)
            v2, t2 = sum(c2[s]["var"] for s in commun), sum(c2[s]["theo"] for s in commun)
            print(f"   variation / théorique : {n1} {_pct(v1, t1)} → {n2} {_pct(v2, t2)}")
            meme = sum(1 for s in commun if c1[s]["fin"] is not None and c2[s]["ini"] is not None and abs(c1[s]["fin"] - c2[s]["ini"]) < 1)
            print(f"   continuité : stock final {n1} = stock initial {n2} sur {meme} / {len(commun)} sites")
            chg = Counter((_src(c1[s]["fin_src"]), _src(c2[s]["fin_src"])) for s in commun)
            print("   source du stock de fin, mois 1 → mois 2 :")
            for (x, y), k in chg.most_common(6):
                print(f"      {k:4d}  {x} → {y}")

        print("\n5. Entrées ENOC de TOUS les sites du tableau (EYDON + Carte Total + ajout, période de chaque site)")
        for n, d in ((n1, d1), (n2, d2)):
            e = [x["entrees"] for x in d.values() if x["entrees"] is not None]
            print(f"   {n} : {_l(sum(e))} sur {sum(1 for v in e if v)} site(s) livré(s) ({len(e)} site(s) avec mouvements ENOC lus)")
        print("   Non calculables, principales raisons :")
        for n, d in ((n1, d1), (n2, d2)):
            for mt, k in Counter(((x["motif"] or "conso théorique n.d.").split(" (")[0][:70])
                                 for x in d.values() if x["var"] is None or x["theo"] is None).most_common(3):
                print(f"      {n}  {k:5d}  {mt}")

        if commun:
            print(f"\n6. Sites calculables les deux mois dont le ratio variation / théorique a le plus baissé (top {o['top']})")
            print("   site       | " + f"{n1}: théo / var / début → fin (sources)".ljust(66) + f"| {n2}: théo / var / début → fin (sources)")
            r = lambda x: x["var"] / x["theo"] if x["theo"] else 0  # noqa: E731
            for s in sorted(commun, key=lambda s: r(c2[s]) - r(c1[s]))[:o["top"]]:
                p = lambda x: (f"{x['theo']:.0f} / {x['var']:.0f} / {x['ini']:.0f} → {x['fin']:.0f} "  # noqa: E731
                               f"({_src(x['ini_src'])[:12]} → {_src(x['fin_src'])[:12]})")
                print(f"   {s:10} | {p(c1[s]):65}| {p(c2[s])}")
        print("\nRien n'a été modifié.")

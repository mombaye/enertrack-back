"""Comparaison LECTURE SEULE « avant / après » : vols, pertes et écarts de stock déclarés dans ENOC (codes VOL-… / PER-…) déduits
de la variation de stock. À montrer au Fuel Manager avant d'activer FUEL_ENOC_DECLARATIONS_PERTES.

Refait le calcul de l'écran Suivi Conso du mois deux fois, sur les mêmes données : règle à 0, puis à 1 (override_settings, le temps
du calcul). Rien n'est écrit dans la base, ENOC ou Snowflake. Les déclarations viennent du registre : lancer d'abord
sync_declarations_pertes_enoc.

Rapide : comme l'écran, les valeurs Snowflake viennent du cache déjà rempli par les tâches de fond (seuls les relevés de gardien ENOC
manquants sont relus). Les valeurs absentes du cache sont signalées ; --snowflake les relit (plusieurs minutes).

    python manage.py comparer_declarations_pertes_enoc --mois 2026-11
    python manage.py comparer_declarations_pertes_enoc --mois 2026-11 --csv data_imports/pertes_enoc_novembre.csv
"""
import calendar
import copy
import csv
import os
import time
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.test import override_settings

from fuel_tracking.management.commands.comparer_releves_terrain_enoc import _l, changements, extraire, resume
from fuel_tracking.services import stock_initial_sources as S


def constat(x: dict, y: dict) -> str:
    """Effet de la déduction sur un site : écart à la conso théorique avant → après."""
    a, b = x.get("ecart_l"), y.get("ecart_l")
    if a is None or b is None:
        return "n.d."
    if (y.get("var_l") or 0) < 0:
        return "variation NÉGATIVE après"
    return "se rapproche" if abs(b) < abs(a) else "s'éloigne" if abs(b) > abs(a) else "identique"


class Command(BaseCommand):
    help = "Avant / après de la déduction des pertes déclarées dans ENOC (aucune écriture en base)."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM (défaut 2026-11)")
        parser.add_argument("--exemples", type=int, default=60, help="Lignes affichées par liste")
        parser.add_argument("--csv", default=None, help="Chemin d'un CSV avec toutes les déclarations et les sites")

        parser.add_argument("--snowflake", action="store_true", help="Relire aussi dans Snowflake les valeurs absentes du cache (lent)")

    def handle(self, *args, **o):
        from fuel_tracking.views_comparison import _cached_build

        try:
            y, m = (int(v) for v in o["mois"].split("-"))
            a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        except ValueError as exc:
            raise CommandError("--mois attendu au format AAAA-MM") from exc
        w = self.stdout.write
        base = _cached_build(a, b, {"date_debut": a.isoformat(), "date_fin": b.isoformat()})["rows"]
        w(f"AVANT / APRÈS — pertes déclarées dans ENOC — {a:%m/%Y} — {len(base)} sites du tableau")
        t0 = time.monotonic()
        paires = S.row_pairs(base)
        S._guard_readings(paires, True)   # relevés de gardien ENOC : ils entrent dans les stocks
        manque = set() if o["snowflake"] else {s for s, _ in S.missing_pairs(paires)}
        res, decl = {}, {}
        for nom, actif in (("avant", False), ("apres", True)):
            rows = copy.deepcopy(base)
            with override_settings(FUEL_ENOC_DECLARATIONS_PERTES=actif):
                err = S.enrich(rows, fetch=o["snowflake"])   # mêmes fonctions que l'écran, lectures seules
            w(f"  Calcul « {nom} » terminé ({time.monotonic() - t0:.0f} s)")
            res[nom] = extraire(rows)
            if actif:
                decl = {r["site_id"]: r["ravitaillement"]["declarations_enoc"] for r in rows
                        if (r.get("ravitaillement") or {}).get("declarations_enoc")}
            del rows
        if err:
            w(f"  Avertissement des sources : {err}")
        av, ap = res["avant"], res["apres"]
        lignes = [(sid, x, d["comptees"]) for sid, d in sorted(decl.items()) for x in d["lignes"]]
        if manque:   # sans ce taux, le niveau Fuel Sensor n'est pas retenu : stock d'une autre source, ou n.d.
            w(f"  ATTENTION : fiabilité du Fuel Sensor pas encore lue pour {len(manque)} site(s), dont {len(manque & set(decl))} avec une déclaration : "
              "leur stock peut encore changer. Relancer quand l'écran Suivi Conso du mois a fini de se charger.")
        etat = lambda x, mois_ok: ("comptée" if x["compte"] and mois_ok else x["motif"]  # noqa: E731
                                   or "non comptée : pertes de ce mois lues dans le fichier de clôture, ou site sans relevé")
        w(f"\nDéclarations du mois : {len(lignes)} sur {len(decl)} sites, {_l(sum(x['litres'] for _, x, _ in lignes))} L, dont comptées "
          f"{sum(x['compte'] and k for _, x, k in lignes)} ({_l(sum(x['litres'] for _, x, k in lignes if x['compte'] and k))} L)")
        for sid, x, k in lignes[: o["exemples"]]:
            w(f"  {x['code']:<20} {sid:<10} {x['nature']:<22} {_l(x['litres']):>7} L  mois {x['mois'] or 'à préciser':<10} {etat(x, k)}")
        if not lignes:
            w("  Aucune : lancer d'abord « python manage.py sync_declarations_pertes_enoc ».")

        ra, rp = resume(av), resume(ap)
        w("\n                                      AVANT        APRÈS")
        for lib, k in (("Variation calculable (sites)", "var"), ("Variation + théorique (sites)", "both"), ("  dont variations négatives", "neg")):
            w(f"  {lib:<34}{ra[k]:>8}{rp[k]:>12}   ({rp[k] - ra[k]:+d})")
        for lib, k in (("Σ variation de stock (L)", "sv"), ("Σ conso théorique (L)", "st")):
            w(f"  {lib:<34}{_l(ra[k]):>8}{_l(rp[k]):>12}")
        for lib, r in (("avant", ra), ("après", rp)):
            if r["st"]:
                w(f"  Variation = {100 * r['sv'] / r['st']:.1f} % de la conso théorique ({lib})")
        w(f"  Alertes avant : {dict(ra['alertes'])}")
        w(f"  Alertes après : {dict(rp['alertes'])}")

        ch = changements(av, ap)
        w(f"\nSites changés : {len(ch)}")
        w(f"  {'site':<10} {'pertes ENOC':>11} {'variation avant → après':>25} {'théorique':>10} {'écart avant → après':>21}  constat")
        for sid, x, z in ch[: o["exemples"]]:
            w(f"  {sid:<10} {_l((decl.get(sid) or {}).get('litres_comptes')):>11} {_l(x.get('var_l')) + ' → ' + _l(z.get('var_l')):>25} "
              f"{_l(z.get('theo_l')):>10} {_l(x.get('ecart_l')) + ' → ' + _l(z.get('ecart_l')):>21}  {constat(x, z)}")
        inattendus = [sid for sid, _, _ in ch if sid not in decl]
        w(f"  Contrôle — sites changés sans déclaration : {len(inattendus)} {'(normal : 0)' if not inattendus else ', '.join(inattendus[:20])}")
        if o["csv"]:
            from django.conf import settings

            chemin = o["csv"] if os.path.isabs(o["csv"]) else os.path.join(settings.BASE_DIR, o["csv"])
            os.makedirs(os.path.dirname(chemin) or ".", exist_ok=True)
            with open(chemin, "w", newline="", encoding="utf-8-sig") as f:
                cw = csv.writer(f, delimiter=";")
                cw.writerow(["site", "code", "nature", "litres", "mois", "etat", "auteur", "saisie_le", "commentaire", "fichier", "variation_avant_l",
                             "variation_apres_l", "conso_theorique_l", "ecart_avant_l", "ecart_apres_l", "constat"])
                for sid, x, k in lignes:
                    p, q = av.get(sid) or {}, ap.get(sid) or {}
                    cw.writerow([sid, x["code"], x["nature"], x["litres"], x["mois"] or "à préciser", etat(x, k), x["auteur"], x["saisie_le"],
                                 x["commentaire"], x["fichier"], p.get("var_l"), q.get("var_l"), q.get("theo_l"), p.get("ecart_l"), q.get("ecart_l"),
                                 constat(p, q)])
            w(f"\nCSV écrit : {chemin} ({len(lignes)} déclarations)")
        w("\nRien n'a été modifié (lecture seule).")

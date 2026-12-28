"""Comparaison LECTURE SEULE « avant / après » : vols, pertes et écarts de stock déclarés dans ENOC (codes VOL-… / PER-…) déduits
de la variation de stock (FUEL_ENOC_DECLARATIONS_PERTES, activé le 28/12/2026 sur décision du Fuel Manager).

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
from collections import Counter
from datetime import date

from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError
from django.test import override_settings

from fuel_tracking.management.commands.comparer_releves_terrain_enoc import _l, changements, extraire, resume
from fuel_tracking.services import declarations_pertes_enoc as DP
from fuel_tracking.services import stock_initial_sources as S


def _jj(iso) -> str:
    return f"{str(iso)[8:10]}/{str(iso)[5:7]}" if iso else "?"


def constat(x: dict, y: dict) -> str:
    """Effet de la déduction sur un site : écart à la conso théorique avant → après."""
    a, b = x.get("ecart_l"), y.get("ecart_l")
    if a is None or b is None:
        return "n.d."
    if (y.get("var_l") or 0) < 0:
        return "variation NÉGATIVE après"
    return "se rapproche" if abs(b) < abs(a) else "s'éloigne" if abs(b) > abs(a) else "identique"


def hors_tableau(vus: set, sites: set, a: date, b: date) -> list:
    """[(raison, nombre, litres, codes)] des déclarations ENOC du registre qui ne sont PAS dans le tableau du mois."""
    from fuel_tracking.models import FuelMovement as MV

    out: dict = {}
    for m in MV.objects.filter(source_type="ENOC", source_event_id__startswith=DP.PREFIXE).order_by("source_event_id"):
        if m.ticket_reference in vus:
            continue
        j = m.movement_datetime.date() if m.movement_datetime else None
        raison = ("annulée ou rejetée" if m.status == "REJECTED" else "mois à préciser" if j is None
                  else f"autre mois : {j:%m/%Y}" if not a <= j <= b
                  else "site absent du tableau du mois" if m.site_id not in sites
                  else "vol hors des dates de relevé du site")
        x = out.setdefault(raison, [0, 0.0, []])
        x[0] += 1
        x[1] += float(m.quantity_l or 0)
        x[2].append(f"{m.ticket_reference} ({m.site_id}{f', {j:%d/%m}' if j and m.movement_type == 'THEFT' else ''})")
    return [(k, *v) for k, v in sorted(out.items())]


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
        if o["snowflake"]:   # un échec récent reste 10 min en cache : on relit aussi ces valeurs
            cache.delete_many([S._pkey(S.PREFIX_FIAB, *pr) for pr, v in S._cached(S.PREFIX_FIAB, paires)[0].items() if v.get("_err")])
            S._fms_reliabilities(paires, True)
        lues, absentes = S._cached(S.PREFIX_FIAB, paires)
        manque = {s for s, _ in absentes} | {s for (s, _), v in lues.items() if v.get("_err")}   # pas encore lue, ou lecture en échec
        res, decl, dates = {}, {}, {}
        for nom, actif in (("avant", False), ("apres", True)):
            rows = copy.deepcopy(base)
            with override_settings(FUEL_ENOC_DECLARATIONS_PERTES=actif):
                err = S.enrich(rows, fetch=o["snowflake"])   # mêmes fonctions que l'écran, lectures seules
            w(f"  Calcul « {nom} » terminé ({time.monotonic() - t0:.0f} s)")
            res[nom] = extraire(rows)
            if actif:
                decl = {r["site_id"]: r["ravitaillement"]["declarations_enoc"] for r in rows
                        if (r.get("ravitaillement") or {}).get("declarations_enoc")}
                dates = {r["site_id"]: (r["ravitaillement"].get("debut"), r["ravitaillement"].get("fin")) for r in rows if r.get("ravitaillement")}
            del rows
        if err:
            w(f"  Avertissement des sources : {err}")
        av, ap = res["avant"], res["apres"]
        lignes = [(sid, x, d["comptees"]) for sid, d in sorted(decl.items()) for x in d["lignes"]]
        if manque:   # sans ce taux, le niveau Fuel Sensor n'est pas retenu : stock d'une autre source, ou n.d.
            w(f"  ATTENTION, CHIFFRES PROVISOIRES : fiabilité du Fuel Sensor non lue (pas encore, ou échec Snowflake) pour {len(manque)} site(s), dont {len(manque & set(decl))} avec une déclaration : "
              "leur stock peut encore changer. Relancer quand l'écran Suivi Conso du mois a fini de se charger.")
        etat = lambda x, mois_ok: ("comptée" if x["compte"] and mois_ok else x["motif"]  # noqa: E731
                                   or "non comptée : pertes de ce mois lues dans le fichier de clôture, ou site sans relevé")
        w(f"\nDéclarations du mois : {len(lignes)} sur {len(decl)} sites, {_l(sum(x['litres'] for _, x, _ in lignes))} L, dont comptées "
          f"{sum(x['compte'] and k for _, x, k in lignes)} ({_l(sum(x['litres'] for _, x, k in lignes if x['compte'] and k))} L)")
        for sid, x, k in lignes[: o["exemples"]]:
            w(f"  {x['code']:<20} {sid:<10} {x['nature']:<22} {_l(x['litres']):>7} L  "
              + (f"vol du {x['jour'][8:]}/{x['jour'][5:7]}, relevés du {_jj(dates.get(sid, (None,) * 2)[0])} au {_jj(dates.get(sid, (None,) * 2)[1])}"
                 if x["jour"] else f"mois {x['mois'] or 'à préciser'}") + f"  {etat(x, k)}")
        suivant = [(sid, x) for sid, x, k in lignes if x["jour"] and x["jour"] > b.isoformat()]
        if suivant:
            w(f"  À CONFIRMER : {len(suivant)} vol(s) détecté(s) après le {b:%d/%m} ({_l(sum(x['litres'] for _, x in suivant))} L), comptés ici car le "
              "relevé final du site est postérieur (même règle que les livraisons ; ils ne seront pas recomptés le mois suivant).")
        reste = hors_tableau({x["code"] for _, x, _ in lignes}, {r["site_id"] for r in base}, a, b)
        w(f"\nDéclarations du registre absentes de ce tableau : {sum(n for _, n, _, _ in reste)}")
        for raison, n, litres, codes in reste:
            w(f"  {raison} : {n} ({_l(litres)} L) — {', '.join(codes[:6])}{' …' if n > 6 else ''}")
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
        avis = Counter(constat(x, z) for _, x, z in ch)
        litres = Counter()
        for sid, x, z in ch:
            litres[constat(x, z)] += (decl.get(sid) or {}).get("litres_comptes") or 0
        w("  Bilan des sites : " + " ; ".join(f"{k} : {n} ({_l(litres[k])} L)" for k, n in avis.most_common()))
        surs = [(abs(x["ecart_l"]), abs(z["ecart_l"])) for _, x, z in ch if x.get("ecart_l") is not None and z.get("ecart_l") is not None]
        w(f"  Écarts à la théorie, sans compensation entre sites : {_l(sum(s for s, _ in surs))} L → {_l(sum(s for _, s in surs))} L")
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

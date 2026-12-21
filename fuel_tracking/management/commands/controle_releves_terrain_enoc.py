"""Contrôle LECTURE SEULE : les « Relevés de terrain » saisis dans ENOC (Fuel & GE › Nouvelle demande › Relevé de terrain,
codes REL-AAAAMMJJ-NNNN, collection MongoDB `fuel_declarations`) sont-ils pris par le Suivi Conso d'eGrid ?

Compare, site par site, chaque relevé de terrain du mois avec le stock final retenu par le bilan du mois (FuelStockBalance :
valeur, date, source). Aucune écriture (Mongo : find seulement ; base : lecture seulement).

    python manage.py controle_releves_terrain_enoc --mois 2026-11
    python manage.py controle_releves_terrain_enoc --mois 2026-11 BKL_1012 DBL_0376     # + détail de ces sites
"""
import calendar
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

TOL_L = 1.0  # écart en litres sous lequel le stock retenu est jugé identique au relevé


def _n(v):
    if v is None or v == "":
        return None
    try:
        return float(Decimal(str(v)))
    except Exception:
        return None


def _d(v):
    """Jour d'une valeur Mongo (datetime ou texte AAAA-MM-JJ / ISO)."""
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v).strip()[:10])
    except ValueError:
        return None


def lire_releves(db, a, b):
    """Relevés de terrain non annulés dont la date de relevé est dans [a, b], par site, triés par date."""
    out = defaultdict(list)
    for doc in db.fuel_declarations.find({"type": "releve_terrain", "status": {"$ne": "cancelled"}}):
        j = _d(doc.get("date_releve"))
        if j is None or not (a <= j <= b):
            continue
        sid = str(doc.get("site_id") or "").strip().upper()
        if not sid:
            continue
        out[sid].append({"code": doc.get("code"), "date": j, "litres": _n(doc.get("level_liters")), "cm": _n(doc.get("level_cm")),
                         "compteur_h": _n(doc.get("hour_meter")), "statut": doc.get("status"), "source": doc.get("source"),
                         "fichier": doc.get("import_file"), "saisi_le": doc.get("submitted_at")})
    for v in out.values():
        v.sort(key=lambda r: (r["date"], str(r["saisi_le"] or "")))
    return dict(out)


def bilans_du_mois(a, b):
    """Dernier bilan calculé par site dont la période se termine dans le mois : {site: {stock_final_l, date, source}}."""
    from fuel_tracking.models import FuelStockBalance as B

    res = {}
    qs = (B.objects.filter(observation_end__date__gte=a, observation_end__date__lte=b, observation_start__date__lte=a)
          .order_by("site_id", "-calculated_at")
          .values("site_id", "stock_final_l", "date_stock_final", "source_stock_final", "calculated_at"))
    for x in qs:
        sid = str(x["site_id"]).upper()
        if sid not in res:
            dt = x["date_stock_final"]
            res[sid] = {"litres": _n(x["stock_final_l"]), "date": timezone.localtime(dt).date() if dt else None,
                        "source": x["source_stock_final"], "calcule_le": x["calculated_at"]}
    return res


def classer(releves, bilans):
    """Pour chaque site ayant un relevé de terrain : catégorie + relevé de référence (le plus tardif du mois)."""
    lignes = []
    for sid, rs in sorted(releves.items()):
        r = rs[-1]
        bl = bilans.get(sid)
        if bl is None:
            cat = "SANS_BILAN"
        elif bl["litres"] is None:
            cat = "STOCK_FINAL_ND"  # le relevé de terrain comblerait un trou
        elif r["litres"] is None:
            cat = "RELEVE_EN_CM"  # relevé en cm seulement : conversion par barème nécessaire
        elif bl["date"] == r["date"] and abs(bl["litres"] - r["litres"]) <= TOL_L:
            cat = "IDENTIQUE"
        elif bl["date"] == r["date"]:
            cat = "MEME_JOUR_VALEUR_DIFFERENTE"
        else:
            cat = "AUTRE_DATE"
        lignes.append({"site": sid, "releve": r, "nb_releves": len(rs), "bilan": bl, "cat": cat})
    return lignes


LIBELLES = {
    "STOCK_FINAL_ND": "stock final n.d. dans le bilan — le relevé de terrain comblerait le trou",
    "AUTRE_DATE": "stock final pris à une autre date que le relevé de terrain",
    "MEME_JOUR_VALEUR_DIFFERENTE": "même jour, valeur différente (autre source retenue)",
    "IDENTIQUE": "même jour et même valeur (±1 L) — coïncidence d'une autre source",
    "RELEVE_EN_CM": "relevé en cm sans litres — barème de cuve nécessaire",
    "SANS_BILAN": "aucun bilan du mois pour ce site",
}


class Command(BaseCommand):
    help = "Contrôle lecture seule : relevés de terrain ENOC (fuel_declarations) vs stock final du Suivi Conso."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM de la date de relevé")
        parser.add_argument("sites", nargs="*", help="Sites à détailler")
        parser.add_argument("--exemples", type=int, default=8, help="Exemples affichés par catégorie")

    def handle(self, *args, **o):
        from django.conf import settings

        from fuel_tracking.services.enoc_mongo_service import _connect

        try:
            y, m = (int(x) for x in o["mois"].split("-"))
            a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        except ValueError as exc:
            raise CommandError("--mois attendu au format AAAA-MM") from exc
        w = self.stdout.write
        w(f"RELEVÉS DE TERRAIN ENOC vs SUIVI CONSO — relevés datés de {a:%m/%Y} (contrôle du {timezone.localtime():%d/%m/%Y %H:%M})")

        client = _connect()
        try:
            releves = lire_releves(client[settings.ENOC_MONGO_DB_NAME], a, b)
        finally:
            client.close()
        tous = [r for rs in releves.values() for r in rs]
        w(f"\n1. ENOC — collection fuel_declarations, type releve_terrain, non annulés")
        w(f"   {len(tous)} relevés sur {len(releves)} sites"
          f" · en litres : {sum(r['litres'] is not None for r in tous)}"
          f" · en cm seulement : {sum(r['litres'] is None and r['cm'] is not None for r in tous)}"
          f" · avec compteur horaire : {sum(r['compteur_h'] is not None for r in tous)}"
          f" · à 0 L : {sum(r['litres'] == 0 for r in tous)}")
        w(f"   statuts : {dict(Counter(r['statut'] for r in tous))} · origine : {dict(Counter(r['source'] for r in tous))}")
        jours = Counter(r["date"] for r in tous)
        fin = sum(n for j, n in jours.items() if j.day >= b.day - 5)
        w(f"   dates : {fin} relevés dans les 6 derniers jours du mois ; jours les plus fréquents : "
          + ", ".join(f"{j:%d/%m} ({n})" for j, n in jours.most_common(6)))

        bilans = bilans_du_mois(a, b)
        lignes = classer(releves, bilans)
        w(f"\n2. Suivi Conso — bilans de stock du mois ({len(bilans)} sites) comparés au relevé de terrain le plus tardif du site")
        w("   Sources lues aujourd'hui par eGrid pour le stock final : Fuel Sensor FMS, ENOC refueling (fuel_requests /"
          " fuel_operations), ENOC relevés gardiens (fuel_level_readings), fichiers Loliforce / SCSS, Closing."
          " La collection fuel_declarations (relevés de terrain) n'est lue par AUCUN calcul.")
        cats = Counter(x["cat"] for x in lignes)
        for k in LIBELLES:
            if cats.get(k):
                w(f"   {cats[k]:>5}  {LIBELLES[k]}")
        src = Counter((x["bilan"] or {}).get("source") or "n.d." for x in lignes)
        w(f"   source du stock final retenu sur ces sites : {dict(src)}")

        w("\n3. Exemples")
        for k in LIBELLES:
            ex = [x for x in lignes if x["cat"] == k][: o["exemples"]]
            if not ex:
                continue
            w(f"   — {LIBELLES[k]}")
            for x in ex:
                self._ligne(x)

        if o["sites"]:
            w("\n4. Détail des sites demandés")
            par_site = {x["site"]: x for x in lignes}
            for s in o["sites"]:
                s = s.strip().upper()
                for r in releves.get(s, []):
                    w(f"   {s} relevé {r['code']} du {r['date']:%d/%m/%Y} : {r['litres']} L / {r['cm']} cm / {r['compteur_h']} h"
                      f" · {r['statut']} · {r['source']} {r['fichier'] or ''}")
                if s in par_site:
                    self._ligne(par_site[s])
                elif s not in releves:
                    w(f"   {s} : aucun relevé de terrain ENOC daté du mois")
        w("\nAucune écriture effectuée (lecture seule).")

    def _ligne(self, x):
        r, bl = x["releve"], x["bilan"] or {}
        rv = f"{r['litres']:.0f} L" if r["litres"] is not None else f"{r['cm']} cm"
        bv = f"{bl['litres']:.0f} L" if bl.get("litres") is not None else "n.d."
        bd = f"{bl['date']:%d/%m}" if bl.get("date") else "—"
        self.stdout.write(f"     {x['site']:<10} terrain {r['date']:%d/%m} {rv:>9} ({r['code']})   |   bilan {bd} {bv:>9} ({bl.get('source') or '—'})")

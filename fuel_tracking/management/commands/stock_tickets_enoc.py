"""Diagnostic LECTURE SEULE : sur combien de sites les tickets ENOC (Carte Total / Truck) donnent-ils une donnée de stock ?

Question du Fuel Manager. Lit la copie des tickets ENOC de notre base (synchro automatique, jamais ENOC directement) et applique
EXACTEMENT les règles de l'écran (refuel_readings, enoc_litres_retenables, stock_plausible) :
  1. tickets du mois : nombre, sites, statuts ;
  2. niveaux saisis dans les tickets : niveau AVANT, niveau APRÈS, et pourquoi un ticket ne donne pas de niveau ;
  3. sites avec au moins un niveau ENOC utilisable dans le mois, puis dans la fenêtre du stock de début et du stock de fin ;
  4. ce que l'écran Consommations retient réellement en « Refueling ENOC » (stock de début / de fin).
Rien n'est écrit.

    python manage.py stock_tickets_enoc --mois 2026-11 [--sans-ecran] [--liste]
"""
import calendar
import copy
import re
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from fuel_tracking.models import FuelEnocQualifiedMovement as EQ
from fuel_tracking.services import stock_initial_sources as S

CHAMPS = ("id", "site_id_resolved", "enoc_reference", "type_family", "raw_movement_type", "raw_status", "requested_at",
          "actual_operation_at", "planned_at", "approved_at", "tank_level_before_l", "tank_level_before_cm", "tank_level_after_l",
          "tank_level_after_cm", "actual_quantity_l", "approved_quantity_l", "generator_hourmeter_before_h",
          "generator_hourmeter_after_h", "field_sources", "comment")


def _aw(d: date):
    return timezone.make_aware(datetime.combine(d, time.min), timezone.get_current_timezone())


def _pct(a, b):
    return "—" if not b else f"{100 * a / b:.0f} %"


class Command(BaseCommand):
    help = "Lecture seule : sites avec une donnée de stock tirée des tickets ENOC, pour un mois."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM (défaut 2026-11)")
        parser.add_argument("--sans-ecran", action="store_true", help="Ne pas recalculer l'écran Consommations (partie 4, plus lente)")
        parser.add_argument("--liste", action="store_true", help="Lister les sites avec un niveau ENOC utilisable")
        parser.add_argument("--regles", default="", help="Options à simuler : C (cm des tickets convertis), D (plus récent utilisable), ex. C,D")

    def handle(self, *args, **o):
        from django.test import override_settings

        r = {x.strip().upper() for x in o["regles"].split(",") if x.strip()}
        cfg = {k: True for x, k in (("C", "FUEL_ENOC_CM_CONVERTI"), ("D", "FUEL_ENOC_PLUS_RECENT_VALABLE")) if x in r}
        if r:
            print(f"Simulation avec les options : {', '.join(sorted(r))} (rien n'est modifié)")
        with override_settings(**cfg):
            self._handle(**o)

    def _handle(self, **o):
        try:
            y, m = (int(x) for x in o["mois"].split("-"))
            a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        except ValueError as exc:
            raise CommandError("--mois attendu au format AAAA-MM") from exc
        wa, wb = S.end_window()
        prev_end = a - timedelta(days=1)
        fen_debut = (prev_end + timedelta(days=wa), prev_end + timedelta(days=wb))
        fen_fin = (b + timedelta(days=wa), b + timedelta(days=wb))
        lo, hi = min(a, fen_debut[0]), max(b, fen_fin[1])

        win = Q()
        for f in ("requested_at", "actual_operation_at", "planned_at", "approved_at"):
            win |= Q(**{f"{f}__gte": _aw(lo), f"{f}__lt": _aw(hi + timedelta(days=1))})
        tous = list(EQ.objects.filter(win, type_family__in=S.REFUEL_FAMILIES).values(*CHAMPS))
        jour = lambda t: timezone.localtime(t).date() if t else None  # noqa: E731
        du_mois = [t for t in tous if any(a <= (jour(t[f]) or date.min) <= b for f in ("requested_at", "actual_operation_at"))]
        avec_site = [t for t in du_mois if t["site_id_resolved"]]
        sites_ticket = {t["site_id_resolved"] for t in avec_site}

        print(f"TICKETS ENOC ET STOCK — {a:%m/%Y}")
        print(f"(fenêtre du stock de début : {fen_debut[0]:%d/%m} → {fen_debut[1]:%d/%m} ; du stock de fin : {fen_fin[0]:%d/%m} → {fen_fin[1]:%d/%m})")

        # 1. Tickets du mois
        st = Counter()
        for t in avec_site:
            s = str(t["raw_status"] or "").lower()
            st["rejetés / annulés" if s in S.REFUEL_REJECTED else "clôturés (opération faite)" if t["actual_operation_at"]
               else "non clôturés"] += 1
        print(f"\n1. Tickets Carte Total / Truck du mois : {len(du_mois)} ({len(du_mois) - len(avec_site)} sans site reconnu)")
        print(f"   sites avec au moins un ticket : {len(sites_ticket)}")
        for k, n in st.most_common():
            print(f"      {n:5d}  {k}")

        # 2. Niveaux saisis
        av, ap = Counter(), Counter()
        s_av, s_ap = set(), set()
        for t in avec_site:
            if str(t["raw_status"] or "").lower() in S.REFUEL_REJECTED:
                continue
            lv_av = S._level_ok(t["tank_level_before_l"], t["tank_level_before_cm"])
            if t["tank_level_before_l"] is None and t["tank_level_before_cm"] is None:
                av["niveau avant non saisi"] += 1
            elif lv_av is None:
                av["niveau avant 0 L par défaut ou hauteur (cm) recopiée en litres"] += 1
            else:
                av["niveau avant utilisable"] += 1
                s_av.add(t["site_id_resolved"])
            if not t["actual_operation_at"]:
                continue
            lv_ap = S._level_ok(t["tank_level_after_l"], t["tank_level_after_cm"])
            q = S._f(t["actual_quantity_l"])
            if lv_ap is None:
                ap["niveau après absent, 0 L ou cm recopiés"] += 1
            elif q is not None and abs(lv_ap - q) < 0.5:
                ap["niveau après = quantité livrée (quantité saisie à la place du niveau ?)"] += 1
            elif lv_av is not None and q is not None and abs(lv_ap - (lv_av + q)) > S.REFUEL_COHERENCE_L:
                ap["niveau après ≠ avant + livré (> 10 L) : écarté"] += 1
            elif not S._apres_mesure(t, lv_av, q):
                ap["niveau après recopié (avant + livré) ou ticket importé : pas une mesure"] += 1
            else:
                ap["niveau après mesuré et cohérent"] += 1
                s_ap.add(t["site_id_resolved"])
        n_ok = sum(1 for t in avec_site if str(t["raw_status"] or "").lower() not in S.REFUEL_REJECTED)
        print(f"\n2. Niveaux saisis dans les {n_ok} tickets non rejetés")
        print(f"   niveau AVANT ravitaillement (à la demande) — sites avec un niveau utilisable : {len(s_av)}")
        for k, n in av.most_common():
            print(f"      {n:5d}  {k} ({_pct(n, n_ok)})")
        n_cl = sum(ap.values())
        print(f"   niveau APRÈS ravitaillement (tickets clôturés : {n_cl}) — sites avec un niveau mesuré : {len(s_ap)}")
        for k, n in ap.most_common():
            print(f"      {n:5d}  {k} ({_pct(n, n_cl)})")

        # 3. Niveaux utilisables (règles de l'écran) par période
        lus = S.refuel_readings([t for t in tous if t["site_id_resolved"]])
        caps = S.tank_capacities({s for s, _ in lus})
        ok = defaultdict(set)
        motifs = Counter()
        for (sid, d), lst in lus.items():
            g = S.enoc_reading(None, lst, None)
            v, raison = S.enoc_litres_retenables(g, None)
            plaus, pmotif = S.stock_plausible(v, caps.get(sid)) if v is not None else (False, None)
            if v is not None and plaus:
                for nom, (d1, d2) in (("mois", (a, b)), ("debut", fen_debut), ("fin", fen_fin)):
                    if d1 <= d <= d2:
                        ok[nom].add(sid)
            elif a <= d <= b:
                txt = raison or pmotif or "niveau inutilisable — 0 L par défaut, cm recopiés ou compteur seul"
                txt = re.sub(r"\b[A-Z]+-\d{6}-\w+\s*", "", txt)          # référence du ticket
                txt = re.sub(r"^\d+(?:\.\d+)? L ", "niveau ", txt)        # valeur
                motifs[txt.split(" (")[0].split(" : ")[0][:95]] += 1
        print("\n3. Sites avec au moins un niveau ENOC UTILISABLE pour le stock (mêmes règles que l'écran)")
        print(f"   dans le mois                         : {len(ok['mois'])} sites (sur {len(sites_ticket)} sites avec un ticket)")
        print(f"   dans la fenêtre du stock de début    : {len(ok['debut'])} sites")
        print(f"   dans la fenêtre du stock de fin      : {len(ok['fin'])} sites")
        print(f"   début ET fin (variation possible avec ENOC seul) : {len(ok['debut'] & ok['fin'])} sites")
        print("   relevés du mois écartés, principaux motifs :")
        for k, n in motifs.most_common(6):
            print(f"      {n:5d}  {k}")

        # 4. Écran Consommations
        if not o["sans_ecran"]:
            from fuel_tracking.views_comparison import _cached_build

            rows = copy.deepcopy(_cached_build(a, b, {"date_debut": a.isoformat(), "date_fin": b.isoformat()})["rows"])
            S.enrich(rows, fetch=True)
            per = {r["site_id"] for r in rows}
            ini = {r["site_id"] for r in rows if (r.get("stock_initial_sources") or {}).get("source") == S.SRC_REFUEL
                   and (r.get("stock_initial_sources") or {}).get("retenue_l") is not None}
            fin = {r["site_id"] for r in rows if (r.get("stock_final_sources") or {}).get("source") == S.SRC_REFUEL
                   and (r.get("stock_final_sources") or {}).get("retenue_l") is not None}
            fin_tot = sum(1 for r in rows if (r.get("stock_final_sources") or {}).get("retenue_l") is not None)
            print(f"\n4. Écran Consommations ({len(per)} sites au tableau)")
            print(f"   sites au tableau avec un ticket ENOC dans le mois : {len(sites_ticket & per)}")
            print(f"   stock de DÉBUT retenu depuis un ticket ENOC : {len(ini)} sites")
            print(f"   stock de FIN retenu depuis un ticket ENOC   : {len(fin)} sites (sur {fin_tot} sites avec un stock de fin)")
            perdus = (ok["fin"] & per) - fin
            if perdus:
                print(f"   niveau ENOC utilisable en fin de mois mais autre source retenue (gardiennage / Fuel Sensor plus proche) : {len(perdus)}")
        if o["liste"]:
            print("\nSites avec un niveau ENOC utilisable dans le mois :")
            print("   " + ", ".join(sorted(ok["mois"])))
        print("\nRien n'a été modifié.")

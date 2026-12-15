"""Diagnostic LECTURE SEULE : pour les sites SANS stock de fin de mois, quelles autres sources existent ?

Le total de la variation de stock est faible surtout parce que la majorité des sites n'ont pas de stock de fin (aucun relevé admis
dans la fenêtre R-08). Pour ces sites, ce diagnostic regarde ce qui existe quand même, source par source :
  A. sociétés de gardiennage : site sous contrat de gardiennage ? relevés du mois ? date du dernier relevé ? relevés dans la
     fenêtre mais inutilisables (cm sans cuve…) ;
  B. Fuel Sensor (faits journaliers Snowflake copiés en base) : niveau présent dans la fenêtre ? (fiabilité trop faible = écarté) ;
  C. tickets ENOC Carte Total / Truck : dans la fenêtre, ou juste après (du J+6 au J+20) ;
  D. GE à l'arrêt tout le mois (temps de marche retenu 0 h) et aucun mouvement ENOC : stock de fin = stock de début (déduction,
     à valider par le Fuel Manager avant tout usage) ;
  E. aucune source.
Rien n'est écrit ni calculé à la place des données : c'est un inventaire pour choisir où agir.

    python manage.py couverture_stock_fin --mois 2026-11
"""
import calendar
import copy
from collections import Counter
from datetime import date, datetime, time, timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Max
from django.utils import timezone

from fuel_tracking.models import FuelEnocQualifiedMovement as MV
from fuel_tracking.models import FuelGuardScope as SCOPE
from fuel_tracking.models import FuelSiteDailyFacts as FACTS
from fuel_tracking.models import FuelStockObservation as OBS
from fuel_tracking.services import stock_initial_sources as S

GUARD_SOURCES = ("LOLIFORCE", "SCSS")
REFUEL = ("TOTAL_CARD", "TRUCK")


def _aw(d: date):
    return timezone.make_aware(datetime.combine(d, time.min), timezone.get_current_timezone())


def _ex(sites, n=6):
    s = sorted(sites)
    return ", ".join(s[:n]) + (f" … (+{len(s) - n})" if len(s) > n else "")


class Command(BaseCommand):
    help = "Lecture seule : sources disponibles pour les sites sans stock de fin de mois."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM (défaut 2026-11)")

    def handle(self, *args, **o):
        from fuel_tracking.views_comparison import _cached_build

        try:
            y, m = (int(x) for x in o["mois"].split("-"))
            a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        except ValueError as exc:
            raise CommandError("--mois attendu au format AAAA-MM") from exc
        rows = copy.deepcopy(_cached_build(a, b, {"date_debut": a.isoformat(), "date_fin": b.isoformat()})["rows"])
        S.enrich(rows, fetch=True)   # mêmes règles que l'écran (lectures seules)
        wa, wb = S.end_window()
        lo, hi = b + timedelta(days=wa), b + timedelta(days=wb)
        sans = {r["site_id"]: r for r in rows if (r.get("stock_final_sources") or {}).get("retenue_l") is None}
        sids = set(sans)
        print(f"Mois {a:%m/%Y} — {len(rows)} sites ; SANS stock de fin : {len(sids)} ; fenêtre du relevé de fin : {lo:%d/%m} → {hi:%d/%m}")

        # A. Gardiennage
        scope = set(SCOPE.objects.filter(site_id__in=sids, active_from__lte=b).exclude(active_to__lt=lo).values_list("site_id", flat=True))
        g = OBS.objects.filter(site_id__in=sids, source_type__in=GUARD_SOURCES)
        g_mois = set(g.filter(observation_datetime__gte=_aw(a), observation_datetime__lt=_aw(b + timedelta(days=1)))
                     .values_list("site_id", flat=True))
        g_fen = g.filter(observation_datetime__gte=_aw(lo), observation_datetime__lt=_aw(hi + timedelta(days=1)))
        g_fen_sites = set(g_fen.values_list("site_id", flat=True))
        derniers = dict(g.filter(observation_datetime__lt=_aw(hi + timedelta(days=1))).values("site_id")
                        .annotate(d=Max("observation_datetime")).values_list("site_id", "d"))
        dates = Counter(timezone.localtime(d).date() for d in derniers.values())
        print("\nA. Sociétés de gardiennage (Loliforce / SCSS)")
        print(f"   sites sous contrat de gardiennage (périmètre configuré) : {len(scope)}")
        print(f"   sites avec au moins un relevé dans le mois : {len(g_mois)} ; dans la fenêtre du relevé de fin : {len(g_fen_sites)}")
        print(f"   sites sans aucun relevé de gardiennage : {len(sids - set(derniers))}")
        print("   date du dernier relevé reçu (sites qui en ont) :", ", ".join(f"{d:%d/%m} : {n}" for d, n in sorted(dates.items())[-10:]))
        motifs = Counter()
        for x in g_fen.values("level_liters", "estimated_liters", "level_cm", "level_value", "validation_status", "estimation_detail"):
            if x["level_liters"] is not None or x["estimated_liters"] is not None:
                motifs["litres présents mais relevé non retenu (hors capacité, option B, date…)"] += 1
            elif x["level_cm"] is not None:
                motifs[f"cm sans litres : {((x['estimation_detail'] or {}).get('refus') or 'cuve à décrire')[:60]}"] += 1
            elif x["level_value"] is None:
                motifs["niveau absent (pas de jauge, illisible…)"] += 1
            else:
                motifs[f"autre ({x['validation_status']})"] += 1
        for k, n in motifs.most_common(6):
            print(f"      {n:5d} relevés dans la fenêtre — {k}")

        # B. Fuel Sensor
        fms = set(FACTS.objects.filter(site_id__in=sids, date__gte=lo, date__lte=hi, fms_level_l__isnull=False)
                  .values_list("site_id", flat=True))
        print("\nB. Fuel Sensor (faits journaliers Snowflake)")
        print(f"   sites avec un niveau Fuel Sensor dans la fenêtre : {len(fms)} (écartés à l'écran : fiabilité calculée trop faible)")
        ecarts = Counter((sans[s].get("stock_final_sources") or {}).get("fms_ecarte_motif") for s in fms)
        for k, n in ecarts.most_common(4):
            if k:
                print(f"      {n:5d}  {k[:100]}")

        # C. Tickets ENOC
        t = MV.objects.filter(site_id_resolved__in=sids, type_family__in=REFUEL)
        t_fen = set(t.filter(actual_operation_at__gte=_aw(lo), actual_operation_at__lt=_aw(hi + timedelta(days=1)))
                    .values_list("site_id_resolved", flat=True))
        t_apres = set(t.filter(actual_operation_at__gte=_aw(hi + timedelta(days=1)), actual_operation_at__lt=_aw(b + timedelta(days=21)))
                      .values_list("site_id_resolved", flat=True))
        print("\nC. Tickets ENOC Carte Total / Truck")
        print(f"   sites avec un ticket dans la fenêtre (niveau non retenu) : {len(t_fen)}")
        print(f"   sites avec un ticket juste après (J+{wb + 1} à J+20) seulement : {len(t_apres - t_fen)}")

        # D. GE à l'arrêt, aucun mouvement
        arret = set()
        for s, r in sans.items():
            e, rv = r.get("estimation_theorique") or {}, r.get("ravitaillement") or {}
            mouv = sum(float(rv.get(k) or 0) for k in ("eydon_l", "carte_total_l", "ajout_l", "retrait_l", *S.RAV_PERTES_CALCUL))
            if e.get("tm_retenu_h") == 0 and rv.get("source") == "ENOC" and mouv == 0:
                arret.add(s)
        avec_ini = {s for s in arret if (sans[s].get("stock_initial_sources") or {}).get("retenue_l") is not None}
        print("\nD. GE à l'arrêt tout le mois (0 h retenu) et aucun mouvement ENOC")
        print(f"   sites : {len(arret)}, dont {len(avec_ini)} avec un stock de début (stock de fin = stock de début par déduction, "
              "à valider par le Fuel Manager)")

        # E. Synthèse
        une = g_fen_sites | fms | t_fen | t_apres | arret
        print("\nE. Synthèse des sites sans stock de fin")
        print(f"   au moins une piste (A fenêtre, B, C ou D) : {len(une)}")
        print(f"   gardiennage seulement hors fenêtre (dernier relevé trop ancien) : {len((set(derniers) - une))}")
        aucun = sids - une - set(derniers)
        print(f"   AUCUNE source (ni gardiennage, ni Fuel Sensor, ni ticket, ni GE à l'arrêt) : {len(aucun)}")
        print(f"      exemples : {_ex(aucun)}")
        ini_nd = sum(1 for s in sids if (sans[s].get("stock_initial_sources") or {}).get("retenue_l") is None)
        print(f"   pour info, {ini_nd} de ces sites n'ont pas non plus de stock de début")
        print("\nRien n'a été modifié.")

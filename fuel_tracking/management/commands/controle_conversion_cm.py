"""Contrôle LECTURE SEULE de la conversion des relevés de niveau en cm → litres (registre des observations de stock).

Pour les relevés saisis en cm sur une période (défaut : le mois + 5 jours, comme la fenêtre du relevé de fin) :
  1. combien sont convertis (litres certifiés : abaque / calibré), estimés « avec réserve » (cm + cuve), ou sans litres ;
  2. pourquoi ceux sans litres n'ont rien (motif de refus, statut de conversion) ;
  3. justesse : quand le relevé porte AUSSI des litres déclarés, écart entre ces litres et la conversion des cm ;
     volumes au-dessus de la capacité, niveaux au-dessus de la hauteur de cuve ;
  4. relevés à ré-estimer : refusés faute de cuve alors que le site a maintenant une cuve décrite
     (`python manage.py reestimate_stock_observations` les recalcule — ce contrôle ne le fait pas).
Rien n'est écrit.

    python manage.py controle_conversion_cm --mois 2026-11
"""
import calendar
import statistics
from collections import Counter
from datetime import date, datetime, time, timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from fuel_tracking.models import FuelStockObservation as OBS
from fuel_tracking.models import FuelTankMaster as TANK


def _aware(d: date):
    return timezone.make_aware(datetime.combine(d, time.min), timezone.get_current_timezone())


def _court(m, n=95):
    return (m or "—").replace("\n", " ")[:n]


class Command(BaseCommand):
    help = "Lecture seule : la conversion des relevés en cm en litres fonctionne-t-elle, et est-elle juste ?"

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM (défaut 2026-11)")
        parser.add_argument("--jours-apres", type=int, default=5, help="Jours ajoutés après la fin du mois (défaut 5)")

    def handle(self, *args, **o):
        try:
            y, m = (int(x) for x in o["mois"].split("-"))
            a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        except ValueError as exc:
            raise CommandError("--mois attendu au format AAAA-MM") from exc
        fin = b + timedelta(days=o["jours_apres"] + 1)
        qs = OBS.objects.filter(observation_datetime__gte=_aware(a), observation_datetime__lt=_aware(fin), level_cm__isnull=False)
        rows = list(qs.values("id", "site_id", "tank_id", "source_type", "level_cm", "level_liters", "estimated_liters", "estimation_mode",
                              "estimation_detail", "conversion_method", "conversion_status", "validation_status", "declared_liters",
                              "capacity_l", "fill_pct", "issue_codes"))
        print(f"Relevés en cm du {a:%d/%m/%Y} au {fin - timedelta(days=1):%d/%m/%Y} : {len(rows)} sur "
              f"{len({r['site_id'] for r in rows})} sites ; par source : {dict(Counter(r['source_type'] for r in rows))}")
        print(f"Réglages : estimation géométrique (cuve validée sans plaque) "
              f"{'AUTORISÉE' if getattr(settings, 'ALLOW_GEOMETRIC_TANK_ESTIMATION_WITH_RESERVE', False) else 'INTERDITE'} ; "
              f"score minimal cuve proposée {getattr(settings, 'FUEL_PROPOSED_TANK_MIN_SCORE', 70)} ; "
              f"estimés admis comme stock : {'oui' if getattr(settings, 'FUEL_GUARD_CM_ESTIME', True) else 'non'}")
        if not rows:
            return

        conv = [r for r in rows if r["level_liters"] is not None]
        est = [r for r in rows if r["level_liters"] is None and r["estimated_liters"] is not None]
        rien = [r for r in rows if r["level_liters"] is None and r["estimated_liters"] is None]
        pc = lambda n: f"{100 * n / len(rows):.0f} %"  # noqa: E731
        print("\n1) Résultat de la conversion")
        print(f"   litres certifiés (conversion validée) : {len(conv):5d} ({pc(len(conv))}) — méthode : "
              f"{dict(Counter(r['conversion_method'] for r in conv))}")
        print(f"   litres estimés avec réserve           : {len(est):5d} ({pc(len(est))}) — mode : {dict(Counter(r['estimation_mode'] for r in est))}")
        print(f"   aucun litre                           : {len(rien):5d} ({pc(len(rien))})")

        print("\n2) Pourquoi aucun litre (motif de refus de l'estimation, sinon statut de conversion)")
        mot = Counter(_court((r["estimation_detail"] or {}).get("refus") or f"statut {r['conversion_status']} / {r['validation_status']}")
                      for r in rien)
        for k, n in mot.most_common(10):
            print(f"   {n:5d}  {k}")

        print("\n3) Justesse")
        cmp_ = []
        for r in rows:
            lit = r["level_liters"] if r["level_liters"] is not None else r["estimated_liters"]
            if lit is not None and r["declared_liters"] is not None and float(r["declared_liters"]) > 0:
                cmp_.append((float(lit) - float(r["declared_liters"])) / float(r["declared_liters"]))
        if cmp_:
            ab = sorted(abs(x) for x in cmp_)
            print(f"   {len(cmp_)} relevés portent aussi des litres déclarés : écart médian {100 * statistics.median(ab):.1f} % ; "
                  f"écart > 10 % : {sum(1 for x in ab if x > 0.10)} ; > 25 % : {sum(1 for x in ab if x > 0.25)} ; "
                  f"conversion plus haute que le déclaré dans {sum(1 for x in cmp_ if x > 0)} cas sur {len(cmp_)}")
        else:
            print("   aucun relevé ne porte à la fois des cm et des litres déclarés : pas de contrôle croisé possible")
        hors = [r for r in rows if r["capacity_l"] and (r["level_liters"] or r["estimated_liters"])
                and float(r["level_liters"] or r["estimated_liters"]) > 1.05 * float(r["capacity_l"])]
        print(f"   volume > capacité + 5 % : {len(hors)} ; remplissage > 100 % : {sum(1 for r in rows if r['fill_pct'] and float(r['fill_pct']) > 100)}")
        print("   codes d'anomalie les plus fréquents :", Counter(c for r in rows for c in (r["issue_codes"] or [])).most_common(8))

        sites_rien = {r["site_id"] for r in rien}
        decrit = set(TANK.objects.filter(site_id__in=sites_rien, active=True, shape_family__isnull=False, dimension_1_cm__isnull=False)
                     .exclude(validation_status="REJETEE").values_list("site_id", flat=True))
        sans_cuve = [r for r in rien if "CM_SANS_CUVE" in ((r["estimation_detail"] or {}).get("refus") or "")]
        a_reest = [r for r in sans_cuve if r["site_id"] in decrit]
        multi = {s for s, n in Counter(TANK.objects.filter(site_id__in=sites_rien, active=True).exclude(validation_status="REJETEE")
                                       .values_list("site_id", flat=True)).items() if n > 1}
        print("\n4) Référentiel des cuves pour les relevés sans litres")
        print(f"   sites concernés : {len(sites_rien)} ; avec une cuve décrite aujourd'hui : {len(decrit)} ; plusieurs cuves : {len(multi)} ; "
              f"relevés sans n° de cuve sur ces sites multi-cuves : {sum(1 for r in rien if r['site_id'] in multi and not r['tank_id'])}")
        print(f"   relevés refusés « sans cuve » alors que le site a maintenant une cuve décrite : {len(a_reest)} "
              f"(à recalculer par reestimate_stock_observations)")
        print("\nRien n'a été modifié.")

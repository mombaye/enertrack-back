"""
Diagnostic LECTURE SEULE du temps de marche GE retenu (Suivi Conso), site par site : chaque source (heures, visibilité,
raison d'écartement), site hors réseau ou non, source retenue et version du code de sélection. Mêmes fonctions que l'écran,
ENOC et Snowflake jamais appelés (cache et base EnerTrack seulement).

    docker compose exec web python manage.py diagnostic_temps_marche --mois 2026-10 --sites DKR_0262,DBL_2323,KLK_0668
"""
from __future__ import annotations

from datetime import date, timedelta
from unittest import mock

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Diagnostic lecture seule du temps de marche GE retenu, site par site."

    def add_arguments(self, parser):
        parser.add_argument("--mois", required=True, help="AAAA-MM")
        parser.add_argument("--sites", required=True, help="site_id séparés par des virgules")

    def handle(self, *args, mois, sites, **opts):
        from fuel_tracking.management.commands.diagnose_conso_theorique import screen_rows
        from fuel_tracking.services import stock_initial_sources as S

        w = self.stdout.write
        w("Version du code : " + ("règles du 03/12/2026 présentes (contrôleur sous-estimé, 0 h confirmé, 24 h/jour)"
                                  if hasattr(S, "TM_JOUR_H") else "ANCIENNE (règles du 03/12/2026 absentes : déploiement non appliqué)"))
        ids = {s.strip().upper() for s in sites.split(",") if s.strip()}
        y, mo = map(int, mois.split("-"))
        d_from, d_to = date(y, mo, 1), date(y + (mo == 12), mo % 12 + 1, 1) - timedelta(days=1)
        with mock.patch.object(S, "request_fact_days", lambda days: None), \
                mock.patch("fuel_tracking.tasks.refresh_ge_info.delay", lambda *a, **k: None, create=True):
            rows = [r for r in screen_rows(d_from, d_to) if (r.get("site_id") or "").upper() in ids]
            S.enrich(rows, fetch=False)
        trouves = set()
        for r in rows:
            e = r.get("estimation_theorique") or {}
            trouves.add(r["site_id"].upper())
            w(f"\n== {r['site_id']} — période {e.get('tm_jours_periode')} jour(s), hors réseau : {e.get('tm_rectifier_off_grid')} ==")
            for k, label, _ in S.TM_SOURCES:
                h = e.get(f"{k}_h")
                vis = e.get(f"{k}_visibilite_pct")
                w(f"  {label:<30} {'n.d.' if h is None else f'{h:g} h':>10}  visibilité {'n.d.' if vis is None else f'{vis:g} %':>8}"
                  + (f"  → écarté : {e.get(f'{k}_ecart_motif')}" if e.get(f"{k}_ecart_motif") else ""))
            w(f"  RETENU : {e.get('tm_retenu_h')} h — {e.get('tm_source')}")
            if e.get("tm_compteur_motif"):
                w(f"  compteur à vérifier : {e['tm_compteur_motif']}")
            if e.get("tm_terrain_motif"):
                w(f"  relevé de terrain : {e['tm_terrain_motif']}")
            w(f"  contrôle terrain : {e.get('tm_terrain_controle')} {e.get('tm_terrain_controle_motif') or ''}")
        for s in sorted(ids - trouves):
            w(f"\n== {s} : absent du tableau Suivi Conso de {mois} ==")

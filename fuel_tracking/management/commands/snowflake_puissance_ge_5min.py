"""
Vérification LECTURE SEULE avant d'ajouter la « méthode 5 minutes » (extraction energy_runtime de l'équipe data) au Suivi Conso :
pour un site et quelques jours, indicateurs jour par jour calculés sur les mesures de 5 minutes de GFMS_DATA_TRACKER_NC, pour
chacune des colonnes de puissance GE candidates, à comparer aux lignes du fichier energy_runtime du même site et des mêmes jours
(GE_MEDIAN_ACTIVE_POWER_KW, GE_MAX_POWER_KW, GE_MIN_POSITIVE_POWER_KW, GE_ACTIVE_POWER_HOURS, seuils P10 / P90).
Liste aussi les colonnes « statut » du GE disponibles (GE_STATUS 0 / 1 / U1 / U2 du fichier) et leurs valeurs.

    docker compose exec web python manage.py snowflake_puissance_ge_5min --site MBR_1582 --debut 2026-10-02 --fin 2026-10-04

Uniquement des SELECT.
"""
from datetime import date

from django.core.management.base import BaseCommand

COLONNES = ("DG_GENSET_TOTAL_INSTANT_POWER_VALUE", "IM_PWC1_DG1_AC_INPUT_TOTAL_ACTIVE_POWER")
TABLE = "DB_GFMS_PROD.GOLD.GFMS_DATA_TRACKER_NC"


class Command(BaseCommand):
    help = "Lecture seule : puissance GE sur les mesures de 5 min (GFMS_DATA_TRACKER_NC), jour par jour, pour un site."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True)
        parser.add_argument("--debut", required=True, type=date.fromisoformat)
        parser.add_argument("--fin", required=True, type=date.fromisoformat)

    def handle(self, *args, site, debut, fin, **opts):
        from fuel_tracking.models import FuelSiteInventory as INV
        from fuel_tracking.services.fuel_daily_facts_snowflake import _connect

        w = self.stdout.write
        did = INV.objects.filter(site_id__iexact=site).values_list("data_id", flat=True).first()
        if did is None:
            w(f"{site} : DATA_ID inconnu dans l'inventaire.")
            return
        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT * FROM {TABLE} LIMIT 0")
            cols = [d[0] for d in cur.description]
            statuts = [c for c in cols if any(m in c.upper() for m in ("STATUS", "STATE", "RUNNING", "_ON", "ALARM"))
                       and any(m in c.upper() for m in ("DG", "GEN", "GE_"))]
            w(f"== {site} (DATA_ID {did}) — {TABLE} : {len(cols)} colonnes ==")
            w("Colonnes « statut / marche » du GE : " + (", ".join(statuts) or "aucune"))
            for c in statuts[:12]:
                cur.execute(f'SELECT TO_VARCHAR("{c}"), COUNT(*) FROM {TABLE} WHERE ID = %(d)s AND CAST("TIMESTAMP" AS DATE) BETWEEN %(a)s AND %(b)s '
                            f'GROUP BY 1 ORDER BY 2 DESC LIMIT 8', {"d": did, "a": debut, "b": fin})
                w(f"  {c} : " + ", ".join(f"{v} ({n})" for v, n in cur.fetchall()))
            for c in COLONNES:
                if c not in cols:
                    w(f"\n{c} : absente de la table")
                    continue
                w(f"\n{c} (valeur brute ; > 0 = GE qui débite) :")
                w("  jour        points  >0  heures>0   min>0     P10   médiane     P90       max")
                cur.execute(
                    f'SELECT CAST("TIMESTAMP" AS DATE) d, COUNT(*), COUNT_IF("{c}" > 0), '
                    f'MIN(IFF("{c}" > 0, "{c}", NULL)), PERCENTILE_CONT(0.1) WITHIN GROUP (ORDER BY IFF("{c}" > 0, "{c}", NULL)), '
                    f'MEDIAN(IFF("{c}" > 0, "{c}", NULL)), PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY IFF("{c}" > 0, "{c}", NULL)), '
                    f'MAX("{c}") FROM {TABLE} WHERE ID = %(d)s AND CAST("TIMESTAMP" AS DATE) BETWEEN %(a)s AND %(b)s GROUP BY 1 ORDER BY 1',
                    {"d": did, "a": debut, "b": fin})
                f = lambda v: "-" if v is None else f"{float(v):.3f}"  # noqa: E731
                for d, n, npos, mn, p10, med, p90, mx in cur.fetchall():
                    w(f"  {d}  {n:6}  {npos:4}  {npos * 5 / 60:7.2f}  {f(mn):>7} {f(p10):>7} {f(med):>8} {f(p90):>7} {f(mx):>9}")
        finally:
            conn.close()

# estimation/services/fms_v1.py
"""
Lecture des mesures FMS brutes pour l'algorithme d'estimation v1.0
(Snowflake, LECTURE SEULE : uniquement des SELECT).

Contrairement au préchargement de la certification, aucune extrapolation n'est
faite ici : on renvoie l'énergie relevée et le nombre de jours couverts, et
c'est ``estimation.algo_v1.mesure_mensuelle`` qui ramène au mois (ES-01).

  - Compteur grid FMS (GRID_REPORT) : Σ énergie journalière, nombre de jours
    renseignés (les jours à zéro comptent : un compteur à zéro doit pouvoir
    être détecté par le garde-fou ZERO_METER).
  - Compteur AC (AC_METER) : MAX − MIN de l'index cumulé et écart en jours
    entre le premier et le dernier relevé (corroboration de l'étape 3).

Une ligne = une paire (site, période) : sert au mois estimé comme aux périodes
des factures (calibrage K sur la période exacte de chaque facture).
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from decimal import Decimal

logger = logging.getLogger(__name__)

PAIRES_PAR_REQUETE = 500


def _dec(v):
    return None if v is None else Decimal(str(v))


def lire_mesures(paires: list[tuple[str, date, date]]) -> dict:
    """
    {(site_id, d1, d2): {"grid_kwh", "grid_jours", "acm_kwh", "acm_jours"}}.
    Lève l'exception de connexion : l'appelant décide du repli.
    """
    from certification.services.snowflake_service import SnowflakeService

    paires = sorted({p for p in paires if p[0]})
    out: dict = {}
    if not paires:
        return out
    sf = SnowflakeService()
    conn = sf._connect()
    db_schema = f"{sf.database}.{sf.schema}"
    try:
        cur = conn.cursor()
        for i in range(0, len(paires), PAIRES_PAR_REQUETE):
            chunk = paires[i:i + PAIRES_PAR_REQUETE]
            values_sql = ",".join(["(%s,%s,%s)"] * len(chunk))
            params = tuple(x for p in chunk for x in p)
            sites = sorted({p[0] for p in chunk})
            site_ph = ",".join(["%s"] * len(sites))
            lo, hi = min(p[1] for p in chunk), max(p[2] for p in chunk)
            cte = (f"WITH p AS (SELECT c1 AS SITE_ID, CAST(c2 AS DATE) AS D1, CAST(c3 AS DATE) AS D2 "
                   f"FROM (VALUES {values_sql}) AS v(c1, c2, c3))")

            cur.execute(f"""
                {cte}
                SELECT p.SITE_ID, p.D1, p.D2, SUM(g.GRID_ENERGY_CONSO_PER_DAY), COUNT(DISTINCT g.DATE)
                FROM p
                JOIN {db_schema}.GRID_REPORT g
                  ON g.SITE_ID = p.SITE_ID AND g.DATE >= p.D1 AND g.DATE <= p.D2
                WHERE g.SITE_ID IN ({site_ph}) AND g.DATE >= %s AND g.DATE <= %s
                  AND g.GRID_ENERGY_CONSO_PER_DAY IS NOT NULL AND g.GRID_ENERGY_CONSO_PER_DAY >= 0
                GROUP BY p.SITE_ID, p.D1, p.D2
            """, params + tuple(sites) + (lo, hi))
            for r in cur.fetchall():
                key = (r[0], _as_date(r[1]), _as_date(r[2]))
                out.setdefault(key, {}).update(grid_kwh=_dec(r[3]), grid_jours=int(r[4] or 0))

            v_acm = "COALESCE(a.ACT_ENERGY_P, a.ACM_ENERGY_P)"
            cur.execute(f"""
                {cte}
                SELECT p.SITE_ID, p.D1, p.D2, MAX({v_acm}) - MIN({v_acm}), DATEDIFF('day', MIN(a.DATE), MAX(a.DATE))
                FROM p
                JOIN {db_schema}.AC_METER a
                  ON a.SITE_ID = p.SITE_ID AND a.DATE >= p.D1 AND a.DATE <= p.D2
                WHERE a.SITE_ID IN ({site_ph}) AND a.DATE >= %s AND a.DATE <= %s
                  AND {v_acm} IS NOT NULL AND {v_acm} > 0
                GROUP BY p.SITE_ID, p.D1, p.D2
            """, params + tuple(sites) + (lo, hi))
            for r in cur.fetchall():
                key = (r[0], _as_date(r[1]), _as_date(r[2]))
                out.setdefault(key, {}).update(acm_kwh=_dec(r[3]), acm_jours=int(r[4] or 0))
    finally:
        try:
            conn.close()
        except Exception:
            pass
    logger.info("[estimation v1] mesures FMS lues : %d paires demandées, %d avec données", len(paires), len(out))
    return out


def _as_date(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])

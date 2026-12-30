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

  - Index AC revenu en arrière (remise à zéro, compteur changé) : nombre de reculs sur la période, lu à part ;
    MAX − MIN est alors faux. Utilisé par le nouveau calcul (algo_v12).
  - Load DC du site (AVERAGE_LOAD) : puissance moyenne du mois, en W. Remplace le rapport PWM importé à la main.

Un code de site saisi en minuscules ou avec des espaces est aussi cherché dans son écriture normale (klk_1052 → KLK_1052).

Une ligne = une paire (site, période) : sert au mois estimé comme aux périodes
des factures (calibrage K sur la période exacte de chaque facture).
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from decimal import Decimal

logger = logging.getLogger(__name__)

PAIRES_PAR_REQUETE = 500
RECUL_MIN_KWH = 0.5
LOAD_MIN_JOURS = 3          # moins de 3 jours : load du mois absent


def _dec(v):
    return None if v is None else Decimal(str(v))


def _ecritures(site_ids) -> dict:
    """{écriture normale: code saisi} des codes mal écrits, sauf si l'écriture normale est déjà un autre site."""
    autres = {s.strip().upper(): s for s in site_ids if s != s.strip().upper()}
    if autres:
        from core.models import Site
        for code in Site.objects.filter(site_id__in=list(autres)).values_list("site_id", flat=True):
            autres.pop(code, None)
    return autres


def _remettre_codes(out: dict, autres: dict) -> dict:
    """Rend à chaque lecture faite sous l'écriture normale le code saisi dans EnerTrack (une lecture directe l'emporte)."""
    for cle in [k for k in out if (k[0] if isinstance(k, tuple) else k) in autres]:
        v = out.pop(cle)
        out.setdefault((autres[cle[0]], *cle[1:]) if isinstance(cle, tuple) else autres[cle], v)
    return out


def lire_mesures(paires: list[tuple[str, date, date]]) -> dict:
    """
    {(site_id, d1, d2): {"grid_kwh", "grid_jours", "acm_kwh", "acm_jours", "acm_reculs"}}.
    Lève l'exception de connexion : l'appelant décide du repli.
    """
    from certification.services.snowflake_service import SnowflakeService

    paires = {p for p in paires if p[0]}
    out: dict = {}
    if not paires:
        return out
    autres = _ecritures({p[0] for p in paires})
    normale = {saisi: code for code, saisi in autres.items()}
    paires = sorted(paires | {(normale[s], d1, d2) for s, d1, d2 in paires if s in normale})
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

            try:   # contrôle à part : s'il échoue, les mesures restent lues et le recul reste inconnu (None)
                cur.execute(f"""
                    {cte},
                    j AS (
                        SELECT p.SITE_ID, p.D1, p.D2, {v_acm} AS V,
                               LAG({v_acm}) OVER (PARTITION BY p.SITE_ID, p.D1, p.D2 ORDER BY a.DATE, {v_acm}) AS AVANT
                        FROM p
                        JOIN {db_schema}.AC_METER a
                          ON a.SITE_ID = p.SITE_ID AND a.DATE >= p.D1 AND a.DATE <= p.D2
                        WHERE a.SITE_ID IN ({site_ph}) AND a.DATE >= %s AND a.DATE <= %s
                          AND {v_acm} IS NOT NULL AND {v_acm} > 0
                    )
                    SELECT SITE_ID, D1, D2, COUNT_IF(V < AVANT - {RECUL_MIN_KWH}) FROM j GROUP BY SITE_ID, D1, D2
                """, params + tuple(sites) + (lo, hi))
                for r in cur.fetchall():
                    out.setdefault((r[0], _as_date(r[1]), _as_date(r[2])), {}).update(acm_reculs=int(r[3] or 0))
            except Exception as e:
                logger.warning("[estimation v1] reculs d'index AC non lus : %s", type(e).__name__)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    logger.info("[estimation v1] mesures FMS lues : %d paires demandées, %d avec données", len(paires), len(out))
    return _remettre_codes(out, autres)


def lire_loads(site_ids, d1: date, d2: date) -> dict:
    """
    {site_id: (load moyen en W, jours lus)} sur la période : load DC telco (AVERAGE_LOAD), la même source que le module Fuel.
    Deux valeurs différentes le même jour, un load nul ou moins de 3 jours : absent. Lève l'exception de connexion.
    """
    from certification.services.snowflake_service import SnowflakeService

    site_ids = {s for s in site_ids if s}
    if not site_ids:
        return {}
    autres = _ecritures(site_ids)
    codes, out = sorted(site_ids | set(autres)), {}
    sf = SnowflakeService()
    conn = sf._connect()
    try:
        cur = conn.cursor()
        for i in range(0, len(codes), PAIRES_PAR_REQUETE):
            chunk = codes[i:i + PAIRES_PAR_REQUETE]
            cur.execute(f"""
                WITH s AS (
                    SELECT SITE_ID, MAX(DATA_ID) AS DATA_ID
                    FROM {sf.database}.{sf.schema}.SITE_ESCO_CURRENT
                    WHERE SITE_ID IN ({",".join(["%s"] * len(chunk))}) AND DATA_ID IS NOT NULL
                    GROUP BY SITE_ID HAVING COUNT(DISTINCT DATA_ID) = 1
                ),
                j AS (
                    SELECT s.SITE_ID, l.DATE AS JOUR, IFF(MIN(l.LOAD_W) = MAX(l.LOAD_W), MAX(l.LOAD_W), NULL) AS W
                    FROM s JOIN {sf.raw_database}.{sf.raw_schema}.AVERAGE_LOAD l ON l.ID = s.DATA_ID
                    WHERE l.DATE >= %s AND l.DATE <= %s
                    GROUP BY s.SITE_ID, l.DATE
                )
                SELECT SITE_ID, AVG(W), COUNT(W) FROM j WHERE W > 0 GROUP BY SITE_ID
            """, tuple(chunk) + (d1, d2))
            for sid, w, n in cur.fetchall():
                if w is not None and int(n or 0) >= LOAD_MIN_JOURS:
                    out[sid] = (_dec(w), int(n))
    finally:
        try:
            conn.close()
        except Exception:
            pass
    logger.info("[estimation v1] load DC lu pour %d sites sur %d", len(out), len(site_ids))
    return _remettre_codes(out, autres)


def _as_date(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])

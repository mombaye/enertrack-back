"""
Diagnostic LECTURE SEULE des heures « Alarme day_dg_on FMS » : pourquoi EnerTrack et Energy Desk diffèrent alors que la source
porte le même nom. Pour chaque site demandé, sur le mois civil ET sur la période du site (Date initiale → Date finale) :
  - EnerTrack (base) : Σ dg_on_runtime_h des faits journaliers (= GENSET_REPORT.DG_RUNTIME_CALCULATED synchronisé), jours renseignés,
    jours à 0 h ;
  - Snowflake GENSET_REPORT : Σ DG_RUNTIME_CALCULATED et Σ DG_RUNTIME_CONTROLLER (relu à l'instant) ; pour CHAQUE DATA_ID du site
    (SITE_ESCO_CURRENT) : jours à plusieurs lignes, jours à valeurs différentes (ignorés par la synchro EnerTrack), Σ max par jour ;
  - Snowflake VW_DG_RT_SENEGAL (« DG Runtime (h) ») et VW_DG_DAY_ON_SENEGAL (« DG Runtime (%) » × 24 h), vues Power BI.

    docker compose exec web python manage.py diagnostic_heures_dg_on --mois 2026-10 --sites ZIG_1749,ZIG_0215,KLK_0071,KDG_2700
    (sans --debut / --fin : période de chaque site lue dans le Suivi Conso)

Uniquement des SELECT. Aucune écriture, ni en base ni dans Snowflake.
"""
import calendar
from datetime import date

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Diagnostic lecture seule des heures Alarme day_dg_on FMS (EnerTrack, GENSET_REPORT, vues Power BI)."

    def add_arguments(self, parser):
        parser.add_argument("--mois", required=True, help="AAAA-MM")
        parser.add_argument("--sites", required=True, help="site_id séparés par des virgules")
        parser.add_argument("--debut", default=None, help="Date initiale du site (AAAA-MM-JJ), sinon veille du 1er du mois")
        parser.add_argument("--fin", default=None, help="Date finale du site (AAAA-MM-JJ), sinon dernier jour du mois")
        parser.add_argument("--ed", default=None, help="Heures Energy Desk à rappeler dans la sortie : SITE=heures,SITE=heures")

    def handle(self, *args, mois, sites, debut, fin, ed=None, **opts):
        import snowflake.connector
        from django.conf import settings

        from fuel_tracking.models import FuelSiteDailyFacts as F, FuelSiteInventory as INV

        w = self.stdout.write
        y, m = int(mois[:4]), int(mois[5:7])
        m0, m1 = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        p0 = date.fromisoformat(debut) if debut else None
        p1 = date.fromisoformat(fin) if fin else None
        ids = [s.strip().upper() for s in sites.split(",") if s.strip()]
        ed_h = {k.strip().upper(): float(v) for k, v in (x.split("=", 1) for x in (ed or "").split(",") if "=" in x)}
        data_ids = {s.upper(): d for s, d in INV.objects.filter(site_id__in=ids).values_list("site_id", "data_id")}
        affiche = self._periodes_suivi_conso(m0, m1, ids) if not (p0 and p1) else {}

        def base(site, a, b, strict_start):
            qs = F.objects.filter(site_id__iexact=site, date__lte=b)
            qs = qs.filter(date__gt=a) if strict_start else qs.filter(date__gte=a)
            vals = list(qs.values_list("date", "dg_on_runtime_h"))
            ren = [float(v) for _, v in vals if v is not None]
            return (round(sum(ren), 2) if ren else None), len(ren), sum(1 for v in ren if v == 0), len(vals)

        def autres(site, a, b, strict_start):
            """Autres temps de marche synchronisés : compteur tracker (incréments DG_TOTAL_RUNNING_TIME) et créneaux 5 min GE en marche."""
            qs = F.objects.filter(site_id__iexact=site, date__lte=b)
            qs = qs.filter(date__gt=a) if strict_start else qs.filter(date__gte=a)
            t, sl, dse = [], [], []
            for tr, n, d in qs.values_list("tracker_runtime_h", "tracker_ge_on_slots", "dse_runtime_h"):
                if tr is not None:
                    t.append(float(tr))
                if n is not None:
                    sl.append(n * 5 / 60)
                if d is not None:
                    dse.append(float(d))
            r = lambda xs: (round(sum(xs), 2) if xs else None, len(xs))  # noqa: E731
            return {"tracker": r(t), "slots": r(sl), "dse": r(dse)}

        kw = dict(account=settings.SNOWFLAKE_ACCOUNT, user=settings.SNOWFLAKE_USER, warehouse=settings.SNOWFLAKE_WAREHOUSE,
                  role=settings.SNOWFLAKE_ROLE, database="DB_GFMS_ANALYTICS_PROD", schema="GOLD",
                  login_timeout=getattr(settings, "SNOWFLAKE_LOGIN_TIMEOUT", 30))
        if getattr(settings, "SNOWFLAKE_PRIVATE_KEY_PATH", None):
            kw.update(authenticator="SNOWFLAKE_JWT", private_key_file=settings.SNOWFLAKE_PRIVATE_KEY_PATH)
            if getattr(settings, "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", None):
                kw["private_key_file_pwd"] = settings.SNOWFLAKE_PRIVATE_KEY_PASSPHRASE
        else:
            kw["password"] = settings.SNOWFLAKE_PASSWORD
        conn = snowflake.connector.connect(**kw)
        cur = conn.cursor()

        def cols(view):
            cur.execute(f"SELECT * FROM {view} LIMIT 0")
            return [d[0] for d in cur.description]

        vues = {}
        for view, valeur, facteur in (("VW_DG_RT_SENEGAL", "DG Runtime (h)", 1.0), ("VW_DG_DAY_ON_SENEGAL", "DG Runtime (%)", 0.24)):
            try:
                cs = cols(view)
                site_c = next((c for c in cs if c.upper() in ("SITE_ID", "SITE ID", "SITEID", "SITE")), None) or next((c for c in cs if "SITE" in c.upper()), None)
                date_c = next((c for c in cs if c.upper() in ("DATE", "DAY", "REPORT_DATE")), None) or next((c for c in cs if "DATE" in c.upper()), None)
                vues[view] = (site_c, date_c, valeur, facteur)
                w(f"{view} : colonnes {', '.join(cs)}")
            except Exception as e:
                w(f"{view} : illisible ({type(e).__name__}: {str(e)[:120]})")

        # Tous les DATA_ID rattachés au site dans SITE_ESCO_CURRENT (un contrôleur remplacé peut en créer un second)
        tous_ids: dict[str, list] = {}
        cur.execute("SELECT SITE_ID, DATA_ID FROM SITE_ESCO_CURRENT WHERE UPPER(SITE_ID) IN (" + ",".join(["%s"] * len(ids)) + ") "
                    "GROUP BY SITE_ID, DATA_ID", ids)
        for s_id, d_id in cur.fetchall():
            tous_ids.setdefault(str(s_id).upper(), []).append(d_id)

        def genset_detail(did, a, b):
            """Par jour : nombre de lignes, valeurs distinctes. EnerTrack ne garde un jour que si toutes ses lignes ont la même valeur."""
            cur.execute("SELECT COUNT(DISTINCT DATE), COUNT(*), "
                        "COUNT_IF(n > 1), COUNT_IF(mn <> mx), SUM(IFF(mn = mx, mx, NULL)), SUM(mx), SUM(sm) FROM ("
                        "  SELECT DATE, COUNT(*) n, MIN(DG_RUNTIME_CALCULATED) mn, MAX(DG_RUNTIME_CALCULATED) mx, SUM(DG_RUNTIME_CALCULATED) sm"
                        "  FROM GENSET_REPORT WHERE DATA_ID = %(d)s AND DATE >= %(a)s AND DATE <= %(b)s GROUP BY DATE)",
                        {"d": did, "a": a, "b": b})
            return cur.fetchone()

        def sf(site, a, b):
            out = {}
            did = data_ids.get(site)
            if did is not None:
                cur.execute("SELECT SUM(DG_RUNTIME_CALCULATED), SUM(DG_RUNTIME_CONTROLLER), COUNT(*), COUNT_IF(DG_RUNTIME_CALCULATED = 0) "
                            "FROM GENSET_REPORT WHERE DATA_ID = %(d)s AND DATE >= %(a)s AND DATE <= %(b)s", {"d": did, "a": a, "b": b})
                out["genset"] = cur.fetchone()
            out["ids"] = {d: genset_detail(d, a, b) for d in sorted(set(tous_ids.get(site, [])) | ({did} if did is not None else set()), key=str)}
            for view, (site_c, date_c, valeur, facteur) in vues.items():
                if not site_c or not date_c:
                    continue
                try:
                    q = lambda c: '"' + c.replace("%", "%%") + '"'  # noqa: E731 — « % » d'un nom de colonne doublé (paramètres %(x)s)
                    cur.execute(f"SELECT SUM(TRY_TO_DOUBLE(REPLACE(TO_VARCHAR({q(valeur)}), '%%', ''))), COUNT(*), "
                                f"MAX(TRY_TO_DOUBLE(REPLACE(TO_VARCHAR({q(valeur)}), '%%', ''))) FROM {view} "
                                f"WHERE {q(site_c)} = %(s)s AND {q(date_c)} >= %(a)s AND {q(date_c)} <= %(b)s", {"s": site, "a": a, "b": b})
                    tot, n, mx = cur.fetchone()
                    if tot is not None and facteur != 1.0:
                        tot = tot * (24.0 if mx is not None and mx <= 1.0 else facteur)   # pourcentage en fraction (0-1) ou en % (0-100)
                    out[view] = (tot, n)
                except Exception as e:
                    out[view] = f"illisible ({type(e).__name__})"
            return out

        f = lambda v: "n.d." if v is None else f"{float(v):,.2f}".replace(",", " ")  # noqa: E731
        for site in ids:
            w(f"\n== {site} (DATA_ID {data_ids.get(site, 'absent de l inventaire')}) ==")
            if site in ed_h:
                w(f"  Energy Desk : {ed_h[site]:g} h")
            periodes = [("mois civil", m0, m1, False)]
            q0, q1, h_aff = (p0, p1, None) if p0 and p1 else affiche.get(site, (None, None, None))
            if q0 and q1:
                periodes.append(("période du site (lendemain Date initiale → Date finale)", q0, q1, True))
                if h_aff is not None or not (p0 and p1):
                    w(f"  Suivi Conso : période {q0} → {q1}, Alarme day_dg_on affichée {f(h_aff)} h")
            elif not (p0 and p1):
                w("  Suivi Conso : date initiale ou finale absente, période du site non comparée")
            for lib, a, b, strict in periodes:
                tot, n, n0, nl = base(site, a, b, strict)
                w(f"  [{lib} : {a} → {b}]")
                w(f"    EnerTrack (base)          : {f(tot)} h  ({n} jour(s) renseigné(s) sur {nl} ligne(s), dont {n0} à 0 h)")
                au = autres(site, a, b, strict)
                w(f"    Compteur tracker (base)   : {f(au['tracker'][0])} h ({au['tracker'][1]} j) ; créneaux GE en marche × 5 min : "
                  f"{f(au['slots'][0])} h ({au['slots'][1]} j) ; compteur contrôleur : {f(au['dse'][0])} h ({au['dse'][1]} j)")
                s = sf(site, a if not strict else date.fromordinal(a.toordinal() + 1), b)
                g = s.get("genset")
                if g:
                    w(f"    GENSET_REPORT calculé     : {f(g[0])} h ; contrôleur {f(g[1])} h  ({g[2]} jour(s), dont {g[3]} à 0 h)")
                for d, x in (s.get("ids") or {}).items():
                    mark = " (utilisé par EnerTrack)" if d == data_ids.get(site) else " (NON utilisé par EnerTrack)"
                    w(f"    DATA_ID {d}{mark} : {x[0]} jour(s), {x[1]} ligne(s) ; {x[2]} jour(s) à plusieurs lignes dont {x[3]} à valeurs "
                      f"différentes (jour ignoré par EnerTrack) ; Σ jours retenus {f(x[4])} h, Σ max par jour {f(x[5])} h, Σ toutes lignes {f(x[6])} h")
                for view in vues:
                    v = s.get(view)
                    w(f"    {view:25}: " + (v if isinstance(v, str) else f"{f(v[0])} h  ({v[1]} ligne(s))") if v is not None else f"    {view:25}: n.d.")
        conn.close()

    @staticmethod
    def _periodes_suivi_conso(m0, m1, ids):
        """site → (Date initiale, Date finale, heures day_dg_on affichées) lus comme l'écran Suivi Conso (cache et base seulement)."""
        from unittest import mock

        from fuel_tracking.management.commands.diagnose_conso_theorique import screen_rows
        from fuel_tracking.services import stock_initial_sources as S

        with mock.patch.object(S, "request_fact_days", lambda days: None), \
                mock.patch("fuel_tracking.tasks.refresh_ge_info.delay", lambda *a, **k: None, create=True):
            rows = [r for r in screen_rows(m0, m1) if (r.get("site_id") or "").upper() in set(ids)]
            S.enrich(rows, fetch=False)
        d = lambda v: date.fromisoformat(str(v)[:10]) if v else None  # noqa: E731
        return {r["site_id"].upper(): (d((r.get("stock_initial_sources") or {}).get("date")), d((r.get("stock_final_sources") or {}).get("date")),
                                       (r.get("estimation_theorique") or {}).get("tm_dg_on_h")) for r in rows}

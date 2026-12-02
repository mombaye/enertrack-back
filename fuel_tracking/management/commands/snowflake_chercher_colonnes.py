"""
Recherche, LECTURE SEULE, de colonnes par leur nom exact dans Snowflake : dans quelles tables / vues elles existent, leur type,
et pour chaque table trouvée le nombre de lignes et de sites du pays, le nombre de valeurs renseignées et la période couverte.

    docker compose exec web python manage.py snowflake_chercher_colonnes                       (liste par défaut ci-dessous)
    docker compose exec web python manage.py snowflake_chercher_colonnes --colonnes GE_MAX_POWER_KW,RECTIFIER_ACTIVE_HOURS
    docker compose exec web python manage.py snowflake_chercher_colonnes --ge      (puissance GE intrajournalière : motifs ci-dessous)

Uniquement des SELECT sur INFORMATION_SCHEMA et des COUNT / MIN / MAX. Aucune écriture. Identifiants lus dans settings, jamais affichés.
"""
from django.core.management.base import BaseCommand

BASES = ("DB_GFMS_PROD", "DB_GFMS_ANALYTICS_PROD", "DB_GFMS_ANALYTICS_DEV")
# Colonnes demandées le 03/12/2026 (fichier « SN_energy_runtime_octobre26 ») : répartition du temps par niveau de puissance GE / redresseur
DEFAUT = """GE_MISSING_POWER_HOURS RECTIFIER_ACTIVE_HOURS RECTIFIER_NON_POSITIVE_POWER_HOURS RECTIFIER_MISSING_POWER_HOURS GE_STATUS_0_HOURS
GE_STATUS_U1_HOURS GE_STATUS_U2_HOURS GE_MAX_POWER_KW GE_MAX_POWER_DURATION_HOURS GE_HIGH_POWER_THRESHOLD_KW GE_HIGH_POWER_DURATION_HOURS
GE_MIN_POSITIVE_POWER_KW GE_MIN_POSITIVE_POWER_DURATION_HOURS GE_LOW_POWER_THRESHOLD_KW GE_LOW_POWER_DURATION_HOURS GE_MIDDLE_POWER_DURATION_HOURS
GE_MEDIAN_ACTIVE_POWER_KW GE_BELOW_MEDIAN_ACTIVE_HOURS GE_AT_OR_ABOVE_MEDIAN_ACTIVE_HOURS RECTIFIER_MAX_POWER_KW RECTIFIER_MAX_POWER_DURATION_HOURS
RECTIFIER_HIGH_POWER_THRESHOLD_KW RECTIFIER_HIGH_POWER_DURATION_HOURS RECTIFIER_MIN_POSITIVE_POWER_KW RECTIFIER_MIN_POSITIVE_POWER_DURATION_HOURS
RECTIFIER_LOW_POWER_THRESHOLD_KW RECTIFIER_LOW_POWER_DURATION_HOURS RECTIFIER_MIDDLE_POWER_DURATION_HOURS RECTIFIER_MEDIAN_ACTIVE_POWER_KW
RECTIFIER_BELOW_MEDIAN_ACTIVE_HOURS RECTIFIER_AT_OR_ABOVE_MEDIAN_ACTIVE_HOURS ENERGY_MEASUREMENT_SOURCE""".split()
# Puissance débitée par le GE plus fine qu'au jour (03/12/2026) : colonnes dont le nom ressemble à ces motifs (ILIKE)
MOTIFS_GE = ["%DG%POWER%", "%GENSET%POWER%", "%GE%ACTIVE%POWER%", "%DG%KW%", "%GENSET%KW%", "%DG%LOAD%", "%GENSET%LOAD%",
             "%GEN%_P_%", "%DG_P%", "%DG%ENERGY%", "%GENSET%ENERGY%"]


class Command(BaseCommand):
    help = "Recherche lecture seule de colonnes Snowflake par nom exact (tables, type, couverture)."

    def add_arguments(self, parser):
        parser.add_argument("--colonnes", default="", help="Noms séparés par des virgules (défaut : liste du 03/12/2026).")
        parser.add_argument("--pays", default="Senegal")
        parser.add_argument("--ge", action="store_true", help="Chercher une puissance GE intrajournalière (motifs MOTIFS_GE).")
        parser.add_argument("--motifs", default="", help="Motifs ILIKE séparés par des virgules (ex. %%DG%%POWER%%).")

    def handle(self, *args, colonnes, pays, ge=False, motifs="", **opts):
        pats = [m.strip() for m in motifs.split(",") if m.strip()] or (MOTIFS_GE if ge else [])
        if pats:
            return self._motifs(pats, pays)
        import snowflake.connector
        from django.conf import settings

        w = self.stdout.write
        wanted = [c.strip().upper() for c in colonnes.split(",") if c.strip()] or DEFAUT

        def connect(db):
            kw = dict(account=settings.SNOWFLAKE_ACCOUNT, user=settings.SNOWFLAKE_USER, warehouse=settings.SNOWFLAKE_WAREHOUSE,
                      role=settings.SNOWFLAKE_ROLE, database=db, login_timeout=getattr(settings, "SNOWFLAKE_LOGIN_TIMEOUT", 30))
            if getattr(settings, "SNOWFLAKE_PRIVATE_KEY_PATH", None):
                kw.update(authenticator="SNOWFLAKE_JWT", private_key_file=settings.SNOWFLAKE_PRIVATE_KEY_PATH)
                if getattr(settings, "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", None):
                    kw["private_key_file_pwd"] = settings.SNOWFLAKE_PRIVATE_KEY_PASSPHRASE
            else:
                kw["password"] = settings.SNOWFLAKE_PASSWORD
            return snowflake.connector.connect(**kw)

        w("=" * 90 + f"\nRECHERCHE DE {len(wanted)} COLONNE(S) DANS SNOWFLAKE (lecture seule)\n" + "=" * 90)
        found: dict[str, list[str]] = {c: [] for c in wanted}
        for db in BASES:
            w(f"\n── {db} ──")
            try:
                conn = connect(db)
            except Exception as e:
                w(f"  connexion impossible : {type(e).__name__}")
                continue
            cur = conn.cursor()
            try:
                cur.execute(f"SELECT TABLE_SCHEMA, TABLE_NAME, UPPER(COLUMN_NAME), DATA_TYPE FROM {db}.INFORMATION_SCHEMA.COLUMNS "
                            "WHERE UPPER(COLUMN_NAME) IN (" + ",".join(["%s"] * len(wanted)) + ") ORDER BY 1, 2", wanted)
                hits = cur.fetchall()
            except Exception as e:
                w(f"  INFORMATION_SCHEMA illisible : {e}")
                conn.close()
                continue
            par_table: dict = {}
            for sch, tab, col, typ in hits:
                par_table.setdefault(f"{db}.{sch}.{tab}", []).append((col, typ))
                found[col].append(f"{db}.{sch}.{tab}")
            if not par_table:
                w("  aucune des colonnes demandées.")
            for fq, cols in par_table.items():
                try:
                    cur.execute(f"SELECT * FROM {fq} LIMIT 0")
                    noms = [d[0].upper() for d in cur.description]
                except Exception:
                    noms = []
                site = next((c for c in ("SITE_ID", "SITE_CODE", "DATA_ID") if c in noms), None)
                datec = next((c for c in ("DATE", "REPORT_DATE", "DAY", "MONTH", "PERIOD_START", "AS_OF_DATE") if c in noms), None)
                where = "WHERE COUNTRY = %(p)s" if "COUNTRY" in noms else ""
                head = f"\n  {fq}  ({len(cols)} colonne(s) trouvée(s) sur {len(wanted)})"
                try:
                    sel = ["COUNT(*)"] + ([f"COUNT(DISTINCT {site})"] if site else []) + ([f'MIN("{datec}")', f'MAX("{datec}")'] if datec else [])
                    cur.execute(f"SELECT {', '.join(sel)} FROM {fq} {where}", {"p": pays})
                    r = list(cur.fetchone())
                    head += f"\n    {r[0]} lignes" + (f", {r[1]} sites ({site})" if site else ", pas de colonne site") \
                        + (f", du {r[-2]} au {r[-1]} ({datec})" if datec else "") + (f", filtre {pays}" if where else ", sans colonne COUNTRY")
                except Exception as e:
                    head += f"\n    comptage impossible ({type(e).__name__})"
                w(head)
                for col, typ in cols:
                    try:
                        cur.execute(f'SELECT COUNT("{col}") FROM {fq} {where}', {"p": pays})
                        n = cur.fetchone()[0]
                        ex = ""
                        if typ.upper() in ("TEXT", "VARCHAR"):
                            cur.execute(f'SELECT "{col}", COUNT(*) FROM {fq} {where} GROUP BY 1 ORDER BY 2 DESC LIMIT 5', {"p": pays})
                            ex = "  valeurs : " + ", ".join(f"{v!r}×{k}" for v, k in cur.fetchall())
                        w(f"    • {col} ({typ}) : {n} valeur(s) renseignée(s){ex}")
                    except Exception as e:
                        w(f"    • {col} ({typ}) : lecture impossible ({type(e).__name__})")
            conn.close()

        w("\n" + "=" * 90 + "\nRÉSUMÉ")
        ok = [c for c in wanted if found[c]]
        ko = [c for c in wanted if not found[c]]
        w(f"  TROUVÉES ({len(ok)}/{len(wanted)}) :")
        for c in ok:
            w(f"    {c} → {', '.join(sorted(set(found[c])))}")
        w(f"  ABSENTES ({len(ko)}/{len(wanted)}) : " + (", ".join(ko) if ko else "aucune"))

    def _motifs(self, pats, pays):
        """Colonnes dont le nom ressemble aux motifs : table, type, et pour chaque table le pas de temps (relevés par site et par jour)."""
        import snowflake.connector
        from django.conf import settings

        w = self.stdout.write
        kw = dict(account=settings.SNOWFLAKE_ACCOUNT, user=settings.SNOWFLAKE_USER, warehouse=settings.SNOWFLAKE_WAREHOUSE,
                  role=settings.SNOWFLAKE_ROLE, login_timeout=getattr(settings, "SNOWFLAKE_LOGIN_TIMEOUT", 30))
        if getattr(settings, "SNOWFLAKE_PRIVATE_KEY_PATH", None):
            kw.update(authenticator="SNOWFLAKE_JWT", private_key_file=settings.SNOWFLAKE_PRIVATE_KEY_PATH)
            if getattr(settings, "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", None):
                kw["private_key_file_pwd"] = settings.SNOWFLAKE_PRIVATE_KEY_PASSPHRASE
        else:
            kw["password"] = settings.SNOWFLAKE_PASSWORD
        w("=" * 90 + f"\nCOLONNES RESSEMBLANT À : {', '.join(pats)} (lecture seule)\n" + "=" * 90)
        for db in BASES:
            w(f"\n── {db} ──")
            try:
                conn = snowflake.connector.connect(database=db, **kw)
                cur = conn.cursor()
                cur.execute(f"SELECT TABLE_SCHEMA||'.'||TABLE_NAME, COLUMN_NAME, DATA_TYPE FROM {db}.INFORMATION_SCHEMA.COLUMNS "
                            "WHERE TABLE_SCHEMA <> 'INFORMATION_SCHEMA' AND (" + " OR ".join(["COLUMN_NAME ILIKE %s"] * len(pats)) + ") ORDER BY 1, 2", pats)
                par: dict = {}
                for t, c, ty in cur.fetchall():
                    par.setdefault(t, []).append(f"{c} ({ty})")
            except Exception as e:
                w(f"  illisible : {type(e).__name__}")
                continue
            if not par:
                w("  rien.")
            for t, cols in par.items():
                fq = f"{db}.{t}"
                try:
                    cur.execute(f"SELECT * FROM {fq} LIMIT 0")
                    noms = [d[0].upper() for d in cur.description]
                    site = next((c for c in ("SITE_ID", "DATA_ID", "ID") if c in noms), None)
                    ts = next((c for c in ("TIMESTAMP", "TS", "DATETIME", "DATE_TIME", "EVENT_TIME") if c in noms), None)
                    day = next((c for c in ("DATE", "REPORT_DATE", "DAY") if c in noms), None)
                    where = "WHERE COUNTRY = %(p)s" if "COUNTRY" in noms else ""
                    grain = ""
                    if site and (ts or day):
                        d = f'CAST("{ts}" AS DATE)' if ts else f'"{day}"'
                        cur.execute(f"SELECT COUNT(*), COUNT(DISTINCT {site}), COUNT(DISTINCT {site}, {d}), MIN({d}), MAX({d}) FROM {fq} {where}", {"p": pays})
                        n, ns, nsd, d0, d1 = cur.fetchone()
                        grain = f" — {n} lignes, {ns} sites, ≈ {round(n / nsd, 1) if nsd else 0} relevé(s) par site et par jour, du {d0} au {d1}"
                except Exception as e:
                    grain = f" — comptage impossible ({type(e).__name__})"
                w(f"  {fq}{grain}\n    {', '.join(cols)[:600]}")
            conn.close()

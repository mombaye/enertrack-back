"""
Inventaire Snowflake, LECTURE SEULE : existe-t-il, par site, un statut de fiabilité du Fuel Sensor (niveau) et du débitmètre (débit),
et des données de débit ? Sert à décider si le statut peut être lu automatiquement ou s'il faut un fichier Excel du Fuel Manager.

    python manage.py snowflake_fiabilite_capteurs            (dans le conteneur web : docker compose exec web python manage.py …)
    python manage.py snowflake_fiabilite_capteurs --pays Senegal --echantillon 5

Uniquement des SELECT sur INFORMATION_SCHEMA et sur les tables trouvées (COUNT, DISTINCT, LIMIT). Aucune écriture.
Identifiants lus dans settings ; jamais affichés.
"""
import re

from django.core.management.base import BaseCommand

BASES = ("DB_GFMS_PROD", "DB_GFMS_ANALYTICS_PROD", "DB_GFMS_ANALYTICS_DEV")
# Colonnes candidates : statut / fiabilité / calibration de capteur, débit / débitmètre.
COLONNES = r"(RELIAB|FIAB|TRUST|VALID|CALIBR|SENSOR_(OK|STATUS|STATE|HEALTH)|HEALTH|FLOW|DEBIT|METER|CONSUMPTION_RATE|LPH|L_H)"
# Tables candidates : capteur, débit, équipement, site.
TABLES = r"(SENSOR|FLOW|DEBIT|METER|DEVICE|EQUIP|ASSET|INVENTOR|SITE|FUEL|GENSET|TANK)"
STATUT = r"(RELIAB|FIAB|TRUST|VALID|CALIBR|STATUS|STATE|HEALTH|_OK$|^IS_|^HAS_)"


class Command(BaseCommand):
    help = "Inventaire lecture seule Snowflake : statut de fiabilité Fuel Sensor / débitmètre et données de débit."

    def add_arguments(self, parser):
        parser.add_argument("--pays", default="Senegal")
        parser.add_argument("--echantillon", type=int, default=5, help="Nombre de valeurs distinctes affichées par colonne de statut.")

    def handle(self, *args, pays, echantillon, **opts):
        import snowflake.connector
        from django.conf import settings

        w = self.stdout.write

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

        w("=" * 90 + "\nINVENTAIRE SNOWFLAKE (lecture seule) — fiabilité Fuel Sensor / débitmètre, données de débit\n" + "=" * 90)
        trouve_statut, trouve_debit = [], []
        for db in BASES:
            w(f"\n── {db} ──")
            try:
                conn = connect(db)
            except Exception as e:
                w(f"  connexion impossible : {type(e).__name__}")
                continue
            cur = conn.cursor()
            try:
                cur.execute(f"SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, DATA_TYPE FROM {db}.INFORMATION_SCHEMA.COLUMNS "
                            "WHERE TABLE_SCHEMA <> 'INFORMATION_SCHEMA' ORDER BY 1, 2, ORDINAL_POSITION")
                cols = cur.fetchall()
            except Exception as e:
                w(f"  INFORMATION_SCHEMA illisible : {e}")
                conn.close()
                continue
            par_table: dict = {}
            for sch, tab, col, typ in cols:
                par_table.setdefault((sch, tab), []).append((col, typ))
            w(f"  {len(par_table)} tables/vues lisibles.")
            for (sch, tab), cs in sorted(par_table.items()):
                hits = [(c, t) for c, t in cs if re.search(COLONNES, c, re.I)]
                if not hits or not re.search(TABLES, tab, re.I):
                    continue
                fq = f"{db}.{sch}.{tab}"
                noms = [c for c, _ in cs]
                site_col = next((c for c in ("SITE_ID", "SITE_CODE", "SITE", "SITE_NAME", "DATA_ID") if c in noms), None)
                pays_col = "COUNTRY" if "COUNTRY" in noms else None
                where = f"WHERE {pays_col} = %(p)s" if pays_col else ""
                try:
                    cur.execute(f"SELECT COUNT(*){f', COUNT(DISTINCT {site_col})' if site_col else ''} FROM {fq} {where}", {"p": pays})
                    r = cur.fetchone()
                    volume = f"{r[0]} lignes" + (f", {r[1]} sites ({site_col})" if site_col else ", pas de colonne site")
                except Exception as e:
                    volume = f"comptage impossible ({type(e).__name__})"
                w(f"\n  {fq}  [{volume}{', filtre ' + pays if pays_col else ', sans colonne COUNTRY'}]")
                w(f"    colonnes site/date : {', '.join(c for c in noms if re.search(r'SITE|DATA_ID|DATE|TIME|COUNTRY', c, re.I))[:300] or '—'}")
                for c, t in hits:
                    ligne = f"    • {c} ({t})"
                    if re.search(STATUT, c, re.I) or t.upper() in ("BOOLEAN", "TEXT", "VARCHAR"):
                        try:
                            cur.execute(f'SELECT "{c}", COUNT(*) FROM {fq} {where} GROUP BY 1 ORDER BY 2 DESC LIMIT {int(echantillon)}', {"p": pays})
                            ligne += "  valeurs : " + ", ".join(f"{v!r}×{n}" for v, n in cur.fetchall())
                        except Exception as e:
                            ligne += f"  valeurs illisibles ({type(e).__name__})"
                        trouve_statut.append(f"{fq}.{c}")
                    if re.search(r"FLOW|DEBIT|METER|RATE|LPH|L_H", c, re.I):
                        trouve_debit.append(f"{fq}.{c}")
                    w(ligne)
            conn.close()

        w("\n" + "=" * 90 + "\nRÉSUMÉ")
        w("  Colonnes de statut / fiabilité candidates : " + (", ".join(trouve_statut) if trouve_statut else "AUCUNE"))
        w("  Colonnes de débit / débitmètre candidates : " + (", ".join(trouve_debit) if trouve_debit else "AUCUNE"))
        w("  (À confirmer avec le Fuel Manager : une colonne candidate n'est pas forcément un statut « déclaré fiable » par site.)")

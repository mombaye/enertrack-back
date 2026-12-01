# fuel_tracking/management/commands/sync_fuel_daily_facts.py
"""
Synchronise les faits bruts Suivi Carburant / CPH (Snowflake, lecture seule)
au grain (country, data_id, date) : inventaire SITE_ESCO_CURRENT puis faits
journaliers des sites du périmètre carburant (même périmètre que le tableau Suivi Conso, décision du 24/11/2026) :
sites avec GE selon l'inventaire (DG_COUNT > 0) + sites qui ont un stock de carburant dans les fichiers de clôture
(DG_COUNT à 0 ou faux dans SITE_ESCO_CURRENT), hors « sans GE et sans cuve » déclarés par Ops.

Usage :
    python manage.py sync_fuel_daily_facts --start 2026-10-01 --end 2026-10-12
    python manage.py sync_fuel_daily_facts --days 3            # J-3 → aujourd'hui
    python manage.py sync_fuel_daily_facts --start 2026-09-01 --end 2026-09-30 --sites DKR_0001,THS_0002 --dry-run
"""
import time
from datetime import date, timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from fuel_tracking.models import FuelDailyFactsSyncRun, FuelSiteDailyFacts, FuelSiteInventory
from fuel_tracking.services import fuel_daily_facts_snowflake as SF


def fuel_stock_sites_between(d_start: date, d_end: date) -> set[str]:
    """Sites (majuscules) qui ont un stock de carburant dans les fichiers de clôture, pour chaque mois de la plage
    (sans ceux déclarés « sans GE et sans cuve » ce mois-là) — mêmes sites que le tableau Suivi Conso."""
    from fuel_tracking.services.conso_comparison import fuel_stock_sites

    out, d = set(), date(d_start.year, d_start.month, 1)
    while d <= d_end:
        out |= fuel_stock_sites(d.strftime("%Y-%m"))
        d = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return out


FACT_FIELDS = [f.name for f in FuelSiteDailyFacts._meta.concrete_fields if not f.primary_key]


def unique_facts(facts: list[dict]) -> tuple[list[dict], int]:
    """Une ligne par (data_id, date) : la dernière occurrence est retenue ; (lignes, nombre de doublons écartés)."""
    by = {}
    for f in facts:
        by[(f["data_id"], f["date"])] = f
    return list(by.values()), len(facts) - len(by)


class Command(BaseCommand):
    help = "Synchronise les faits journaliers Snowflake nécessaires au calcul CPH (lecture seule)."

    def add_arguments(self, parser):
        parser.add_argument("--start", type=date.fromisoformat)
        parser.add_argument("--end", type=date.fromisoformat)
        parser.add_argument("--days", type=int, help="Fenêtre glissante : J-N → aujourd'hui.")
        parser.add_argument("--country", default=None, help="Pays Snowflake (défaut : FUEL_CPH_COUNTRIES).")
        parser.add_argument("--sites", default=None, help="site_id séparés par des virgules.")
        parser.add_argument("--dry-run", action="store_true")

    def say(self, msg: str, style=None) -> None:
        """Affiche tout de suite (y compris derrière un « | tail » ou dans un conteneur sans TTY) : avancement visible."""
        self.stdout.write(style(msg) if style else msg)
        self.stdout.flush()

    def handle(self, *args, **opts):
        today = timezone.localdate()
        t0 = time.monotonic()
        if opts["days"] is not None:
            d_start, d_end = today - timedelta(days=opts["days"]), today
        else:
            d_start, d_end = opts["start"], opts["end"]
        if not d_start or not d_end or d_end < d_start:
            raise CommandError("Préciser --start/--end (YYYY-MM-DD, fin ≥ début) ou --days N.")
        countries = [opts["country"]] if opts["country"] else list(getattr(settings, "FUEL_CPH_COUNTRIES", ["Senegal"]))
        site_filter = {s.strip() for s in opts["sites"].split(",")} if opts["sites"] else None
        dry = opts["dry_run"]

        run = None if dry else FuelDailyFactsSyncRun.objects.create(date_from=d_start, date_to=d_end)
        written = 0
        warnings: list[str] = []
        try:
            for country in countries:
                self.say(f"{country} : lecture de l'inventaire Snowflake (SITE_ESCO_CURRENT)…")
                inventory = SF.fetch_inventory(country)
                self.say(f"{country} : {len(inventory)} DATA_ID dans SITE_ESCO_CURRENT")
                if not dry:
                    FuelSiteInventory.objects.bulk_create(
                        [FuelSiteInventory(**row, synced_at=timezone.now()) for row in inventory],
                        batch_size=1000, update_conflicts=True, unique_fields=["country", "data_id"],
                        update_fields=["site_id", "site_name", "grid_supply", "dg_count", "synced_at"],
                    )
                stock_sites = fuel_stock_sites_between(d_start, d_end)
                from fuel_tracking.services.conso_comparison import base_ge_sites

                bge = base_ge_sites()   # sites du fichier Base GE : affichés dans le Suivi Carburant, donc synchronisés (01/12/2026)
                ge_rows = [r for r in inventory
                           if ((r["dg_count"] or 0) > 0 or (r["site_id"] or "").upper() in stock_sites | bge)
                           and (site_filter is None or r["site_id"] in site_filter)]
                n_dg = sum(1 for r in ge_rows if (r["dg_count"] or 0) > 0)
                n_stock = sum(1 for r in ge_rows if (r["dg_count"] or 0) <= 0 and (r["site_id"] or "").upper() in stock_sites)
                site_by_data_id = {r["data_id"]: r["site_id"] for r in ge_rows}
                windows = list(SF.date_windows(d_start, d_end))
                self.say(f"  {len(ge_rows)} DATA_ID retenus ({n_dg} avec GE dans l'inventaire + {n_stock} avec stock "
                         f"dans les fichiers de clôture + {len(ge_rows) - n_dg - n_stock} du fichier Base GE) — "
                         f"{len(windows)} fenêtre(s) de dates à lire "
                         "(plusieurs minutes possibles, avancement ci-dessous)")

                for n, (w_start, w_end) in enumerate(windows, 1):
                    t = time.monotonic()
                    self.say(f"  [{n}/{len(windows)}] {w_start} → {w_end} : lecture Snowflake en cours…")
                    facts = SF.fetch_daily_facts(list(site_by_data_id), w_start, w_end, country, warnings=warnings)
                    self.say(f"  [{n}/{len(windows)}] {w_start} → {w_end} : {len(facts)} ligne(s) site/jour "
                             f"({time.monotonic() - t:.0f} s)")
                    if dry:
                        continue
                    objs, dup = unique_facts(facts)
                    if dup:
                        warnings.append(f"{w_start} → {w_end} : {dup} ligne(s) site/jour en double dans Snowflake, "
                                        "dernière occurrence retenue")
                    objs = [FuelSiteDailyFacts(country=country, site_id=site_by_data_id[f["data_id"]],
                                               synced_at=timezone.now(), **f) for f in objs]
                    with transaction.atomic():
                        FuelSiteDailyFacts.objects.filter(
                            country=country, data_id__in=list(site_by_data_id), date__gte=w_start, date__lte=w_end,
                        ).delete()
                        # Écriture idempotente : une autre synchro (tâche planifiée, ou synchro à la demande lancée par
                        # l'affichage d'un site) peut écrire les mêmes jours en même temps → mise à jour, jamais d'échec.
                        FuelSiteDailyFacts.objects.bulk_create(
                            objs, batch_size=2000, update_conflicts=True, unique_fields=["country", "data_id", "date"],
                            update_fields=[f for f in FACT_FIELDS if f not in ("country", "data_id", "date")])
                    written += len(objs)
        except Exception as e:
            if run:
                run.status = FuelDailyFactsSyncRun.Status.FAILED
                run.error_message = str(e)
                run.rows_written = written
                run.finished_at = timezone.now()
                run.save()
            raise
        for w in warnings:
            self.say(f"AVERTISSEMENT : {w}", self.style.WARNING)
        if run:
            run.status = FuelDailyFactsSyncRun.Status.SUCCESS
            run.rows_written = written
            run.finished_at = timezone.now()
            # Succès partiel visible dans le journal des synchros (une source manquante n'est jamais silencieuse).
            run.error_message = ("AVERTISSEMENT : " + " | ".join(warnings)) if warnings else None
            run.save()
        self.say(f"Terminé — {written} ligne(s) écrite(s) en {time.monotonic() - t0:.0f} s." if not dry else "DRY RUN — rien écrit.",
                 self.style.SUCCESS)

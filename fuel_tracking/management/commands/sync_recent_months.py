# fuel_tracking/management/commands/sync_recent_months.py
"""
Synchronise les N derniers mois complets (défaut : 2 = M-1 et M courant)
en enchaînant ENOC → Consommation Snowflake → faits journaliers CPH → Réévaluation financière.

Appelé au démarrage du conteneur (docker-compose command / Dockerfile CMD)
pour garantir que la base est à jour sans intervention manuelle — les mois
couverts sont calculés dynamiquement, pas hardcodés.

Usage:
    python manage.py sync_recent_months              # M-1 et M courant
    python manage.py sync_recent_months --months 3   # M-2, M-1 et M courant
    python manage.py sync_recent_months --months 1   # M courant seulement
"""
import time
from contextlib import contextmanager
from datetime import date

from django.core.management.base import BaseCommand

# 14/12/2026 : lancée au démarrage du conteneur web pendant que beat lance les mêmes synchros toutes les 5 min —
# chaque étape prend désormais le même verrou que la tâche planifiée correspondante (écritures concurrentes,
# connexions Snowflake en double). Si le verrou est pris, on attend au plus VERROU_ATTENTE_S puis l'étape est sautée.
VERROU_ATTENTE_S = 10 * 60
VERROU_TTL_S = 2 * 3600
VERROUS = {
    "enoc": "fuel_tracking:lock:sync_enoc_fuel_movements",
    "conso": "fuel_tracking:lock:sync_fuel_consommation",
    "faits": "fuel_tracking:daily_facts_sync_lock",
    "stock": "fuel_tracking:lock:sync_fuel_stock",
}


@contextmanager
def verrou(nom: str, attente_s: int = VERROU_ATTENTE_S):
    """Rend True si le verrou est pris (ou si le cache est indisponible), False si l'étape doit être sautée."""
    from django.core.cache import cache

    key, fin = VERROUS[nom], time.monotonic() + attente_s
    acquired = None
    while True:
        try:
            acquired = cache.add(key, "sync_recent_months", timeout=VERROU_TTL_S)
        except Exception:
            acquired = None                       # cache indisponible : on exécute quand même
        if acquired is not False or time.monotonic() >= fin:
            break
        time.sleep(15)
    try:
        yield acquired is not False
    finally:
        if acquired:
            try:
                cache.delete(key)
            except Exception:
                pass


def _months_back(n: int) -> list[str]:
    """Retourne une liste de n mois [M-(n-1), ..., M courant] au format YYYY-MM."""
    today = date.today()
    months = []
    for i in range(n - 1, -1, -1):
        month = today.month - i
        year = today.year
        while month <= 0:
            month += 12
            year -= 1
        months.append(f"{year}-{month:02d}")
    return months


class Command(BaseCommand):
    help = "Synchronise les N derniers mois (ENOC + Snowflake conso + faits journaliers CPH) — mois calculés dynamiquement"

    def add_arguments(self, parser):
        parser.add_argument(
            "--months",
            type=int,
            default=2,
            help="Nombre de mois à couvrir en remontant depuis le mois courant (défaut : 2)",
        )
        parser.add_argument(
            "--skip-financial",
            action="store_true",
            help="Ne pas relancer recompute_financial_evaluations à la fin",
        )

    def handle(self, *args, **options):
        from django.core.management import call_command

        n = options["months"]
        months = _months_back(n)
        from_month = months[0]
        to_month = months[-1]

        self.stdout.write(f"\n[sync_recent_months] Couverture : {from_month} → {to_month} ({n} mois)")

        # 1. ENOC (mois par mois — sync_enoc_fuel_movements n'accepte qu'un seul mois)
        self.stdout.write("  ── ENOC fuel movements ──")
        with verrou("enoc") as ok:
            for m in (months if ok else []):
                try:
                    call_command("sync_enoc_fuel_movements", month=m)
                except Exception as e:
                    self.stdout.write(self.style.WARNING(f"  ENOC {m} : {e}"))
            if not ok:
                self.stdout.write(self.style.WARNING("  ENOC sautée : synchro planifiée en cours"))

        # 2. Consommation Snowflake (plage from → to en une seule commande)
        self.stdout.write("  ── Consommation Snowflake ──")
        with verrou("conso") as ok:
            try:
                if ok:
                    call_command("sync_fuel_consommation", from_month=from_month, to_month=to_month)
                else:
                    self.stdout.write(self.style.WARNING("  Conso sautée : synchro planifiée en cours"))
            except Exception as e:
                self.stdout.write(self.style.WARNING(f"  Conso Snowflake : {e}"))

        # 3. Faits journaliers CPH (Snowflake, lecture seule) du 1er jour de la
        # fenêtre à aujourd'hui — le calcul CPH se fait ensuite à la demande.
        self.stdout.write("  ── Faits journaliers CPH ──")
        with verrou("faits") as ok:
            try:
                if ok:
                    call_command("sync_fuel_daily_facts", start=date.fromisoformat(f"{from_month}-01"), end=date.today())
                else:
                    self.stdout.write(self.style.WARNING("  Faits journaliers sautés : synchro planifiée en cours"))
            except Exception as e:
                self.stdout.write(self.style.WARNING(f"  Faits journaliers CPH : {e}"))

        # 4. Snapshot stock mensuel fin-de-mois (stock_initial M-1 / stock_final M)
        self.stdout.write("  ── Snapshots stock mensuels ──")
        with verrou("stock") as ok:
            if not ok:
                self.stdout.write(self.style.WARNING("  Stock sauté : synchro planifiée en cours"))
            for m in (months if ok else []):
                try:
                    call_command("sync_fuel_stock", month=m)
                except Exception as e:
                    self.stdout.write(self.style.WARNING(f"  Stock snapshot {m} : {e}"))

            # 5. Stock courant (état présent, sans argument mois)
            self.stdout.write("  ── Stock courant ──")
            try:
                if ok:
                    call_command("sync_fuel_stock")
            except Exception as e:
                self.stdout.write(self.style.WARNING(f"  Stock courant : {e}"))

        # 6. Réévaluation financière sur la même fenêtre
        if not options["skip_financial"]:
            self.stdout.write("  ── Réévaluation financière ──")
            try:
                call_command("recompute_financial_evaluations", months=n)
            except Exception as e:
                self.stdout.write(self.style.WARNING(f"  Financial : {e}"))

        self.stdout.write(self.style.SUCCESS(f"\n[sync_recent_months] Terminé ({from_month} → {to_month})\n"))

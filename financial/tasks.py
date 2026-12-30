# financial/tasks.py
"""
Tâche Celery planifiée (voir CELERY_BEAT_SCHEDULE dans settings.py) pour la
synchronisation automatique de la conso financière (Snowflake Grid/ACM +
Solaire) — jamais planifiée jusqu'ici (2026-09), seulement lancée
manuellement pendant les tests locaux, d'où le badge Snowflake "connecté"
en local mais pas en prod : FinancialConsoSyncRun n'y avait jamais tourné
avec succès, même principe que le trou découvert sur sync_fuel_cph/
sync_fuel_stock (voir fuel_tracking/tasks.py).
"""
import logging

from celery import shared_task

logger = logging.getLogger(__name__)


from fuel_tracking.tasks import _exclusive  # noqa: E402 — même verrou anti-chevauchement que les synchros carburant


# Planifiée toutes les 30 min. Constaté en prod le 2026-11-09 : sans limite de temps ni verrou, 4 exécutions
# lancées à 30-40 min d'écart tournaient encore des heures après (elles se bloquaient mutuellement sur les mêmes
# tables) et occupaient les 4 processus du worker → plus aucune autre tâche, certification figée à 1 %.
# Désormais : une seule exécution à la fois (les suivantes sont ignorées) et arrêt forcé au bout de 45 min.
@shared_task(bind=True, name="financial.sync_financial_conso_auto", soft_time_limit=40 * 60, time_limit=45 * 60)
@_exclusive("financial_conso_sync", 50 * 60)
def sync_financial_conso_auto(self, mois: int = 4):
    # Toutes les 30 min : les 4 derniers mois. La nuit : 13 mois (settings), pour reprendre une correction faite sur Snowflake sur un
    # mois plus ancien. Chaque passage relit tout et remplace : une valeur modifiée à la source est donc reprise.
    from django.core.management import call_command

    try:
        call_command("sync_financial_conso_auto", rolling_months=mois)
    except Exception:
        logger.exception("[financial] Échec sync_financial_conso_auto planifiée")


@shared_task(bind=True, name="financial.lire_factures_aktivco", soft_time_limit=15 * 60, time_limit=20 * 60)
@_exclusive("factures_aktivco", 25 * 60)
def lire_factures_aktivco(self):
    """Après l'import d'un fichier de targets ou de closing : redevances facturées par Aktivco (financial/services/facture_aktivco.py)."""
    from financial.services.facture_aktivco import synchroniser

    return [{k: str(v) for k, v in x.items()} for x in synchroniser()]

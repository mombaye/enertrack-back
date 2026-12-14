# core/tasks.py
"""Tâches planifiées transverses (voir CELERY_BEAT_SCHEDULE)."""
import logging

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(name="core.check_sync_freshness", soft_time_limit=60, time_limit=90)
def check_sync_freshness() -> dict:
    """Toutes les heures : signale (log ERROR) chaque synchronisation qui n'a plus réussi dans son délai.

    Ne relance rien : chaque synchronisation a déjà sa planification et son verrou. Le but est qu'un retard
    de données soit visible dans la surveillance avant que les écrans n'affichent des chiffres périmés.
    """
    from .sync_freshness import A_JOUR, sync_freshness

    etat = sync_freshness()
    for s in etat["sources"]:
        if s["etat"] == A_JOUR:
            continue
        dernier = s["derniere_execution"] or {}
        logger.error(
            "[fraicheur] %s : %s — dernier succès %s (âge %s min, maximum %s min) ; dernière exécution %s%s",
            s["libelle"], s["etat"], s["dernier_succes"] or "jamais", s["age_minutes"], s["age_max_minutes"],
            dernier.get("statut") or "aucune", f" : {dernier['erreur']}" if dernier.get("erreur") else "",
        )
    return {"tout_a_jour": etat["tout_a_jour"], "nb_en_alerte": etat["nb_en_alerte"]}

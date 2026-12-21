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


@shared_task(name="core.sync_referentiel_sites", soft_time_limit=900, time_limit=960)
def sync_referentiel_sites() -> dict:
    """Chaque nuit, avant le référentiel GE : base de sites unique GRID + Carburant. N'écrit que si REFERENTIEL_SITES_SYNC_AUTO=1
    (sinon essai à blanc journalisé), pour qu'un premier passage soit relu avant d'activer l'écriture automatique."""
    from django.conf import settings

    from .services.referentiel_sites import synchroniser

    r = synchroniser(appliquer=settings.REFERENTIEL_SITES_SYNC_AUTO)
    if r["bloque"]:
        logger.error("[referentiel_sites] écriture bloquée : %s sites seraient créés (limite 300) — vérifier les sources", r["crees"])
    logger.info("[referentiel_sites] %s : %s créés, %s mis à jour, %s", "appliqué" if r["applique"] else "essai à blanc",
                r["crees"], r["sites_mis_a_jour"], r["par_champ"])
    return {k: v for k, v in r.items() if k != "changements"}

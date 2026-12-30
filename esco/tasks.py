"""Tâche de nuit Pilotage ESCO (MVP0) : recalcul de l'Évaluation financière (marge GRID) du mois précédent et du mois en
cours, puis génération / fermeture automatique des tickets. Jusqu'ici l'évaluation n'était lancée qu'à la main."""
import logging

from celery import shared_task

logger = logging.getLogger(__name__)


def mois_a_recalculer(aujourd_hui):
    prec = (aujourd_hui.year, aujourd_hui.month - 1) if aujourd_hui.month > 1 else (aujourd_hui.year - 1, 12)
    return [prec, (aujourd_hui.year, aujourd_hui.month)]


def pilotage_esco_nuit(aujourd_hui=None):
    from django.utils import timezone

    from esco.services.tickets import generer_tickets
    from financial.services.facture_aktivco import synchroniser
    from financial.views import _run_financial_evaluation

    aujourd_hui = aujourd_hui or timezone.localdate()
    evals = {}
    try:   # redevances facturées par Aktivco, dans les fichiers importés côté Fuel depuis la veille
        synchroniser()
    except Exception:
        logger.exception("Lecture des redevances facturées en échec")
    for y, m in mois_a_recalculer(aujourd_hui):
        try:
            r = _run_financial_evaluation(y, m)
            evals[f"{y:04d}-{m:02d}"] = {k: r.get(k) for k in ("processed", "ok", "nok", "no_data")}
        except Exception as e:   # un mois en échec n'empêche pas l'autre ni les tickets
            logger.exception("Évaluation financière %s-%02d en échec", y, m)
            evals[f"{y:04d}-{m:02d}"] = {"erreur": str(e)[:300]}
    return {"evaluations": evals, "tickets": generer_tickets(aujourd_hui)}


@shared_task(name="esco.pilotage_nuit", soft_time_limit=40 * 60, time_limit=45 * 60)
def pilotage_nuit():
    r = pilotage_esco_nuit()
    logger.info("Pilotage ESCO nuit : %s", r)
    return r


@shared_task(name="esco.alertes_mail", soft_time_limit=540, time_limit=600)
def alertes_mail():
    """Mail quotidien par responsable (après la génération des tickets de la nuit)."""
    from esco.services.alertes import envoyer_alertes

    r = envoyer_alertes()
    logger.info("Pilotage ESCO alertes mail : %s", r)
    return r

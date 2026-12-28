# estimation/services/batch_auto.py
"""
A8 (note Energy Desk du 22/12/2026) : batch d'estimation lancé automatiquement le 2 de chaque mois pour M−1,
alerte si le batch échoue ou n'est pas terminé sous 24 heures, rapport de batch envoyé à la fin.

Destinataires : variable d'environnement GRID_ESTIMATION_DESTINATAIRES (adresses séparées par des virgules)
et utilisateurs actifs de rôle ESCO NRJ Desk ou Grid Manager ayant un e-mail. Aucun destinataire : rien n'est
envoyé, l'événement est seulement journalisé.
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.core.mail import send_mail
from django.utils import timezone

from ..models import EstimationBatch

logger = logging.getLogger(__name__)

ROLES_DESTINATAIRES = ("NRJ_DESK", "GRID_MANAGER")
DELAI_MAX = timedelta(hours=24)


def destinataires() -> list[str]:
    from django.contrib.auth import get_user_model

    out = list(getattr(settings, "GRID_ESTIMATION_DESTINATAIRES", []) or [])
    for email in (get_user_model().objects
                  .filter(is_active=True, role_esco__in=ROLES_DESTINATAIRES)
                  .exclude(email="").values_list("email", flat=True)):
        if email not in out:
            out.append(email)
    return out


def _envoyer(sujet: str, texte: str) -> bool:
    dest = destinataires()
    if not dest:
        logger.warning("[estimation] aucun destinataire pour « %s »", sujet)
        return False
    try:
        send_mail(sujet, texte, getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@enertrack.local"), dest)
        return True
    except Exception as e:                                       # le batch ne doit jamais échouer à cause du mail
        logger.error("[estimation] envoi « %s » en échec : %s", sujet, e)
        return False


def mois_a_estimer(aujourd_hui=None) -> tuple[int, int]:
    d = aujourd_hui or timezone.localdate()
    return (d.year, d.month - 1) if d.month > 1 else (d.year - 1, 12)


def lancer_batch_mensuel(aujourd_hui=None) -> dict:
    """Crée et lance le batch de M−1, sauf s'il est déjà terminé ou en cours."""
    from ..views import LotVerrouille, _reset_and_launch

    year, month = mois_a_estimer(aujourd_hui)
    existant = EstimationBatch.objects.filter(year=year, month=month).first()
    if existant and existant.status == EstimationBatch.Status.DONE:
        return {"lance": False, "motif": "déjà terminé", "batch_id": existant.id}
    try:
        batch, _, deja = _reset_and_launch(year, month, None)
    except LotVerrouille as e:
        return {"lance": False, "motif": str(e), "batch_id": existant.id if existant else None}
    if deja:
        return {"lance": False, "motif": f"estimation déjà en cours ({batch.label})", "batch_id": batch.id}
    EstimationBatch.objects.filter(pk=batch.pk).update(lance_auto=True, alerte_envoyee_le=None)
    logger.info("[estimation] batch %s lancé automatiquement (#%s)", batch.label, batch.id)
    return {"lance": True, "batch_id": batch.id, "label": batch.label}


def surveiller_batchs_auto(maintenant=None) -> list[int]:
    """Alerte une fois par batch automatique échoué, ou non terminé 24 h après son lancement."""
    maintenant = maintenant or timezone.now()
    alertes = []
    for b in EstimationBatch.objects.filter(lance_auto=True, alerte_envoyee_le__isnull=True).exclude(
            status=EstimationBatch.Status.DONE):
        if b.status == EstimationBatch.Status.FAILED:
            motif = "a échoué"
        elif b.created_at and maintenant - b.created_at > DELAI_MAX:
            motif = "n'est pas terminé 24 heures après son lancement"
        else:
            continue
        texte = (f"Le batch d'estimation de la provision grid {b.label} {motif}.\n"
                 f"Statut : {b.get_status_display()} · sites : {b.total}\n"
                 f"{b.fms_erreur or ''}\n\nÀ relancer depuis EnerTrack (Conso & estimation).")
        _envoyer(f"[EnerTrack] Batch d'estimation {b.label} : {motif}", texte)
        EstimationBatch.objects.filter(pk=b.pk).update(alerte_envoyee_le=maintenant)
        alertes.append(b.id)
    return alertes


def texte_rapport(batch: EstimationBatch) -> str:
    r = batch.rapport or {}
    s = r.get("s") or {}
    ind = r.get("indicateurs") or {}
    fiab = r.get("fiabilite") or {}
    fourchette = fiab.get("fourchette")

    def m(v):
        return "n.d." if v is None else f"{v / 1e6:,.1f} M".replace(",", " ").replace(".", ",")

    comp = r.get("montants_par_composante") or {}
    lignes = [
        f"Batch d'estimation {batch.label} terminé ({batch.total} sites).",
        "",
        "Complétude (A1)",
        f"  sites attendus : {r.get('attendus', 'n.d.')} · estimés : {r.get('estimes', 'n.d.')} · "
        f"non estimés : {r.get('non_estimes', 'n.d.')}",
        f"  non estimés par motif : {r.get('nc_par_motif') or {}}",
        f"  provision Grid Manager {r.get('provision_gm_mois', '')} : {r.get('provision_gm_nb', 0)} sites, "
        f"{r.get('provision_gm_absents_sans_motif', 'n.d.')} absents du batch",
        f"  sites de la provision inconnus du référentiel : {len(r.get('sites_inconnus_provision_gm') or [])}",
        "",
        f"HISTO_OUTLIER (A2) : {ind.get('HISTO_OUTLIER', 0)} · factures suspectes : {ind.get('FACTURE_SUSPECTE', 0)}",
        f"S (A3) : retenu {s.get('retenu', 'n.d.')} · brut {s.get('brut', 'n.d.')} sur {s.get('nb_sites', 'n.d.')} "
        f"sites ({s.get('periode', '')})" + (" · HORS BORNES, validation Energy Desk requise" if s.get("hors_bornes") else ""),
        f"K_CAP (A4) : {ind.get('K_CAP', 0)} · K site instable : {ind.get('K_SITE_INSTABLE', 0)}",
        f"Indice de fiabilité (A7) : {fiab.get('indice') if fiab.get('indice') is not None else 'n.d.'} / 100 · sites par classe : "
        + (", ".join(f"{c['classe']} {c['sites']}" for c in fiab.get("classes") or []) or "n.d."),
        "Fourchette prudente du facturé : " + (f"{m(fourchette['bas'])} à {m(fourchette['haut'])} FCFA HT" if fourchette else
                                              "n.d. (pas assez de factures certifiées)"),
        "",
        "Montants HT : " + (" · ".join(f"{k} {m(v)}" for k, v in comp.items()) or "n.d."),
        f"Statut de la provision : {batch.get_statut_provision_display()}. Le Grid Manager la revoit et la valide dans EnerTrack.",
    ]
    return "\n".join(lignes)


def envoyer_rapport(batch: EstimationBatch) -> bool:
    return _envoyer(f"[EnerTrack] Rapport du batch d'estimation {batch.label}", texte_rapport(batch))

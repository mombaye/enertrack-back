# certification/tasks.py — v5
#
# CHANGEMENTS v5 (par rapport à v4.1) :
#   1. DÉCORRÉLATION alerte ↔ certification dans _apply_certification_rules :
#      - flag_mesure_alert est désormais calculé INDÉPENDAMMENT du statut
#      - une facture peut être CERTIFIED_FMS + flag_mesure_alert=True
#      - MESURE_A_VERIFIER est réservé aux non-certifiées avec alerte
#
#   2. GARDE-FOU cohérence interne (nouveau) :
#      - si |ratio_fms_periode - ratio_fms_30j| > 0,5 → flag_mesure_alert=True
#      - attrape les cas où une fenêtre SQL est vérolée par un point aberrant
#        que l'autre ne capte pas (ex KLD_2007 : 6,27 vs 0,93)
#
#   3. LOGS enrichis pour distinguer "certifié sain" de "certifié + alerte"
#
# Pas de changement modèle / migration. Les compteurs continuent de fonctionner :
# `mesure_alert` reste mappé sur le statut MESURE_A_VERIFIER (non-certifié + alerte),
# ce qui garde la barre de progression cohérente (segments mutuellement exclusifs).

import logging
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from celery import shared_task
from django.db import DatabaseError, transaction
from django.core.cache import cache
from django.db.models import F
from django.utils import timezone

from .models import STATUS_COUNTER_FIELDS, CertificationBatch, CertificationResult, CertificationStatusHistory
from .services.efms import EfmsConnectionError, EfmsQueryError
from .services.snowflake_efms import SnowflakeEfmsService as EfmsService
from .services.billing_check import check_montant_coherence

logger = logging.getLogger(__name__)

D0 = Decimal("0")

# ─── Seuils (dossier v1.1, CE-09 / TR-02) ────────────────────────────────────
# Lus dans les paramètres datés (billing.GridParameter) à la date de la période :
#   SEUIL_CERTIF_MESURE      |mesure / facturé − 1| ≤ 5 %  → certifiée
#   SEUIL_ANALYSE_MESURE     écart ≤ 50 % → analyses à faire ; au-delà → mesure à vérifier
#   SEUIL_INCOHERENCE_RATIOS |ratio période − ratio 30 j| maximal


def _seuils_mesure(invoice) -> tuple[Decimal, Decimal, Decimal]:
    from billing.senelec_engine import get_params
    p = get_params(invoice.date_debut_periode or invoice.date_comptable_facture)
    return (Decimal(str(p["SEUIL_CERTIF_MESURE"])),
            Decimal(str(p["SEUIL_ANALYSE_MESURE"])),
            Decimal(str(p["SEUIL_INCOHERENCE_RATIOS"])))


def _ecart(ratio) -> Decimal | None:
    """Écart de mesure borné des deux côtés : |ratio − 1| (CE-09)."""
    return None if ratio is None else abs(ratio - Decimal("1"))


def _dans_tolerance(ratio, seuil) -> bool:
    e = _ecart(ratio)
    return e is not None and e <= seuil


def _safe_div(a, b) -> Decimal | None:
    try:
        a = Decimal(str(a))
        b = Decimal(str(b))
        if b == D0:
            return None
        return a / b
    except (InvalidOperation, TypeError):
        return None


def _fetch_internal_history(invoice) -> tuple[Decimal | None, Decimal | None]:
    from billing.models import MonthlySynthesis
    if not invoice.site_id:
        return None, None
    qs = (
        MonthlySynthesis.objects
        .filter(source__site_id=invoice.site_id)
        .exclude(source_id=invoice.id)
        .exclude(conso__isnull=True)
        .exclude(conso=D0)
        .order_by("-year", "-month")
        .values("conso", "period_total_days", "days_covered")
    )
    last_conso = None
    consos_30j = []
    for row in qs[:3]:
        days = row["days_covered"]
        if days and days > 0:
            conso_30j = Decimal(str(row["conso"])) * 30 / Decimal(str(days))
            consos_30j.append(conso_30j)
            if last_conso is None:
                last_conso = conso_30j
    if not consos_30j:
        return None, None
    return last_conso, sum(consos_30j) / Decimal(str(len(consos_30j)))


# ═════════════════════════════════════════════════════════════════════════════
# ÉTAPE 4 — DOUBLONS DE PÉRIODE / ÉTAPE 5 — CONTINUITÉ DES INDEX
# ═════════════════════════════════════════════════════════════════════════════

def _check_period_duplicate(invoice):
    """Étape 4 : facture du même contrat déjà reçue dont la période chevauche celle-ci.

    « Historique » = factures d'un import antérieur (ou plus anciennes dans le même fichier), hors facture annulée
    et hors réimport de la même facture (même numéro). Les factures successives d'un contrat s'enchaînent sans se
    chevaucher (début = fin précédente + 1 jour) : seul un vrai chevauchement est un doublon.
    Retourne (statut, facture historique) ou (None, None). Doublon payé → « Période déjà facturée », sinon
    (impayé ou paiement non renseigné) → « Période facturée Impayée ».
    """
    from django.db.models import Q
    from billing.models import SonatelInvoice

    if not (invoice.date_debut_periode and invoice.date_fin_periode):
        return None, None
    d1, d2 = invoice.date_debut_periode, invoice.date_fin_periode
    # CE-03 : intersection d'intervalles, l'égalité de bornes (relève du jour de la bascule) n'étant pas un
    # chevauchement ; une période identique reste un doublon, même d'un seul jour.
    hist = list(
        SonatelInvoice.objects.filter(numero_compte_contrat=invoice.numero_compte_contrat)
        .filter(Q(date_debut_periode__lt=d2, date_fin_periode__gt=d1)
                | Q(date_debut_periode=d1, date_fin_periode=d2))
        .filter(Q(batch__imported_at__lt=invoice.batch.imported_at) | Q(batch_id=invoice.batch_id, id__lt=invoice.id))
        .exclude(numero_facture=invoice.numero_facture)
        .exclude(payment_status=SonatelInvoice.PaymentStatus.CANCELLED)
        .order_by("-date_fin_periode", "-id")
    )
    if not hist:
        return None, None
    paid = [h for h in hist if h.payment_status == SonatelInvoice.PaymentStatus.PAID]
    if paid:
        return CertificationResult.Status.PERIODE_DEJA_FACTUREE, paid[0]
    return CertificationResult.Status.PERIODE_IMPAYEE, hist[0]


def _index_observations(invoice) -> tuple[bool, bool, list[str]]:
    """Étape 5 : ancien index (K1, K2, réactif, H1) = nouvel index de la facture précédente du contrat, et aucun
    index décroissant (CE-17) ; index K1/K2 identiques = facture estimée. Observation seulement : le traitement
    continue. Retourne (incohérence, estimée, observations)."""
    from billing.models import SonatelInvoice

    obs, incoherent, estimee = [], False, False
    a1, a2, n1, n2 = (invoice.ancien_index_k1, invoice.ancien_index_k2, invoice.nouvel_index_k1, invoice.nouvel_index_k2)
    if a1 is not None and n1 is not None and a1 == n1 and (a2 is None or n2 is None or a2 == n2):
        estimee = True
        obs.append("Facture estimée : ancien et nouvel index identiques")
    if invoice.date_debut_periode:
        prev = (
            SonatelInvoice.objects.filter(numero_compte_contrat=invoice.numero_compte_contrat,
                                          date_fin_periode__lt=invoice.date_debut_periode)
            .exclude(numero_facture=invoice.numero_facture)
            .exclude(payment_status=SonatelInvoice.PaymentStatus.CANCELLED)
            .order_by("-date_fin_periode", "-id").first()
        )
        if prev is not None:
            for k, champ in _REGISTRES_INDEX:
                cur, before = getattr(invoice, f"ancien_index_{champ}"), getattr(prev, f"nouvel_index_{champ}")
                if cur is not None and before is not None and cur != before:
                    incoherent = True
                    obs.append(f"Incohérence index {k} : ancien index {cur:g} ≠ nouvel index {before:g} "
                               f"de la facture précédente {prev.numero_facture}")
    # CE-17 : un index ne décroît jamais sans changement de compteur déclaré.
    for k, champ in _REGISTRES_INDEX:
        ai, ni = getattr(invoice, f"ancien_index_{champ}"), getattr(invoice, f"nouvel_index_{champ}")
        if ai is not None and ni is not None and ni < ai:
            incoherent = True
            obs.append(f"Index {k} décroissant : nouvel index {ni:g} < ancien index {ai:g}")
    return incoherent, estimee, obs


# Registres chaînés d'une facture à la suivante (CE-17). H2 n'est pas importé (TR-05).
_REGISTRES_INDEX = (("K1", "k1"), ("K2", "k2"), ("réactif", "reactif"), ("H1", "h1"))


def _record_status(result, from_status, source=None, user=None, comment=None):
    CertificationStatusHistory.objects.create(
        result=result, from_status=from_status, to_status=result.status,
        source=source or CertificationStatusHistory.Source.AUTO, changed_by=user, comment=comment,
    )


# ═════════════════════════════════════════════════════════════════════════════
# RÈGLES DE CERTIFICATION — v5
# ═════════════════════════════════════════════════════════════════════════════

def _conso_facturee_hors_pertes(result) -> tuple:
    """(conso période, conso 30 j) facturées sans la majoration transformateur (CE-12).

    La majoration n'est retirée que si la facture prouve qu'elle est incluse dans la conso facturée :
    conso facturée = Σ (nouvel − ancien index K1/K2) + rappels + majorations, à 1 kWh près. Sinon (BT, index
    absents, conso déjà nette) la conso facturée est reprise telle quelle : jamais de retrait supposé.
    """
    fact_p, fact_30 = result.conso_facturee_periode, result.conso_facturee_30j
    inv = result.invoice
    ma = sum((Decimal(str(x)) for x in (inv.majoration_k1, inv.majoration_k2) if x is not None), Decimal("0"))
    champs = (inv.nouvel_index_k1, inv.ancien_index_k1, inv.nouvel_index_k2, inv.ancien_index_k2)
    if fact_p is None or ma <= 0 or any(x is None for x in champs):
        return fact_p, fact_30
    index = sum(Decimal(str(n)) - Decimal(str(a)) for n, a in zip(champs[::2], champs[1::2]))
    rappels = sum((Decimal(str(x)) for x in (inv.rappel_k1, inv.rappel_k2) if x is not None), Decimal("0"))
    fact_p = Decimal(str(fact_p))
    if abs(fact_p - (index + rappels + ma)) > 1 or fact_p - ma <= 0:
        return fact_p, fact_30
    net = fact_p - ma
    nb_j = result.nb_jours_facturation
    return net, (net * 30 / Decimal(str(nb_j)) if nb_j else fact_30)


def _apply_certification_rules(result: CertificationResult) -> None:
    """
    v5 — Décorrélation alerte / certification + garde-fou cohérence interne.

    Source PRIMAIRE : Grid (conso_fms_*)
    Source FALLBACK : ACM (acm_available=True)

    DÉCISIONS DÉSORMAIS ORTHOGONALES :

    • flag_mesure_alert (booléen) : alerte sur la mesure FMS / historique
        - |ratio − 1| > Seuil_Mesure (50 %) des deux côtés
        - |ratio_periode - ratio_30j| > 50pts (incohérence interne v5)

    • status : écart borné des deux côtés (dossier v1.1, CE-09)
        - CERTIFIED_FMS    : |ratio FMS période − 1| OU |ratio 30j − 1| ≤ Seuil_Certif (5 %)
        - CERTIFIED_SENELEC: |ratio histo 3M − 1| ≤ Seuil_Certif
        - MESURE_A_VERIFIER: aucune certif + flag_mesure_alert=True
        - NEEDS_REVIEW     : aucune certif + pas d'alerte

    Conséquence : 4 cas possibles
        (A) CERTIFIED + flag=False        → certifié sain
        (B) CERTIFIED + flag=True         → certifié mais mesure suspecte (à investiguer)
        (C) MESURE_A_VERIFIER + flag=True → non certifié + mesure suspecte (combo perdant)
        (D) NEEDS_REVIEW + flag=False     → non certifié, mesure correcte, simple écart 50-95%
    """
    fact_30 = result.conso_facturee_30j
    # CE-12 : le compteur SENELEC est en amont du transformateur, le FMS / l'ACM en aval. Les mesures du site
    # se comparent à la conso facturée sans les pertes transformateur ; l'historique facturé, lui, les contient.
    fact_p_site, fact_30_site = _conso_facturee_hors_pertes(result)

    # ── Calcul des ratios ────────────────────────────────────────────────────
    result.ratio_fms_periode = _safe_div(result.conso_fms_periode, fact_p_site)
    result.ratio_fms_30j     = _safe_div(result.conso_fms_30j,     fact_30_site)
    result.ratio_histo_3mois = _safe_div(result.histo_3mois_avg,   fact_30)

    # Ratios ACM informatifs (toujours calculés si donnée ACM dispo)
    if result.estim_conso_acm_periode is not None or result.estim_conso_acm_30j is not None:
        result.ratio_acm_periode = _safe_div(result.estim_conso_acm_periode, fact_p_site)
        result.ratio_acm_30j     = _safe_div(result.estim_conso_acm_30j,     fact_30_site)

    seuil_certif, seuil_analyse, seuil_incoherence = _seuils_mesure(result.invoice)

    # ── 1. CALCUL DU FLAG_MESURE_ALERT (indépendant du statut) ───────────────
    flag_mesure = False
    triggers    = []

    def _check(ratio, label):
        nonlocal flag_mesure
        if ratio is None:
            return
        if _ecart(ratio) > seuil_analyse:
            flag_mesure = True
            sens = "<" if ratio < Decimal("1") else ">"
            triggers.append(f"{label} écart{sens}{seuil_analyse:.0%} ({ratio:.3f})")

    # Alertes bidirectionnelles classiques (v4.1)
    if result.fms_available:
        _check(result.ratio_fms_periode, "FMS_p")
        _check(result.ratio_fms_30j,     "FMS_30j")
    _check(result.ratio_histo_3mois, "Histo")

    # ✅ v5 — Garde-fou cohérence interne période ↔ 30j
    # Sur des factures de ~30 jours, les deux ratios doivent être proches.
    # Un écart > 0,5 (50pts) signe une fenêtre vérolée par un point aberrant
    # capté par une fenêtre SQL et pas par l'autre.
    # Cas typique : KLD_2007 facture 7541624499 → r_p=5,52 vs r_30j=0,92
    # (aujourd'hui certifié à tort, demain flaggé).
    if (result.fms_available
        and result.ratio_fms_periode is not None
        and result.ratio_fms_30j is not None):
        ecart_fms = abs(result.ratio_fms_periode - result.ratio_fms_30j)
        if ecart_fms > seuil_incoherence:
            flag_mesure = True
            triggers.append(f"incoherence_FMS_p_vs_30j ({ecart_fms:.2f})")

    result.flag_mesure_alert = flag_mesure

    # ── 2. ALERTE MESURE PRIORITAIRE (cahier des charges v4, étape 9) ─────────
    # « Avant toute vérification de seuil » : une mesure suspecte passe en « Mesure à vérifier »,
    # résolue ensuite par Approuver / Rejeter après vérification de la facture ET de la source.
    if flag_mesure:
        result.status = CertificationResult.Status.MESURE_A_VERIFIER
        result.certified_by_rule = None
        logger.info("[rules] %s → MESURE_A_VERIFIER | %s", result.invoice.numero_facture, " | ".join(triggers))
        return

    # ── 3. COHÉRENCES 1 (FMS) PUIS 2 (Senelec) ───────────────────────────────
    # Cohérence 1 : FMS (Grid primaire ou ACM fallback)
    if result.fms_available:
        fms_ok = (
            _dans_tolerance(result.ratio_fms_periode, seuil_certif)
            or _dans_tolerance(result.ratio_fms_30j, seuil_certif)
        )
        if fms_ok:
            result.status = CertificationResult.Status.CERTIFIED_FMS
            if result.acm_available:
                result.certified_by_rule = (
                    CertificationResult.CertifiedByRule.ACM_PERIODE
                    if _dans_tolerance(result.ratio_acm_periode, seuil_certif)
                    else CertificationResult.CertifiedByRule.ACM_30J
                )
            else:
                result.certified_by_rule = (
                    CertificationResult.CertifiedByRule.FMS_PERIODE
                    if _dans_tolerance(result.ratio_fms_periode, seuil_certif)
                    else CertificationResult.CertifiedByRule.FMS_30J
                )
            log_suffix = "  ⚠ AVEC ALERTE MESURE" if flag_mesure else ""
            logger.info(
                "[rules] %s → CERTIFIED_FMS rule=%s acm_fallback=%s%s | triggers=%s",
                result.invoice.numero_facture, result.certified_by_rule,
                result.acm_available, log_suffix,
                " | ".join(triggers) if triggers else "—",
            )
            return

    # Cohérence 2 : Historique
    if _dans_tolerance(result.ratio_histo_3mois, seuil_certif):
        result.status            = CertificationResult.Status.CERTIFIED_SENELEC
        result.certified_by_rule = CertificationResult.CertifiedByRule.HISTO_3MOIS
        log_suffix = "  ⚠ AVEC ALERTE MESURE" if flag_mesure else ""
        logger.info(
            "[rules] %s → CERTIFIED_SENELEC%s | triggers=%s",
            result.invoice.numero_facture, log_suffix,
            " | ".join(triggers) if triggers else "—",
        )
        return

    # Aucune certification : « Analyses FMS à faire » si une mesure FMS existe (ratios hors seuil),
    # sinon « Analyses Senelec à faire » (historique hors seuil ou absent).
    result.status = (CertificationResult.Status.NEEDS_REVIEW if result.fms_available
                     else CertificationResult.Status.ANALYSES_SENELEC)
    logger.info("[rules] %s → %s", result.invoice.numero_facture, result.status)


# ═════════════════════════════════════════════════════════════════════════════
# COMPTEURS BATCH
# ═════════════════════════════════════════════════════════════════════════════

# Note : `mesure_alert` reste mappé au statut MESURE_A_VERIFIER (non-certifié+alerte)
# pour garder la barre de progression cohérente (segments mutuellement exclusifs).
# Le total des certifiées-avec-alerte se voit au niveau des lignes (icône + bg peach)
# et via le filtre "Alertes seulement" qui filtre sur flag_mesure_alert=True.
_STATUS_TO_COUNTER = STATUS_COUNTER_FIELDS


def _increment_batch_counter(cert_batch_id: int, status: str) -> None:
    counter_field = _STATUS_TO_COUNTER.get(status)
    if counter_field:
        CertificationBatch.objects.filter(pk=cert_batch_id).update(
            **{counter_field: F(counter_field) + 1}
        )


# ═════════════════════════════════════════════════════════════════════════════
# TÂCHES CELERY (inchangées par rapport à v4.1)
# ═════════════════════════════════════════════════════════════════════════════

@shared_task(bind=True, max_retries=2, default_retry_delay=60,
             name="certification.certify_single_invoice")
def certify_single_invoice(self, result_id: int) -> dict:
    try:
        result = CertificationResult.objects.select_related(
            "invoice", "site", "cert_batch"
        ).get(id=result_id)
    except CertificationResult.DoesNotExist:
        logger.error(f"[certify] CertificationResult #{result_id} introuvable.")
        return {"result_id": result_id, "status": "ERROR", "error": "not_found"}

    try:
        return _certify_result(result, EfmsService(cert_batch=result.cert_batch))
    except Exception as exc:
        logger.exception(f"[certify] Erreur inattendue result #{result_id}: {exc}")
        raise self.retry(exc=exc)


def _certify_result(result, efms) -> dict:
    """Calcul complet d'UNE facture (étapes 4 à 8) et enregistrement de son statut. `efms` fournit les valeurs
    préchargées (get_prefetched_entries) et, si une entrée manque, les requêtes de repli. Lève en cas d'erreur."""
    result_id     = result.id
    invoice       = result.invoice
    cert_batch_id = result.cert_batch_id
    site_id       = result.site.site_id


    # ── Étape 4 : Normalisation conso facturée ────────────────────────────
    nb_jours = None
    if invoice.date_debut_periode and invoice.date_fin_periode:
        nb_jours = (invoice.date_fin_periode - invoice.date_debut_periode).days + 1

    conso_p   = invoice.conso_facturee
    conso_30j = (
        Decimal(str(conso_p)) * 30 / Decimal(str(nb_jours))
        if conso_p and nb_jours and nb_jours > 0 else None
    )

    result.conso_facturee_periode = conso_p
    result.nb_jours_facturation   = nb_jours
    result.conso_facturee_30j     = conso_30j
    previous_status = result.status

    # ── Étape 5 (cahier v4) : continuité des index — observation, traitement non bloqué ──
    result.flag_index_incoherent, result.flag_facture_estimee, observations = _index_observations(invoice)

    # ── Étape 4 (cahier v4) : doublon de période → rejet automatique, arrêt du traitement ──
    dup_status, dup = _check_period_duplicate(invoice)
    if dup_status:
        result.status = dup_status
        result.doublon_facture = dup.numero_facture
        observations.insert(0, f"Période {dup.date_debut_periode:%d/%m/%Y} – {dup.date_fin_periode:%d/%m/%Y} "
                               f"déjà facturée (facture {dup.numero_facture}, "
                               f"{dup.get_payment_status_display() if dup.payment_status else 'paiement non renseigné'})")
        result.observations = "\n".join(observations) or None
        return _save_result(result, previous_status)

    date_debut = invoice.date_debut_periode
    date_fin   = invoice.date_fin_periode

    # ── Étape 5 : Source PRIMAIRE — Grid ─────────────────────────────────
    # Une lecture de cache par source. Entrée présente mais vide = le préchargement a déjà interrogé
    # Snowflake pour cette période exacte sans rien trouver : les requêtes de repli (mêmes fenêtres,
    # mêmes filtres) redonneraient le même « rien », au prix de 3 connexions par facture.
    grid_entry, acm_entry = (
        efms.get_prefetched_entries(cert_batch_id, site_id, date_debut, date_fin)
        if date_debut and date_fin else (None, None)
    )
    grid_p, grid_30j, last_month = (
        (grid_entry.get("periode"), grid_entry.get("30j"), grid_entry.get("last_month_date"))
        if grid_entry else (None, None, None)
    )

    if grid_p is None and grid_30j is None and grid_entry is None and date_debut and date_fin:
        try:
            grid_p, method = efms.get_conso_periode(site_id, date_debut, date_fin)
            if grid_p is None:
                grid_30j_val, last_month = efms.get_conso_last_complete_month(site_id, date_debut)
                grid_30j = grid_30j_val
            else:
                grid_30j = grid_p * 30 / Decimal(str(nb_jours)) if nb_jours else None
        except EfmsConnectionError as e:
            result.fms_error = f"Snowflake inaccessible : {e}"
        except EfmsQueryError as e:
            result.fms_error = str(e)

    if grid_p is not None or grid_30j is not None:
        # Grid disponible → source principale
        result.fms_available           = True
        result.conso_fms_periode       = grid_p
        result.conso_fms_30j           = grid_30j
        result.fms_last_complete_month = last_month

        # Charger ACM informatif (Grid primaire mais ACM affiché)
        acm_p_info, acm_30j_info = (
            (acm_entry.get("periode"), acm_entry.get("30j")) if acm_entry else (None, None)
        )
        if acm_p_info is not None or acm_30j_info is not None:
            result.estim_conso_acm_periode = acm_p_info
            result.estim_conso_acm_30j     = acm_30j_info

    else:
        # ── Étape 5B : Fallback — ACM ─────────────────────────────────────
        acm_p, acm_30j = (
            (acm_entry.get("periode"), acm_entry.get("30j")) if acm_entry else (None, None)
        )

        if acm_p is None and acm_30j is None and acm_entry is None and date_debut and date_fin:
            try:
                acm_p, acm_30j = efms.get_conso_acm(site_id, date_debut, date_fin)
            except EfmsConnectionError as e:
                result.acm_error = f"Snowflake inaccessible : {e}"
            except EfmsQueryError as e:
                result.acm_error = str(e)

        if acm_p is not None or acm_30j is not None:
            result.fms_available           = True
            result.conso_fms_periode       = acm_p
            result.conso_fms_30j           = acm_30j
            result.acm_available           = True
            result.estim_conso_acm_periode = acm_p
            result.estim_conso_acm_30j     = acm_30j
        else:
            result.fms_available = False
            if not result.fms_error and not result.acm_error:
                result.fms_error = "Grid et ACM indisponibles pour ce site"

    # ── Étape 6 : Historique interne Senelec ─────────────────────────────
    result.histo_last_conso, result.histo_3mois_avg = _fetch_internal_history(invoice)

    # ── Étape 7 : Règles de certification (v5) ────────────────────────────
    _apply_certification_rules(result)

    # ── Étape 8 : Cohérence montant ───────────────────────────────────────
    try:
        mhtva, variation, coherent, err8 = check_montant_coherence(invoice)
        result.montant_htva_calcule  = mhtva
        result.variation_montant_pct = variation
        result.montant_coherent      = coherent
        result.montant_check_error   = err8
    except Exception as exc8:
        result.montant_check_error = f"Erreur étape 8: {exc8}"

    # ── Étape 10 (cahier v4) : consommation certifiée mais montant HTVA hors tolérance (≥ 7 %) ──
    if result.montant_coherent is False and result.status in (CertificationResult.Status.CERTIFIED_FMS,
                                                               CertificationResult.Status.CERTIFIED_SENELEC):
        result.status = CertificationResult.Status.MONTANT_NON_COHERENT

    # ── Contrôles du dossier v1.1 (C01, C03, C04, C08, C15, C16, C22, C27) ──
    try:
        from certification.services.controles_v11 import evaluer
        result.controles = evaluer(result)
    except Exception as exc_c:
        logger.exception("[certification] contrôles v1.1 en échec pour %s", invoice.numero_facture)
        result.controles = [{"code": "V11", "resultat": "NON_EVALUABLE", "message": f"Erreur : {exc_c}"}]
    for c in result.controles:
        if c["resultat"] == "KO":
            observations.append(f"{c['code']} : {c['message']}")
    # C15 : consommation physiquement impossible → une facture certifiée passe en revue
    if any(c["code"] == "C15" and c["resultat"] == "KO" for c in result.controles) and result.is_certified:
        result.status = CertificationResult.Status.NEEDS_REVIEW

    result.observations = "\n".join(observations) or None
    return _save_result(result, previous_status)


def _save_result(result, previous_status) -> dict:
    """Étape 11 : statut attribué, horodaté et historisé. Un statut certifié automatiquement est clôturé."""
    result_id, cert_batch_id = result.id, result.cert_batch_id
    now = timezone.now()
    result.date_statut = now
    if result.is_certified:
        result.date_cloture = now
    # force_update : si la campagne a été supprimée pendant le calcul, ne jamais recréer le résultat.
    try:
        with transaction.atomic():  # point de sauvegarde : l'échec n'invalide pas la transaction englobante
            result.save(force_update=True)
            _record_status(result, previous_status)
    except DatabaseError:
        if not CertificationResult.objects.filter(pk=result_id).exists():
            logger.info("[certify] #%d : campagne supprimée pendant le calcul — abandon", result_id)
            return {"result_id": result_id, "status": "CANCELLED"}
        raise
    _increment_batch_counter(cert_batch_id, result.status)

    logger.info(
        "[certify] #%d → %s | rule=%s | grid=%s | acm_fallback=%s | acm_info=%s | alert=%s",
        result_id, result.status, result.certified_by_rule,
        result.fms_available and not result.acm_available,
        result.acm_available,
        result.estim_conso_acm_periode is not None,
        result.flag_mesure_alert,
    )
    return {"result_id": result_id, "status": result.status}


@shared_task(name="certification.finalize_certification_batch")
def finalize_certification_batch(results: list, cert_batch_id: int) -> dict:
    try:
        batch = CertificationBatch.objects.get(id=cert_batch_id)
    except CertificationBatch.DoesNotExist:
        return {"error": "batch_not_found"}

    batch.refresh_counters()
    batch.status      = CertificationBatch.Status.DONE
    batch.finished_at = timezone.now()
    batch.save(update_fields=["status", "finished_at"])
    return {
        "cert_batch_id":     cert_batch_id,
        "status":            "DONE",
        "total":             batch.total,
        "certified_fms":     batch.certified_fms,
        "certified_senelec": batch.certified_senelec,
        "needs_review":      batch.needs_review,
        "unknown_contract":  batch.unknown_contract,
        "fms_unavailable":   batch.fms_unavailable,
        "mesure_alert":      batch.mesure_alert,
    }


def _contract_key(value):
    """Clé de comparaison d'un numéro de contrat : « 22005301879 », « 22005301879.0 » et 22005301879 se valent."""
    if value is None:
        return None
    s = str(value).strip()
    if s.endswith(".0"):
        s = s[:-2]
    if s.isdigit():
        s = s.lstrip("0") or "0"
    return s or None


def _sites_for_unlinked_invoices(invoices) -> dict:
    """Contrat → Site (tous périmètres) pour les factures importées sans site rattaché.

    Sources, par ordre de priorité :
      1. table contrat → site (ContractSiteLink) ;
      2. numéro de contrat porté par la fiche site de la plateforme (core.Site.contract_number) ;
      3. sites mis à jour dans Pilotage Grid (/pilotage-grid/sites : PgSite.contrat → site_key),
         rattachés au site de la plateforme portant le même identifiant.
    Un contrat introuvable partout reste « Inconnu » : on n'invente aucun rattachement.
    """
    from billing.models import ContractSiteLink
    from core.models import Site
    from pilotage_grid.models import PgSite

    wanted = {}
    for c in invoices.filter(site__isnull=True).values_list("numero_compte_contrat", flat=True):
        key = _contract_key(c)
        if key:
            wanted[key] = c
    if not wanted:
        return {}

    found: dict = {}   # clé contrat → Site
    counts = {"contract_link": 0, "site_contract": 0, "pilotage_grid": 0}

    for link in ContractSiteLink.objects.filter(numero_compte_contrat__in=list(wanted.values())).select_related("site"):
        key = _contract_key(link.numero_compte_contrat)
        if key in wanted and key not in found:
            found[key] = link.site
            counts["contract_link"] += 1

    missing = set(wanted) - set(found)
    if missing:
        for site in Site.objects.exclude(contract_number__isnull=True).exclude(contract_number=""):
            key = _contract_key(site.contract_number)
            if key in missing and key not in found:
                found[key] = site
                counts["site_contract"] += 1

    missing = set(wanted) - set(found)
    numeric = [int(k) for k in missing if k.isdigit()]
    if numeric:
        pg_by_key = {}
        for contrat, site_key in PgSite.objects.filter(contrat__in=numeric).values_list("contrat", "site_key"):
            pg_by_key.setdefault(_contract_key(contrat), site_key)
        sites = Site.objects.in_bulk(set(pg_by_key.values()), field_name="site_id")
        for key, site_key in pg_by_key.items():
            if key not in found and site_key in sites:
                found[key] = sites[site_key]
                counts["pilotage_grid"] += 1

    logger.info(
        "[launch] rattachement des factures sans site : %s contrats, résolus %s, toujours inconnus %s",
        len(wanted), counts, len(set(wanted) - set(found)),
    )
    return {wanted[k]: site for k, site in found.items()}


# Factures par lot : préchargement Snowflake d'un lot (≈ 1 requête groupée par source) puis calcul de ce lot.
# La progression avance dès le premier lot ; un lot en échec n'empêche pas les suivants.
CERT_CHUNK_SIZE = 250
# Lots en échec consécutifs avant d'arrêter (Snowflake vraisemblablement indisponible) : la suite reste en attente.
CERT_MAX_CONSECUTIVE_FAILURES = 2
PROGRESS_TTL = 6 * 3600


def _progress_key(cert_batch_id: int) -> str:
    return f"cert-progress:{cert_batch_id}"


def _set_progress(cert_batch_id: int, **info) -> None:
    """Phase en cours affichée à l'écran (cache seulement : aucune migration, aucune écriture métier)."""
    try:
        cache.set(_progress_key(cert_batch_id), {**info, "since": timezone.now().isoformat()}, timeout=PROGRESS_TTL)
    except Exception:   # le cache ne doit jamais bloquer le calcul
        logger.debug("[certify] progression non enregistrée", exc_info=True)


def get_progress(cert_batch_id: int):
    try:
        return cache.get(_progress_key(cert_batch_id))
    except Exception:
        return None


def _prefetch_and_dispatch(cert_batch, result_ids: list[int]) -> dict:
    """Calcule les factures d'une campagne PAR LOTS : préchargement Snowflake du lot (durée bornée) puis calcul du lot.

    Constaté en prod le 02/12/2026 (fichier d'octobre, 1 808 factures) : 26 / 1 808 pendant des heures — tout le
    préchargement devait finir avant la première facture, et un échec de la voie groupée déclenchait le repli
    période par période (des centaines de requêtes). Maintenant :
      • la progression avance après chaque lot de CERT_CHUNK_SIZE factures ;
      • chaque requête Snowflake est bornée (STATEMENT_TIMEOUT_IN_SECONDS, paramètre de session) ;
      • un lot dont le préchargement échoue est laissé « En attente » (aucun repli en rafale, aucune valeur
        inventée) et les lots suivants continuent ; après CERT_MAX_CONSECUTIVE_FAILURES échecs consécutifs
        (Snowflake indisponible), le reste est laissé en attente ;
      • la campagne se termine toujours : « Terminée », ou « Échec » si des factures restent en attente
        (« Reprendre le calcul » ne recalcule que celles-là).
    Commun au lancement et à la reprise d'une campagne."""
    cert_batch_id = cert_batch.id
    rows = list(
        CertificationResult.objects.filter(id__in=result_ids).order_by("id")
        .values_list("id", "site__site_id", "invoice__date_debut_periode", "invoice__date_fin_periode")
    )
    chunks = [rows[i:i + CERT_CHUNK_SIZE] for i in range(0, len(rows), CERT_CHUNK_SIZE)]
    efms = EfmsService(cert_batch=cert_batch)
    done = errors = left_pending = 0
    consecutive_failures = 0
    last_error = None

    for i, chunk in enumerate(chunks, 1):
        if not CertificationBatch.objects.filter(pk=cert_batch_id).exists():
            logger.info("[certify] campagne #%s supprimée pendant le calcul — arrêt", cert_batch_id)
            return {"cert_batch_id": cert_batch_id, "status": "CANCELLED", "done": done}
        if consecutive_failures >= CERT_MAX_CONSECUTIVE_FAILURES:
            left_pending += sum(len(c) for c in chunks[i - 1:])
            logger.warning("[certify] campagne #%s : %d lots en échec consécutifs — %d lot(s) restant(s) laissé(s) "
                           "en attente", cert_batch_id, consecutive_failures, len(chunks) - i + 1)
            break

        groups = [([sid], d1, d2) for _, sid, d1, d2 in chunk if sid and d1 and d2]
        _set_progress(cert_batch_id, phase="prefetch", chunk=i, chunks=len(chunks), size=len(chunk))
        t0 = timezone.now()
        try:
            acm, grid = efms.prefetch_pairs(groups) if groups else ({}, {})
        except Exception as exc:   # connexion, délai dépassé, erreur SQL : le lot reste en attente
            consecutive_failures += 1
            left_pending += len(chunk)
            last_error = str(exc)[:300]
            logger.warning("[Snowflake-eFMS prefetch] campagne #%s lot %d/%d (%d factures) en échec : %s — "
                           "factures laissées en attente", cert_batch_id, i, len(chunks), len(chunk), exc)
            continue
        consecutive_failures = 0
        logger.info("[Snowflake-eFMS prefetch] campagne #%s lot %d/%d : %d paires en %.1f s", cert_batch_id, i,
                    len(chunks), len(groups), (timezone.now() - t0).total_seconds())

        _set_progress(cert_batch_id, phase="compute", chunk=i, chunks=len(chunks), size=len(chunk))
        out = _compute_results(cert_batch_id, [r[0] for r in chunk], _InMemoryPrefetch(efms, grid=grid, acm=acm))
        if out["cancelled"]:
            return {"cert_batch_id": cert_batch_id, "status": "CANCELLED", "done": done + out["done"]}
        done += out["done"]
        errors += out["errors"]

    if not CertificationBatch.objects.filter(pk=cert_batch_id).exists():
        return {"cert_batch_id": cert_batch_id, "status": "CANCELLED", "done": done}
    result = finalize_certification_batch([], cert_batch_id)
    if left_pending:
        # Des factures n'ont pas pu être préchargées : « Échec » rend la reprise visible, rien n'est inventé.
        # (Une facture en erreur au calcul laisse la campagne « Terminée » : l'écran propose alors « Reprendre le
        # calcul » tant qu'il reste des factures en attente — comportement voulu, cf. tests_prefetch_fallback.)
        CertificationBatch.objects.filter(pk=cert_batch_id).update(status=CertificationBatch.Status.FAILED)
        result["status"] = "FAILED"
        _set_progress(cert_batch_id, phase="failed", pending=left_pending, error=last_error)
    else:
        cache.delete(_progress_key(cert_batch_id))
    logger.info("[certify] campagne #%s terminée : %d calculée(s), %d erreur(s), %d laissée(s) en attente "
                "(préchargement en échec)", cert_batch_id, done, errors, left_pending)
    return {**result, "done": done, "errors": errors, "left_pending": left_pending}


class _InMemoryPrefetch:
    """Valeurs préchargées d'un lot, en mémoire ; requêtes de repli déléguées au service réel."""

    def __init__(self, efms, grid: dict, acm: dict):
        self._efms = efms
        self._grid = grid or {}
        self._acm = acm or {}

    def get_prefetched_entries(self, cert_batch_id, site_id, date_debut, date_fin):
        k = self._efms._cache_entry_key(site_id, date_debut, date_fin)
        return self._grid.get(k), self._acm.get(k)

    def __getattr__(self, name):
        return getattr(self._efms, name)


def _compute_results(cert_batch_id: int, result_ids: list[int], efms) -> dict:
    """Calcule les factures UNE PAR UNE (progression enregistrée facture par facture). Une facture en erreur reste
    « En attente » (reprise possible) sans bloquer les autres."""
    done, errors = 0, 0
    for n, rid in enumerate(result_ids, 1):
        if n % 50 == 1 and not CertificationBatch.objects.filter(pk=cert_batch_id).exists():
            logger.info("[certify] campagne #%s supprimée pendant le calcul — arrêt", cert_batch_id)
            return {"done": done, "errors": errors, "cancelled": True}
        try:
            result = CertificationResult.objects.select_related("invoice", "site", "cert_batch").get(id=rid)
        except CertificationResult.DoesNotExist:
            continue
        if result.is_terminal:
            continue
        if n % 25 == 0:
            _set_progress(cert_batch_id, phase="compute", done_in_chunk=n, size=len(result_ids))   # battement de cœur (watchdog)
        try:
            out = _certify_result(result, efms)
            if out.get("status") == "CANCELLED":
                return {"done": done, "errors": errors, "cancelled": True}
            done += 1
        except Exception as exc:   # une facture en erreur reste « En attente » : « Reprendre le calcul » la recalculera
            errors += 1
            logger.exception("[certify] #%s : erreur, facture laissée en attente (%s)", rid, exc)
    return {"done": done, "errors": errors, "cancelled": False}


# ── Calcul dans un processus Python NEUF ─────────────────────────────────────────────────────────────────────────────
# Constaté en prod le 03/12/2026 (campagne #72) : dans le processus « fork » du worker Celery, le processus meurt pendant la
# connexion Snowflake (« Making Snowflake login request », puis plus rien) alors que la même connexion réussit en 2 s hors
# Celery (commande certification_diagnostic). La tâche Celery lance donc le calcul dans un sous-processus
# (manage.py certification_calculer) et attend sa fin : un arrêt brutal devient « Échec » avec la sortie d'erreur, jamais
# une campagne « RUNNING » muette. Désactivable par CERT_SUBPROCESS=0 ; jamais pendant les tests.
def _use_subprocess() -> bool:
    import os
    import sys

    return os.environ.get("CERT_SUBPROCESS", "1") == "1" and "test" not in sys.argv[1:2]


CERT_SUBPROCESS_TIMEOUT_S = 3 * 3600          # durée maximale d'un calcul de campagne (lancement ou reprise)


def _run_in_subprocess(action: str, cert_batch_id: int) -> dict:
    import subprocess
    import sys

    from django.conf import settings

    cmd = [sys.executable, str(settings.BASE_DIR / "manage.py"), "certification_calculer", str(cert_batch_id), "--action", action]
    logger.info("[certify] campagne #%s : calcul (%s) dans un processus séparé", cert_batch_id, action)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(settings.BASE_DIR),
                              timeout=CERT_SUBPROCESS_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        # 14/12/2026 : un calcul bloqué (Snowflake muet) ne garde plus indéfiniment un processus de la file « interactive ».
        logger.error("[certify] campagne #%s : calcul (%s) arrêté après %s s", cert_batch_id, action, CERT_SUBPROCESS_TIMEOUT_S)
        if CertificationBatch.objects.filter(pk=cert_batch_id, status=CertificationBatch.Status.RUNNING).update(
                status=CertificationBatch.Status.FAILED, finished_at=timezone.now()):
            _set_progress(cert_batch_id, phase="failed", error=f"calcul arrêté après {CERT_SUBPROCESS_TIMEOUT_S // 60} min")
        return {"cert_batch_id": cert_batch_id, "status": "FAILED", "returncode": None}
    if proc.returncode != 0:
        tail = ((proc.stderr or "") + (proc.stdout or ""))[-1500:]
        logger.error("[certify] campagne #%s : processus de calcul arrêté (code %s) : %s", cert_batch_id, proc.returncode, tail)
        if CertificationBatch.objects.filter(pk=cert_batch_id, status=CertificationBatch.Status.RUNNING).update(
                status=CertificationBatch.Status.FAILED, finished_at=timezone.now()):
            _set_progress(cert_batch_id, phase="failed", error=f"processus de calcul arrêté (code {proc.returncode}) : {tail[-300:]}")
        return {"cert_batch_id": cert_batch_id, "status": "FAILED", "returncode": proc.returncode}
    # Le processus a fini normalement mais la campagne peut être en échec (Snowflake indisponible : factures laissées
    # en attente). Ses avertissements partaient dans sa sortie et n'atteignaient pas les journaux du worker.
    for ligne in ((proc.stderr or "") + (proc.stdout or "")).splitlines()[-20:]:
        if ligne.strip():
            logger.info("[certify] campagne #%s : %s", cert_batch_id, ligne[:500])
    return {"cert_batch_id": cert_batch_id, "status": "OK"}


@shared_task(name="certification.launch_certification_batch", soft_time_limit=3 * 3600 + 300, time_limit=3 * 3600 + 600)
def launch_certification_batch(cert_batch_id: int) -> None:
    if _use_subprocess():
        return _run_in_subprocess("lancer", cert_batch_id)
    return launch_certification_batch_direct(cert_batch_id)


def launch_certification_batch_direct(cert_batch_id: int) -> None:
    try:
        cert_batch = CertificationBatch.objects.select_related("import_batch").get(id=cert_batch_id)
    except CertificationBatch.DoesNotExist:
        return

    cert_batch.status = CertificationBatch.Status.RUNNING
    cert_batch.save(update_fields=["status"])
    _set_progress(cert_batch_id, phase="prepare")

    try:
        invoices = cert_batch.import_batch.rows.select_related("site").all()
        if not invoices.exists():
            cert_batch.status      = CertificationBatch.Status.FAILED
            cert_batch.finished_at = timezone.now()
            cert_batch.save(update_fields=["status", "finished_at"])
            return

        result_ids    = []
        unknown_count = 0
        sites_by_contract = _sites_for_unlinked_invoices(invoices)

        with transaction.atomic():
            for invoice in invoices:
                # Périmètre certification = tous les sites du fichier connus de la table contrat→site.
                # L'import ne rattache que les sites Aktivco/grid_fee (périmètre facturation, inchangé) ;
                # ici on rattache aussi les autres. Seul un contrat absent de la table reste « Inconnu ».
                site = invoice.site if invoice.site_id is not None else sites_by_contract.get(invoice.numero_compte_contrat)
                if site is None:
                    CertificationResult.objects.create(
                        cert_batch=cert_batch, invoice=invoice,
                        site=None, status=CertificationResult.Status.UNKNOWN_CONTRACT, date_statut=timezone.now(),
                    )
                    unknown_count += 1
                    continue

                result, created = CertificationResult.objects.get_or_create(
                    cert_batch=cert_batch, invoice=invoice,
                    defaults={"site": site, "status": CertificationResult.Status.PENDING_CERTIFICATION},
                )
                if not created and result.is_terminal:
                    continue
                result_ids.append(result.id)

        if unknown_count:
            CertificationBatch.objects.filter(pk=cert_batch_id).update(
                unknown_contract=F("unknown_contract") + unknown_count
            )

        if not result_ids:
            cert_batch.refresh_counters()
            cert_batch.status      = CertificationBatch.Status.DONE
            cert_batch.finished_at = timezone.now()
            cert_batch.save(update_fields=["status", "finished_at"])
            return

        CertificationBatch.objects.filter(pk=cert_batch_id).update(total=len(result_ids) + unknown_count)

        _prefetch_and_dispatch(cert_batch, result_ids)

    except Exception as exc:
        logger.exception(f"[launch] Erreur critique batch #{cert_batch_id}: {exc}")
        cert_batch.status = CertificationBatch.Status.FAILED
        cert_batch.save(update_fields=["status"])
        raise

def _relink_unknown_contracts(cert_batch) -> int:
    """Contrat inconnu → En attente certification quand le référentiel contrat → site a été corrigé (§2.5)."""
    from billing.models import SonatelInvoice

    unknown = list(cert_batch.results.filter(status=CertificationResult.Status.UNKNOWN_CONTRACT).select_related("invoice"))
    if not unknown:
        return 0
    invoices = SonatelInvoice.objects.filter(id__in=[r.invoice_id for r in unknown])
    by_contract = _sites_for_unlinked_invoices(invoices)
    n = 0
    for r in unknown:
        site = r.invoice.site or by_contract.get(r.invoice.numero_compte_contrat)
        if site is None:
            continue
        r.site, r.status, r.date_statut = site, CertificationResult.Status.PENDING_CERTIFICATION, timezone.now()
        r.save(update_fields=["site", "status", "date_statut"])
        _record_status(r, CertificationResult.Status.UNKNOWN_CONTRACT, CertificationStatusHistory.Source.RELANCE,
                       comment="Site rattaché après correction du référentiel")
        n += 1
    return n


@shared_task(name="certification.resume_certification_batch", soft_time_limit=3 * 3600 + 300, time_limit=3 * 3600 + 600)
def resume_certification_batch(cert_batch_id: int) -> dict:
    if _use_subprocess():
        return _run_in_subprocess("reprendre", cert_batch_id)
    return resume_certification_batch_direct(cert_batch_id)


def resume_certification_batch_direct(cert_batch_id: int) -> dict:
    """
    Reprend une campagne arrêtée ou bloquée SANS rien supprimer : seuls les résultats encore
    « En attente » sont (re)calculés ; ceux déjà calculés et les contrats inconnus sont conservés.
    S'il ne reste rien à calculer, la campagne passe simplement à « Terminée » (compteurs recalculés).
    """
    try:
        cert_batch = CertificationBatch.objects.get(id=cert_batch_id)
    except CertificationBatch.DoesNotExist:
        return {"error": "batch_not_found"}

    relinked = _relink_unknown_contracts(cert_batch)
    pending = list(
        cert_batch.results.filter(status=CertificationResult.Status.PENDING_CERTIFICATION)
        .exclude(site__isnull=True).values_list("id", flat=True)
    )
    if relinked:
        logger.info("[resume] campagne #%s : %d contrat(s) inconnu(s) désormais rattaché(s), relancé(s)",
                    cert_batch_id, relinked)
    cert_batch.refresh_counters()  # progression = résultats déjà calculés, recomptés depuis la base
    if not pending:
        cert_batch.status = CertificationBatch.Status.DONE
        cert_batch.finished_at = cert_batch.finished_at or timezone.now()
        cert_batch.save(update_fields=["status", "finished_at"])
        logger.info("[resume] campagne #%s : rien à recalculer → terminée", cert_batch_id)
        return {"cert_batch_id": cert_batch_id, "resumed": 0}

    # launched_at repart de maintenant : le délai « bloquée » (2 h) se compte depuis la reprise.
    CertificationBatch.objects.filter(pk=cert_batch_id).update(
        status=CertificationBatch.Status.RUNNING, finished_at=None, launched_at=timezone.now())
    cert_batch.refresh_from_db()
    _set_progress(cert_batch_id, phase="prepare")
    logger.info("[resume] campagne #%s : %d facture(s) en attente relancée(s)", cert_batch_id, len(pending))
    try:
        _prefetch_and_dispatch(cert_batch, pending)
    except Exception as exc:
        logger.exception("[resume] Erreur critique batch #%s: %s", cert_batch_id, exc)
        CertificationBatch.objects.filter(pk=cert_batch_id).update(status=CertificationBatch.Status.FAILED)
        raise
    return {"cert_batch_id": cert_batch_id, "resumed": len(pending)}


# ── Watchdog : campagne « RUNNING » orpheline ────────────────────────────────────────────────────────────────────────
# Constaté en prod (campagne lancée le 02/12/2026 à 11:17, restée à 26 / 1 808) : si le worker Celery redémarre pendant
# le calcul (déploiement, mémoire), la tâche est perdue et la campagne reste « RUNNING » sans fin. Le calcul écrit un
# battement de cœur (cache) à chaque lot et toutes les 25 factures ; sans battement depuis CERT_STALL_AFTER, la campagne
# est reprise automatiquement (seules les factures encore « En attente » sont calculées, rien n'est supprimé).
CERT_STALL_AFTER = timedelta(minutes=45)
CERT_WATCHDOG_LOCK = "cert-watchdog-resume:{}"


def stalled_batches(now=None) -> list:
    """Campagnes RUNNING / PENDING sans battement de cœur depuis CERT_STALL_AFTER (ni lancement / reprise récents)."""
    now = now or timezone.now()
    out = []
    for b in CertificationBatch.objects.filter(status__in=(CertificationBatch.Status.RUNNING, CertificationBatch.Status.PENDING)):
        if b.launched_at and now - b.launched_at < CERT_STALL_AFTER:
            continue
        prog = get_progress(b.id) or {}
        since = prog.get("since")
        try:
            last = datetime.fromisoformat(since) if since else None
        except ValueError:
            last = None
        if last is not None and now - last < CERT_STALL_AFTER:
            continue
        out.append(b)
    return out


@shared_task(name="certification.watchdog_stalled_batches", soft_time_limit=120, time_limit=180)
def watchdog_stalled_batches() -> dict:
    """Relance les campagnes orphelines (voir CERT_STALL_AFTER). Une seule relance par campagne et par fenêtre."""
    relances = []
    for b in stalled_batches():
        if not cache.add(CERT_WATCHDOG_LOCK.format(b.id), 1, timeout=int(CERT_STALL_AFTER.total_seconds())):
            continue
        logger.warning("[certify] campagne #%s (%s) sans activité depuis plus de %s : reprise automatique",
                       b.id, b.echeance_label, CERT_STALL_AFTER)
        resume_certification_batch.delay(b.id)
        relances.append(b.id)
    return {"relancees": relances}

# certification/services/billing_check.py
# Étape 8 — Recalcul du montant HTVA d'une facture Senelec et comparaison
# avec le montant facturé.
#
# Depuis le dossier Améliorations v1.1 (TR-03), le calcul est délégué au
# moteur tarifaire unique ``billing.senelec_engine``, partagé avec le module
# d'estimation. Le seuil de variation (CE-08) est lu dans les paramètres
# datés (GridParameter « SEUIL_VARIATION_MONTANT_PCT »), jamais en dur.
#
# HISTORIQUE :
#   v2 [BUG 1] Prime fixe × PS
#   v2 [BUG 2] cos φ ≤ 0 → pas de poste cos φ
#   v3 [BUG 3] Pénalité sans doublon PS
#   v4 (v1.1)  Moteur unique : tranches BT proratisées et tronquées, majoration
#              rappels inclus sur H1 relevé, barème cos φ complet, tarif
#              introuvable ou police inconnue → non calculable (plus de tarifs à 0).

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Optional

from billing import senelec_engine as engine

logger = logging.getLogger(__name__)

D0 = Decimal("0")

# Rétrocompatibilité des imports existants
_d = engine.d
_q = engine.q3
_normalize_police = engine.normalize_police


def _nb_jours(invoice) -> Optional[int]:
    nb = invoice.nb_jour_facturation
    if nb and nb > 0:
        return nb
    if invoice.date_debut_periode and invoice.date_fin_periode:
        return (invoice.date_fin_periode - invoice.date_debut_periode).days + 1
    return None


def compute_detail(invoice, params: dict | None = None) -> engine.ResultatTarif:
    """Recalcul poste par poste d'une facture (résultat du moteur unique)."""
    police = engine.normalize_police(invoice.type_de_tarif)
    if not police:
        return engine.ResultatTarif(erreur="type_de_tarif manquant ou non reconnu")
    ref_date = invoice.date_debut_periode or invoice.date_comptable_facture
    if not ref_date:
        return engine.ResultatTarif(erreur="Date de référence manquante (date_debut ou date_comptable)")
    nb_jours = _nb_jours(invoice)
    if not nb_jours:
        return engine.ResultatTarif(erreur="nb_jour_facturation manquant et période incomplète")
    params = params if params is not None else engine.get_params(ref_date)
    tarif = engine.charger_tarif(police, ref_date) if engine.segment(police, params) else None
    qte = engine.quantites_depuis_facture(invoice, police, nb_jours)
    res = engine.calculer_htva(qte, tarif, params)
    if res.erreur and "Tarif introuvable" in res.erreur:
        res.erreur = f"{res.erreur} à {ref_date}"
    return res


def compute_montant_htva(invoice) -> tuple[Optional[Decimal], Optional[str]]:
    """
    Recalcule le montant HTVA d'une facture Senelec.

    Returns (montant_htva_calcule, error_msg). Montant None si non calculable
    (police non prise en charge, tarif introuvable, cos φ hors barème…).
    """
    try:
        res = compute_detail(invoice)
    except Exception as exc:
        logger.warning("[billing_check] Erreur calcul facture %s : %s",
                       getattr(invoice, "numero_facture", "?"), exc)
        return None, f"Erreur calcul: {exc}"
    if not res.ok:
        logger.info("[billing_check] %s non calculable : %s",
                    getattr(invoice, "numero_facture", "?"), res.erreur)
        return None, res.erreur
    logger.debug(
        "[billing_check] %s | seg=%s nrj=%.2f cosphi=%.2f tco=%.2f redev=%.2f → htva=%.2f",
        getattr(invoice, "numero_facture", "?"), res.segment, res.montant_nrj,
        res.montant_cosphi, res.montant_tco, res.montant_redevance, res.htva,
    )
    return res.htva, None


def seuil_variation(invoice) -> Decimal:
    """Seuil de variation en % en vigueur à la date de la période (CE-08)."""
    ref_date = invoice.date_debut_periode or invoice.date_comptable_facture
    return Decimal(str(engine.get_params(ref_date)["SEUIL_VARIATION_MONTANT_PCT"]))


def check_montant_coherence(
    invoice,
) -> tuple[Optional[Decimal], Optional[Decimal], Optional[bool], Optional[str]]:
    """
    Calcule et compare le montant HTVA recalculé vs facturé.

    Returns (montant_htva_calcule, variation_pct, coherent, error_msg)
      • variation_pct = (HTVA_facture / HTVA_recalculé − 1) × 100
      • coherent      = |variation_pct| ≤ Seuil_Variation (paramètre daté)
    """
    montant_akt, err = compute_montant_htva(invoice)

    if montant_akt is None:
        return None, None, None, err

    htva_facture = _d(invoice.montant_hors_tva)
    if htva_facture == D0:
        return montant_akt, None, None, "montant_hors_tva = 0 ou manquant dans la facture"
    if montant_akt == D0:
        return montant_akt, None, None, "montant recalculé nul : variation non calculable"

    variation = _q((htva_facture / montant_akt - Decimal("1")) * Decimal("100"))
    coherent = abs(variation) <= seuil_variation(invoice)

    return montant_akt, variation, coherent, None

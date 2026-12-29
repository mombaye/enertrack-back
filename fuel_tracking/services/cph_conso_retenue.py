"""Lot R3 § 3.3 (addendum PO-1, 17/12/2026) — Base de comparaison du Contrôle CPH = conso retenue (addendum v1.1).

Sur un MOIS ENTIER (du 1er au dernier jour), la conso théorique CPH d'un site avec GE est comparée à la conso retenue de
Suivis Consommations (variation de stock nette des pertes qualifiées, mêmes stocks et mouvements que cet écran), avec la
règle unique du module Fuel (lot R1). Elle n'est plus comparée à « stock initial + livraisons ± mouvements − stock final »
recalculé à part par le moteur CPH.
Sur une période libre (ex. 01→16/12), la conso retenue mensuelle ne s'aligne pas : le rapprochement du moteur est gardé, et
la source de comparaison est affichée dans les deux cas (`source_comparaison`).
Inchangé (§ 3.5) : l'ordre des blocages, « une donnée absente reste — », la conso théorique seulement si tous les jours sont
calculés (sinon : CPH non calculé, pas de verdict).
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import Decimal

logger = logging.getLogger(__name__)

SOURCE_RETENUE = "CONSO_RETENUE"
SOURCE_STOCK_CPH = "STOCK_CPH"
LIBELLES = {SOURCE_RETENUE: "conso retenue de Suivis Consommations (mois entier)",
            SOURCE_STOCK_CPH: "bilan de stock du Contrôle CPH (période libre)"}
REGLE_UNIQUE = "bilans terrain, de relevé réel à relevé réel (règle unique § 15.3, même statut que Suivi Conso Fuel)"


def mois_entier(start: date, end: date) -> bool:
    return start.day == 1 and start.year == end.year and start.month == end.month and (end + timedelta(days=1)).day == 1


def _d(v):
    return None if v is None else Decimal(str(v))


def retenues(start: date, end: date) -> dict[str, dict]:
    """site (majuscules) → valeurs de Suivis Consommations du mois : conso retenue, stocks, mouvements, motif."""
    from fuel_tracking.services import stock_initial_sources as S
    from fuel_tracking.views_comparison import _cached_build

    rows = S.enriched_copy(_cached_build(start, end, {"date_debut": start.isoformat(), "date_fin": end.isoformat()})["rows"])
    out = {}
    for r in rows:
        sid = (r.get("site_id") or "").upper()
        if not sid:
            continue
        av = r.get("analyse_variation") or {}
        rv = r.get("ravitaillement") or {}
        # moteur unique : conso du mois hors régularisations d'un mois déjà envoyé (la même base que l'écart de Suivi Conso)
        cmp_ = (r.get("moteur") or {}).get("conso_comparee_l")
        out[sid] = {"retenue_l": av.get("variation_l") if cmp_ is None else cmp_, "motif": av.get("variation_motif"),
                    "stock_initial_l": (r.get("stock_initial_sources") or {}).get("retenue_l"),
                    "stock_final_l": (r.get("stock_final_sources") or {}).get("retenue_l"),
                    "livraisons_l": None if rv.get("source") != "ENOC" else (rv.get("eydon_l") or 0) + (rv.get("carte_total_l") or 0),
                    "rajouts_l": rv.get("ajout_l"), "retraits_l": rv.get("retrait_l"),
                    "vols_l": rv.get("vole_retenu_l"), "vidanges_l": rv.get("vidange_retenu_l"),
                    "enoc": rv.get("source") == "ENOC",
                    # à partir de décembre 2026 : statut des bilans terrain ; avant : règle du lot R1, inchangée
                    "certification_unique": av.get("certification") if r.get("moteur") else None,
                    "estimee": bool((r.get("moteur") or {}).get("conso_estimee"))}
    return out


def rapprochement(row: dict, v: dict | None, start: date, end: date) -> dict:
    """Rapprochement d'un site sur la conso retenue (mêmes clés que cph_engine.reconcile)."""
    from fuel_tracking.services import cph_engine as E
    from fuel_tracking.services.regle_certification import CERTIFIE, certifier

    v = v or {}
    th = row.get("conso_theorique_l")
    jours = (end - start).days + 1
    rec = {"observation_start": start, "observation_end": end,
           **{k: _d(v.get(k)) for k in ("stock_initial_l", "stock_final_l", "livraisons_l", "rajouts_l", "retraits_l", "vols_l", "vidanges_l")},
           "observation_status": "Suivis Consommations", "import_file": None,
           "livraisons_statut": E.LIVRAISONS_ENOC_RACCORDEES if v.get("enoc") else E.LIVRAISONS_ENOC_A_CONTROLER,
           "conso_theorique_l": th, "jours_conso_calculee": row.get("cph_days"), "jours_observation": jours,
           "conso_stock_l": None, "ecart_l": None, "ecart_pct": None, "source_comparaison": SOURCE_RETENUE}
    if th is None:
        return {**rec, "statut": E.R_CPH_NON_CALCULE,
                "motifs": [f"consommation théorique non qualifiée : {row.get('cph_days') or 0}/{jours} jour(s) calculé(s)"]}
    retenue = _d(v.get("retenue_l"))
    if retenue is None:
        motif = v.get("motif") or ("site absent de Suivis Consommations" if not v else "conso retenue n.d.")
        return {**rec, "statut": E.R_DONNEES_INCOMPLETES, "motifs": [f"conso retenue n.d. : {motif}"]}
    ecart = retenue - th
    pct = (Decimal("100") * ecart / th) if th != 0 else None
    cu = v.get("certification_unique")
    if cu is not None:
        rec["certification"] = cu
        if v.get("estimee"):                      # P1-14 : conso = théorique, rien n'est mesuré
            return {**rec, "stock_final_l": None, "statut": E.R_DONNEES_INCOMPLETES,
                    "motifs": [f"aucun relevé de fin : conso estimée ({float(retenue):.0f} L), écart non mesurable"]}
        statut = {CERTIFIE: E.R_CERTIFIE, "NON_CERTIFIE": E.R_NON_CERTIFIE}.get(cu.get("statut"), E.R_DONNEES_INCOMPLETES)
        motifs = [] if statut == E.R_CERTIFIE else [f"{cu.get('libelle') or 'non certifiable'} : {cu.get('motif') or 'voir les bilans terrain'}"]
        if pct is None:
            motifs = [*motifs, "conso théorique = 0 L : écart % non calculable"]
        return {**rec, "conso_stock_l": retenue, "ecart_l": ecart, "ecart_pct": pct, "statut_ancien": None, "statut": statut, "motifs": motifs,
                "certification_unique_calculee": True}
    cert = certifier(th, retenue, jour=end)
    return {**rec, "conso_stock_l": retenue, "ecart_l": ecart, "ecart_pct": pct, "certification": cert, "statut_ancien": None,
            "statut": E.R_CERTIFIE if cert["statut"] == CERTIFIE else E.R_NON_CERTIFIE,
            "motifs": [] if pct is not None else ["conso théorique = 0 L : écart % non calculable"]}


def appliquer(rows: list[dict], start: date, end: date, valeurs: dict[str, dict] | None = None) -> dict:
    """Remplace le rapprochement des sites avec GE par la comparaison à la conso retenue sur un mois entier ; renvoie la
    source utilisée. Si Suivis Consommations n'est pas lisible, le rapprochement du moteur est gardé, avec la raison."""
    from fuel_tracking.services import cph_engine as E

    if not mois_entier(start, end):
        return {"source": SOURCE_STOCK_CPH, "libelle": LIBELLES[SOURCE_STOCK_CPH],
                "motif": "période libre : la conso retenue est mensuelle, comparaison au bilan de stock du Contrôle CPH"}
    if valeurs is None:
        try:
            valeurs = retenues(start, end)
        except Exception:  # noqa: BLE001 — jamais bloquant : l'écran garde l'ancien rapprochement et le dit
            logger.warning("[cph] conso retenue illisible pour %s→%s", start, end, exc_info=True)
            return {"source": SOURCE_STOCK_CPH, "libelle": LIBELLES[SOURCE_STOCK_CPH],
                    "motif": "Suivis Consommations indisponible : comparaison au bilan de stock du Contrôle CPH"}
    for r in rows:
        if r.get("perimetre", E.PERIMETRE_GE) != E.PERIMETRE_GE:
            continue
        rec = rapprochement(r, valeurs.get(r["site_id"].upper()), start, end)
        r["rapprochement"], r["reconciliations"] = rec, [rec]
        r["rapprochement_statut"] = rec["statut"]
        r["statut_rapprochement_calcul"] = E.rapprochement_calc_status(rec)
    unique = any((v or {}).get("certification_unique") for v in valeurs.values())
    return {"source": SOURCE_RETENUE, "libelle": LIBELLES[SOURCE_RETENUE] + (f" ; certification : {REGLE_UNIQUE}" if unique else ""), "motif": None}

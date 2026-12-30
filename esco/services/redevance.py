"""Redevance ESCO GRID du MVP0 (décision du 21/12/2026) : la grille de la marge réelle (FinancialFeeRule, fichier
« Redevance et Cible Akt », typologie × configuration × load exact), telle que l'Évaluation financière l'applique.

Ce module ne recalcule rien : il compare, site par site, la redevance retenue par l'Évaluation financière à celle de la
seconde grille de la plateforme (GridTargetRule, par bande de load ; l'estimation ne la lit plus depuis le 30/12/2026), pour
lister les écarts à faire trancher. Les deux grilles ne sont jamais mélangées.
"""
from __future__ import annotations

from decimal import Decimal

SEUIL_ECART_FCFA = Decimal("1")


def ecarts_grilles(year: int, month: int) -> dict:
    from core.models import GridTargetRule
    from financial.models import FinancialEvaluation as FE

    regles = {(r.configuration or "", r.site_type or "", r.load_band or ""): r.grid_fee_amount
              for r in GridTargetRule.objects.filter(active=True).exclude(grid_fee_amount__isnull=True)}
    lignes, sans_seconde, nb = [], 0, 0
    for ev in FE.objects.select_related("site").filter(year=year, month=month).exclude(redevance__isnull=True):
        nb += 1
        s = ev.site
        autre = regles.get((s.configuration or "", s.site_type or "", s.load_band or ""))
        if autre is None:
            sans_seconde += 1
            continue
        ecart = Decimal(ev.redevance) - Decimal(autre)
        if abs(ecart) >= SEUIL_ECART_FCFA:
            lignes.append({"site_id": s.site_id, "site_nom": s.name or "", "redevance_marge": float(ev.redevance),
                           "redevance_certification": float(autre), "ecart": float(ecart),
                           "typologie": ev.typology, "configuration": ev.configuration, "load_w": ev.load_w,
                           "load_band": s.load_band})
    lignes.sort(key=lambda l: -abs(l["ecart"]))
    return {"periode": f"{year:04d}-{month:02d}", "sites_avec_redevance": nb, "sans_regle_certification": sans_seconde,
            "nb_ecarts": len(lignes), "ecarts": lignes}

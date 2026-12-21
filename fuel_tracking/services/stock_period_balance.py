# fuel_tracking/services/stock_period_balance.py
"""
Bilan stock par site et période EXACTE (observation_start → observation_end ; semaine, quinzaine, mois ou intervalle libre).

    conso_reelle_l = stock_initial_l + livraisons_truck_l + ravitaillements_carte_total_l + transferts_entrants_l + rajouts_l
                     − transferts_sortants_l − retraits_l − vols_l − vidanges_l − stock_final_l

Trois résultats distincts (statut_bilan) : PRET_A_CERTIFIER, ESTIMATION_AVEC_RESERVE, NON_CALCULABLE, avec un score de confiance
explicable (0-100) et la cause principale. NULL reste NULL : stock initial ou final inconnu → conso NULL, NON_CALCULABLE.

Stocks (jamais « le plus proche » par défaut) :
  - relevé EXACT (même jour que la borne) d'abord ; sinon relevé ANTÉRIEUR dans la tolérance : 1-3 j (fresh_stock_days) exploitable,
    4-14 j (reserve_stock_days) estimation avec réserve, > 14 j non calculable. Un relevé postérieur à la borne n'est jamais utilisé
    silencieusement (listé comme candidat écarté).
  - valeur : litre direct > cm converti (cuve validée, plaque) > cm estimé cuve géométrique sans plaque > cm estimé cuve proposée
    (score de compatibilité ≥ seuil). Les estimations sont de confiance FAIBLE et ne donnent jamais « prêt à certifier ».
  - à tier égal : relevé certifiable avant estimation, puis priorité de source (closing > gardiennage > ENOC qualifié > autre).
Mouvements : comptés entre le relevé initial et le relevé final retenus ; ceux survenus entre le relevé final et la fin de période
sont listés (réserve). ENOC : seuls les mouvements intégrés (statut éligible, date comptable) ; Ponction = transfert interne
(impact net nul au niveau pays) ; mouvements de fichiers déjà couverts par ENOC écartés (DOUBLON_POTENTIEL).
La certification est une action explicite du Fuel Manager (historique non modifiable).
"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

RULE_VERSION = "bilan-v2"
MVP_RULE_VERSION = "bilan-v7-mvp"  # 21/12/2026 : relevé de terrain ENOC prioritaire pour le stock final (± 3 j) ; v6 = 18/11/2026 : stocks = ligne du fichier du mois aux dates exactes ; v5 = stock final tardif retenu ; v4 = fichiers = stocks seulement, mouvements ENOC  # règles du cahier des charges 16/11/2026 (FUEL_MVP_IGNORE_VALIDATION / FUEL_APP_STOCK_START / …)


MIN_RATE_HOURS = 1                       # conso journalière non significative sous 1 h entre les deux relevés
MAX_RATE_L = Decimal("99999999999.999")  # plus grande valeur d'une colonne de litres (14 chiffres dont 3 décimales)


def daily_rate(conso, t0, t1):
    """Consommation journalière (L/jour) = conso ÷ jours entre les deux relevés. n.d. (None) si la conso est n.d., si les
    relevés sont à moins d'1 h d'écart (division par presque 0 : un débit journalier n'y a aucun sens) ou si le résultat
    sort de la colonne — jamais une valeur qui bloque l'enregistrement de tous les bilans."""
    if conso is None or t0 is None or t1 is None:
        return None
    seconds = (t1 - t0).total_seconds()
    if seconds < MIN_RATE_HOURS * 3600:
        return None
    rate = (conso / Decimal(str(seconds / 86400))).quantize(Decimal("0.001"))
    return rate if abs(rate) <= MAX_RATE_L else None


def current_rule_version() -> str:
    """Version de règle effectivement appliquée (enregistrée sur chaque bilan) : permet de repérer les bilans à recalculer."""
    return MVP_RULE_VERSION if bool(getattr(settings, "FUEL_MVP_IGNORE_VALIDATION", False)) or getattr(settings, "FUEL_APP_STOCK_START", None) \
        else RULE_VERSION
D0 = Decimal("0")
FMS_SOURCE = "FMS"  # niveau Fuel Sensor du jour de la borne (faits journaliers Snowflake), capteur déclaré fiable « Oui » (08/12/2026)
SOURCE_RANK = {"FMS": 1, "CLOSING": 1, "LOLIFORCE": 2, "SCSS": 2, "ENOC": 3}
GUARD_SOURCES = ("LOLIFORCE", "SCSS")   # fichiers des sociétés de gardiennage importés dans Configuration (09/12/2026)
SOURCE_LABEL = {"CLOSING": "Closing mensuel validé", "LOLIFORCE": "Sociétés de gardiennage (Loliforce)", "SCSS": "Sociétés de gardiennage (SCSS)",
                "ENOC": "Relevé ENOC qualifié", "APP": "Stock final du bilan précédent (EnerTrack)",
                "ENOC_TERRAIN": "Relevé terrain ENOC", "ENOC_GARDIENNAGE": "Relevé gardiennage ENOC",
                FMS_SOURCE: "Fuel Sensor FMS (Snowflake, capteur déclaré fiable)"}
APP_SOURCE = "APP"  # stock initial repris du stock final du bilan précédent (règle MVP, à partir de FUEL_APP_STOCK_START)
MIN_REFERENCE_L = Decimal(20)  # sous ce seuil, une référence (CPH théorique, Snowflake) ne permet pas de calculer un pourcentage d'écart
COMPONENTS = ("truck_l", "carte_total_l", "transferts_entrants_l", "transferts_sortants_l", "vols_l", "vidanges_l",
              "retraits_l", "rajouts_l", "livraisons_externes_l")
OTHER_COMPONENT = {"DELIVERY": "livraisons_externes_l", "DELIVERY_EYDON": "livraisons_externes_l",
                   "DELIVERY_TOTAL_CARD": "carte_total_l", "ADD": "rajouts_l", "TRANSFER_IN": "transferts_entrants_l",
                   "TRANSFER_OUT": "transferts_sortants_l", "WITHDRAWAL": "retraits_l", "THEFT": "vols_l", "DRAIN": "vidanges_l"}
DELIVERY_COMPS = ("livraisons_externes_l", "carte_total_l")
CERTIFIABLE = ("PRET_A_CERTIFIER", "ESTIMATION_AVEC_RESERVE")
DEFAULT_WEIGHTS = {"stock_initial": 25, "stock_final": 25, "litre_direct_ou_cuve_validee": 20, "mouvements_complets": 15,
                   "stock_recent": 10, "sans_alerte_majeure": 5}
ESTIMATE_MODES = ("CM_CONVERTI_CUVE_GEOMETRIQUE_RESERVE", "CM_CONVERTI_CUVE_PROPOSEE_RESERVE",
                  "ESTIMATION_ENERGY_DESK_RESERVE")  # stock final estimé par l'Energy Desk (fichier Output App Fuel)
VALUE_RANK = {"LITRE_DIRECT": 1, "CM_CONVERTI_CUVE_VALIDEE": 2, "CM_CONVERTI_CUVE_GEOMETRIQUE_RESERVE": 3,
              "CM_CONVERTI_CUVE_PROPOSEE_RESERVE": 4, "ESTIMATION_ENERGY_DESK_RESERVE": 5}


class BalanceError(ValueError):
    pass


def cfg() -> dict:
    return {
        "fresh_days": int(getattr(settings, "FUEL_BALANCE_FRESH_STOCK_DAYS", 3)),
        "reserve_days": int(getattr(settings, "FUEL_BALANCE_RESERVE_STOCK_DAYS", 14)),
        "weights": {**DEFAULT_WEIGHTS, **(getattr(settings, "FUEL_BALANCE_SCORE_WEIGHTS", None) or {})},
        "ready": int(getattr(settings, "FUEL_BALANCE_SCORE_READY", 80)),
        "reserve": int(getattr(settings, "FUEL_BALANCE_SCORE_RESERVE", 50)),
        "horizon_days": int(getattr(settings, "FUEL_ORDER_HORIZON_DAYS", 30)),
        "dup_qty_pct": float(getattr(settings, "FUEL_BALANCE_DUPLICATE_QTY_PCT", 2)),
        # Règles MVP (cahier des charges 16/11/2026) — voir settings.py
        "ignore_validation": bool(getattr(settings, "FUEL_MVP_IGNORE_VALIDATION", False)),
        "app_stock_start": _parse_day(getattr(settings, "FUEL_APP_STOCK_START", None)),
        "final_sources": [str(s).strip().upper() for s in (getattr(settings, "FUEL_FINAL_STOCK_SOURCES", None) or []) if str(s).strip()],
        "file_movements": bool(getattr(settings, "FUEL_BALANCE_FILE_MOVEMENTS", True)),
        "closing_crosscheck": bool(getattr(settings, "FUEL_BALANCE_CLOSING_CROSSCHECK", True)),
        # Relevé de clôture (Closing / Output App Fuel) daté jusqu'à N jours APRÈS la borne : utilisable avec réserve
        # (campagne de relevés terrain étalée sur les premiers jours du mois suivant). 0 = jamais (règle stricte).
        "post_days": int(getattr(settings, "FUEL_BALANCE_CLOSING_POST_BOUNDARY_DAYS", 0) or 0),
        # À partir de FUEL_APP_STOCK_START : relevé ENOC fait jusqu'à N jours APRÈS la fin de période accepté comme stock final
        # (avec réserve ; le mois suivant repart de ce relevé), décision du 08/12/2026. 0 = jamais.
        "final_post_days": int(getattr(settings, "FUEL_FINAL_STOCK_POST_DAYS", 5) or 0),
        # Relevé de terrain ENOC (21/12/2026) : premier choix du stock final s'il est à ± N jours de la fin de période
        "terrain_enoc": bool(getattr(settings, "FUEL_TERRAIN_ENOC_PRIORITE", True)),
        "terrain_enoc_j": int(getattr(settings, "FUEL_TERRAIN_ENOC_FENETRE_J", 3)),
        # écart d'arrondi : |variation négative| ≤ tolérance = 0 L (ex. −0,0006 L issu des stocks à 12 décimales du fichier), pas une anomalie
        "neg_tolerance": Decimal(str(getattr(settings, "FUEL_BALANCE_NEGATIVE_TOLERANCE_L", 0) or 0)),
        # Mois de RÉFÉRENCE (ex. septembre 2026) : le bilan reprend TELLE QUELLE la ligne du fichier Closing (aucun recalcul)
        "reference_periods": [str(m).strip()[:7] for m in (getattr(settings, "FUEL_CLOSING_REFERENCE_PERIODS", None) or []) if str(m).strip()],
    }


def _parse_day(v):
    """AAAA-MM-JJ → date ; vide → None (règle désactivée)."""
    if not v:
        return None
    if hasattr(v, "year"):
        return v if not isinstance(v, datetime) else v.date()
    return datetime.strptime(str(v).strip()[:10], "%Y-%m-%d").date()


def _f(v):
    return float(v) if v is not None else None


def _iso(v):
    return v.isoformat() if v else None


def _day(dt):
    return timezone.localtime(dt).date() if timezone.is_aware(dt) else dt.date()


# ── Stocks candidats ──────────────────────────────────────────────────────────────────────────────────────
def _candidate(o: dict, boundary, final: bool, c: dict) -> dict:
    """Relevé candidat : utilisable ou non (motif), âge, tier de fraîcheur, nature de la valeur. Mesure brute toujours conservée."""
    t = o["observation_datetime"]
    quality = o.get("reading_quality_status")
    reason = None
    # MVP : un relevé non (encore) validé est utilisable ; seul un relevé REJETÉ est écarté.
    validated_ok = o["validation_status"] != "REJECTED" if c.get("ignore_validation") else o["validation_status"] == "VALIDATED"
    certifiable_liters = o["level_liters"] is not None and o["conversion_status"] == "VALID" and validated_ok
    estimated = o.get("estimated_liters") is not None and o.get("estimation_mode") in ESTIMATE_MODES \
        and o["validation_status"] in ("PENDING", "VALIDATED")
    if certifiable_liters:
        litres, mode, est = float(o["level_liters"]), quality or ("LITRE_DIRECT" if o["level_unit"] == "L" else "CM_CONVERTI_CUVE_VALIDEE"), False
    elif estimated:
        litres, mode, est = float(o["estimated_liters"]), o["estimation_mode"], True
    else:
        litres, mode, est = None, quality, False
        if o["validation_status"] == "REJECTED":
            reason = "relevé rejeté (valeur invalide)"
        elif o["level_unit"] not in ("L", "CM"):
            reason = "UNITE_INCONNUE : unité non reconnue"
        elif o["level_liters"] is None and o["level_unit"] == "CM":
            refus = (o.get("estimation_detail") or {}).get("refus")
            reason = "CONVERSION_CUVE_MANQUANTE : niveau en cm sans cuve exploitable — aucun litre calculé" + (f" ({refus})" if refus else "")
        elif o["validation_status"] != "VALIDATED":
            reason = f"relevé non validé ({o['validation_status']})"
        else:
            reason = f"conversion non retenue ({o['conversion_status']})"
    if reason is None and o["source_type"] == "ENOC" and not o.get("eligible_for_stock"):
        if not c.get("ignore_validation") or o.get("business_status") in ("REJETEE", "HISTORIQUE_NON_VERIFIABLE"):
            reason = f"relevé ENOC non qualifié (statut {o.get('business_status') or 'inconnu'})"
    age = (_day(boundary) - _day(t)).days
    if age == 0:
        tier = "EXACT"
    elif age > 0:
        tier = "FRAIS" if age <= c["fresh_days"] else "RESERVE" if age <= c["reserve_days"] else "TROP_ANCIEN"
    elif o["source_type"] == "CLOSING" and -age <= c.get("post_days", 0):
        tier = "APRES_BORNE"  # relevé de clôture fait quelques jours après la borne : période effective décalée, avec réserve
    else:
        tier = "POSTERIEUR"
    if tier == "TROP_ANCIEN" and final and o["source_type"] == "CLOSING" and c.get("closing_final_any_age")             and _day(t) >= c["closing_final_any_age"]:          # relevé fait DANS le mois (jamais le stock de début repris)
        # Mois où le fichier de clôture fait foi (sept./oct. 2026) : le stock final retenu par Ops est accepté quel que soit
        # son âge (décision du 17/11/2026), toujours AVEC RÉSERVE — jamais pour un relevé ENOC.
        tier = "CLOSING_RETENU"
    if tier == "POSTERIEUR" and final and o["source_type"] == "CLOSING" and o.get("batch_id") in (c.get("closing_month_batches") or ()):
        # Ligne du fichier de clôture DU MOIS dont Ops a retenu un stock final relevé plus tard (ex. 28/10 dans le Closing de septembre) :
        # retenu avec réserve, bilan sur la période effective (le mois suivant repart de ce même relevé : pas de double comptage).
        tier = "CLOSING_RETENU_APRES"
    if tier == "POSTERIEUR" and final and o["source_type"] not in ("CLOSING", APP_SOURCE) and c.get("app_stock_start") \
            and _day(boundary) >= c["app_stock_start"] and -age <= c.get("final_post_days", 0):
        # Novembre et après : relevé ENOC fait quelques jours après la fin du mois (≤ final_post_days) : stock final avec réserve,
        # période effective jusqu'à ce relevé ; le mois suivant repart de ce même relevé (pas de double comptage).
        tier = "ENOC_APRES_BORNE"
    if tier == "POSTERIEUR" and not final and o["source_type"] == APP_SOURCE:
        # Stock initial = stock final du bilan précédent relevé après la borne : continuité exacte avec le mois précédent.
        tier = "BILAN_PRECEDENT_APRES"
    if tier == "TROP_ANCIEN" and not final and o["source_type"] == APP_SOURCE:
        # Date de Relevé Initiale du mois = Date de Relevé Finale du mois précédent, quel que soit son âge (08/12/2026) : le mois
        # précédent s'arrête à ce relevé, le mois repart de lui (ex. octobre 20/09 → 15/10, novembre 15/10 → 09/11).
        tier = "BILAN_PRECEDENT"
    if reason is None and tier == "TROP_ANCIEN":
        reason = f"relevé trop ancien ({age} j > {c['reserve_days']} j)"
    if reason is None and tier == "POSTERIEUR":
        reason = "relevé postérieur à la borne : non utilisé silencieusement"
    certifiable = (not est) and mode in ("LITRE_DIRECT", "CM_CONVERTI_CUVE_VALIDEE")
    return {
        "observation_id": o["id"], "source": o["source_type"], "source_libelle": SOURCE_LABEL.get(o["source_type"], f"Autre source : {o['source_type']}"),
        "rang_priorite": SOURCE_RANK.get(o["source_type"], 4), "date": _iso(t), "age_jours": abs(age), "tier": tier,
        "valeur_brute": o["level_raw"], "unite_origine": o["level_unit"], "niveau_cm": _f(o.get("level_cm")),
        "litres": litres, "estimation": est, "mode_valeur": mode, "qualite_releve": quality,
        "methode_conversion": o["conversion_method"], "modele_cuve": o.get("tank_model_ref"),
        "regle_conversion": o.get("conversion_rule"), "cuve": o.get("tank_id"),
        "confiance": "FAIBLE" if est else (o.get("confidence") or ("MOYENNE" if o["source_type"] == "ENOC" else "HAUTE" if certifiable else "FAIBLE")),
        "detail_estimation": o.get("estimation_detail") if est else None, "contexte_source": o.get("source_context") or None, "lot": o.get("batch_id"),
        "certifiable": certifiable, "dans_periode": tier in ("EXACT",) or (tier == "POSTERIEUR" and not final),
        "ecart_borne_h": round(abs((t - boundary).total_seconds()) / 3600, 1),
        "utilisable": reason is None, "motif_rejet": reason,
    }


def _tier_rank(tier: str) -> int:
    return {"EXACT": 0, "FRAIS": 1, "RESERVE": 2, "APRES_BORNE": 2, "FICHIER_DU_MOIS": 2, "CLOSING_RETENU": 3, "CLOSING_RETENU_APRES": 4, "BILAN_PRECEDENT_APRES": 1, "BILAN_PRECEDENT": 1, "ENOC_APRES_BORNE": 2}.get(tier, 9)


def _select(obs: list[dict], boundary, final: bool, tanks: list, c: dict) -> tuple[dict | None, list[dict], list[str]]:  # noqa: C901
    alerts = []
    cands = [_candidate(o, boundary, final, c) for o in obs]
    usable = [x for x in cands if x["utilisable"]]
    # 0-3 j (EXACT et FRAIS) = « exploitable normalement » : à fraîcheur équivalente, la valeur CERTIFIABLE prime sur une estimation, même plus récente
    # (sinon un stock en litres à 2 j perdrait contre une estimation géométrique du jour et le bilan ne serait plus certifiable). Puis le relevé exact avant le frais.
    group = lambda x: 0 if x["tier"] in ("EXACT", "FRAIS") else _tier_rank(x["tier"])  # noqa: E731
    key = lambda x: (group(x), 0 if x["certifiable"] else 1, _tier_rank(x["tier"]), x["rang_priorite"],  # noqa: E731
                     VALUE_RANK.get(x["mode_valeur"], 9), x["age_jours"])
    if final and c.get("final_sources"):
        # MVP : stock final = relevé le PLUS RÉCENT (≤ borne) parmi les sources ENOC ; à date égale, ordre de FUEL_FINAL_STOCK_SOURCES.
        # 08/12/2026 : relevé le plus PROCHE de la borne (jours d'écart ; avant la borne de préférence à écart égal) ;
        # Fuel Sensor fiable d'abord ; sinon le relevé le plus récent du jour, puis ordre de FUEL_FINAL_STOCK_SOURCES.
        order = {s: i for i, s in enumerate(c["final_sources"])}
        # 21/12/2026 : relevé de terrain ENOC à ± terrain_enoc_j jours de la borne passe devant toutes les autres sources
        terrain = lambda x: 0 if (c.get("terrain_enoc") and x["source"] == "ENOC_TERRAIN"  # noqa: E731
                                  and x["age_jours"] <= c.get("terrain_enoc_j", 3)) else 1
        key = lambda x: (terrain(x), x["age_jours"], 1 if x["tier"] == "ENOC_APRES_BORNE" else 0, 0 if x["source"] == FMS_SOURCE else 1,  # noqa: E731
                         -datetime.fromisoformat(x["date"]).timestamp(), order.get(str(x["source"]).upper(), 99),
                         VALUE_RANK.get(x["mode_valeur"], 9))
    usable.sort(key=key)
    cands.sort(key=lambda x: (_tier_rank(x["tier"]), x["age_jours"], x["rang_priorite"]))
    validated_tanks = [t for t in tanks if t.validated]
    chosen = None
    if usable and len(validated_tanks) > 1 and str(usable[0].get("cuve") or "").upper() != "SITE":  # « SITE » = stock total (Closing)
        best = usable[0]
        per_tank = {}
        for x in usable:
            if x["source"] == best["source"] and x["date"][:10] == best["date"][:10] and x["cuve"] and str(x["cuve"]).upper() not in per_tank:
                per_tank[str(x["cuve"]).upper()] = x
        missing = [t.tank_id for t in validated_tanks if str(t.tank_id).upper() not in per_tank]
        if missing:
            alerts.append(f"Site à {len(validated_tanks)} cuves : relevé {best['source_libelle']} manquant pour la cuve {', '.join(missing)}.")
        else:
            parts = list(per_tank.values())
            chosen = {**best, "litres": sum(p["litres"] for p in parts), "cuves": [p["cuve"] for p in parts],
                      "observation_ids": [p["observation_id"] for p in parts], "estimation": any(p["estimation"] for p in parts),
                      "certifiable": all(p["certifiable"] for p in parts)}
            if chosen["estimation"]:
                chosen["confiance"] = "FAIBLE"
    elif usable:
        chosen = dict(usable[0])
    if chosen:
        others = [x for x in usable if x["source"] != chosen["source"] and x["tier"] == chosen["tier"]]
        cap = sum(float(t.check_capacity_l() or 0) for t in validated_tanks) or None
        tol = max(100.0, 0.10 * cap) if cap else 100.0
        for o in others:
            if abs(o["litres"] - chosen["litres"]) > tol and len(validated_tanks) <= 1:
                alerts.append(f"ECART_STOCK_CANDIDATS : {chosen['source_libelle']} {chosen['litres']:.0f} L vs {o['source_libelle']} "
                              f"{o['litres']:.0f} L (écart > {tol:.0f} L) — valeur retenue selon la priorité, à contrôler.")
        tier_txt = {"EXACT": "relevé du jour de la borne", "FRAIS": f"relevé antérieur de {chosen['age_jours']} j (frais ≤ {c['fresh_days']} j)",
                    "RESERVE": f"relevé antérieur de {chosen['age_jours']} j (réserve, ≤ {c['reserve_days']} j)",
                    "APRES_BORNE": f"relevé de clôture postérieur de {chosen['age_jours']} j à la borne (réserve, ≤ {c.get('post_days', 0)} j)",
                    "CLOSING_RETENU": f"stock final retenu par Ops dans le fichier de clôture, relevé {chosen['age_jours']} j avant la borne (réserve)",
                    "CLOSING_RETENU_APRES": f"stock final retenu par Ops dans le fichier de clôture du mois, relevé {chosen['age_jours']} j après la borne (réserve)",
                    "ENOC_APRES_BORNE": f"relevé postérieur de {chosen['age_jours']} j à la fin de période (réserve, ≤ {c.get('final_post_days', 0)} j)",
                    "BILAN_PRECEDENT": f"stock final du bilan précédent, relevé {chosen['age_jours']} j avant le début (continuité avec le mois précédent)",
                    "BILAN_PRECEDENT_APRES": f"stock final du bilan précédent, relevé {chosen['age_jours']} j après la borne (continuité, période effective décalée)"}[chosen["tier"]]
        chosen["motif_selection"] = (
            f"{chosen['source_libelle']} (priorité {chosen['rang_priorite']}) — {tier_txt} ; valeur {chosen['mode_valeur']}"
            + (" (ESTIMATION, confiance faible)" if chosen["estimation"] else "")
            + (f" ; {len(usable) - 1} autre(s) candidat(s) utilisable(s) écarté(s) par la priorité" if len(usable) > 1 else ""))
    return chosen, cands, alerts


# ── Règles MVP : origine des stocks ───────────────────────────────────────────────────────────────────────
def _uses_app_initial(start, c: dict) -> bool:
    """Vrai si le stock initial de la période vient de l'application (bilan précédent) et non plus du Closing."""
    return bool(c.get("app_stock_start")) and _day(start) >= c["app_stock_start"]


def _previous_final_stocks(site_ids, start, c: dict) -> dict:
    """site_id → relevé « APP » (même forme qu'un fuel_stock_observation) construit depuis le stock final du dernier bilan enregistré
    qui se termine avant `start`. Uniquement à partir de FUEL_APP_STOCK_START ; jamais recalculé, repris tel quel."""
    from fuel_tracking.models import FuelStockBalance as B

    if not site_ids or not _uses_app_initial(start, c):
        return {}
    out = {}
    # Le relevé final du mois précédent est repris même s'il est daté APRÈS le début de la période (ex. stock final d'octobre
    # relevé le 03/11, retenu par Ops) : la période effective repart de ce relevé, sans trou ni double comptage (08/12/2026).
    # Seulement le bilan de la période JUSTE AVANT (fin ≤ 1 jour avant le début, 10/12/2026) : un mois précédent sans stock final ne
    # fait jamais remonter au mois d'avant (ex. novembre repris du stock final de septembre au 30/09 → période du 30/09 au 30/10).
    qs = (B.objects.filter(site_id__in=list(site_ids), observation_end__lt=start, observation_end__gte=start - timedelta(days=1),
                           stock_final_l__isnull=False, date_stock_final__isnull=False)
          .order_by("site_id", "-observation_end", "-calculated_at"))
    for b in qs:
        if b.site_id in out:
            continue
        detail = b.stock_final_detail or {}
        mode = detail.get("mode_valeur")
        estimated = mode in ESTIMATE_MODES or detail.get("certifiable") is False
        out[b.site_id] = {
            "id": None, "site_id": b.site_id, "tank_id": "SITE", "source_type": APP_SOURCE, "observation_datetime": b.date_stock_final,
            "level_raw": f"{b.stock_final_l} L (bilan #{b.pk})", "level_value": b.stock_final_l, "level_unit": "L", "level_cm": None,
            "level_liters": None if estimated else b.stock_final_l, "conversion_method": "BILAN_PRECEDENT", "conversion_status": "VALID",
            "conversion_rule": None, "tank_model_ref": None, "validation_status": "VALIDATED", "eligible_for_stock": True, "business_status": None,
            "reading_quality_status": None if estimated else "LITRE_DIRECT", "confidence": detail.get("confiance"),
            "estimated_liters": b.stock_final_l if estimated else None, "estimation_mode": (mode if mode in ESTIMATE_MODES else ESTIMATE_MODES[0]) if estimated else None,
            "estimation_detail": None, "batch_id": None,
            "source_context": {"type": "bilan_precedent", "bilan_id": b.pk, "source_origine": b.source_stock_final,
                               "releve_initial_precedent": _iso(b.date_stock_initial) if b.date_stock_initial else None,
                               "periode": [_iso(b.observation_start), _iso(b.observation_end)]},
        }
    return out


def target_final_day(start, end, previous: dict | None) -> date:
    """Date de Relevé Finale du mois (décision du 08/12/2026, à partir de FUEL_APP_STOCK_START), pour CHAQUE site :
    date initiale du mois (= date finale du mois précédent) + même nombre de jours qu'au mois précédent (date finale − date
    initiale du bilan précédent). Sans dates au mois précédent : dernier jour de la période."""
    ctx = (previous or {}).get("source_context") or {}
    ini_iso, fin_dt = ctx.get("releve_initial_precedent"), (previous or {}).get("observation_datetime")
    d_ini_prev = _day(datetime.fromisoformat(ini_iso)) if ini_iso else None
    d_fin_prev = _day(fin_dt) if fin_dt else None
    if d_ini_prev and d_fin_prev and d_fin_prev > d_ini_prev:
        d = d_fin_prev + (d_fin_prev - d_ini_prev)
        # mois précédent court (ex. 02/10 → 16/10) : la date calculée tombe avant le début de la période → fin de période (10/12/2026)
        if d >= _day(start):
            return d
    return _day(end)


def _day_end(end, d: date):
    """Fin du jour `d` (même heure et fuseau que la borne de fin de période)."""
    return end + timedelta(days=(d - _day(end)).days)


def _fms_observations(site_ids, start, end, c: dict, previous: dict | None = None) -> dict:
    """Niveaux Fuel Sensor (FMS) utilisables comme relevés à partir de FUEL_APP_STOCK_START (décision du 08/12/2026) : seulement les
    sites dont le capteur est déclaré fiable « Oui » (fichier « Fiabilité capteurs ») ; niveau du jour de fin (stock final, à la
    borne) et de la veille du début (repli du stock initial). Lu dans les faits journaliers copiés de Snowflake (aucun appel
    Snowflake ici) ; niveau absent ou contradictoire → aucun relevé (jamais 0)."""
    if not site_ids or not _uses_app_initial(start, c):
        return {}
    from fuel_tracking.services import fiabilite_capteurs as FC
    from fuel_tracking.services.stock_initial_sources import _fetch_snowflake

    st = FC.statuts()
    ok = [s for s in site_ids if (st.get(str(s).upper()) or {}).get("fuel_sensor") is True]
    if not ok:
        return {}
    d_ini = _day(start) - timedelta(days=1)
    fins = {s: target_final_day(start, end, (previous or {}).get(s)) for s in ok}   # jour de la Date de Relevé Finale du site
    vals, _err = _fetch_snowflake({(s, d) for s in ok for d in (d_ini, fins[s])})
    out = defaultdict(list)
    for (sid, d), v in vals.items():
        lvl = v.get("niveau_l")
        if lvl is None:
            continue
        lvl = Decimal(str(lvl))
        out[sid].append({
            "id": None, "site_id": sid, "tank_id": "SITE", "source_type": FMS_SOURCE,
            "observation_datetime": _day_end(end, d) if d == fins[sid] else start - timedelta(seconds=1),
            "level_raw": f"{lvl} L (Fuel Sensor du {d:%d/%m/%Y})", "level_value": lvl, "level_unit": "L", "level_cm": None, "level_liters": lvl,
            "conversion_method": "FUEL_SENSOR", "conversion_status": "VALID", "conversion_rule": None, "tank_model_ref": None,
            "validation_status": "VALIDATED", "eligible_for_stock": True, "business_status": None, "reading_quality_status": "LITRE_DIRECT",
            "confidence": "HAUTE", "estimated_liters": None, "estimation_mode": None, "estimation_detail": None, "batch_id": None,
            "source_context": {"type": "fuel_sensor_fms", "jour": d.isoformat(), "fichier_fiabilite": (st.get(str(sid).upper()) or {}).get("fichier")},
        })
    return out


def _closing_conso_reference(obs: list[dict], start, end, c: dict) -> dict | None:
    """Conso déclarée au Closing (mesure de CONTRÔLE) pour la période : ligne de Closing dont la date de relevé finale tombe
    dans [début, fin + tolérance de réserve]. Indépendante de l'origine des stocks retenus."""
    lo, hi = _day(start), _day(end) + timedelta(days=c["reserve_days"])
    best = None
    for o in obs:
        ctx = o.get("source_context") or {}
        if o["source_type"] != "CLOSING" or ctx.get("type") != "closing_periode" or not ctx.get("periode"):
            continue
        try:
            fin = datetime.fromisoformat(str(ctx["periode"][1])).date()
        except ValueError:
            continue
        if lo <= fin <= hi and (best is None or fin > best[0]):
            best = (fin, ctx)
    return dict(best[1]) if best else None


# ── Calcul ────────────────────────────────────────────────────────────────────────────────────────────────
def compute_balances(start, end, site_ids=None, persist=True) -> list[dict]:
    """Calcule (et enregistre) le bilan de chaque site pour la période exacte [start, end]."""
    from core.models import Site
    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ, FuelMovement, FuelStockObservation as Obs, FuelTankMaster
    from fuel_tracking.services.site_energy_profile import energy_profiles
    from fuel_tracking.services.stock_enoc import check_transfer_balance
    from fuel_tracking.services.stock_registry import site_tanks

    if end <= start:
        raise BalanceError("La fin de période doit être postérieure au début.")
    c = cfg()
    pad = timedelta(days=c["reserve_days"] + 1)
    lo, hi = start - pad - timedelta(days=45), end + pad
    # Relevés : fenêtre élargie pour voir (et signaler) les relevés trop anciens plutôt que de les ignorer en silence
    obs_lo = start - timedelta(days=c["reserve_days"] + 31 + 45)
    # + 45 j : stock final d'une ligne du fichier de clôture du mois relevé tard (retenu par Ops, voir CLOSING_RETENU_APRES)
    obs_qs = Obs.objects.filter(observation_datetime__range=(obs_lo, hi + timedelta(days=45))).exclude(source_type="SNOWFLAKE")
    # Mouvements chargés jusqu'à 45 j après la fin : un relevé final tardif retenu par Ops (CLOSING_RETENU_APRES) doit voir les
    # mouvements jusqu'à sa date ; seuls ceux compris entre le relevé initial et le relevé final de chaque site sont comptés.
    mv_hi = hi + timedelta(days=45)
    enoc_qs = EQ.objects.filter(Q(accounting_at__range=(lo, mv_hi)) | Q(accounting_at__isnull=True, actual_operation_at__range=(lo, mv_hi)))
    mv_qs = FuelMovement.objects.filter(movement_datetime__range=(lo, mv_hi))
    if site_ids is not None:
        site_ids = list(site_ids)
        obs_qs = obs_qs.filter(site_id__in=site_ids)
        enoc_qs = enoc_qs.filter(Q(site_id_resolved__in=site_ids) | Q(ponction_source_site_resolved__in=site_ids))
        mv_qs = mv_qs.filter(site_id__in=site_ids)

    obs_by_site = defaultdict(list)
    for o in obs_qs.values("id", "site_id", "tank_id", "source_type", "observation_datetime", "level_raw", "level_value", "level_unit",
                           "level_cm", "level_liters", "conversion_method", "conversion_status", "conversion_rule", "tank_model_ref",
                           "validation_status", "eligible_for_stock", "business_status", "reading_quality_status", "confidence",
                           "estimated_liters", "estimation_mode", "estimation_detail", "source_context", "batch_id"):
        obs_by_site[o["site_id"]].append(o)
    enoc_by_site = defaultdict(list)
    for q in enoc_qs:
        for sid in {q.site_id_resolved, q.ponction_source_site_resolved if q.type_family == "PONCTION" else None} - {None}:
            enoc_by_site[sid].append(q)
    mv_by_site = defaultdict(list)
    for m in mv_qs:
        mv_by_site[m.site_id].append(m)

    if site_ids is None:
        tank_sites = set(FuelTankMaster.objects.filter(active=True).exclude(validation_status="REJETEE").values_list("site_id", flat=True))
        # Sites ayant déjà un bilan sur cette période : toujours recalculés, sinon un site qui a perdu ses données (fichier retiré)
        # garderait un bilan périmé au lieu de passer « non calculable ».
        from fuel_tracking.models import FuelStockBalance
        known = set(FuelStockBalance.objects.filter(observation_start=start, observation_end=end).values_list("site_id", flat=True))
        site_ids = sorted(set(obs_by_site) | set(enoc_by_site) | set(mv_by_site) | tank_sites | known)
    sites = {s["site_id"]: s for s in Site.objects.filter(site_id__in=site_ids).values("site_id", "name", "zone", "country", "installed_typology")}
    # Site absent de core.Site mais connu de l'inventaire Snowflake : reconnu (les informations de site viennent de Snowflake).
    from fuel_tracking.models import FuelSiteInventory

    for sid, name in FuelSiteInventory.objects.filter(site_id__in=[x for x in site_ids if x not in sites]).values_list("site_id", "site_name"):
        sites.setdefault(sid, {"site_id": sid, "name": name, "zone": None, "country": None, "installed_typology": None})
    profiles = energy_profiles(site_ids)
    tanks = site_tanks(site_ids)
    unbalanced = {b["transfer_id"] for b in check_transfer_balance()}
    from fuel_tracking.models import FuelImportBatch

    batch_ids = {o["batch_id"] for lst in obs_by_site.values() for o in lst if o.get("batch_id")}
    batches = dict(FuelImportBatch.objects.filter(pk__in=batch_ids).values_list("pk", "file_name"))
    previous = _previous_final_stocks(site_ids, start, c)
    for sid, lst in _fms_observations(site_ids, start, end, c, previous).items():
        obs_by_site[sid].extend(lst)
    month = reference_month(start, end, c)
    if month:
        c = {**c, "reference_batches": reference_batches(month)}
    if c.get("app_stock_start") and not _uses_app_initial(start, c):
        c = {**c, "closing_month_batches": set(month_file_batches(_day(start).strftime("%Y-%m")))}
    rows = [_site_balance(sid, start, end, c, obs_by_site.get(sid, []), enoc_by_site.get(sid, []), mv_by_site.get(sid, []),
                          tanks.get(sid, []), sites.get(sid), profiles.get(sid, {}), unbalanced, batches, previous.get(sid))
            for sid in site_ids]
    if persist:
        _persist(rows, start, end)
    return rows


def _movements(site_id, enoc, movements, t0, t1, end, c, unbalanced):  # noqa: C901
    comps = {k: D0 for k in COMPONENTS}
    counted, excluded, after_final = [], [], []
    st = {"unknown": 0, "pending_fm": 0, "historical": 0, "integrated": 0, "defects": 0, "undated": 0, "unbalanced": []}
    defect_kinds = set()

    def inside(dt):
        return dt is not None and t0 < dt <= t1

    for q in enoc:
        when = q.accounting_at or q.actual_operation_at
        ref = {"source": "ENOC", "reference": q.enoc_reference, "date": _iso(when), "type": q.raw_movement_type, "statut_brut": q.raw_status,
               "statut_metier": q.business_status, "qualite": q.quality_status_global or q.quality_status, "date_source": q.date_source_used,
               "lien_enoc_id": q.pk, "source_record_id": q.source_record_id}
        if when is not None and t1 < when <= end and q.integration_status == "INTEGRE":
            after_final.append({**ref, "quantite_l": _f(q.integrated_quantity_l)})
        if not inside(when):
            continue
        if q.integration_status == "INTEGRE":
            if q.type_family == "PONCTION":
                if q.fuel_manager_alert == "EN_ATTENTE":
                    st["pending_fm"] += 1
                continue  # comptée via ses deux écritures de transfert
            if q.site_id_resolved != site_id or q.integrated_quantity_l is None:
                continue
            comp = "carte_total_l" if q.type_family == "TOTAL_CARD" else "truck_l"
            comps[comp] += q.integrated_quantity_l
            if comp == "truck_l":
                comps["livraisons_externes_l"] += q.integrated_quantity_l
            st["integrated"] += 1
            if q.quality_status_global in ("DEFAUTS_MINEURS", "DEFAUTS_MAJEURS"):
                st["defects"] += 1
                defect_kinds.update(k for k, ok in (("niveaux", not q.has_levels_before_after), ("preuve", not q.has_proof),
                                                    ("compteur", not q.has_hourmeter), ("écart de niveau", q.level_coherence_status == "ECART")) if ok)
            counted.append({**ref, "composante": comp, "quantite_l": _f(q.integrated_quantity_l)})
            continue
        if q.business_status == "HISTORIQUE_NON_VERIFIABLE":
            st["historical"] += 1
            excluded.append({**ref, "motif": "Historique non vérifiable (ancien connecteur) : exclu du bilan."})
            continue
        if q.execution_state in ("DEMANDE", "APPROUVEE", "REJETEE"):
            continue
        if q.type_family != "PONCTION" and q.site_id_resolved != site_id:
            continue
        st["unknown"] += 1
        excluded.append({**ref, "motif": f"Mouvement exécuté non intégrable ({q.non_integration_cause}) : impact inconnu, à contrôler."})

    enoc_deliveries = [m for m in counted if m["composante"] in DELIVERY_COMPS + ("truck_l",)]
    for m in movements:
        when = m.movement_datetime
        base = {"source": m.source_type, "reference": m.transfer_id or m.source_event_id, "date": _iso(when), "type": m.movement_type,
                "qualite": m.quality_status}
        if m.source_type == "ENOC":
            if m.movement_type in ("TRANSFERT_INTERSITE_SORTANT", "TRANSFERT_INTERSITE_ENTRANT") and m.retained_in_stock:
                if when is not None and t1 < when <= end:
                    after_final.append({**base, "quantite_l": _f(m.impact_stock_l)})
                if not inside(when):
                    continue
                if m.transfer_id in unbalanced:
                    st["unbalanced"].append(m.transfer_id)
                    excluded.append({**base, "motif": "Transfert techniquement déséquilibré (somme des impacts ≠ 0) : bilan non calculable."})
                    continue
                comp = "transferts_entrants_l" if m.movement_type.endswith("ENTRANT") else "transferts_sortants_l"
                comps[comp] += abs(m.impact_stock_l or D0)
                st["integrated"] += 1
                counted.append({**base, "composante": comp, "quantite_l": _f(m.impact_stock_l), "contrepartie": m.counterpart_site_id})
            continue
        if not c.get("file_movements", True):
            # MVP : seuls les mouvements ENOC sont comptés ; ceux des fichiers restent visibles (traçabilité), sans effet sur le bilan.
            if inside(when) and m.status != "REJECTED":
                excluded.append({**base, "quantite_l": _f(m.quantity_l),
                                 "motif": "Mouvement issu d'un fichier, non compté (règle MVP : mouvements ENOC uniquement)."})
            continue
        if not inside(when):
            if when is None and m.retained_in_stock:
                st["undated"] += 1
            continue
        comp = OTHER_COMPONENT.get(m.movement_type or "")
        if m.status == "REJECTED" or m.source_category == "DEMANDE_LIVRAISON":
            continue
        if m.retained_in_stock and m.status == "VALIDATED" and m.quantity_l is not None and comp:
            qty = abs(m.quantity_l)
            dup = None
            if comp in DELIVERY_COMPS:  # même livraison déjà couverte par ENOC : jamais comptée deux fois
                for e in enoc_deliveries:
                    de = datetime.fromisoformat(e["date"])
                    if abs(( when - de).total_seconds()) <= 86400 and abs(Decimal(str(e["quantite_l"])) - qty) <= max(Decimal("5"), qty * Decimal(str(c["dup_qty_pct"])) / 100):
                        dup = e
                        break
            if dup is not None:
                excluded.append({**base, "quantite_l": _f(qty), "motif": f"DOUBLON_POTENTIEL : livraison déjà intégrée via ENOC ({dup['reference']}) — non recomptée."})
                continue
            comps[comp] += qty
            st["integrated"] += 1
            counted.append({**base, "composante": comp, "quantite_l": _f(qty)})
        else:
            st["unknown"] += 1
            excluded.append({**base, "motif": "Mouvement sans quantité validée ou type non classifié : impact inconnu, à contrôler."})
    return comps, counted, excluded, after_final, st, sorted(defect_kinds)


def alert_codes_of(alertes) -> set:
    """Codes d'alerte (préfixe « CODE : texte ») d'une liste d'alertes de bilan."""
    import re

    return {m.group(1) for a in (alertes or []) if (m := re.match(r"^([A-Z][A-Z_]{5,}) :", a))}


def effective_parameters() -> dict:
    """Valeurs EFFECTIVES (celles que le moteur applique en ce moment) des paramètres métier du suivi carburant."""
    import os

    g = lambda k, d=None: getattr(settings, k, d)  # noqa: E731
    allow = bool(g("ALLOW_GEOMETRIC_TANK_ESTIMATION_WITH_RESERVE", False))
    return {
        "ALLOW_GEOMETRIC_TANK_ESTIMATION_WITH_RESERVE": allow,
        "ALLOW_GEOMETRIC_TANK_ESTIMATION_WITH_RESERVE_definie_dans_l_environnement": "ALLOW_GEOMETRIC_TANK_ESTIMATION_WITH_RESERVE" in os.environ,
        "FUEL_PROPOSED_TANK_MIN_SCORE": g("FUEL_PROPOSED_TANK_MIN_SCORE", 70),
        "FUEL_CLOSING_AUTHORITATIVE_PERIODS": list(g("FUEL_CLOSING_AUTHORITATIVE_PERIODS", []) or []),
        "FUEL_CLOSING_CONFLICT_REVIEW_L": g("FUEL_CLOSING_CONFLICT_REVIEW_L", 300),
        "FUEL_BALANCE_FRESH_STOCK_DAYS": g("FUEL_BALANCE_FRESH_STOCK_DAYS", 3), "FUEL_BALANCE_RESERVE_STOCK_DAYS": g("FUEL_BALANCE_RESERVE_STOCK_DAYS", 14),
        "FUEL_BALANCE_SCORE_READY": g("FUEL_BALANCE_SCORE_READY", 80), "FUEL_BALANCE_SCORE_RESERVE": g("FUEL_BALANCE_SCORE_RESERVE", 50),
        "FUEL_ORDER_HORIZON_DAYS": g("FUEL_ORDER_HORIZON_DAYS", 30), "FUEL_PRIORITY_TANK_SITES": list(g("FUEL_PRIORITY_TANK_SITES", []) or []),
        # Règles MVP (cahier des charges Consommation & Stock)
        "FUEL_MVP_IGNORE_VALIDATION": bool(g("FUEL_MVP_IGNORE_VALIDATION", False)), "FUEL_APP_STOCK_START": g("FUEL_APP_STOCK_START", None),
        "FUEL_FINAL_STOCK_SOURCES": list(g("FUEL_FINAL_STOCK_SOURCES", []) or []), "FUEL_FINAL_STOCK_POST_DAYS": g("FUEL_FINAL_STOCK_POST_DAYS", 5),
        "FUEL_TERRAIN_ENOC_PRIORITE": bool(g("FUEL_TERRAIN_ENOC_PRIORITE", True)), "FUEL_TERRAIN_ENOC_FENETRE_J": g("FUEL_TERRAIN_ENOC_FENETRE_J", 3),
        "FUEL_BALANCE_FILE_MOVEMENTS": bool(g("FUEL_BALANCE_FILE_MOVEMENTS", True)),
        "FUEL_BALANCE_CLOSING_CROSSCHECK": bool(g("FUEL_BALANCE_CLOSING_CROSSCHECK", True)),
        "FUEL_BALANCE_CLOSING_POST_BOUNDARY_DAYS": g("FUEL_BALANCE_CLOSING_POST_BOUNDARY_DAYS", 0),
    }


def _closing_reference(ini, fin) -> dict | None:
    """Totaux de période d'un fichier de clôture, si les deux stocks retenus viennent d'un fichier de clôture et que la période
    du fichier du stock FINAL commence le jour du stock initial retenu (même ligne de Closing, ou stock final du Closing de
    septembre repris comme stock initial du fichier d'octobre)."""
    if not (ini and fin) or ini.get("source") != "CLOSING" or fin.get("source") != "CLOSING":
        return None
    a, b = ini.get("contexte_source") or {}, fin.get("contexte_source") or {}
    if b.get("type") != "closing_periode" or not b.get("periode"):
        return None
    if a.get("periode") and a.get("periode") == b.get("periode"):
        return dict(b)
    if str(b["periode"][0] or "")[:10] == str(ini.get("date") or "")[:10]:
        return dict(b)
    return None


def _closing_crosscheck(ref, ini, fin, comps, counted, excluded, t1, c, batches, alerts, reserves, major, motifs):  # noqa: C901
    """Complète / confronte les mouvements d'ENOC avec les totaux du Closing. Retourne (comps, counted, excluded) ; alertes et réserves par effet de bord."""
    D = lambda k: Decimal(str(ref.get(k) or 0))  # noqa: E731
    livre, rr, vole, vid = D("livre_l"), D("rajout_retrait_l"), D("vole_l"), D("vidange_l")
    cl_in, cl_out = max(livre, D0) + max(rr, D0), max(-livre, D0) + max(-rr, D0) + vole + vid
    en_in = comps["livraisons_externes_l"] + comps["carte_total_l"] + comps["transferts_entrants_l"] + comps["rajouts_l"]
    en_out = comps["transferts_sortants_l"] + comps["retraits_l"] + comps["vols_l"] + comps["vidanges_l"]
    tol = lambda x: max(Decimal(20), Decimal("0.05") * abs(x))  # noqa: E731
    d_in, d_out = cl_in - en_in, cl_out - en_out
    lot = ini.get("lot")
    fichier = batches.get(lot)
    trace = f"lot #{lot}, fichier « {fichier} », feuille « {ref.get('feuille') or 'Synthese conso fuel'} »" if lot else "Closing (lot non tracé)"
    info = {"lot": lot, "fichier": fichier, "livre_closing_l": _f(livre), "rajout_retrait_closing_l": _f(rr), "vole_closing_l": _f(vole),
            "vidange_closing_l": _f(vid), "conso_closing_l": ref.get("conso_closing_l"), "entrees_closing_l": _f(cl_in), "entrees_egrid_l": _f(en_in),
            "sorties_closing_l": _f(cl_out), "sorties_egrid_l": _f(en_out), "ecart_entrees_l": _f(d_in), "ecart_sorties_l": _f(d_out),
            "mouvements_nets_closing_l": _f(cl_in - cl_out), "mouvements_nets_egrid_l": _f(en_in - en_out), "ecart_l": _f((en_in - en_out) - (cl_in - cl_out)),
            "decision": "CONCORDANT"}
    period_month = str((ref.get("periode") or ["", ""])[1])[:7]
    authoritative = period_month in (getattr(settings, "FUEL_CLOSING_AUTHORITATIVE_PERIODS", None) or [])
    conflict_in, conflict_out = (-d_in if d_in < -tol(en_in) else D0), (-d_out if d_out < -tol(en_out) else D0)
    comp_in, comp_out = (d_in if d_in > tol(cl_in) else D0), (d_out if d_out > tol(cl_out) else D0)

    def entry(comp, qty, label):
        return {"source": "CLOSING", "reference": label, "date": _iso(t1), "type": "COMPLEMENT_CLOSING", "composante": comp, "quantite_l": _f(qty),
                "qualite": None, "statut_brut": None, "statut_metier": "COMPLEMENT_CLOSING", "lot": lot, "fichier": fichier}

    if (conflict_in or conflict_out or comp_in or comp_out) and authoritative:
        # Période au Closing validé : les totaux du Closing remplacent ceux d'ENOC dès qu'ils divergent, dans un sens comme dans
        # l'autre (livraison absente d'ENOC comprise) — ENOC reste visible dans les mouvements exclus.
        excluded = excluded + [{**m, "motif": f"Remplacé par les totaux du Closing (période {period_month} validée) — valeur ENOC conservée pour audit."} for m in counted]
        comps = {k: D0 for k in comps}
        comps["livraisons_externes_l"], comps["rajouts_l"] = max(livre, D0), max(rr, D0)
        comps["retraits_l"], comps["vols_l"], comps["vidanges_l"] = max(-livre, D0) + max(-rr, D0), vole, vid
        counted = [entry(k, v, "Totaux de période du Closing (période validée)") for k, v in comps.items() if v]
        info["decision"] = "CLOSING_FAIT_FOI"
        alerts.append(f"CONFLIT_ENOC_CLOSING : ENOC {_f(en_in):.0f} L entrés / {_f(en_out):.0f} L sortis, Closing {_f(cl_in):.0f} / {_f(cl_out):.0f} L — "
                      f"Closing retenu (période {period_month} validée), ENOC conservé ({trace}).")
        reserves.append(f"Mouvements issus du Closing de la période validée {period_month} (ENOC en conflit) : estimation, non certifiable automatiquement.")
    elif conflict_in or conflict_out:
        gap = max(conflict_in, conflict_out)
        info["decision"] = "CONFLIT"
        msg = (f"CONFLIT_ENOC_CLOSING : ENOC {_f(en_in):.0f} L entrés / {_f(en_out):.0f} L sortis, Closing {_f(cl_in):.0f} L entrés / {_f(cl_out):.0f} L sortis "
               f"(écart {_f(gap):.0f} L) — les deux valeurs sont conservées ({trace}).")
        alerts.append(msg)
        major.append(msg)
        if gap > Decimal(str(getattr(settings, "FUEL_CLOSING_CONFLICT_REVIEW_L", 300))):
            ref["_conflit_a_controler"] = True
            motifs.append(f"Conflit ENOC / Closing de {_f(gap):.0f} L (> {getattr(settings, 'FUEL_CLOSING_CONFLICT_REVIEW_L', 300):.0f} L) : bilan à contrôler, "
                          "consommation non calculée tant que les deux sources divergent.")
        else:
            reserves.append(f"Conflit ENOC / Closing de {_f(gap):.0f} L : valeurs ENOC conservées, Closing affiché en regard, à arbitrer.")
    if comp_in and not authoritative:
        comps = {**comps, "livraisons_externes_l": comps["livraisons_externes_l"] + comp_in}
        counted = counted + [entry("livraisons_externes_l", comp_in, "Livraison du Closing absente d'ENOC")]
        info["decision"] = "COMPLEMENT_CLOSING" if info["decision"] == "CONCORDANT" else info["decision"]
        alerts.append(f"LIVRAISON_CLOSING_ABSENTE_ENOC : {_f(comp_in):.0f} L de livraison au Closing, absents d'ENOC — ajoutés au calcul ({trace}).")
        reserves.append(f"{_f(comp_in):.0f} L de livraison issus du Closing (absents d'ENOC) : estimation avec réserve, non certifiable automatiquement.")
    if comp_out and not authoritative:
        comps = {**comps, "retraits_l": comps["retraits_l"] + comp_out}
        counted = counted + [entry("retraits_l", comp_out, "Sortie du Closing (volé / vidangé / retrait) absente d'ENOC")]
        info["decision"] = "COMPLEMENT_CLOSING" if info["decision"] == "CONCORDANT" else info["decision"]
        alerts.append(f"SORTIE_CLOSING_ABSENTE_ENOC : {_f(comp_out):.0f} L de sortie (volé / vidangé / retrait) au Closing, absents d'eGrid — ajoutés au calcul ({trace}).")
        reserves.append(f"{_f(comp_out):.0f} L de sortie issus du Closing (absents d'eGrid) : estimation avec réserve, non certifiable automatiquement.")
    for x in (ini, fin):
        x["reference_closing"] = info
    ref["_decision"] = info["decision"]
    return comps, counted, excluded


def ponctions_globales(start, end) -> dict:
    """Ponctions de la période, sur les mouvements eux-mêmes (indépendant des fenêtres de stock de chaque site) :
    entrées − sorties doit valoir 0 (chaque transfert a deux écritures liées de somme nulle)."""
    from django.db.models import Sum

    from fuel_tracking.models import FuelMovement

    qs = FuelMovement.objects.filter(retained_in_stock=True, movement_datetime__range=(start, end),
                                     movement_type__in=("TRANSFERT_INTERSITE_SORTANT", "TRANSFERT_INTERSITE_ENTRANT"))
    ent = qs.filter(movement_type="TRANSFERT_INTERSITE_ENTRANT").aggregate(v=Sum("impact_stock_l"))["v"] or D0
    sor = qs.filter(movement_type="TRANSFERT_INTERSITE_SORTANT").aggregate(v=Sum("impact_stock_l"))["v"] or D0
    return {"entrantes_l": float(abs(ent)), "sortantes_l": float(abs(sor)), "impact_global_l": round(float(ent + sor), 3)}


def _score(c, ini, fin, st, major_alerts, has_movement_defects) -> tuple[int, list[dict]]:
    w = c["weights"]
    present = [x for x in (ini, fin) if x]
    detail = []

    def add(key, ok, why_ok, why_ko):
        detail.append({"critere": key, "points_max": w[key], "points": w[key] if ok else 0, "motif": why_ok if ok else why_ko})

    add("stock_initial", bool(ini), "Stock initial exploitable.", "Stock initial absent ou inexploitable.")
    add("stock_final", bool(fin), "Stock final exploitable.", "Stock final absent ou inexploitable.")
    add("litre_direct_ou_cuve_validee", bool(present) and all(x["certifiable"] for x in present),
        "Stocks en litres directs ou cuve validée.", "Stock estimé (cuve géométrique sans plaque / proposée) ou absent.")
    add("mouvements_complets", not has_movement_defects and not st["unknown"] and not st["historical"],
        "Mouvements complets (ou aucun mouvement).", "Mouvement(s) avec niveau / preuve / compteur manquant, écart, historique ou impact inconnu.")
    add("stock_recent", bool(ini and fin) and ini["tier"] in ("EXACT", "FRAIS") and fin["tier"] in ("EXACT", "FRAIS"),
        f"Stocks à ≤ {c['fresh_days']} j des bornes.", f"Stock absent ou ancien (> {c['fresh_days']} j).")
    add("sans_alerte_majeure", not major_alerts, "Aucune alerte majeure.", "Alerte majeure : " + "; ".join(major_alerts[:2]))
    return sum(d["points"] for d in detail), detail


def _initial_observations(obs: list[dict], start, c: dict, previous: dict | None, infos: list, reserves: list) -> list[dict]:
    """Relevés candidats au stock INITIAL selon la règle MVP :
      - période avant FUEL_APP_STOCK_START : fichier de clôture (Closing) uniquement, utilisé comme historique ;
      - à partir de FUEL_APP_STOCK_START : stock final du bilan précédent (EnerTrack) ; à défaut, dernier Closing connu (avec réserve).
    Sans FUEL_APP_STOCK_START (règle désactivée) : comportement historique, toutes les sources."""
    if not c.get("app_stock_start"):
        return obs
    closing = [o for o in obs if o["source_type"] == "CLOSING"]
    if not _uses_app_initial(start, c):
        return closing
    if previous is not None:
        return [previous]
    # Pas de stock final au mois précédent (08/12/2026) : relevé disponible juste avant le début — Fuel Sensor fiable de la veille,
    # relevé ENOC (≤ réserve, 14 j) ou fichier de clôture ; toujours avec réserve.
    allowed = set(c.get("final_sources") or []) | {FMS_SOURCE} | set(GUARD_SOURCES)
    alt = [o for o in obs if str(o["source_type"]).upper() in allowed and o["observation_datetime"] <= start]
    if alt:
        reserves.append("Stock initial : aucun stock final au bilan précédent — repli sur le dernier relevé disponible avant le début "
                        "(Fuel Sensor fiable, relevé ENOC ≤ 14 j ou fichier de clôture).")
    elif closing:
        reserves.append("Stock initial : aucun bilan précédent calculé par EnerTrack — repli sur le dernier stock du fichier de clôture (Closing).")
    return closing + alt


def _terrain_enoc_day(obs: list[dict], target, c: dict, start) -> date | None:
    """Jour du relevé de terrain ENOC (avec des litres, convertis ou estimés) le plus proche de `target` à ± terrain_enoc_j jours
    (à écart égal : avant la date prévue), après le début de période ; None si la règle est désactivée ou aucun relevé."""
    if not c.get("terrain_enoc"):
        return None
    jours = {_day(o["observation_datetime"]) for o in obs if o["source_type"] == "ENOC_TERRAIN" and o["validation_status"] != "REJECTED"
             and (o["level_liters"] is not None or o.get("estimated_liters") is not None)}
    t, s, n = _day(target), _day(start), int(c.get("terrain_enoc_j", 3))
    return next((t + timedelta(days=k) for k in sorted(range(-n, n + 1), key=lambda k: (abs(k), k > 0))
                 if t + timedelta(days=k) in jours and t + timedelta(days=k) > s), None)


def _final_observations(obs: list[dict], end, c: dict, start=None) -> list[dict]:
    """Relevés candidats au stock FINAL :
      - période avant FUEL_APP_STOCK_START (septembre, octobre 2026) : stock final du fichier de clôture (Closing) ;
      - ensuite : sources de FUEL_FINAL_STOCK_SOURCES uniquement (ENOC : terrain, gardiennage, ravitaillement)."""
    app = bool(c.get("app_stock_start")) and start is not None and _uses_app_initial(start, c)
    window = [o for o in obs if o["observation_datetime"] <= end + timedelta(days=1 + (c.get("final_post_days", 0) if app else 0))]
    if c.get("app_stock_start") and start is not None and not _uses_app_initial(start, c):
        horizon = end + timedelta(days=1 + c.get("post_days", 0))
        month_batches = c.get("closing_month_batches") or ()
        return [o for o in obs if o["source_type"] == "CLOSING" and (o["observation_datetime"] <= horizon or o.get("batch_id") in month_batches)]
    if not c.get("final_sources"):
        return window
    # novembre et après : relevés des sociétés de gardiennage (fichiers Loliforce / SCSS importés) acceptés aussi (09/12/2026)
    allowed = set(c["final_sources"]) | ({FMS_SOURCE, *GUARD_SOURCES} if app else set())
    return [o for o in window if str(o["source_type"]).upper() in allowed]


def month_file_batches(month: str) -> list[int]:
    """Lots de fichiers de clôture du mois (Closing OU Output App Fuel), mois déclaré à l'import sinon mois majoritaire des stocks
    finaux, hors fichiers retirés ; les plus récents d'abord."""
    from fuel_tracking.models import FuelImportBatch
    from fuel_tracking.services.closing_upload import CANCEL_KEY, MONTH_KEY, final_stock_month

    out = []
    for b in FuelImportBatch.objects.filter(source_type="CLOSING").order_by("-received_at", "-pk"):
        s = b.summary or {}
        if CANCEL_KEY not in s and (s.get(MONTH_KEY) or final_stock_month(b)[0]) == month:
            out.append(b.pk)
    return out


def _month_file_line(obs: list[dict], c: dict):
    """(relevé initial, relevé final) de la ligne du fichier de clôture DU MOIS pour le site (lots déclarés pour le mois) ;
    None si le site n'a pas de ligne complète dans ce fichier."""
    batches = c.get("closing_month_batches") or ()
    lines = defaultdict(list)
    for o in obs:
        ctx = o.get("source_context") or {}
        if o["source_type"] == "CLOSING" and o.get("batch_id") in batches and ctx.get("type") == "closing_periode" and ctx.get("periode") \
                and o["validation_status"] != "REJECTED":
            lines[tuple(ctx["periode"])].append(o)
    best = None
    for per, group in lines.items():
        d0, d1 = str(per[0] or "")[:10], str(per[1] or "")[:10]
        if not d0 or not d1 or d1 <= d0:
            continue
        ini = next((o for o in group if _day(o["observation_datetime"]).isoformat() == d0 and "stock initial" in (o.get("level_raw") or "")), None) \
            or next((o for o in group if _day(o["observation_datetime"]).isoformat() == d0), None)
        fin = next((o for o in group if _day(o["observation_datetime"]).isoformat() == d1 and "stock final" in (o.get("level_raw") or "")), None) \
            or next((o for o in group if _day(o["observation_datetime"]).isoformat() == d1), None)
        if ini and fin and (best is None or d1 > best[2]):
            best = (ini, fin, d1)
    return (best[0], best[1]) if best else None


def _file_candidate(o: dict, boundary, final: bool, c: dict) -> dict:
    """Relevé de la ligne du fichier du mois, retenu tel quel (date exacte du fichier), quel que soit son écart à la borne du mois."""
    x = _candidate(o, boundary, final, c)
    if x["litres"] is None and o.get("level_value") is not None and o.get("level_unit") == "L":
        x["litres"] = float(o["level_value"])
    if x["tier"] not in ("EXACT", "FRAIS"):
        x["tier"] = "FICHIER_DU_MOIS"
    x.update(utilisable=x["litres"] is not None, motif_rejet=None if x["litres"] is not None else x["motif_rejet"],
             motif_selection=f"Ligne du fichier de clôture du mois : relevé du {x['date'][:10]} (date exacte du fichier).")
    return x


REFERENCE_CAUSE = "REFERENCE_CLOSING"   # bilan repris tel quel du fichier Closing (mois de référence)
OUTPUT_FILE_LABEL = "Output App Fuel"


def reference_month(start, end, c: dict) -> str | None:
    """« AAAA-MM » si la période est un mois de référence (FUEL_CLOSING_REFERENCE_PERIODS) entièrement contenu dans ce mois."""
    m = _day(start).strftime("%Y-%m")
    return m if m in (c.get("reference_periods") or []) and _day(end).strftime("%Y-%m") == m else None


def reference_batches(month: str) -> list[int]:
    """Lots « fichier Closing » (hors Output App Fuel, hors fichiers retirés) qui servent de référence au mois `month`, du plus
    prioritaire au moins prioritaire : d'abord ceux dont le mois a été DÉCLARÉ à l'import, puis ceux sans mois déclaré dont la
    majorité des stocks finaux tombe dans ce mois ; à égalité, le plus récent."""
    from fuel_tracking.models import FuelImportBatch
    from fuel_tracking.services.closing_upload import CANCEL_KEY, MONTH_KEY, final_stock_month

    declared, guessed = [], []
    for b in FuelImportBatch.objects.filter(source_type="CLOSING").order_by("-received_at", "-pk"):
        summary = b.summary or {}
        if CANCEL_KEY in summary or (summary.get("stocks_closing") or {}).get("format") == OUTPUT_FILE_LABEL:
            continue
        if summary.get(MONTH_KEY):
            if summary[MONTH_KEY] == month:
                declared.append(b.pk)
        elif final_stock_month(b)[0] == month:
            guessed.append(b.pk)
    return declared + guessed


def _reference_line(obs: list[dict], start, end, c: dict):
    """Ligne du fichier Closing du mois de référence : (contexte, relevé initial, relevé final). La ligne est prise dans le lot de
    référence du mois (voir reference_batches), TELLE QUELLE, quelles que soient ses dates ; le fichier Output App Fuel est ignoré.
    Sans lot de référence connu : ligne dont la date de relevé finale tombe dans le mois (ou jusqu'à N j après)."""
    rank = {pk: i for i, pk in enumerate(c.get("reference_batches") or [])}
    lo, hi = _day(start), _day(end) + timedelta(days=c.get("post_days", 0))
    lines = defaultdict(list)
    for o in obs:
        ctx = o.get("source_context") or {}
        if o["source_type"] != "CLOSING" or ctx.get("type") != "closing_periode" or not ctx.get("periode") \
                or ctx.get("fichier") == OUTPUT_FILE_LABEL or o["validation_status"] == "REJECTED":
            continue
        if rank:
            if o.get("batch_id") in rank:
                lines[(rank[o["batch_id"]], tuple(ctx["periode"]))].append(o)
            continue
        try:
            fin = date.fromisoformat(str(ctx["periode"][1])[:10])
        except (TypeError, ValueError):
            continue
        if lo <= fin <= hi:
            lines[(0, tuple(ctx["periode"]))].append(o)
    if not lines:
        return None, None, None
    best = min(r for r, _p in lines)
    key = max((k for k in lines if k[0] == best), key=lambda k: (str(k[1][1]), str(k[1][0])))
    per = key[1]
    lines = {per: lines[key]}
    group = sorted(lines[per], key=lambda o: o["observation_datetime"])
    pick = lambda d: next((o for o in group if _day(o["observation_datetime"]).isoformat() == str(d)[:10]), None)  # noqa: E731
    return dict(group[-1].get("source_context") or {}), pick(per[0]), pick(per[1])


def _reference_balance(site_id, start, end, c, obs, tanks, site, profile, month: str) -> dict:  # noqa: C901
    """Mois de référence : bilan = ligne du fichier Closing TELLE QUELLE (stocks, mouvements, consommation considérée) — aucun
    relevé ENOC, aucune règle de fraîcheur, aucun rapprochement. Le fichier fait foi ; une formule incohérente est signalée, jamais corrigée."""
    ctx, o_ini, o_fin = _reference_line(obs, start, end, c)
    L = lambda o: Decimal(str(o["level_value"])) if o is not None and o.get("level_value") is not None else None  # noqa: E731
    V = lambda k: Decimal(str(ctx.get(k))) if ctx and ctx.get(k) is not None else D0  # noqa: E731
    C = lambda k: Decimal(str(ctx[k])) if ctx and ctx.get(k) is not None else None  # noqa: E731
    ini_l = L(o_ini) if o_ini is not None else C("stock_initial_l")      # valeur du fichier même si le relevé n'a pas été créé
    fin_l = L(o_fin) if o_fin is not None else C("stock_final_l")

    def detail(o, boundary, final):
        if o is None:
            return {}
        d = _candidate(o, boundary, final, c)
        d.update(litres=float(o["level_value"]), utilisable=True, motif_rejet=None, reference=True)
        return d

    ini, fin = detail(o_ini, start, False), detail(o_fin, end, True)
    rr = V("rajout_retrait_l")
    comps = {k: D0 for k in COMPONENTS}
    comps.update(livraisons_externes_l=V("livre_l"), rajouts_l=max(rr, D0), retraits_l=max(-rr, D0), vols_l=V("vole_l"), vidanges_l=V("vidange_l"))
    file_conso = Decimal(str(ctx["conso_closing_l"])) if ctx and ctx.get("conso_closing_l") is not None else None
    motifs, alerts, infos = [], [], []
    variation = conso = None
    cause, statut = None, "NON_CALCULABLE"
    if not ctx:
        cause = "DONNEES_STOCK_INCOMPLETES"
        motifs.append(f"Mois de référence {month} : aucune ligne du fichier Closing pour ce site.")
    elif file_conso is None and (ini_l is None or fin_l is None):
        cause = "DONNEES_STOCK_INCOMPLETES"
        motifs.append(f"Mois de référence {month} : ligne du Closing sans consommation ni stocks complets.")
    else:
        calc = None if ini_l is None or fin_l is None else (ini_l + comps["livraisons_externes_l"] + comps["rajouts_l"] - comps["retraits_l"]
                                                            - comps["vols_l"] - comps["vidanges_l"] - fin_l)
        variation = file_conso if file_conso is not None else calc
        infos.append(f"Mois de référence {month} : données reprises TELLES QUELLES du fichier Closing (stocks, mouvements et "
                     f"consommation considérée) — aucun recalcul EnerTrack.")
        if file_conso is not None and calc is not None and abs(calc - file_conso) > max(Decimal(20), abs(file_conso) * Decimal("0.05")):
            alerts.append("CLOSING_FORMULE_INCOHERENTE : formule du Closing incohérente pour ce site")
            motifs.append(f"Formule du Closing incohérente : stocks et mouvements donnent {calc:.0f} L, le Closing retient "
                          f"{file_conso:.0f} L (valeur du Closing affichée telle quelle).")
        if variation < 0:
            cause = "CONSO_NEGATIVE"
            motifs.append(f"Consommation négative dans le fichier Closing ({variation:.0f} L) : à contrôler avec Ops.")
            alerts.append("VARIATION_NEGATIVE : consommation négative dans le fichier Closing")
        else:
            conso, statut, cause = variation, "PRET_A_CERTIFIER", REFERENCE_CAUSE
    t0 = o_ini["observation_datetime"] if o_ini else start
    t1 = o_fin["observation_datetime"] if o_fin else end
    conso_j = daily_rate(conso, t0, t1) if (o_ini and o_fin) else None
    entrees_ext = comps["livraisons_externes_l"]
    ref = {**(ctx or {}), "decision": REFERENCE_CAUSE}
    if ini:
        ini["reference_closing"] = ref
    if fin:
        fin["reference_closing"] = ref
    out = {
        "country": (site or {}).get("country"), "site_id": site_id, "site_name": (site or {}).get("name"), "zone": (site or {}).get("zone"),
        "typologie": (site or {}).get("installed_typology"), "profil_energetique": profile.get("profil"),
        "observation_start": start, "observation_end": end,
        "stock_initial_l": ini_l, "source_stock_initial": "CLOSING" if ini_l is not None else None, "date_stock_initial": t0 if o_ini else None,
        "stock_initial_detail": ini, "stock_final_l": fin_l, "source_stock_final": "CLOSING" if fin_l is not None else None,
        "date_stock_final": t1 if o_fin else None, "stock_final_detail": fin,
        **comps, "consommation_reelle_l": conso, "variation_stock_l": variation, "conso_journaliere_l": conso_j,
        "conso_closing_l": file_conso, "source_conso_closing": "CLOSING" if file_conso is not None else None,
        "statut_bilan": statut, "resultat_bilan": statut, "cause_principale": cause, "score_confiance": 100 if conso is not None else None,
        "score_detail": [{"critere": "reference_closing", "points": 100 if conso is not None else 0,
                          "motif": "Mois de référence : le fichier Closing fait foi."}],
        "reserves": [], "estimation": False,
        "age_stock_initial_j": ini.get("age_jours") if ini else None, "age_stock_final_j": fin.get("age_jours") if fin else None,
        "entrees_externes_nettes_l": entrees_ext, "volume_transfere_l": D0, "impact_ponctions_l": D0, "volume_brut_integre_l": entrees_ext,
        "motifs": motifs + infos, "alertes": alerts, "candidats": {"initial": [ini] if ini else [], "final": [fin] if fin else []},
        "mouvements": [], "mouvements_exclus": [], "periode_effective_debut": t0, "periode_effective_fin": t1, "rule_version": current_rule_version(),
    }
    out["proposition"] = _proposition(out, tanks, c)
    return out


def _site_balance(site_id, start, end, c, obs, enoc, movements, tanks, site, profile, unbalanced, batches=None,  # noqa: C901
                  previous=None) -> dict:
    month = reference_month(start, end, c)
    if month:
        return _reference_balance(site_id, start, end, c, obs, tanks, site, profile, month)
    motifs, alerts, reserves, major, infos = [], [], [], [], []
    cause = None
    ini, ini_cands, a1 = _select(_initial_observations(obs, start, c, previous, infos, reserves), start, False, tanks, c)
    month = _day(start).strftime("%Y-%m")
    # Mois dont les stocks viennent du fichier de clôture (avant FUEL_APP_STOCK_START : septembre, octobre 2026) : le stock final retenu
    # par Ops est accepté quel que soit son âge s'il est relevé dans le mois (décision du 17/11/2026), avec réserve.
    any_age = bool(c.get("app_stock_start")) and not _uses_app_initial(start, c)
    c_fin = {**c, "closing_final_any_age": _day(start) + timedelta(days=1) if any_age else None}
    target = None
    if _uses_app_initial(start, c):
        # Décision du 08/12/2026 : Date de Relevé Finale = date initiale + même nombre de jours qu'au mois précédent (sinon fin de
        # période) ; stock final = relevé (Fuel Sensor fiable, ENOC) de CE jour, sinon n.d. — jamais un autre jour.
        target = _day_end(end, target_final_day(start, end, previous))
        fin, tj = None, _terrain_enoc_day(obs, target, c_fin, start)
        if tj is not None:
            # 21/12/2026 : relevé de terrain ENOC à ± terrain_enoc_j jours de la date prévue : il fixe la Date de Relevé Finale
            t_terrain = _day_end(end, tj)
            same_day = [o for o in _final_observations(obs, t_terrain, c_fin, start)
                        if _day(o["observation_datetime"]) == tj and o["source_type"] == "ENOC_TERRAIN"]
            fin, fin_cands, a2 = _select(same_day, t_terrain, True, tanks, c_fin)
            if fin:
                target = t_terrain
                infos.append(f"Date de Relevé Finale du mois : {tj:%d/%m/%Y} (relevé de terrain ENOC à ± {c.get('terrain_enoc_j', 3)} j "
                             "de la date prévue, prioritaire).")
        if not fin:
            same_day = [o for o in _final_observations(obs, target, c_fin, start) if _day(o["observation_datetime"]) == _day(target)]
            fin, fin_cands, a2 = _select(same_day, target, True, tanks, c_fin)
            infos.append(f"Date de Relevé Finale du mois : {_day(target):%d/%m/%Y} ("
                         + ("date initiale + même nombre de jours qu'au mois précédent" if _day(target) != _day(end) else "fin de période")
                         + ") ; stock final = relevé de ce jour" + ("." if fin else " : aucun relevé ce jour-là (n.d.)."))
    else:
        fin, fin_cands, a2 = _select(_final_observations(obs, end, c_fin, start), end, True, tanks, c_fin)
    line = _month_file_line(obs, c_fin) if any_age else None
    if line:
        # Décision du 18/11/2026 : les dates sont celles du fichier (Date de Relevé Initiale / Finale), jamais recalées sur le mois ;
        # le bilan et tous les mouvements portent EXACTEMENT sur l'intervalle [relevé initial ; relevé final] de la ligne du fichier.
        ini, fin = _file_candidate(line[0], start, False, c_fin), _file_candidate(line[1], end, True, c_fin)
        ini_cands, fin_cands, a1, a2 = [ini], [fin], [], []
        infos.append(f"Période du bilan = dates exactes du fichier de clôture : du {ini['date'][:10]} au {fin['date'][:10]}.")
    alerts += a1 + a2
    official = set(c.get("final_sources") or []) | ({APP_SOURCE, "CLOSING", *GUARD_SOURCES} if c.get("app_stock_start") else set())
    if ini and fin and datetime.fromisoformat(fin["date"]) <= datetime.fromisoformat(ini["date"]):
        motifs.append("Le relevé final retenu n'est pas postérieur au relevé initial : bilan impossible.")
        fin, cause = None, "RELEVES_INCOHERENTS"
    for label, chosen, cands in (("initial", ini, ini_cands), ("final", fin, fin_cands)):
        if chosen:
            continue
        old = [x for x in cands if x["tier"] == "TROP_ANCIEN"]
        nocuve = [x for x in cands if x["motif_rejet"] and "CONVERSION_CUVE_MANQUANTE" in x["motif_rejet"]]
        why = (f"relevé(s) présent(s) mais non utilisables, voir candidats" if cands else "aucun relevé dans la tolérance")
        motifs.append(f"Stock {label} absent : {why}.")
        if not cause:
            cause = "STOCK_TROP_ANCIEN" if old and not nocuve else "CM_SANS_CUVE" if nocuve else "DONNEES_STOCK_INCOMPLETES"
    if any(x["motif_rejet"] and "CONVERSION_CUVE_MANQUANTE" in x["motif_rejet"] for x in ini_cands + fin_cands):
        alerts.append("CONVERSION_CUVE_MANQUANTE : relevé(s) en cm sans cuve exploitable rattachée au site (aucun litre inventé).")
    for x, label in ((ini, "initial"), (fin, "final")):
        if x:
            if x["estimation"]:
                reserves.append(f"Stock {label} ESTIMÉ ({x['mode_valeur']}, confiance faible).")
                if str(x["mode_valeur"]).endswith("GEOMETRIQUE_RESERVE"):
                    reserves.append(f"Stock {label} : volume calculé à partir des dimensions de cuve, plaque non confirmée.")
            if x["tier"] == "RESERVE":
                reserves.append(f"Stock {label} ancien de {x['age_jours']} j (4-{c['reserve_days']} j) : estimation avec réserve.")
            elif x["tier"] == "ENOC_APRES_BORNE":
                reserves.append(f"Stock {label} relevé {x['age_jours']} j après la fin de période (≤ {c.get('final_post_days', 0)} j) : "
                                f"bilan sur la période effective (jusqu'à ce relevé), avec réserve ; le mois suivant repart de ce relevé.")
            elif x["tier"] == "CLOSING_RETENU_APRES":
                reserves.append(f"Stock {label} relevé {x['age_jours']} j après la borne mais retenu par Ops dans le fichier de clôture du mois : "
                                f"bilan sur la période effective (jusqu'à ce relevé), avec réserve.")
            elif x["tier"] == "CLOSING_RETENU":
                reserves.append(f"Stock {label} relevé {x['age_jours']} j avant la borne (> {c['reserve_days']} j) mais retenu par Ops "
                                f"dans le fichier de clôture : bilan sur la période effective, avec réserve.")
            elif x["tier"] == "APRES_BORNE":
                reserves.append(f"Stock {label} relevé {x['age_jours']} j après la borne (campagne de clôture) : bilan calculé sur la "
                                f"période effective du relevé initial au relevé final, avec réserve.")
            elif x["tier"] == "FRAIS" and x["age_jours"]:
                infos.append(f"Stock {label} antérieur de {x['age_jours']} j à la borne (≤ {c['fresh_days']} j : exploitable normalement).")
            if x["rang_priorite"] >= 3 and str(x["source"]).upper() not in official:
                reserves.append(f"Stock {label} issu de {x['source_libelle']} (source moins fiable).")
            if x["source"] == APP_SOURCE:
                ctx = x.get("contexte_source") or {}
                infos.append(f"Stock {label} repris du stock final du bilan précédent #{ctx.get('bilan_id')} "
                             f"(source d'origine : {ctx.get('source_origine') or 'inconnue'}).")

    t0 = datetime.fromisoformat(ini["date"]) if ini else start
    t1 = datetime.fromisoformat(fin["date"]) if fin else (target or end)   # sans relevé : données lues jusqu'à la date finale du mois
    comps, counted, excluded, after_final, st, defect_kinds = _movements(site_id, enoc, movements, t0, t1, target or end, c, unbalanced)
    if st["unbalanced"]:
        cause = cause or "TRANSFERT_DESEQUILIBRE"
        motifs.append(f"Transfert(s) déséquilibré(s) : {', '.join(sorted(set(st['unbalanced']))[:3])}.")
    if st["unknown"]:
        cause = cause or "MOUVEMENTS_A_CONTROLER"
        motifs.append(f"{st['unknown']} mouvement(s) exécuté(s) dont l'impact n'est pas établi : consommation réelle non calculée.")
    if st["pending_fm"]:
        major.append(f"{st['pending_fm']} Ponction(s) en attente de contrôle Fuel Manager (écart de niveau).")
    if after_final:
        major.append(f"{len(after_final)} mouvement(s) entre le relevé final ({_iso(t1)[:10]}) et la fin de période : non comptés, à vérifier.")
    if st["historical"]:
        reserves.append(f"{st['historical']} mouvement(s) historique(s) non vérifiable(s) exclu(s).")
    if st["undated"]:
        reserves.append(f"{st['undated']} mouvement(s) sans date comptable exclu(s).")
    if st["defects"]:
        reserves.append(f"{st['defects']} mouvement(s) intégré(s) avec contrôles manquants ({', '.join(defect_kinds)}).")
    if any("ECART_STOCK_CANDIDATS" in a for a in alerts):
        major.append("Écart important entre relevés candidats.")
    if ini and fin and ini["litres"] == fin["litres"] and not any(comps[k] for k in ("livraisons_externes_l", "carte_total_l", "transferts_entrants_l", "rajouts_l")):
        major.append("Stock initial et final identiques sans aucun mouvement : consommation nulle suspecte (relevé reporté ou capteur figé ?).")
    if site is None:
        cause = "SITE_NON_RECONNU"
        motifs.insert(0, "Site absent de Gestion des sites : bilan non calculable.")

    # Closing / ENOC : quand les DEUX stocks viennent du même Closing, ses totaux de période (livré, rajouts/retraits, volé, vidangé) sont
    # comparés aux mouvements d'ENOC. Closing seul → il COMPLÈTE (estimation avec réserve) ; divergence → conflit tracé, jamais écrasé en silence.
    closing_ref = _closing_reference(ini, fin)
    if not c.get("closing_crosscheck"):
        # MVP : plus de rapprochement Closing / ENOC (ni complément, ni conflit) ; la conso du Closing reste une mesure de contrôle.
        closing_ref = None
    if closing_ref:
        comps, counted, excluded = _closing_crosscheck(closing_ref, ini, fin, comps, counted, excluded, t1, c, batches or {},
                                                       alerts, reserves, major, motifs)
    # Conso Closing (contrôle) : celle du rapprochement s'il a lieu, sinon la ligne de Closing de la période, quelle que soit l'origine des stocks.
    control_ref = closing_ref or _closing_conso_reference(obs, start, end, c)
    if closing_ref:
        if closing_ref.get("_conflit_a_controler") and not cause:
            cause = "CONFLIT_ENOC_CLOSING"

    conso = None
    variation = None          # résultat mathématique du bilan, négatif conservé (anomalie visible)
    can = ini and fin and not cause
    if can:
        conso = (Decimal(str(ini["litres"])) + comps["livraisons_externes_l"] + comps["carte_total_l"] + comps["transferts_entrants_l"]
                 + comps["rajouts_l"] - comps["transferts_sortants_l"] - comps["retraits_l"] - comps["vols_l"] - comps["vidanges_l"]
                 - Decimal(str(fin["litres"])))
        variation = conso
        if Decimal("0") > conso >= -c.get("neg_tolerance", Decimal("0")):
            motifs.append(f"Variation de stock de {conso:.4f} L ramenée à 0 L : écart d'arrondi (tolérance {c['neg_tolerance']} L).")
            conso = variation = Decimal("0")
        if conso < 0:
            motifs.append(f"Variation de stock négative ({conso:.0f} L) : mouvement manquant ou relevé erroné — anomalie, non certifiable.")
            alerts.append("VARIATION_NEGATIVE : variation de stock négative, bilan non certifiable")
            conso, cause = None, "CONSO_NEGATIVE"
    score, detail = _score(c, ini, fin, st, major, st["defects"] > 0)
    if conso is None:
        statut = "NON_CALCULABLE"
        cause = cause or "DONNEES_STOCK_INCOMPLETES"
    elif score < c["reserve"]:
        statut, conso, cause = "NON_CALCULABLE", None, "SCORE_INSUFFISANT"
        motifs.append(f"Score de confiance {score} < {c['reserve']} : non calculable.")
    elif score >= c["ready"] and not reserves and not major:
        statut = "PRET_A_CERTIFIER"
    else:
        statut = "ESTIMATION_AVEC_RESERVE"
        cause = "ESTIMATION" if any(x and x["estimation"] for x in (ini, fin)) else "RESERVES"
    conso_j = daily_rate(conso, t0, t1) if (ini and fin) else None

    entrees_ext = comps["livraisons_externes_l"] + comps["carte_total_l"]
    volume_transfere = comps["transferts_sortants_l"]
    out = {
        "country": (site or {}).get("country"), "site_id": site_id, "site_name": (site or {}).get("name"), "zone": (site or {}).get("zone"),
        "typologie": (site or {}).get("installed_typology"), "profil_energetique": profile.get("profil"),
        "observation_start": start, "observation_end": end,
        "stock_initial_l": Decimal(str(ini["litres"])) if ini else None, "source_stock_initial": ini["source"] if ini else None,
        "date_stock_initial": t0 if ini else None, "stock_initial_detail": ini or {},
        "stock_final_l": Decimal(str(fin["litres"])) if fin else None, "source_stock_final": fin["source"] if fin else None,
        "date_stock_final": t1 if fin else None, "stock_final_detail": fin or {},
        **comps, "consommation_reelle_l": conso, "variation_stock_l": variation, "conso_journaliere_l": conso_j,
        # conso_closing_l : champ first-class extrait du Closing, indépendant du calcul bilan.
        # NULL si aucun Closing importé pour la période (ne jamais substituer à consommation_reelle_l).
        "conso_closing_l": (
            Decimal(str(control_ref["conso_closing_l"]))
            if control_ref and control_ref.get("conso_closing_l") is not None
            else None
        ),
        "source_conso_closing": "CLOSING" if control_ref and control_ref.get("conso_closing_l") is not None else None,
        "statut_bilan": statut, "resultat_bilan": statut, "cause_principale": cause, "score_confiance": score, "score_detail": detail,
        "reserves": list(dict.fromkeys(reserves)), "estimation": any(x and x["estimation"] for x in (ini, fin)),
        "age_stock_initial_j": ini["age_jours"] if ini else None, "age_stock_final_j": fin["age_jours"] if fin else None,
        "entrees_externes_nettes_l": entrees_ext, "volume_transfere_l": volume_transfere,
        "impact_ponctions_l": comps["transferts_entrants_l"] - comps["transferts_sortants_l"],
        "volume_brut_integre_l": entrees_ext + volume_transfere,
        "motifs": motifs + list(dict.fromkeys(reserves)) + major + infos, "alertes": list(dict.fromkeys(alerts + major)),
        "candidats": {"initial": ini_cands[:20], "final": fin_cands[:20]},
        "mouvements": counted, "mouvements_exclus": excluded + [{**m, "motif": "Mouvement après le relevé final : non compté."} for m in after_final],
        "periode_effective_debut": t0, "periode_effective_fin": t1, "rule_version": current_rule_version(),
    }
    out["proposition"] = _proposition(out, tanks, c)
    return out


def _proposition(r: dict, tanks, c: dict) -> dict:
    """Données préparées pour la future recommandation de commande. INDICATIF : aucune commande n'est créée."""
    fin = r["stock_final_l"]
    est = r["statut_bilan"] != "PRET_A_CERTIFIER"
    out = {"indicatif": True, "commande_automatique": False, "stock_final_l": _f(fin), "fraicheur_stock_final_j": r["age_stock_final_j"],
           "conso_reference_jour_l": _f(r["conso_journaliere_l"]), "score_confiance": r["score_confiance"],
           "alertes": (r["alertes"] + r["reserves"])[:10], "horizon_jours": c["horizon_days"], "quantite_indicative_l": None,
           "avertissement": "ESTIMATION — VALIDATION FUEL MANAGER REQUISE" if est else None}
    if fin is not None and r["conso_journaliere_l"] is not None:
        need = r["conso_journaliere_l"] * c["horizon_days"] - fin
        cap = sum(Decimal(str(t.check_capacity_l() or 0)) for t in tanks if t.validated) or None
        if cap:
            need = min(need, cap - fin)
            out["capacite_l"] = _f(cap)
        out["quantite_indicative_l"] = _f(max(need, D0).quantize(Decimal("1")))
    return out


FINGERPRINT_KEYS = ("stock_initial_l", "stock_final_l", "consommation_reelle_l", "variation_stock_l", "source_stock_initial", "source_stock_final",
                    "date_stock_initial", "date_stock_final", "score_confiance", *COMPONENTS)


def fingerprint(row: dict) -> str:
    payload = {k: str(row.get(k)) if row.get(k) is not None else None for k in FINGERPRINT_KEYS}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _persist(rows: list[dict], start, end):
    from fuel_tracking.models import FuelStockBalance as B

    existing = {b.site_id: b for b in B.objects.filter(observation_start=start, observation_end=end).prefetch_related("certifications")}
    now = timezone.now()
    with transaction.atomic():
        for r in rows:
            fp = fingerprint(r)
            b = existing.get(r["site_id"])
            values = {k: v for k, v in r.items() if k not in ("id", "niveau_certification")}
            values.update(fingerprint=fp, calculated_at=now)
            if b is None:
                b = B(**values)
            else:
                for k, v in values.items():
                    setattr(b, k, v)
            last = b.certifications.all()[0] if b.pk and b.certifications.exists() else None
            if last is None:
                b.niveau_certification = "NON_CERTIFIE"
            elif last.fingerprint == fp:
                b.niveau_certification = last.action
            else:
                b.niveau_certification = "A_RECERTIFIER"
            b.save()
            r["id"], r["niveau_certification"] = b.pk, b.niveau_certification


SNAPSHOT_KEYS = ("site_id", "observation_start", "observation_end", "stock_initial_l", "source_stock_initial", "stock_final_l",
                 "source_stock_final", *COMPONENTS, "consommation_reelle_l", "variation_stock_l", "statut_bilan", "score_confiance", "reserves", "motifs")


def certify(balance, user, decision: str, comment: str):
    """Certification explicite par le Fuel Manager. Une estimation ne peut être que « certifiée avec réserve »."""
    from fuel_tracking.models import FuelStockBalanceCertification as C

    comment = (comment or "").strip()
    action = {"certifier": "CERTIFIE", "certifier_avec_reserve": "CERTIFIE_AVEC_RESERVE"}.get(decision)
    if action is None:
        raise BalanceError("Décision inconnue (certifier | certifier_avec_reserve).")
    if balance.statut_bilan not in CERTIFIABLE:
        raise BalanceError(f"Bilan au statut {balance.statut_bilan} : seul un bilan calculable peut être certifié.")
    if action == "CERTIFIE" and balance.statut_bilan != "PRET_A_CERTIFIER":
        raise BalanceError("Estimation avec réserve : utiliser « Certifier avec réserve » (commentaire obligatoire).")
    if action == "CERTIFIE_AVEC_RESERVE" and not comment:
        raise BalanceError("Commentaire obligatoire pour une certification avec réserve.")
    snapshot = {k: (str(getattr(balance, k)) if not isinstance(getattr(balance, k), (list, dict, type(None))) else getattr(balance, k))
                for k in SNAPSHOT_KEYS}
    with transaction.atomic():
        cert = C.objects.create(balance=balance, action=action, comment=comment, user=user if getattr(user, "is_authenticated", False) else None,
                                user_label=getattr(user, "username", "") or "", fingerprint=balance.fingerprint, snapshot=snapshot)
        balance.niveau_certification = action
        balance.save(update_fields=["niveau_certification"])
    return cert


def reconciliation(start, end, country=None, zone=None) -> list[dict]:
    """
    Consommation réelle / estimée (bilan stock) / instrumentée (Snowflake) / théorique (CPH) côte à côte, même période exacte.
    Aucun écart n'est calculé si la consommation stock est NULL ; une estimation est signalée comme telle.
    """
    from fuel_tracking.models import FuelStockBalance as B
    from fuel_tracking.services.cph_service import compute_period_summary

    from fuel_tracking.services.period_utils import balances_for_days, to_day

    balances = balances_for_days(to_day(start), to_day(end))
    if country:
        balances = balances.filter(country__iexact=country)
    if zone:
        balances = balances.filter(zone__iexact=zone)
    balances = list(balances)
    try:
        cph = {r["site_id"]: r for r in compute_period_summary(start.date(), end.date(), country=country, zone=zone)}
        cph_error = None
    except Exception as e:  # une source indisponible ne casse pas l'écran
        cph, cph_error = {}, f"CPH / Snowflake indisponibles ({type(e).__name__})"
    out = []
    for b in balances:
        r = cph.get(b.site_id) or {}
        real = b.consommation_reelle_l
        # La conso mesurée est sous r["comparaison"] (pas au premier niveau) : elle était toujours vide ici.
        instr, theo = (r.get("comparaison") or {}).get("conso_mesuree_l"), r.get("conso_theorique_l")
        motif = []
        if real is None:
            motif.append("Consommation stock non calculée : aucun écart.")
        elif b.estimation or b.statut_bilan == "ESTIMATION_AVEC_RESERVE":
            motif.append("Consommation ESTIMÉE (avec réserve), non certifiée.")
        if instr is None:
            motif.append("Consommation instrumentée indisponible.")
        if theo is None:
            motif.append("Consommation théorique CPH non calculable" + (f" ({r.get('cph_status')})" if r.get("cph_status") else "") + ".")
        if theo is not None and abs(float(theo)) < float(MIN_REFERENCE_L):
            motif.append(f"Référence CPH quasi nulle ({float(theo):.1f} L) : temps de marche absent ? Pourcentage non calculé.")
        if instr is not None and abs(float(instr)) < float(MIN_REFERENCE_L):
            motif.append(f"Consommation instrumentée quasi nulle ({float(instr):.1f} L) : sonde / période à vérifier. Pourcentage non calculé.")
        if cph_error:
            motif.append(cph_error)

        def gap(ref):
            if real is None or ref is None:
                return None, None
            g = Decimal(str(real)) - Decimal(str(ref))
            # Référence quasi nulle (temps de marche / mesure absents) : l'écart en litres reste visible, le pourcentage n'a aucun sens
            return _f(g), (_f(g / Decimal(str(ref)) * 100) if ref and abs(Decimal(str(ref))) >= MIN_REFERENCE_L else None)

        g_i, p_i = gap(instr)
        g_t, p_t = gap(theo)
        out.append({"bilan_id": b.pk, "site_id": b.site_id, "site_name": b.site_name, "zone": b.zone, "country": b.country,
                    "conso_reelle_l": _f(real), "est_estimation": bool(real is not None and (b.estimation or b.statut_bilan != "PRET_A_CERTIFIER")),
                    "conso_instrumentee_l": _f(instr), "conso_theorique_l": _f(theo),
                    "ecart_reel_instrumentee_l": g_i, "ecart_reel_instrumentee_pct": p_i,
                    "ecart_reel_theorique_l": g_t, "ecart_reel_theorique_pct": p_t, "score_confiance": b.score_confiance,
                    "statut_bilan": b.statut_bilan, "niveau_certification": b.niveau_certification, "motif": " ".join(motif) or None})
    return out

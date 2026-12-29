# fuel_tracking/services/conso_comparison.py
"""
« Suivis Consommations » : UN tableau, UNE période exacte (jours entiers 00:00:00 → 23:59:59), UNE ligne par site. CINQ mesures distinctes, jamais confondues :

  1. Variation de stock (L)                    bilan mathématique des stocks et mouvements (jamais appelée « consommation réelle » automatiquement)
  2. Consommation Closing (L)                  consommation déclarée historiquement dans le Closing (contrôle)
  3. Consommation instrumentée Snowflake (L)   mesure capteur, indépendante du stock
  4. Consommation théorique CPH (L)            complète / partielle (runtime GE × CPH de la courbe)
  5. Consommation réelle certifiée (L)         variation de stock validée EXPLICITEMENT par le Fuel Manager (vide tant que non certifiée)

Écarts (périodes strictement identiques) : écart = autre mesure − variation de stock sauf mention contraire ; variation − Closing ; variation − target.
Une donnée absente reste NULL (jamais 0). Aucune valeur n'est inventée ni substituée.
"""
from __future__ import annotations

import csv
import io
from datetime import date, timedelta

from django.conf import settings
from django.utils import timezone

from fuel_tracking.services import fuel_target as TG
from fuel_tracking.services import gap_explanation as GX
from fuel_tracking.services.period_utils import day_bounds, latest_balances_by_site
from fuel_tracking.services.stock_period_balance import alert_codes_of, current_rule_version

# ── Libellés et aides (définition · formule · unité · période · source · limites) ───────────────────────────────────────────────────
LABELS = {
    "variation": "Variation de stock (L)",
    "closing": "Consommation Closing (L)",
    "instrumentee": "Consommation instrumentée Snowflake (L)",
    "cph_complete": "Consommation théorique CPH complète (L)",
    "cph_partielle": "Consommation théorique CPH partielle (L)",
    "certifiee": "Consommation réelle certifiée (L)",
    "target": "Target fuel période (L)",
}
HELP = {
    "variation": "Définition : résultat mathématique du bilan de stock. Formule : stock initial + livraisons + transferts entrants + rajouts − transferts sortants − retraits − vols − "
                 "vidanges − stock final. Unité : L. Période : exacte sélectionnée. Source : relevés de stock (Closing, gardiennage, terrain) et mouvements ENOC. "
                 "Limite : n'est PAS une consommation réelle tant qu'elle n'est pas certifiée. Négative = anomalie.",
    "closing": "Consommation déclarée dans le fichier Closing (référence de contrôle historique). Elle ne remplace ni la variation de stock ni la certification.",
    "instrumentee": "Mesure déduite des capteurs de niveau Snowflake sur les jours exploitables. Indépendante du stock, jamais utilisée pour le remplacer ; "
                    "comparée à la variation seulement sur une période strictement identique.",
    "cph_complete": "Σ jours (runtime GE × CPH L/h de la courbe), uniquement si TOUS les jours de la période sont calculés (runtime qualifié, puissance exploitable, "
                    "puissance nominale connue, courbe valide).",
    "cph_partielle": "Somme des seuls jours calculés. Elle ne couvre pas toute la période : à ne jamais lire comme une consommation théorique totale.",
    "certifiee": "Variation de stock validée explicitement par le Fuel Manager (action « Certifier le bilan »). Vide tant que le statut n'est pas CONSOMMATION_REELLE_CERTIFIEE.",
    "target": "Target fuel mensuel du site (L/mois), proratisé au nombre de jours sélectionnés, mois par mois. Valeur historique du Closing : à confirmer pour l'année de la période. "
              "Jamais déduit d'une puissance, d'un modèle de GE, d'une courbe CPH, d'un target load ou énergie.",
    "ecart_closing": "Variation de stock − Consommation Closing (L). % = écart / Closing, seulement si les deux existent et que le Closing est non nul.",
    "ecart_target": "Variation de stock − Target fuel période (L). % = écart / target, seulement si les deux existent et que le target est non nul.",
    "ecart_instrumentee": "Variation de stock − Consommation instrumentée (L), sur période strictement identique.",
    "ecart_cph": "Variation de stock − CPH complète (L). Jamais calculé avec la CPH partielle.",
}

# Statuts du bilan
NON_CALCULABLE, VARIATION_CALCULEE, ESTIMATION, PRET, CERTIFIEE = (
    "NON_CALCULABLE", "VARIATION_CALCULEE", "ESTIMATION_AVEC_RESERVE", "PRET_A_CERTIFIER", "CONSOMMATION_REELLE_CERTIFIEE")
REFERENCE = "REFERENCE_CLOSING"   # mois de référence : ligne du fichier Closing reprise telle quelle (aucun recalcul)
STATUTS_BILAN = (NON_CALCULABLE, VARIATION_CALCULEE, ESTIMATION, PRET, REFERENCE, CERTIFIEE)
_BLOCKING_CAUSES = {"DONNEES_STOCK_INCOMPLETES", "CM_SANS_CUVE", "STOCK_TROP_ANCIEN", "CONFLIT_ENOC_CLOSING", "MOUVEMENTS_A_CONTROLER", "TRANSFERT_DESEQUILIBRE",
                    "RELEVES_INCOHERENTS", "SITE_NON_RECONNU", "SCORE_INSUFFISANT"}
_CERTIFIED = ("CERTIFIE", "CERTIFIE_AVEC_RESERVE")


def _f(v, places=3):
    return None if v is None else round(float(v), places)


def _cfg(name, default):
    return getattr(settings, name, default)


def bilan_status(b) -> str:
    if b is None:
        return NON_CALCULABLE
    if b.niveau_certification in _CERTIFIED and b.statut_bilan != "NON_CALCULABLE":
        return CERTIFIEE
    if b.cause_principale == REFERENCE and b.statut_bilan != "NON_CALCULABLE":
        return REFERENCE
    if b.cause_principale == "CONSO_NEGATIVE" and b.variation_stock_l is not None:
        return VARIATION_CALCULEE                                    # visible mais anomalie : jamais certifiable
    if b.statut_bilan == "NON_CALCULABLE" or b.cause_principale in _BLOCKING_CAUSES:
        return NON_CALCULABLE
    if b.statut_bilan == "PRET_A_CERTIFIER":
        return PRET
    if b.statut_bilan == "ESTIMATION_AVEC_RESERVE":
        return ESTIMATION
    return VARIATION_CALCULEE


def variation_of(b, statut: str) -> float | None:
    """Variation de stock affichée : valeur du bilan (négative conservée), jamais pour un bilan non calculable."""
    if b is None or statut == NON_CALCULABLE:
        return None
    v = b.variation_stock_l if b.variation_stock_l is not None else b.consommation_reelle_l      # anciens bilans (avant recalcul)
    return _f(v)


def _pct(gap, base, min_ref=0.0) -> tuple[float | None, str | None]:
    if gap is None:
        return None, None
    if base is None or base == 0 or abs(float(base)) < min_ref:
        return None, "Référence nulle ou quasi nulle"
    return round(float(gap) / float(base) * 100, 1), None


def _extreme(a, b) -> bool:
    """Écart extrême entre deux mesures censées être du même ordre de grandeur (signalé « à investiguer », jamais corrigé ni remplacé)."""
    if a is None or b is None:
        return False
    big, small = max(abs(a), abs(b)), min(abs(a), abs(b))
    min_l = float(_cfg("FUEL_COMPARE_EXTREME_MIN_L", 100))
    ratio = float(_cfg("FUEL_COMPARE_EXTREME_RATIO", 5))
    return (big - small) >= min_l and (small == 0 or big / small >= ratio)


def _gap(a, b):
    return None if a is None or b is None else round(a - b, 1)


def _closing_of(b) -> dict | None:
    """
    Retourne un dict {"conso_closing_l": <valeur>} pour le bilan b.

    Priorité :
    1. Champ first-class b.conso_closing_l (migration 0057+) — source la plus fiable.
    2. Fallback legacy : lecture dans stock_initial_detail / stock_final_detail JSON
       (bilans calculés avant la migration 0057, ou recalcul en attente).
    """
    # 1. Champ first-class (préféré)
    if b is not None and getattr(b, "conso_closing_l", None) is not None:
        return {"conso_closing_l": b.conso_closing_l}

    # 2. Fallback legacy JSON
    for d in ((b.stock_initial_detail or {}), (b.stock_final_detail or {})):
        ref = d.get("reference_closing")
        if ref and ref.get("conso_closing_l") is not None:
            return ref
    for d in ((b.stock_initial_detail or {}), (b.stock_final_detail or {})):
        ctx = d.get("source_context") or {}
        if ctx.get("conso_closing_l") is not None:
            return {"conso_closing_l": ctx["conso_closing_l"]}
    return None


def _days(b) -> int | None:
    """Nombre de jours entre le relevé initial et le relevé final retenus (« Nbre Jour cons » du fichier Closing)."""
    if b is None or not b.date_stock_initial or not b.date_stock_final:
        return None
    n = (b.date_stock_final.date() - b.date_stock_initial.date()).days
    return n if n > 0 else None


def raison_non_calcul(b, statut: str, var, sans_ge_ops: set | None = None) -> str | None:
    """Message clair, en une phrase, qui dit POURQUOI la consommation d'un site n'est pas calculée (ou est à contrôler) et quoi faire.
    None pour un site calculé. Lecture seule : déduit du bilan enregistré, aucune valeur inventée."""
    if b is None:
        return "Aucun bilan pour cette période : aucune donnée de stock ou de mouvement pour ce site. Lancer le calcul du bilan de la période."
    if statut not in (NON_CALCULABLE, VARIATION_CALCULEE):
        return None
    cause = b.cause_principale or ""
    ini, fin = b.stock_initial_l is not None, b.stock_final_l is not None
    if sans_ge_ops and b.site_id.upper() in sans_ge_ops and not (ini and fin):
        return ("Ops déclare ce site « sans GE et sans cuve » dans le fichier de clôture du mois : aucun stock de fin de mois. "
                "Snowflake lui connaît pourtant un GE : vérifier l'inventaire avec Ops.")
    if var is None and b.variation_stock_l is not None:
        var = float(b.variation_stock_l)
    if cause == "CONSO_NEGATIVE" or (var is not None and var < 0):
        return (f"Consommation négative ({var:.0f} L) : le stock final est plus haut que ce qu'expliquent le stock initial et les mouvements "
                f"ENOC — une livraison ou un rajout manque probablement dans ENOC, ou un relevé de stock est faux.") if var is not None else \
            "Consommation négative : une livraison manque probablement dans ENOC, ou un relevé de stock est faux."
    if cause == "SITE_NON_RECONNU":
        return "Site absent de Gestion des sites : l'importer (Import Sites) pour que son bilan soit calculé."
    if cause in ("DONNEES_STOCK_INCOMPLETES", "STOCK_TROP_ANCIEN", "CM_SANS_CUVE") and not (ini and fin):
        which = "initial et final" if not ini and not fin else "initial" if not ini else "final"
        src = "le fichier de clôture (Closing / Output App Fuel)" if b.observation_start.date().isoformat() < "2026-11-01" else "ENOC"
        if cause == "STOCK_TROP_ANCIEN":
            return f"Stock {which} trop ancien : le relevé disponible est trop éloigné de la borne de la période. Il faut un relevé plus récent dans {src}."
        if cause == "CM_SANS_CUVE":
            return f"Stock {which} relevé en cm sans cuve validée : impossible de le convertir en litres. Valider la cuve du site (Suivi Stock)."
        return f"Stock {which} {'absents' if not ini and not fin else 'absent'} : aucun relevé de stock pour ce site dans {src} autour de la borne de la période."
    if cause == "RELEVES_INCOHERENTS":
        return "Relevés incohérents : le relevé final n'est pas postérieur au relevé initial. Vérifier les dates des relevés."
    if cause == "MOUVEMENTS_A_CONTROLER":
        return "Un mouvement ENOC exécuté n'a pas d'impact établi (quantité ou sens inconnu) : le compléter dans ENOC."
    if cause == "TRANSFERT_DESEQUILIBRE":
        return "Ponction déséquilibrée dans ENOC (sortie et entrée de quantités différentes) : corriger la ponction."
    if cause == "SCORE_INSUFFISANT":
        return f"Données trop peu fiables (score {b.score_confiance}/100) : stock estimé, relevé ancien ou mouvements incomplets."
    if cause == "CONFLIT_ENOC_CLOSING":
        return "Conflit entre les mouvements ENOC et le fichier de clôture : à arbitrer."
    first = (b.motifs or [None])[0]
    return first or "Données insuffisantes pour calculer la consommation (voir le détail du bilan)."


def _source_text(src) -> str | None:
    lab = {"CLOSING": "Closing", "LOLIFORCE": "Loliforce", "SCSS": "SCSS", "ENOC": "ENOC", "HISTORICAL_REFUELING": "Historique refueling"}
    return lab.get(src, src)


def _certif(b) -> dict:
    out = {"valeur_l": None, "par": None, "date": None, "commentaire": None, "niveau": b.niveau_certification if b else None}
    if b is None or b.niveau_certification not in _CERTIFIED:
        return out
    c = b.certifications.order_by("-created_at").first()
    out.update(valeur_l=_f(b.variation_stock_l if b.variation_stock_l is not None else b.consommation_reelle_l), par=getattr(c, "user_label", None) or None,
               date=c.created_at.isoformat() if c else None, commentaire=getattr(c, "comment", None) or None)
    return out


def _energy_typology(b, cph) -> str | None:
    parts = [(b.profil_energetique if b is not None else None), (cph or {}).get("kind")]
    return " · ".join(dict.fromkeys(str(p) for p in parts if p)) or None


def _action(b, statut) -> str:
    from fuel_tracking.services.stock_reports import action_for

    if b is None:
        return "Calculer le bilan de stock de la période (aucun bilan pour ce site)."
    if statut == CERTIFIEE:
        return "Aucune : bilan certifié."
    if statut == PRET:
        return "Certification par le Fuel Manager."
    if statut == REFERENCE:
        return "Aucune : données du fichier Closing (mois de référence), affichées telles quelles."
    return action_for(b)


def _row(cph: dict | None, b, d_from: date, d_to: date, days: int, target, thresholds_used: dict, sans_ge_ops: set | None = None,
         site_id: str | None = None, site_name: str | None = None) -> dict:
    """Une ligne du tableau. Site du fichier Base GE sans bilan ni calcul CPH : site_id / site_name donnés, valeurs n.d."""
    site_id = (cph or {}).get("site_id") or (b.site_id if b is not None else site_id)
    statut = bilan_status(b)
    var = variation_of(b, statut)
    certif = _certif(b) if b is not None else {"valeur_l": None, "par": None, "date": None, "commentaire": None, "niveau": None}
    if statut == CERTIFIEE:
        certif["valeur_l"] = var
    else:
        certif["valeur_l"] = None                                     # vide tant que non certifiée

    # Closing
    ref = _closing_of(b) if b is not None else None
    conso_closing = _f(ref.get("conso_closing_l")) if ref else None
    ecart_cl = _gap(var, conso_closing)
    pct_cl, na_cl = _pct(ecart_cl, conso_closing)

    # Target
    tgt_l = TG.prorated_target(target.target_mensuel_l, d_from, d_to) if target is not None else None
    tgt_f = _f(tgt_l)
    if target is None:
        statut_target = TG.INDISPONIBLE
    elif not TG.confirmed_for(target, d_from, d_to):
        statut_target = TG.A_CONFIRMER
    else:
        statut_target = TG.classify(var, tgt_f) or TG.A_CONFIRMER
    position = TG.classify(var, tgt_f)
    ecart_tg = _gap(var, tgt_f)
    pct_tg, na_tg = _pct(ecart_tg, tgt_f)

    # Instrumentée : couverture = jours mesurés / jours de la période
    cmp_ = (cph or {}).get("comparaison") or {}
    instr_total, jours_mesure = cmp_.get("conso_mesuree_l"), cmp_.get("jours_mesure") or 0
    n_days = (cph or {}).get("days") or days
    instr_cov = round(jours_mesure / n_days * 100, 1) if n_days else None
    instr_ok = instr_total is not None and instr_cov is not None and instr_cov >= float(_cfg("FUEL_COMPARE_INSTR_MIN_COVERAGE_PCT", 80))
    instr_l = _f(instr_total)
    strict_instr = instr_ok and jours_mesure == n_days                  # comparaison seulement sur période strictement identique
    ecart_in = _gap(var, instr_l) if strict_instr else None
    pct_in, na_in = _pct(ecart_in, instr_l, float(_cfg("FUEL_COMPARE_MIN_REFERENCE_L", 20)))

    # CPH : complète séparée de partielle
    cph_status = (cph or {}).get("cph_status")
    complete = _f((cph or {}).get("conso_theorique_l")) if cph_status == "COMPLET" else None
    partielle = _f((cph or {}).get("conso_partielle_l")) if cph_status == "PARTIEL" else None
    cph_cov = round(((cph or {}).get("cph_days") or 0) / n_days * 100, 1) if (cph and n_days) else None
    ecart_cp = _gap(var, complete)
    pct_cp, na_cp = _pct(ecart_cp, complete, float(_cfg("FUEL_COMPARE_MIN_REFERENCE_L", 20)))

    motifs = []
    if b is None:
        motifs.append("Aucun bilan de stock calculé pour ce site sur la période exacte.")
    else:
        motifs.extend((b.motifs or [])[:3])
        if statut != NON_CALCULABLE and b.reserves:
            motifs.append(b.reserves[0])
    if statut == VARIATION_CALCULEE and var is not None and var < 0:
        motifs.insert(0, f"Variation de stock négative ({var:.0f} L) : anomalie à contrôler.")

    alerts = sorted(alert_codes_of(b.alertes)) if b is not None else []
    cause = b.cause_principale if b is not None else "AUCUN_BILAN"

    # Stock identique suspect : stock initial = stock final > 0 sans aucun mouvement → stock probablement non mis à jour (jamais présenté comme « 0 L consommé » fiable)
    if b is not None and statut != NON_CALCULABLE and var is not None and abs(var) < 0.5 and b.stock_initial_l is not None and b.stock_final_l is not None \
            and b.stock_initial_l == b.stock_final_l and b.stock_initial_l > 0 \
            and not any((x or 0) for x in (b.livraisons_externes_l, b.carte_total_l, b.transferts_entrants_l, b.transferts_sortants_l, b.rajouts_l, b.retraits_l, b.vols_l, b.vidanges_l)):
        alerts = alerts + ["STOCK_IDENTIQUE_SUSPECT"]
        motifs.insert(0, "Stock initial = stock final sans aucun mouvement : stock probablement non mis à jour (variation de 0 L à confirmer sur le terrain).")

    # Alertes de comparaison (valeurs conservées, signalées à investiguer)
    cmp_alerts = []
    if var is not None and instr_ok and _extreme(var, instr_l):
        cmp_alerts.append("INSTRUMENTEE_ECART_EXTREME")
    if var is not None and complete is not None and _extreme(var, complete):
        cmp_alerts.append("CPH_ECART_EXTREME")
    if var is not None and complete == 0 and var > float(_cfg("FUEL_COMPARE_EXTREME_MIN_L", 100)):
        cmp_alerts.append("CPH_NULLE_VARIATION_POSITIVE")
    cmp_alerts = list(dict.fromkeys(cmp_alerts))

    # Indépendance du contrôle Closing : si les deux stocks ET les mouvements viennent du Closing, l'écart nul est mécanique (pas une validation indépendante)
    closing_indep = None
    if ref is not None and b is not None:
        closing_indep = not (b.source_stock_initial == "CLOSING" and b.source_stock_final == "CLOSING" and (ref.get("decision") in (None, "COMPLEMENT_CLOSING", "CONFLIT", "CLOSING_FAIT_FOI")))
    explication = GX.explain(b, var, conso_closing, ref) if b is not None else GX.explain(None, None, None, None)
    row = {
        "site_id": site_id, "site_name": (cph or {}).get("site_name") or (b.site_name if b else None) or site_name, "country": (cph or {}).get("country") or (b.country if b else None),
        "zone": (cph or {}).get("zone") or (b.zone if b else None), "typologie": (b.typologie if b else None) or (cph or {}).get("site_type"),
        "typologie_energie": _energy_typology(b, cph), "modele_ge": (cph or {}).get("ge_label"), "puissance_nominale_kva": _f((cph or {}).get("ge_kva")),
        "source_puissance": (cph or {}).get("power_source_main"),
        "periode": {"debut": d_from.isoformat(), "fin": d_to.isoformat(), "jours": days},
        "stock": {
            "initial_l": _f(b.stock_initial_l) if b else None, "source_initial": _source_text(b.source_stock_initial) if b else None,
            "entrees_l": None if b is None else _f(sum((x or 0) for x in (b.livraisons_externes_l, b.carte_total_l, b.transferts_entrants_l, b.rajouts_l))),
            "carte_total_l": _f(b.carte_total_l) if b else None, "truck_l": _f(b.truck_l) if b else None, "livraisons_externes_l": _f(b.livraisons_externes_l) if b else None,
            "ponctions_entrantes_l": _f(b.transferts_entrants_l) if b else None, "ponctions_sortantes_l": _f(b.transferts_sortants_l) if b else None,
            "rajouts_l": _f(b.rajouts_l) if b else None, "retraits_l": _f(b.retraits_l) if b else None, "vols_l": _f(b.vols_l) if b else None, "vidanges_l": _f(b.vidanges_l) if b else None,
            "final_l": _f(b.stock_final_l) if b else None, "source_final": _source_text(b.source_stock_final) if b else None,
            # dates des relevés retenus et conso moyenne L/jour (colonnes du fichier Closing : AS, CD, EQ, ER)
            "date_initial": _date_releve(b, "initial"),
            "date_final": _date_releve(b, "final"),
            # date affichée sans relevé de stock ce jour-là (n.d.) : période lue jusqu'à la Date de Relevé Finale du mois (08/12/2026)
            "date_final_sans_releve": bool(b and b.date_stock_final is None and _date_releve(b, "final")),
            "jours": _days(b), "conso_moyenne_jour_l": _f(var / _days(b), 2) if var is not None and _days(b) else None,
            "variation_l": var, "statut": statut, "statut_moteur": b.statut_bilan if b else None, "cause": cause,
            "score": b.score_confiance if b else None, "reserves": (b.reserves or []) if b else [], "alertes": alerts, "alertes_comparaison": cmp_alerts, "bilan_id": b.pk if b else None,
            "motif": " · ".join(motifs) or None, "action": _action(b, statut),
            "raison_non_calcul": raison_non_calcul(b, statut, var, sans_ge_ops),
        },
        "closing": {"conso_l": conso_closing, "ecart_l": ecart_cl, "ecart_pct": pct_cl, "pct_na": na_cl, "controle_independant": closing_indep, "explication": explication},
        "target": {"periode_l": tgt_f, "mensuel_l": _f(target.target_mensuel_l) if target else None, "source": target.source_target if target else None,
                   "statut": statut_target, "position": position, "annee_reference": target.reference_year if target else None,
                   "ecart_l": ecart_tg, "ecart_pct": pct_tg, "pct_na": na_tg},
        "instrumentee": {"conso_l": instr_l if instr_ok else None, "jours_mesure": jours_mesure, "jours": n_days, "couverture_pct": instr_cov, "disponible": instr_ok,
                         "ecart_l": ecart_in, "ecart_pct": pct_in, "pct_na": na_in},
        "cph": {"complete_l": complete, "partielle_l": partielle, "statut": cph_status, "jours_cph": (cph or {}).get("cph_days"), "couverture_pct": cph_cov,
                "ecart_l": ecart_cp, "ecart_pct": pct_cp, "pct_na": na_cp, "motif_code": ((cph or {}).get("motif_cph") or {}).get("code"),
                "runtime_h": _f((cph or {}).get("runtime_total_h"), 1), "runtime_source": (cph or {}).get("runtime_source_main"),
                "runtime_disponibilite": _f((cph or {}).get("runtime_source_availability"), 2), "power_source": (cph or {}).get("power_source_main"),
                "charge_pct": _f((cph or {})["charge_moy"] * 100 if (cph or {}).get("charge_moy") is not None else None, 1), "cph_l_h": _f((cph or {}).get("cph_moy_l_h"), 2),
                "niveau_mediane": None, "nb_mesures": None},          # renseignés avec la cascade de médianes (étape CPH)
        "certification": {"valeur_l": certif["valeur_l"], "par": certif["par"], "date": certif["date"], "commentaire": certif["commentaire"], "niveau": certif["niveau"]},
        "hors_referentiel": bool((cph or {}).get("hors_referentiel")),
    }
    return row


def _filter(rows: list[dict], p) -> list[dict]:
    def eq(value: str, getter):
        nonlocal rows
        v = (value or "").strip().lower()
        if v:
            rows = [r for r in rows if (str(getter(r) or "")).lower() == v]

    eq(p.get("pays"), lambda r: r["country"])
    eq(p.get("zone"), lambda r: r["zone"])
    eq(p.get("typologie"), lambda r: r["typologie"])
    eq(p.get("typologie_energie"), lambda r: r["typologie_energie"])
    eq(p.get("statut_bilan"), lambda r: r["stock"]["statut"])
    eq(p.get("source_runtime"), lambda r: r["cph"]["runtime_source"] or "AUCUNE")
    eq(p.get("source_puissance"), lambda r: r["cph"]["power_source"] or "AUCUNE")
    eq(p.get("source_target"), lambda r: r["target"]["source"] or "AUCUNE")
    eq(p.get("fabricant_ge"), lambda r: (r.get("ge") or {}).get("fabricant") or "AUCUN")
    eq(p.get("type_ge"), lambda r: (r.get("ge") or {}).get("type") or "AUCUN")
    eq(p.get("source_ge"), lambda r: (r.get("ge") or {}).get("source") or "AUCUN")
    ts = (p.get("type_site") or "").strip()   # Type de site (17/12/2026) : sites sans GE boostés ou suivi habituel
    if ts == "booste":
        rows = [r for r in rows if r.get("boost")]
    elif ts == "habituel":
        rows = [r for r in rows if not r.get("boost")]
    elif ts:
        rows = [r for r in rows if (r.get("boost") or {}).get("sous_palier") == ts]
    ge = (p.get("avec_ge") or "").strip().lower()   # avec GE = le Type de GE s'affiche (décision du 25/11/2026)
    if ge in ("oui", "non"):
        rows = [r for r in rows if bool((r.get("ge") or {}).get("type")) == (ge == "oui")]
    site = (p.get("site") or "").strip().lower()
    if site:
        rows = [r for r in rows if site in r["site_id"].lower() or site in (r["site_name"] or "").lower()]
    corr = (p.get("correspondance") or "").strip().lower()
    if corr == "avec":
        rows = [r for r in rows if r["correspondance"]["utilise"]]
    elif corr == "sans":
        rows = [r for r in rows if not r["correspondance"]["utilise"]]
    cert = (p.get("statut_certification") or "").strip().lower()
    if cert == "certifie":
        rows = [r for r in rows if r["stock"]["statut"] == CERTIFIEE]
    elif cert == "non_certifie":
        rows = [r for r in rows if r["stock"]["statut"] != CERTIFIEE]
    src = (p.get("source_stock") or "").strip().lower()
    if src:
        rows = [r for r in rows if src in {(r["stock"]["source_initial"] or "").lower(), (r["stock"]["source_final"] or "").lower()}]
    q = (p.get("qualite") or "").strip().lower()
    if q == "reserve":
        rows = [r for r in rows if r["stock"]["reserves"]]
    elif q == "sans_reserve":
        rows = [r for r in rows if not r["stock"]["reserves"] and r["stock"]["variation_l"] is not None]
    elif q == "anomalie":
        rows = [r for r in rows if r["stock"]["statut"] in (NON_CALCULABLE, VARIATION_CALCULEE) or r["stock"]["alertes_comparaison"] or "STOCK_IDENTIQUE_SUSPECT" in r["stock"]["alertes"]]
    return rows


def _ops_deliveries(d_from: date, d_to: date, site_ids: set[str]) -> dict[str, float]:
    """Livraisons ATTENDUES par site selon le fichier de clôture de la période (Closing / Output App Fuel : Eydon + Carte Total).
    Sert seulement à mesurer la complétude d'ENOC (jamais compté dans le bilan)."""
    from datetime import date as _date, timedelta

    from django.conf import settings

    from fuel_tracking.models import FuelStockObservation as Obs

    hi = d_to + timedelta(days=int(getattr(settings, "FUEL_BALANCE_CLOSING_POST_BOUNDARY_DAYS", 0) or 0))
    best: dict[str, tuple] = {}
    for sid, ctx in Obs.objects.filter(source_type="CLOSING", site_id__in=list(site_ids)).values_list("site_id", "source_context"):
        ctx = ctx or {}
        if ctx.get("type") != "closing_periode" or not ctx.get("periode") or ctx.get("livre_l") is None:
            continue
        try:
            fin = _date.fromisoformat(str(ctx["periode"][1])[:10])
        except (TypeError, ValueError):
            continue
        if d_from <= fin <= hi and (sid not in best or fin > best[sid][0]):
            best[sid] = (fin, float(ctx["livre_l"]))
    return {sid: v for sid, (_f, v) in best.items()}


def _suivi_kpis(rows: list[dict], d_from: date, d_to: date) -> dict:
    """KPI de suivi : couverture du calcul, conso moyenne / site / jour, sites à contrôler, écart vs Ops, complétude ENOC."""
    n = len(rows)
    calc = [r for r in rows if r["stock"]["variation_l"] is not None and r["stock"]["statut"] != NON_CALCULABLE]
    neg = [r for r in calc if r["stock"]["variation_l"] < 0]
    rates = [r["stock"].get("conso_moyenne_jour_l") for r in calc if r["stock"].get("conso_moyenne_jour_l") is not None]
    both = [r for r in calc if r["closing"]["conso_l"] is not None]
    v_ops, c_ops = sum(r["stock"]["variation_l"] for r in both), sum(r["closing"]["conso_l"] for r in both)
    ids = {r["site_id"] for r in calc}
    attendu = _ops_deliveries(d_from, d_to, ids) if ids else {}
    enoc_l = sum((r["stock"].get("livraisons_externes_l") or 0) + (r["stock"].get("carte_total_l") or 0) for r in calc if r["site_id"] in attendu)
    ops_l = sum(attendu.values())
    pct = lambda a, b: round(a / b * 100, 1) if b else None  # noqa: E731
    return {
        "couverture": {"sites_calcules": len(calc), "sites": n, "pct": pct(len(calc), n)},
        "conso_moyenne_site_jour_l": round(sum(rates) / len(rates), 2) if rates else None,
        "a_controler": {"sites": len(neg), "litres_manquants": round(-sum(r["stock"]["variation_l"] for r in neg), 1)},
        "ecart_ops": {"sites": len(both), "conso_enertrack_l": round(v_ops, 1), "conso_ops_l": round(c_ops, 1),
                      "ecart_l": round(v_ops - c_ops, 1) if both else None, "ecart_pct": pct(v_ops - c_ops, c_ops) if both else None},
        "completude_enoc": {"sites": len(attendu), "livraisons_enoc_l": round(enoc_l, 1), "livraisons_attendues_l": round(ops_l, 1),
                            "pct": pct(enoc_l, ops_l)},
    }


def _kpis(rows: list[dict]) -> dict:
    n = len(rows)
    calc = [r for r in rows if r["stock"]["variation_l"] is not None]
    cert = [r for r in rows if r["stock"]["statut"] == CERTIFIEE]
    clo = [r for r in rows if r["closing"]["conso_l"] is not None]
    ins = [r for r in rows if r["instrumentee"]["disponible"]]
    cpc = [r for r in rows if r["cph"]["complete_l"] is not None]
    cpp = [r for r in rows if r["cph"]["partielle_l"] is not None]
    with_t = [r for r in rows if r["target"]["periode_l"] is not None]
    comp = [r for r in with_t if r["stock"]["variation_l"] is not None]
    s = lambda grp, f: round(sum(f(r) for r in grp), 1) if grp else None  # noqa: E731
    sum_var, sum_tgt = sum(r["stock"]["variation_l"] for r in comp), sum(r["target"]["periode_l"] for r in comp)
    cnt = lambda st: sum(1 for r in rows if r["stock"]["statut"] == st)  # noqa: E731
    return {
        "sites": n,
        "variation": {"total_l": s(calc, lambda r: r["stock"]["variation_l"]), "sites": len(calc), "negatives": sum(1 for r in calc if r["stock"]["variation_l"] < 0)},
        "certifiee": {"total_l": s(cert, lambda r: r["certification"]["valeur_l"] or 0), "sites": len(cert)},
        "closing": {"total_l": s(clo, lambda r: r["closing"]["conso_l"]), "sites": len(clo)},
        "instrumentee": {"total_l": s(ins, lambda r: r["instrumentee"]["conso_l"]), "sites": len(ins)},
        "cph_complete": {"total_l": s(cpc, lambda r: r["cph"]["complete_l"]), "sites": len(cpc)},
        "cph_partielle": {"total_l": s(cpp, lambda r: r["cph"]["partielle_l"]), "sites": len(cpp)},
        "target": {
            "total_periode_l": s(with_t, lambda r: r["target"]["periode_l"]), "sites_avec_target": len(with_t), "sites_sans_target": n - len(with_t),
            "target_moyen_site_l": round(sum_tgt / len(comp), 1) if comp else None, "variation_moyenne_site_l": round(sum_var / len(comp), 1) if comp else None,
            "sites_comparables": len(comp),
            # Écart global = (Σ variations comparables − Σ targets comparables) / Σ targets comparables : jamais une moyenne de pourcentages
            "ecart_global_l": round(sum_var - sum_tgt, 1) if comp else None,
            "ecart_global_pct": round((sum_var - sum_tgt) / sum_tgt * 100, 1) if comp and sum_tgt else None,
            "couverture_pct": round(len(with_t) / n * 100, 1) if n else None,
            "a_confirmer": sum(1 for r in with_t if r["target"]["statut"] == TG.A_CONFIRMER),
        },
        "ponctions": {
            "entrantes_l": s(rows, lambda r: r["stock"]["ponctions_entrantes_l"] or 0), "sortantes_l": s(rows, lambda r: r["stock"]["ponctions_sortantes_l"] or 0),
            "ecart_perimetre_l": s(rows, lambda r: (r["stock"]["ponctions_entrantes_l"] or 0) - (r["stock"]["ponctions_sortantes_l"] or 0)),
            "note": "Un écart non nul ici signifie que le site en face d'une Ponction n'a pas de bilan sur la période affichée : l'impact global ENOC reste de 0 L.",
        },
        "alertes": {
            "stock_identique_suspect": sum(1 for r in rows if "STOCK_IDENTIQUE_SUSPECT" in r["stock"]["alertes"]),
            "instrumentee_ecart_extreme": sum(1 for r in rows if "INSTRUMENTEE_ECART_EXTREME" in r["stock"]["alertes_comparaison"]),
            "cph_ecart_extreme": sum(1 for r in rows if "CPH_ECART_EXTREME" in r["stock"]["alertes_comparaison"]),
            "cph_nulle_variation_positive": sum(1 for r in rows if "CPH_NULLE_VARIATION_POSITIVE" in r["stock"]["alertes_comparaison"]),
            "closing_non_independant": sum(1 for r in rows if r["closing"]["controle_independant"] is False),
        },
        "bilans": {"prets": cnt(PRET), "avec_reserve": cnt(ESTIMATION), "non_calculables": cnt(NON_CALCULABLE), "certifies": cnt(CERTIFIEE), "variation_calculee": cnt(VARIATION_CALCULEE),
                   "reference_closing": cnt(REFERENCE)},
        "couverture_cph_pct": round(len(cpc) / n * 100, 1) if n else None,
    }


def bloc_kpis(rows: list[dict], d_from: date, d_to: date, n_sans_ge: int, n_base: int) -> dict:
    """Bloc `kpis` de l'écran sur les lignes gardées (refait par la vue quand le filtre de statut passe après ce calcul)."""
    utiles = [r for r in rows if r["correspondance"]["utilise"] and not r.get("boost")]
    return {**_kpis(utiles), "suivi": _suivi_kpis(utiles, d_from, d_to), "sans_ge_exclus": n_sans_ge,
            "sans_correspondance": {"sites": sum(1 for r in rows if not r["correspondance"]["utilise"]), "base_closing_sites": n_base,
                                    "note": "Sites hors du fichier Closing : affichés, non utilisés dans les totaux."}}


def _date_releve(b, which: str) -> str | None:
    """Date de Relevé Initiale / Finale affichée. Date du relevé retenu ; à partir de FUEL_APP_STOCK_START, sans relevé : bornes de
    la période lue par le bilan (Date de Relevé Finale du mois = date initiale + même nombre de jours qu'au mois précédent, sinon
    fin de période ; initiale = veille du début), décision du 08/12/2026. Le stock reste n.d. : seule la date est affichée."""
    if b is None:
        return None
    d = b.date_stock_initial if which == "initial" else b.date_stock_final
    if d is not None:
        return timezone.localtime(d).date().isoformat() if timezone.is_aware(d) else d.date().isoformat()
    from fuel_tracking.services import stock_period_balance as SB

    if not SB._uses_app_initial(b.observation_start, SB.cfg()):
        return None
    e = b.periode_effective_fin if which == "final" else b.periode_effective_debut
    if e is None:
        return None
    day = timezone.localtime(e).date() if timezone.is_aware(e) else e.date()
    return (day - timedelta(days=1) if which == "initial" else day).isoformat()


def _has_filter(params) -> bool:
    keys = ("pays", "zone", "typologie", "typologie_energie", "statut_bilan", "statut_certification", "source_stock", "source_runtime",
            "source_puissance", "source_target", "correspondance", "qualite", "site", "fabricant_ge", "type_ge", "source_ge", "avec_ge")
    return any((params or {}).get(k) for k in keys)


def _closing_kpis(d_from: date, d_to: date, sites: set[str] | None = None) -> dict | None:
    """KPI de synthèse « comme le fichier Closing » (mois complet) — jamais bloquant pour l'écran."""
    try:
        from fuel_tracking.services.closing_kpis import kpis_for_period

        return kpis_for_period(d_from, d_to, sites)
    except Exception:  # noqa: BLE001
        return None


def snowflake_sites() -> tuple[set[str], set[str]] | None:
    """(tous les sites, sites avec GE) de l'inventaire Snowflake SITE_ESCO_CURRENT (copie locale, lecture seule) ; None si jamais synchronisé."""
    from fuel_tracking.models import FuelSiteInventory as INV

    rows = list(INV.objects.values_list("site_id", "dg_count"))
    if not rows:
        return None
    return {s.upper() for s, _ in rows if s}, {s.upper() for s, n in rows if s and (n or 0) >= 1}


def perimeter_sites(month: str) -> set[str]:
    """PÉRIMÈTRE de suivi carburant d'un mois (base de tous les totaux, KPI et contrôles), décision du 18/11/2026 :
      sites AVEC GE selon l'inventaire Snowflake + sites qui ont un stock de carburant dans les fichiers de clôture (sans ceux
      déclarés « sans GE et sans cuve ») — aucun site qui a du carburant n'est perdu si l'inventaire Snowflake est incomplet.
    Lot R2 (17/12/2026) : dès que le référentiel GE est calculé, le périmètre est celui-là (sites « GE fixe », tirés des
    fichiers de Configuration) — le même pour les 7 écrans Fuel ; la règle ci-dessus ne sert plus qu'en repli."""
    from fuel_tracking.services.perimetre_ge import ensemble

    ref = ensemble()
    if ref is not None:
        return ref
    sf = snowflake_sites()
    return (sf[1] if sf is not None else set()) | fuel_stock_sites(month) | base_ge_sites()


def base_ge_sites() -> set[str]:
    """Sites du dernier fichier Base GE importé (Configuration → Base GE) : le fichier déclare un GE sur chacun, ils sont donc
    toujours dans le périmètre et affichés, même sans bilan de stock ni GE dans l'inventaire Snowflake (01/12/2026)."""
    from fuel_tracking.services.base_ge import latest_sites

    return set(latest_sites())


def fuel_stock_sites(month: str) -> set[str]:
    """Sites qui ont un stock de carburant dans les fichiers de clôture, sans ceux déclarés « sans GE et sans cuve » pour le mois."""
    from fuel_tracking.services.output_app_fuel import sites_without_genset

    return closing_base_sites() - sites_without_genset(month, latest=True)   # mois sans Output : dernière liste connue (08/12/2026)


def closing_base_sites() -> set[str]:
    """Base de référence = sites présents dans le fichier Closing (mêmes sites que le fichier). Vide si aucun Closing n'a été importé."""
    from fuel_tracking.models import FuelStockObservation as Obs

    return {s.upper() for s in Obs.objects.filter(source_type="CLOSING").values_list("site_id", flat=True).distinct() if s}


def _attach_ge(rows: list[dict]) -> None:
    """r["ge"] = fabricant, type et famille de source du type de GE, mêmes valeurs que les colonnes du tableau (Base GE →
    fichier de clôture du mois → ENOC / Snowflake). Jamais bloquant : en cas d'erreur, valeurs absentes (« n.d. »)."""
    info = {}
    try:
        from fuel_tracking.services import ge_info as G
        from fuel_tracking.services import stock_initial_sources as S

        info = G.sites_info([r["site_id"] for r in rows], S.closing_genset_types(S._file_line_values(rows)))
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).exception("Fabricant / type de GE non calculés pour les filtres")
        G = None
    for r in rows:
        g = info.get(r["site_id"].upper()) or {}
        r["ge"] = {"fabricant": g.get("fabricant_ge"), "type": g.get("type_ge"),
                   "source": G.source_family(g.get("source_ge")) if G else None}


def build(d_from: date, d_to: date, params=None, with_cph_quality: bool = True) -> dict:
    """Calcule le tableau de comparaison unique pour la période EXACTE [d_from 00:00:00 ; d_to 23:59:59]."""
    from fuel_tracking.services.cph_health import freshness
    from fuel_tracking.services.cph_service import compute_period_summary
    from fuel_tracking.views_cph import _couvertures

    params = params or {}
    start, end = day_bounds(d_from, d_to)
    days = (d_to - d_from).days + 1
    cph_rows = compute_period_summary(d_from, d_to, country=params.get("pays") or None, zone=params.get("zone") or None)
    cph_by_site = {r["site_id"]: r for r in cph_rows}
    balances = latest_balances_by_site(d_from, d_to)
    targets = TG.active_targets()
    from fuel_tracking.services.base_ge import latest_sites

    bge = latest_sites()   # sites du fichier Base GE : tous affichés (décision du 01/12/2026)
    orig = {s.upper(): s for s in [*cph_by_site, *balances]}   # identifiant tel que le calcul le connaît (casse)
    ids = sorted(set(balances) | {s for s, r in cph_by_site.items() if r.get("perimetre", "GE") == "GE"}
                 | {orig.get(s, s) for s in bge})
    # Sites facturés SANS GE qui ont reçu du carburant (Pure Solar boostés…), décision du 17/12/2026 : ajoutés au tableau
    boost = {}
    try:
        from fuel_tracking.services.sites_boostes import sites_boostes

        boost = sites_boostes(d_from, d_to)
    except Exception:  # noqa: BLE001 — jamais bloquant pour le tableau
        import logging

        logging.getLogger(__name__).exception("Sites boostés non calculés")
    if boost:
        connus = {s.upper() for s in ids}
        ids = sorted(set(ids) | {orig.get(s, s) for s in boost if s not in connus})
    from fuel_tracking.services.output_app_fuel import sites_without_genset as _sans_ge

    sans_ge_ops = _sans_ge(d_from.strftime("%Y-%m"), latest=True)
    rows = [_row(cph_by_site.get(sid), balances.get(sid), d_from, d_to, days, targets.get(sid.upper()), {}, sans_ge_ops,
                 site_id=sid, site_name=bge.get(sid.upper()) or (boost.get(sid.upper()) or {}).get("nom")) for sid in ids]
    for r in rows:
        if r["site_id"].upper() in boost:
            bo = r["boost"] = dict(boost[r["site_id"].upper()])
            if not bo.get("region") and r.get("zone"):   # région de la Base GE absente : zone du calcul (CPH / bilan)
                bo["region"] = r["zone"]
                bo["anomalies"] = [a for a in bo.get("anomalies") or [] if a != "région manquante"]
            # addendum v1.1 § 2.2 : AUCUNE variation de stock pour un site sans GE fixe boosté, même si un bilan existe
            from fuel_tracking.services.sites_boostes import VAR_MOTIF

            r["stock"] = {**r["stock"], "variation_l": None, "conso_moyenne_jour_l": None, "raison_non_calcul": VAR_MOTIF}
    # Correspondance avec la base du fichier Closing : un site sans correspondance est AFFICHÉ mais jamais utilisé dans les totaux et indicateurs.
    # Périmètre = sites avec GE selon l'inventaire Snowflake. Sites SANS GE selon Snowflake (ou déclarés « sans GE et sans cuve ») :
    # hors périmètre carburant, non affichés. Sites absents de l'inventaire : affichés pour information, exclus des totaux.
    from fuel_tracking.services.output_app_fuel import sites_without_genset

    from fuel_tracking.services.perimetre_ge import bloc as _bloc_ge, ensemble as _ensemble_ge

    ref_ge = _ensemble_ge()
    base = perimeter_sites(d_from.strftime("%Y-%m"))
    sf = snowflake_sites()
    sans_ge = (((sf[0] - sf[1]) - base) if sf is not None else sites_without_genset(d_from.strftime("%Y-%m"), latest=True)) - set(bge) - set(boost)
    n_sans_ge = sum(1 for r in rows if r["site_id"].upper() in sans_ge)
    rows = [r for r in rows if r["site_id"].upper() not in sans_ge]
    for r in rows:
        if r.get("boost"):   # site sans GE qui a reçu du carburant : dans le périmètre (sa conso est réelle)
            r["correspondance"] = {"base_closing": False, "utilise": True,
                                   "motif": f"Site sans GE fixe ({r['boost']['sous_palier']}) boosté par GE mobile : affiché, conso boost présentée à part, "
                                            "hors total de variation, hors « Nbre de sites avec GE » et hors des 3 analyses (addendum v1.1)."}
            continue
        ok = (not base) or r["site_id"].upper() in base
        motif = None if ok else ("Site hors des sites avec GE du référentiel (fichiers de Configuration) : affiché pour information, "
                                 "exclu des totaux et des indicateurs." if ref_ge is not None else
                                 "Site hors périmètre (ni GE dans l'inventaire Snowflake, ni stock dans les fichiers de clôture) : affiché pour information, "
                                 "exclu des totaux et des indicateurs." if sf is not None
                                 else "Site absent du fichier Closing (base de référence) : affiché pour information, exclu des totaux et des indicateurs.")
        r["correspondance"] = {"base_closing": ok, "utilise": ok, "motif": motif}
    _attach_ge(rows)   # fabricant / type / source de GE, comme dans le tableau : filtrables
    perimetre_ge = _bloc_ge([r["site_id"] for r in rows if r["correspondance"]["utilise"] and not r.get("boost")], ref_ge,
                            "Inventaire Snowflake + clôture + Base GE")
    # nombre de sites par statut avec les AUTRES filtres (le filtre de statut lui-même ne doit pas vider les compteurs)
    # liste des sites de la période (pour les suggestions de la barre de recherche), avant tout filtre
    site_options = [{"id": sid, "nom": nom} for sid, nom in sorted({(r["site_id"], r["site_name"] or "") for r in rows})]
    statut_counts = {}
    for r in _filter(rows, {**(params or {}), "statut_bilan": None}):
        statut_counts[r["stock"]["statut"]] = statut_counts.get(r["stock"]["statut"], 0) + 1
    # nombre de sites par type de site avec les AUTRES filtres (liste déroulante « Type de site »)
    from collections import Counter as _Counter

    types_site = _Counter((r.get("boost") or {}).get("sous_palier") or "" for r in _filter(rows, {**(params or {}), "type_site": None}))
    rows = _filter(rows, params)
    order = (params.get("tri") or "site").strip()
    sev = {NON_CALCULABLE: 0, VARIATION_CALCULEE: 1, ESTIMATION: 2, PRET: 3, REFERENCE: 3, CERTIFIEE: 4}
    if order == "gravite":
        rows.sort(key=lambda r: (sev[r["stock"]["statut"]], r["site_id"]))
    elif order == "variation":
        rows.sort(key=lambda r: (r["stock"]["variation_l"] is None, -(abs(r["stock"]["variation_l"] or 0)), r["site_id"]))
    elif order == "ecart_target":
        rows.sort(key=lambda r: (r["target"]["ecart_l"] is None, -abs(r["target"]["ecart_l"] or 0), r["site_id"]))
    else:
        rows.sort(key=lambda r: r["site_id"])
    fr = freshness()
    last = fr["facts_last_date"]
    non_couverts = max(0, min(days, (d_to - last).days)) if last else days
    uniq = lambda f: sorted({f(r) for r in rows if f(r)})  # noqa: E731
    return {
        "fraicheur": {
            "snowflake_derniere_date": last.isoformat() if last else None, "age_jours": fr["facts_age_days"], "seuil_jours": fr["stale_after_days"],
            "perime": bool(fr["facts_stale"]), "synchro_en_echec": bool(fr["last_sync_failed"]), "erreur_synchro": fr["last_sync_error"],
            "jours_non_couverts": non_couverts, "periode_incomplete": non_couverts > 0,
        },
        "periode": {"debut": d_from.isoformat(), "fin": d_to.isoformat(), "debut_dt": start.isoformat(), "fin_dt": end.isoformat(), "jours": days,
                    "libelle": f"{d_from:%d/%m/%Y} 00:00:00 → {d_to:%d/%m/%Y} 23:59:59",
                    "bilan_disponible": bool(balances), "sites_avec_bilan": len(balances),
                    "sites_calculables": sum(1 for b in balances.values() if bilan_status(b) != NON_CALCULABLE), "regle": current_rule_version()},
        "kpis": bloc_kpis(rows, d_from, d_to, n_sans_ge, len(base)),
        "rows": rows, "labels": LABELS, "aide": HELP, "perimetre_ge": perimetre_ge,
        # KPI dynamiques : période exacte affichée et, si un filtre est actif, seulement les sites affichés
        "kpis_closing": _closing_kpis(d_from, d_to, {r["site_id"].upper() for r in rows if r["correspondance"]["utilise"]}
                                      if _has_filter(params) else None),
        "qualite_cph": [c for c in _couvertures([r for r in cph_rows if r.get("perimetre", "GE") == "GE"]) if c.get("code") != "rapprochement"] if with_cph_quality else [],
        "facettes": {
            "pays": uniq(lambda r: r["country"]), "zones": uniq(lambda r: r["zone"]), "typologies": uniq(lambda r: r["typologie"]),
            "typologies_energie": uniq(lambda r: r["typologie_energie"]), "statuts_bilan": list(STATUTS_BILAN), "statuts_compte": statut_counts, "sites": site_options,
            "sources_stock": uniq(lambda r: r["stock"]["source_initial"]), "sources_runtime": uniq(lambda r: r["cph"]["runtime_source"]),
            "sources_puissance": uniq(lambda r: r["cph"]["power_source"]), "sources_target": uniq(lambda r: r["target"]["source"]),
            "fabricants_ge": uniq(lambda r: r["ge"]["fabricant"] or "AUCUN"), "types_ge": uniq(lambda r: r["ge"]["type"] or "AUCUN"),
            "types_site": {"habituel": types_site.get("", 0), "booste": sum(n for k, n in types_site.items() if k),
                           "sous_paliers": {k: n for k, n in sorted(types_site.items()) if k}},
            "sources_ge": uniq(lambda r: r["ge"]["source"] or "AUCUN"),
        },
        "seuils": {"couverture_instrumentee_min_pct": float(_cfg("FUEL_COMPARE_INSTR_MIN_COVERAGE_PCT", 80)), "tolerance_target_pct": TG.tolerance_pct(),
                   "reference_minimale_l": float(_cfg("FUEL_COMPARE_MIN_REFERENCE_L", 20))},
    }


# ── Exports CSV ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
EXPORTS = {
    "controle_complet": {"label": "Contrôle complet", "description": "Toutes les colonnes : stock, comparaisons, CPH, certification, sources et motifs."},
    "anomalies_fuel": {"label": "Anomalies Fuel", "description": "Bilans non certifiables : non calculables et variations à contrôler (dont négatives)."},
    "priorites_donnees": {"label": "Priorités données", "description": "Stocks manquants, cuves à traiter, conflits, mouvements incomplets, conversions impossibles."},
    "rapport_imports": {"label": "Rapport imports", "description": "Imports acceptés, rejetés, doublons et motifs (hash, date, utilisateur, version de règle)."},
}
PRIORITY_CAUSES = {
    "DONNEES_STOCK_INCOMPLETES": "Stock initial ou final manquant", "CM_SANS_CUVE": "Cuve à traiter / conversion cm vers litres impossible",
    "STOCK_TROP_ANCIEN": "Relevé de stock trop éloigné de la borne", "CONFLIT_ENOC_CLOSING": "Conflit ENOC / Closing",
    "MOUVEMENTS_A_CONTROLER": "Mouvement incomplet ou à contrôler", "TRANSFERT_DESEQUILIBRE": "Ponction déséquilibrée",
    "RELEVES_INCOHERENTS": "Relevés de stock incohérents (conflit de relevés)", "SITE_NON_RECONNU": "Site non reconnu", "SCORE_INSUFFISANT": "Score de confiance insuffisant",
    "CONSO_NEGATIVE": "Variation de stock négative", "AUCUN_BILAN": "Aucun bilan de stock pour ce site (aucune donnée de stock)",
}


def _csv(columns: list[str], lines: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=columns, delimiter=";", extrasaction="ignore")
    w.writeheader()
    for r in lines:
        w.writerow({k: ("" if v is None else v) for k, v in r.items()})
    return "﻿" + buf.getvalue()


def _flat(r: dict) -> dict:
    s, cl, tg, ins, cp, ce = r["stock"], r["closing"], r["target"], r["instrumentee"], r["cph"], r["certification"]
    pc = lambda g: g["ecart_pct"] if g["ecart_pct"] is not None else g.get("pct_na")  # noqa: E731
    return {
        "Correspondance base Closing": "oui" if r["correspondance"]["utilise"] else "non (affiché, exclu des totaux)",
        "Pays": r["country"], "Zone": r["zone"], "Site ID": r["site_id"], "Nom du site": r["site_name"], "Typologie site": r["typologie"], "Typologie énergie": r["typologie_energie"],
        "Modèle GE": r["modele_ge"], "Puissance nominale GE (kVA)": r["puissance_nominale_kva"], "Source puissance GE": r["source_puissance"],
        "Date début": r["periode"]["debut"], "Date fin": r["periode"]["fin"], "Nombre de jours": r["periode"]["jours"],
        "Stock initial (L)": s["initial_l"], "Source stock initial": s["source_initial"], "Entrées carburant (L)": s["entrees_l"], "Carte Total (L)": s["carte_total_l"],
        "Truck (L)": s["truck_l"], "Livraisons externes (L)": s["livraisons_externes_l"], "Ponctions entrantes (L)": s["ponctions_entrantes_l"],
        "Ponctions sortantes (L)": s["ponctions_sortantes_l"], "Rajouts (L)": s["rajouts_l"], "Retraits (L)": s["retraits_l"], "Vols (L)": s["vols_l"], "Vidanges (L)": s["vidanges_l"],
        "Stock final (L)": s["final_l"], "Source stock final": s["source_final"], LABELS["variation"]: s["variation_l"], "Statut bilan": s["statut"], "Score": s["score"],
        "Réserve / motif": s["motif"], "Alertes": " | ".join(s["alertes"]), "Alertes de comparaison": " | ".join(s["alertes_comparaison"]), "Action attendue": s["action"],
        LABELS["closing"]: cl["conso_l"], "Contrôle Closing indépendant": ("oui" if cl["controle_independant"] else "non" if cl["controle_independant"] is False else ""), "Écart variation vs Closing (L)": cl["ecart_l"], "Écart variation vs Closing (%)": pc(cl),
        "Explication de l'écart Closing": " | ".join(f"{i['label']}" + (f" ({i['montant_l']:+.0f} L)" if i["montant_l"] is not None else "") for i in cl["explication"]["items"]),
        "Écart Closing expliqué (L)": cl["explication"]["explique_l"], "Écart Closing inexpliqué (L)": cl["explication"]["residuel_l"],
        LABELS["target"]: tg["periode_l"], "Target mensuel (L/mois)": tg["mensuel_l"], "Source target": tg["source"], "Statut target": tg["statut"], "Position vs target": tg["position"],
        "Écart variation vs target (L)": tg["ecart_l"], "Écart variation vs target (%)": pc(tg),
        LABELS["instrumentee"]: ins["conso_l"], "Couverture instrumentée (%)": ins["couverture_pct"], "Écart variation vs instrumentée (L)": ins["ecart_l"],
        "Écart variation vs instrumentée (%)": pc(ins), LABELS["cph_complete"]: cp["complete_l"], LABELS["cph_partielle"]: cp["partielle_l"], "Couverture CPH (%)": cp["couverture_pct"],
        "Écart variation vs CPH complète (L)": cp["ecart_l"], "Écart variation vs CPH complète (%)": pc(cp),
        "Runtime retenu (h)": cp["runtime_h"], "Source runtime": cp["runtime_source"], "Disponibilité runtime": cp["runtime_disponibilite"], "Source puissance": cp["power_source"],
        "Niveau médiane": cp["niveau_mediane"], "Nombre de mesures": cp["nb_mesures"], "Taux de charge (%)": cp["charge_pct"], "CPH retenu (L/h)": cp["cph_l_h"],
        "Motif CPH non calculée": cp["motif_code"],
        LABELS["certifiee"]: ce["valeur_l"], "Validée par": ce["par"], "Date validation": ce["date"], "Commentaire certification": ce["commentaire"],
    }


def export_csv(kind: str, d_from: date, d_to: date, params, data: dict | None = None) -> tuple[str, str, int]:
    """data : résultat déjà calculé de l'écran (période longue en cache) ; sinon calcul direct."""
    label = f"{d_from:%Y-%m-%d}_{d_to:%Y-%m-%d}"
    if kind == "rapport_imports":
        from fuel_tracking.models import FuelImportBatch as B

        cols = ["Type fichier", "Nom fichier", "Empreinte (SHA-256)", "Date import", "Utilisateur", "Lignes lues", "Lignes acceptées", "Lignes avec alerte", "Lignes rejetées",
                "Doublons", "Statut", "Motif / message", "Version de règle"]
        lines = [{"Type fichier": b.source_type, "Nom fichier": b.file_name, "Empreinte (SHA-256)": b.file_hash, "Date import": b.received_at.isoformat(),
                  "Utilisateur": getattr(b.received_by, "email", None) or getattr(b.received_by, "username", None), "Lignes lues": b.rows_total, "Lignes acceptées": b.rows_accepted,
                  "Lignes avec alerte": b.rows_warning, "Lignes rejetées": b.rows_rejected, "Doublons": b.rows_duplicate, "Statut": b.status, "Motif / message": b.status_message,
                  "Version de règle": b.mapping_version} for b in B.objects.select_related("received_by").order_by("-received_at")[:500]]
        return "rapport_imports.csv", _csv(cols, lines), len(lines)
    data = data if data is not None else build(d_from, d_to, params, with_cph_quality=False)
    rows = data["rows"]
    if kind == "anomalies_fuel":
        lines = [_flat(r) for r in rows if r["stock"]["statut"] in (NON_CALCULABLE, VARIATION_CALCULEE)]
        cols = list(_flat(rows[0]).keys()) if rows else []
        return f"anomalies_fuel_{label}.csv", _csv(cols, lines), len(lines)
    if kind == "priorites_donnees":
        cols = ["Site ID", "Nom du site", "Zone", "Priorité", "Cause", "Statut bilan", "Motif", "Action attendue"]
        lines = []
        for r in rows:
            st = r["stock"]
            if st["cause"] in PRIORITY_CAUSES and st["statut"] in (NON_CALCULABLE, VARIATION_CALCULEE):
                prio, cause = PRIORITY_CAUSES[st["cause"]], st["cause"]
            elif "STOCK_IDENTIQUE_SUSPECT" in st["alertes"]:
                prio, cause = "Stock identique suspect (stock probablement non mis à jour)", "STOCK_IDENTIQUE_SUSPECT"
            elif st["alertes_comparaison"]:
                prio, cause = "Écart extrême entre mesures à investiguer", " | ".join(st["alertes_comparaison"])
            else:
                continue
            lines.append({"Site ID": r["site_id"], "Nom du site": r["site_name"], "Zone": r["zone"], "Priorité": prio, "Cause": cause, "Statut bilan": st["statut"],
                          "Motif": st["motif"], "Action attendue": st["action"]})
        return f"priorites_donnees_{label}.csv", _csv(cols, lines), len(lines)
    if kind == "controle_complet":
        lines = [_flat(r) for r in rows]
        cols = list(_flat(rows[0]).keys()) if rows else []
        return f"controle_complet_{label}.csv", _csv(cols, lines), len(lines)
    raise ValueError(f"Export inconnu : {kind}")


def evolution(limit: int = 12) -> dict:
    """Série par période (les `limit` plus récentes, ordre chronologique) : somme des variations de stock et des consommations Closing.
    Un total est None quand aucun site n'a la valeur (jamais 0 inventé). Instrumentée/CPH ne sont pas historisées : absentes de la série."""
    from fuel_tracking.models import FuelStockBalance as B
    from fuel_tracking.services.period_utils import available_periods, to_day

    wanted = {(date.fromisoformat(p["debut"]), date.fromisoformat(p["fin"])): p for p in available_periods(limit)}
    acc = {k: {"var": None, "n_var": 0, "clo": None, "n_clo": 0} for k in wanted}
    for b in B.objects.filter(observation_end__gte=min((k[1] for k in wanted), default=date.max)).iterator():
        a = acc.get((to_day(b.observation_start), to_day(b.observation_end)))
        if a is None:
            continue
        if b.variation_stock_l is not None:
            a["var"] = (a["var"] or 0.0) + float(b.variation_stock_l)
            a["n_var"] += 1
        ref = _closing_of(b)
        c = _f(ref.get("conso_closing_l")) if ref else None
        if c is not None:
            a["clo"] = (a["clo"] or 0.0) + c
            a["n_clo"] += 1
    out = []
    for (ds, de), p in sorted(wanted.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        a = acc[(ds, de)]
        out.append({"debut": p["debut"], "fin": p["fin"], "jours": (de - ds).days + 1, "sites": p["sites"],
                    "variation_l": None if a["var"] is None else round(a["var"], 1), "sites_variation": a["n_var"],
                    "closing_l": None if a["clo"] is None else round(a["clo"], 1), "sites_closing": a["n_clo"]})
    return {"periodes": out}

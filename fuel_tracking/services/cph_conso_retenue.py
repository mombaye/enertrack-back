"""Contrôle CPH branché sur Suivi Conso Fuel (demande du 29/12/2026 ; avant : lot R3 § 3.3, mois entier seulement).

Pour TOUTE période, la conso réelle, la conso théorique, les heures de marche, le CPH, l'écart et le statut d'un site sont ceux de la
ligne de Suivi Conso Fuel : aucun second calcul, aucun nouveau seuil. L'écart est écrit conso réelle − conso théorique (Suivi Conso
affiche l'inverse).
  * mois entier à partir de décembre 2026 : statut des bilans terrain ; période libre : écart dans ou hors du seuil unique, pour information ;
  * novembre 2026 et avant : règle du lot R1, sur les mêmes valeurs que Suivi Conso Fuel ;
  * conso estimée ou borne estimée : rien n'est mesuré, donc ni écart ni verdict.
Le CPH de l'abaque, calculé jour par jour par le moteur CPH, reste à côté : il dit ce que la courbe du GE prévoit à la charge observée.
Une donnée absente reste « — » avec son motif. Suivi Conso illisible : bilan de stock du moteur CPH, avec la raison."""
from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import Decimal

logger = logging.getLogger(__name__)

SOURCE_RETENUE = "CONSO_RETENUE"
SOURCE_STOCK_CPH = "STOCK_CPH"
LIBELLES = {SOURCE_RETENUE: "conso réelle, conso théorique, heures et CPH de Suivi Conso Fuel",
            SOURCE_STOCK_CPH: "bilan de stock du Contrôle CPH"}
REGLE_UNIQUE = "bilans terrain, de relevé réel à relevé réel (règle unique § 15.3, même statut que Suivi Conso Fuel)"
CACHE, CACHE_TTL, ATTENTE_TTL = "fuel_cph_conso:v2:", 600, 10


def mois_entier(start: date, end: date) -> bool:
    return start.day == 1 and start.year == end.year and start.month == end.month and (end + timedelta(days=1)).day == 1


def _d(v):
    return None if v is None else Decimal(str(v))


def _heures_ramenees(e: dict, det: dict, heures, jours_periode: int | None) -> tuple[float | None, int | None, int | None]:
    """(heures ramenées à tous les jours de la fenêtre comparée, jours reçus, jours de la fenêtre). Des jours d'heures manquent : même rythme
    que les jours reçus, comme la théorique comparée. Sert au seul CPH réel ; None si la couverture de la source n'est pas connue."""
    from fuel_tracking.services import stock_initial_sources as S

    if heures is None:
        return None, None, jours_periode
    vus = det.get("jours_vus")
    if vus is None:
        cle = next((k for k, _, lib in S.TM_SOURCES if lib == e.get("tm_source")), None)
        if cle is None:
            return None, None, jours_periode
        vus = e.get(f"{cle}_jours") or jours_periode          # relevé de terrain : période entière
    if not vus or not jours_periode:
        return heures, vus, jours_periode
    vus = min(vus, jours_periode)
    return round(heures * jours_periode / vus, 3), vus, jours_periode


def _valeurs(r: dict, end: date | None = None) -> dict:
    """Une ligne enrichie de Suivi Conso Fuel → ce que le Contrôle CPH en montre. Mêmes lectures que l'écran (`valeursSite`) : la conso, la
    théorique, les heures et le CPH affichés d'un côté ; de l'autre, les deux termes de l'écart (conso hors régularisation d'un mois déjà
    envoyé, théorique ramenée à tous les jours)."""
    av, rv, e, mu, si, sf, cph = (r.get(k) or {} for k in ("analyse_variation", "ravitaillement", "estimation_theorique", "moteur", "stock_initial_sources",
                                                           "stock_final_sources", "cph"))
    unique = bool(r.get("moteur"))
    theo, conso = av.get("conso_theorique_retenue_l"), av.get("variation_l")
    det, regul = mu.get("theorique_detail") or {}, None
    if unique:
        from fuel_tracking.services.moteur_unique import theo_comparee

        theo_c = theo_comparee(mu)
        conso_c = mu["conso_comparee_l"] if mu.get("conso_comparee_l") is not None else conso
        ecart = mu.get("ecart_l") if mu.get("mesurable") else None
        if mu.get("conso_l") is not None and mu.get("conso_comparee_l") is not None:
            regul = round(mu["conso_l"] - mu["conso_comparee_l"], 3) or None
        debut = si.get("date") if mu.get("type") == "ANALYSE" else (r.get("periode") or {}).get("debut")      # période libre : du relevé de départ à la fin
        jours = None
        if end is not None and debut:
            debut = debut if isinstance(debut, date) else date.fromisoformat(str(debut)[:10])
            jours = (end - debut).days + (0 if mu.get("type") == "ANALYSE" else 1)
        jours = jours or det.get("jours")
    else:
        theo_c, conso_c = theo, conso
        ecart = None if theo is None or conso is None else round(conso - theo, 3)
        jours = e.get("tm_jours_periode")
    heures, source = e.get("tm_retenu_h"), e.get("tm_source")
    h_cmp, vus, jours = _heures_ramenees(e, det, heures, jours)
    if heures is None:
        heures, source = cph.get("runtime_h"), source or cph.get("runtime_source")
    eydon, carte = rv.get("eydon_l"), rv.get("carte_total_l")
    return {
        "retenue_l": conso, "motif": av.get("variation_motif"), "conso_comparee_l": conso_c, "regularisation_l": regul,
        "theorique_l": theo, "theorique_motif": av.get("conso_theorique_motif"), "theorique_comparee_l": theo_c, "ecart_l": ecart,
        "heures_h": heures, "heures_source": source, "heures_comparees_h": h_cmp, "jours_vus": vus, "jours": jours,
        "cph_l_h": e.get("cph_l_h") if e.get("cph_l_h") is not None else cph.get("cph_l_h"),
        "stock_initial_l": si.get("retenue_l"), "stock_final_l": sf.get("retenue_l"), "stock_initial_statut": si.get("statut"), "stock_final_statut": sf.get("statut"),
        "livraisons_l": None if rv.get("source") != "ENOC" or (eydon is None and carte is None) else (eydon or 0) + (carte or 0),
        "rajouts_l": rv.get("ajout_l"), "retraits_l": rv.get("retrait_l"), "vols_l": rv.get("vole_retenu_l"), "vidanges_l": rv.get("vidange_retenu_l"),
        "enoc": rv.get("source") == "ENOC", "boost": bool(r.get("boost")),
        # à partir de décembre 2026 : statut des bilans terrain, ou lecture « dans / hors seuil » d'une période libre ; avant : règle du lot R1
        "type": mu.get("type"), "certification_unique": av.get("certification") if unique else None, "certification": None if unique else av.get("certification"),
        "non_certifiable": mu.get("non_certifiable"), "estimee": bool(mu.get("conso_estimee")), "borne_estimee": bool(mu.get("borne_estimee")),
        "borne_estimee_motif": mu.get("borne_estimee_motif"), "motif_moteur": mu.get("motif"),
    }


class Valeurs(dict):
    """Valeurs par site ; `en_attente` : sites dont un relevé ENOC est encore lu en tâche de fond (chiffres pas encore définitifs)."""

    en_attente = 0


def _lancer_lectures(rows: list[dict], end: date) -> int:
    """Comme l'écran Suivi Conso Fuel : les relevés pas encore lus le sont en tâche de fond, jamais pendant l'affichage. Renvoie le nombre de
    sites en attente. À partir de décembre 2026, les chiffres viennent du moteur unique : rien à attendre."""
    from fuel_tracking.services import ge_info as G
    from fuel_tracking.services import moteur_unique as MU
    from fuel_tracking.services import stock_initial_sources as S

    if G.is_stale(G.cached()):
        G.request_refresh()
    if MU.concerne(end):
        return 0
    manque = S.missing_pairs(S.row_pairs(rows))
    if manque:
        try:
            from fuel_tracking.tasks import warm_stock_initial_sources

            new = S.claim_pairs(manque)
            for i in range(0, len(new), S.WARM_CHUNK):
                warm_stock_initial_sources.delay([[s, d.isoformat()] for s, d in new[i:i + S.WARM_CHUNK]])
        except Exception:  # noqa: BLE001 — pas de file Celery : les chiffres connus sont affichés, l'écran dit ce qui manque
            logger.warning("[cph] lecture des relevés ENOC non lancée", exc_info=True)
    return len({s for s, _ in manque})


def _calculer(start: date, end: date) -> dict[str, dict]:
    from fuel_tracking.services import stock_initial_sources as S
    from fuel_tracking.views_comparison import _cached_build

    lignes = _cached_build(start, end, {"date_debut": start.isoformat(), "date_fin": end.isoformat()})["rows"]
    attente = _lancer_lectures(lignes, end)
    out = Valeurs({str(r["site_id"]).upper(): _valeurs(r, end) for r in S.enriched_copy(lignes) if r.get("site_id")})
    out.en_attente = attente
    return out


def retenues(start: date, end: date) -> dict[str, dict]:
    """site (majuscules) → valeurs de Suivi Conso Fuel sur la période, en cache 10 min tant que les données de cet écran ne changent pas
    (même clé que ses totaux) ; quelques secondes seulement tant que des relevés sont encore lus."""
    import hashlib

    from django.core.cache import cache
    from fuel_tracking.models import FuelImportBatch
    from fuel_tracking.services import ge_info as G
    from fuel_tracking.views_comparison import _data_version, _vchaine

    base = FuelImportBatch.objects.filter(source_type="BASE_GE").order_by("-received_at").values_list("pk", flat=True).first()
    cle = CACHE + hashlib.sha1(repr((str(start), str(end), _data_version(), base, (G.cached() or {}).get("lu_le"), _vchaine(end))).encode()).hexdigest()
    try:
        hit = cache.get(cle)
    except Exception:  # noqa: BLE001 — cache en panne : calcul direct
        hit = None
    if hit is not None:
        out = Valeurs(hit["sites"])
        out.en_attente = hit["en_attente"]
        return out
    out = _calculer(start, end)
    try:
        cache.set(cle, {"sites": dict(out), "en_attente": out.en_attente}, ATTENTE_TTL if out.en_attente else CACHE_TTL)
    except Exception:  # noqa: BLE001
        pass
    return out


def _l(v) -> str:
    return f"{float(v):,.0f} L".replace(",", " ")


def _phrase(libelle: str | None, motif: str | None) -> str:
    """« Libellé : motif », sans répéter deux fois la même chose."""
    x = [m for m in (libelle, motif) if m]
    return x[0] if len(x) == 2 and x[0].casefold() == x[1].casefold() else " : ".join(x)


def rapprochement(row: dict, v: dict | None, start: date, end: date) -> dict:
    """Rapprochement d'un site sur sa ligne de Suivi Conso Fuel (mêmes clés que cph_engine.reconcile, complétées). `conso_stock_l` et
    `conso_theorique_l` sont les chiffres affichés par cet écran ; `conso_comparee_l` et `theorique_comparee_l`, les deux termes de l'écart."""
    from fuel_tracking.services import cph_engine as E

    connu, v = v is not None, v or {}
    th, conso, th_c, conso_c = (_d(v.get(k)) for k in ("theorique_l", "retenue_l", "theorique_comparee_l", "conso_comparee_l"))
    ecart = _d(v.get("ecart_l"))
    rec = {"observation_start": start, "observation_end": end,
           **{k: _d(v.get(k)) for k in ("stock_initial_l", "stock_final_l", "livraisons_l", "rajouts_l", "retraits_l", "vols_l", "vidanges_l",
                                        "heures_h", "heures_comparees_h", "cph_l_h", "regularisation_l")},
           "stock_initial_statut": v.get("stock_initial_statut"), "stock_final_statut": v.get("stock_final_statut"),
           "observation_status": "Suivi Conso Fuel", "import_file": None,
           "livraisons_statut": None if not connu else E.LIVRAISONS_ENOC_RACCORDEES if v.get("enoc") else E.LIVRAISONS_ENOC_A_CONTROLER,
           "conso_theorique_l": th, "theorique_motif": v.get("theorique_motif") if th is None else None, "theorique_comparee_l": th_c,
           "conso_stock_l": conso, "conso_motif": v.get("motif") if conso is None else None, "conso_comparee_l": conso_c,
           "conso_estimee": bool(v.get("estimee")), "borne_estimee": bool(v.get("borne_estimee")),
           "jours_conso_calculee": v.get("jours_vus"), "jours_observation": v.get("jours") or (end - start).days + 1,
           "heures_source": v.get("heures_source"), "ecart_l": None, "ecart_pct": None, "statut_ancien": None, "source_comparaison": SOURCE_RETENUE}
    sans = lambda statut, motif, **k: {**rec, **k, "statut": statut, "motifs": [motif]}  # noqa: E731
    if not connu:
        return sans(E.R_DONNEES_INCOMPLETES, "site absent de Suivi Conso Fuel sur cette période", hors_suivi=True)
    if v.get("boost"):
        return sans(E.R_DONNEES_INCOMPLETES, "site boosté (GE mobile) : suivi à part dans Suivi Conso Fuel, hors de ce contrôle", hors_suivi=True)
    cu, cert = v.get("certification_unique"), v.get("certification") or {}
    rec["certification"] = cu if cu is not None else cert or None
    notes = []
    if ecart is not None:
        rec["ecart_l"] = ecart
        if th_c:
            rec["ecart_pct"] = Decimal("100") * ecart / th_c
        else:
            notes.append("conso théorique = 0 L : écart % non calculable")
        if th is None:
            notes.append(f"conso attendue n.d. dans Suivi Conso Fuel ({v.get('theorique_motif') or 'heures de marche ou CPH absents'}) : écart calculé sur {_l(th_c or 0)}")
    verdicts = {"CERTIFIE": E.R_CERTIFIE, "NON_CERTIFIE": E.R_NON_CERTIFIE}
    if cu is None:                              # novembre 2026 et avant : certification du lot R1, celle de la ligne de Suivi Conso
        statut = verdicts.get(cert.get("statut"))
        if statut:
            return {**rec, "statut": statut, "motifs": [m for m in (cert.get("motif"), *notes) if m]}
    elif v.get("type") == "ANALYSE":            # période libre : même lecture que Suivi Conso Fuel, jamais « certifié »
        if ecart is not None:
            from fuel_tracking.services.moteur_unique import seuil_unique

            rec["certification_unique_calculee"] = True
            if v.get("non_certifiable"):
                return {**rec, "statut": E.R_DONNEES_INCOMPLETES, "motifs": [f"non certifiable : {v['non_certifiable']}", *notes]}
            seuil = seuil_unique(th_c)
            dans = abs(float(ecart)) <= seuil
            return {**rec, "statut": E.R_CERTIFIE if dans else E.R_NON_CERTIFIE, "motifs": notes if dans else [f"écart {_l(abs(ecart))} > seuil {_l(seuil)}", *notes]}
    else:                                       # mois entier : le statut des bilans terrain, même quand l'écart du mois n'est pas mesurable
        statut = verdicts.get(cu.get("statut"))
        rec["bilan_terrain"] = True
        if ecart is not None:
            rec["certification_unique_calculee"] = True
        if statut or ecart is not None:
            motifs = [] if statut == E.R_CERTIFIE else [_phrase(cu.get("libelle") or "non certifiable", v.get("non_certifiable") or cu.get("motif") or "voir les bilans terrain")]
            return {**rec, "statut": statut or E.R_DONNEES_INCOMPLETES, "motifs": [*motifs, *notes]}
    # Aucun verdict : même ordre de causes que la liste « Priorités données » de Suivi Conso Fuel
    if conso is None:
        return sans(E.R_DONNEES_INCOMPLETES, f"conso réelle n.d. dans Suivi Conso Fuel : {v.get('motif') or v.get('motif_moteur') or 'stock ou mouvement absent'}")
    if v.get("estimee") or v.get("borne_estimee"):          # P1-14, C8.4 : borne ou conso estimée, rien n'est mesuré
        return sans(E.R_DONNEES_INCOMPLETES, f"conso estimée ({_l(conso)}), écart non mesurable : {v.get('borne_estimee_motif') or v.get('motif_moteur') or 'aucun relevé réel de fin'}")
    if th_c is None:
        return sans(E.R_CPH_NON_CALCULE, f"conso théorique n.d. dans Suivi Conso Fuel : {v.get('theorique_motif') or 'heures de marche ou CPH absents'}")
    return sans(E.R_DONNEES_INCOMPLETES, f"écart non calculable dans Suivi Conso Fuel : {v.get('motif_moteur') or (rec['certification'] or {}).get('motif') or 'motif non précisé'}")


def appliquer(rows: list[dict], start: date, end: date, valeurs: dict[str, dict] | None = None) -> dict:
    """Met dans chaque site avec GE les valeurs de Suivi Conso Fuel ; renvoie la source utilisée. Si cet écran n'est pas lisible, le
    rapprochement du moteur CPH est gardé, avec la raison."""
    from fuel_tracking.services import cph_engine as E

    if valeurs is None:
        try:
            valeurs = retenues(start, end)
            motif = None if valeurs else "Suivi Conso Fuel n'a aucun site sur cette période : comparaison au bilan de stock du Contrôle CPH"
        except Exception:  # noqa: BLE001 — jamais bloquant : l'écran garde l'ancien rapprochement et le dit
            logger.warning("[cph] Suivi Conso illisible pour %s→%s", start, end, exc_info=True)
            valeurs, motif = {}, "Suivi Conso Fuel indisponible : comparaison au bilan de stock du Contrôle CPH"
        if motif:
            return {"source": SOURCE_STOCK_CPH, "libelle": LIBELLES[SOURCE_STOCK_CPH], "motif": motif}
    for r in rows:
        if r.get("perimetre", E.PERIMETRE_GE) != E.PERIMETRE_GE:
            continue
        rec = rapprochement(r, valeurs.get(r["site_id"].upper()), start, end)
        r["rapprochement"], r["reconciliations"] = rec, [rec]
        r["rapprochement_statut"] = rec["statut"]
        r["statut_rapprochement_calcul"] = E.rapprochement_calc_status(rec)
    unique = any((v or {}).get("certification_unique") and v.get("type") != "ANALYSE" for v in valeurs.values())
    return {"source": SOURCE_RETENUE, "libelle": LIBELLES[SOURCE_RETENUE] + (f" ; certification : {REGLE_UNIQUE}" if unique else ""), "motif": None, "bilans_terrain": unique,
            "sources_en_attente": getattr(valeurs, "en_attente", 0)}

"""Entrées du moteur de validation v1.2 (S0) lues depuis les sources EnerTrack — LECTURE SEULE.

  - relevés de stock : ENOC « relevé de gardien » (MongoDB fuel_level_readings), niveaux avant / après des refuelings ENOC
    (copie locale FuelEnocQualifiedMovement), fichiers des sociétés de gardiennage (Loliforce / SCSS), niveau Fuel Sensor
    journalier (VW_FUEL_REPORT, copie locale) avec sa fiabilité (R-12) ;
  - mouvements : tickets ENOC qualifiés (Carte Total / Truck = LIVRAISON, Ponction = AJOUT au destinataire et RETRAIT à la
    source), vols et vidanges déclarés (FuelMovement THEFT / DRAIN) ;
  - heures et charge : faits journaliers Snowflake (GENSET_REPORT, redresseurs) ; compteurs terrain des relevés ;
  - GE : type (Base GE → fichier de clôture), PRP et courbe CPH de GENSET DB (ge_info).

Aucune valeur n'est inventée ni complétée : une donnée absente reste absente et le moteur le signale. Les points ouverts de la
spécification (§16) sont signalés TODO_SPEC, jamais tranchés ici.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from fuel_tracking.services import validation_v12 as V

logger = logging.getLogger(__name__)

CLOSED = {"done", "closed", "completed", "termine", "terminé", "cloture", "clôturé"}
TODO_METHODE_ENOC = ("Spec §16.2 : ENOC ne distingue pas un relevé mesuré d'un stock calculé ; relevé ENOC en litres sans hauteur "
                     "classé RELEVE_LITRES (seul DQ-02 peut détecter un stock recopié).")
ENERGY_DESK_ESTIMATE = "ESTIMATION_ENERGY_DESK_RESERVE"
CM_RESERVE_MODES = ("CM_CONVERTI_CUVE_GEOMETRIQUE_RESERVE", "CM_CONVERTI_CUVE_PROPOSEE_RESERVE")
TODO_VOLS = "Spec §16.1 : registre des vols non arrêté ; vols / vidanges = mouvements ENOC THEFT / DRAIN déclarés, non rejetés."


def _f(v):
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def _naive(t):
    from django.utils import timezone

    if t is None:
        return None
    return timezone.localtime(t).replace(tzinfo=None) if timezone.is_aware(t) else t


def window_bounds(first: date, last: date, p: dict) -> tuple[date, date]:
    return first + timedelta(days=int(p["PARAM_START_WINDOW"][0])), last + timedelta(days=int(p["PARAM_END_WINDOW"][1]))


# ── Relevés ──────────────────────────────────────────────────────────────────────────────────────────────────────────
def guard_readings(sites: set[str], lo: date, hi: date) -> tuple[dict, str | None]:
    """site → [relevé] ENOC gardien sur [lo ; hi] (tous les relevés, pas seulement le dernier du jour)."""
    from django.conf import settings

    from fuel_tracking.services import stock_initial_sources as S
    from fuel_tracking.services.enoc_mongo_service import _connect

    if not sites:
        return {}, None
    try:
        client = _connect()
    except Exception as e:  # noqa: BLE001 — ENOC injoignable : aucun relevé gardien, message affiché
        logger.warning("ENOC injoignable (validation v1.2) : %s", type(e).__name__)
        return {}, "ENOC injoignable : relevés de gardien non lus."
    out: dict = {}
    try:
        db = client[settings.ENOC_MONGO_DB_NAME]
        hi1 = hi + timedelta(days=1)
        crit = {"site_id": {"$in": sorted(sites)}, "$or": [
            {"date_releve": {"$gte": lo.isoformat(), "$lt": hi1.isoformat()}},
            {"date_releve": {"$gte": datetime.combine(lo, datetime.min.time()), "$lt": datetime.combine(hi1, datetime.min.time())}},
        ]}
        for doc in db.fuel_level_readings.find(crit):
            day = S._enoc_day(doc.get("date_releve"))
            if day is None or not lo <= day <= hi:
                continue
            tanks = doc.get("tanks") or []
            litres, cms, defaut = [], [], False
            for t in tanks:
                lit, cm = S._num(t.get("level_liters")), S._num(t.get("level_cm"))
                if lit == 0 and cm is None:
                    defaut = True   # 0 L sans hauteur = valeur par défaut de l'import ENOC
                    continue
                litres.append(lit)
                cms.append(cm)
            if defaut and not litres:
                continue
            v = S._parse_guard_doc(doc)
            heure = v.get("heure")
            ts = datetime.fromisoformat(heure) if heure else datetime.combine(day, datetime.min.time())
            ref = f"ENOC-GARDIEN-{doc.get('_id')}"
            if not litres or any(x is None for x in litres):
                out.setdefault(doc.get("site_id"), []).append({
                    "reading_id": ref, "ts": ts, "methode": "INCONNU", "litres_declares": None, "role": "GARDIEN",
                    "source_system": "ENOC", "compteur": v.get("compteur")})
                continue
            methode = "RELEVE_CM" if cms and all(c is not None for c in cms) else "RELEVE_LITRES"
            out.setdefault(doc.get("site_id"), []).append({
                "reading_id": ref, "ts": ts, "methode": methode, "litres_declares": round(sum(litres), 3),
                "hauteurs_cm_source": cms, "role": "GARDIEN", "source_system": "ENOC", "compteur": v.get("compteur"),
                "heure_connue": bool(heure)})
        err = None
    except Exception as e:  # noqa: BLE001
        logger.warning("Lecture ENOC fuel_level_readings impossible (validation v1.2) : %s", type(e).__name__)
        out, err = {}, "ENOC : relevés de gardien non lus (erreur de lecture)."
    finally:
        client.close()
    return out, err


def refuel_level_readings(sites: set[str], lo: date, hi: date) -> dict:
    """site → [relevé] niveaux avant / après mesurés des refuelings ENOC (jamais « avant + quantité »)."""
    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ
    from fuel_tracking.services import stock_initial_sources as S

    movs = list(_qualified(sites, lo - timedelta(days=1), hi + timedelta(days=1), S.REFUEL_FAMILIES)
                .values("id", "site_id_resolved", "enoc_reference", "type_family", "raw_status", "requested_at", "actual_operation_at",
                        "planned_at", "approved_at", "tank_level_before_l", "tank_level_before_cm", "tank_level_after_l",
                        "tank_level_after_cm", "actual_quantity_l", "approved_quantity_l", "generator_hourmeter_before_h",
                        "generator_hourmeter_after_h", "field_sources", "comment"))
    by = {m["id"]: m for m in movs}
    out: dict = {}
    for (site, day), lst in S.refuel_readings(movs).items():
        if not lo <= day <= hi:
            continue
        for x in lst:
            if x.get("type") not in ("avant", "apres", "apres_estime") or x.get("litres") is None:
                continue
            if x["type"] == "avant" and not x.get("cloture") and x.get("approuve_l") is None:
                continue   # demande non clôturée sans quantité approuvée : niveau déclaré, pas une mesure (règle du 10/12/2026)
            m = by.get(x.get("mouvement")) or {}
            cm = m.get("tank_level_before_cm") if x["type"] == "avant" else m.get("tank_level_after_cm")
            methode = "CALCULE" if x["type"] == "apres_estime" else ("RELEVE_CM" if cm is not None else "RELEVE_LITRES")
            out.setdefault(site, []).append({
                "reading_id": f"ENOC-{x.get('ref')}-{x['type'].upper()}", "ts": datetime.fromisoformat(x["heure"]), "methode": methode,
                "litres_declares": x["litres"], "role": "TECHNICIEN", "source_system": "ENOC", "compteur": x.get("compteur")})
    return out


def guard_file_level_readings(sites: set[str], lo: date, hi: date) -> dict:
    """site → [relevé] des fichiers Loliforce / SCSS importés (par cuve ; estimations Energy Desk = CALCULE)."""
    from fuel_tracking.models import FuelStockObservation as Obs

    out: dict = {}
    qs = (Obs.objects.filter(source_type__in=("LOLIFORCE", "SCSS"), site_id__in=sites, observation_datetime__date__gte=lo,
                             observation_datetime__date__lte=hi)
          .exclude(validation_status="REJECTED")
          .values("id", "site_id", "observation_datetime", "level_liters", "estimated_liters", "estimation_mode", "level_cm", "hour_meter",
                  "source_type", "source_reference"))
    grouped: dict = {}
    for o in qs:
        grouped.setdefault((o["site_id"], _naive(o["observation_datetime"]), o["source_type"]), []).append(o)
    for (site, ts, src), obs in grouped.items():
        base = {"reading_id": f"{src}-{obs[0]['id']}", "ts": ts, "role": "GARDIEN", "source_system": src,
                "compteur": next((float(o["hour_meter"]) for o in obs if o["hour_meter"] is not None), None)}
        if any(o["estimation_mode"] == ENERGY_DESK_ESTIMATE for o in obs):
            out.setdefault(site, []).append({**base, "methode": "CALCULE", "litres_declares": None})   # estimation, pas une mesure
            continue
        litres, reserve = [], False
        for o in obs:
            if o["level_liters"] is not None:
                litres.append(float(o["level_liters"]))
            elif o["level_cm"] is not None and o["estimated_liters"] is not None and o["estimation_mode"] in CM_RESERVE_MODES:
                # hauteur MESURÉE en cm, convertie par EnerTrack (R-06) sur une cuve proposée / géométrique non encore validée
                litres.append(float(o["estimated_liters"]))
                reserve = True
            else:
                litres = None
                break
        if litres is None:
            out.setdefault(site, []).append({**base, "methode": "RELEVE_CM", "hauteur_cm": None, "litres_declares": None,
                                             "conversion_impossible": True})
            continue
        methode = "RELEVE_CM" if all(o["level_cm"] is not None for o in obs) else "RELEVE_LITRES"
        out.setdefault(site, []).append({**base, "methode": methode, "litres_declares": round(sum(litres), 3), "conversion_reserve": reserve})
    return out


def sensor_readings(sites: set[str], lo: date, hi: date, facts: dict, manual: dict, caps: dict, p: dict, fetch: bool = True,
                    month: date | None = None) -> tuple[dict, str | None]:
    """site → [relevé SONDE] : dernier niveau valide du jour (VW_FUEL_REPORT), fiable selon R-12 :
    (a) mesure du jour ; (b)(c) fiabilité Fuel Sensor sur 30 j ≥ seuil (statut OK, couverture, pas de pic ni de saut sans
    remplissage) ; (d) concordance avec le dernier relevé manuel des 30 jours précédents à max(ABS ; REL × capacité) près."""
    from fuel_tracking.services import stock_initial_sources as S

    pairs = {(s, d) for s in sites for d, v in (facts.get(s) or {}).items() if lo <= d <= hi and v.get("fms_level_l") is not None}
    fiab, err = S._fms_reliabilities(pairs, fetch) if pairs else ({}, None)
    seuil = S.fms_seuil_auto_pct()
    out: dict = {}
    for s, d in sorted(pairs):
        lvl = facts[s][d]["fms_level_l"]
        f = fiab.get((s, d)) or {}
        pct = f.get("fiabilite_pct")
        ok, motif, sans_concordance = True, None, False
        if pct is None or pct < seuil:
            ok, motif = False, f"fiabilité Fuel Sensor {pct if pct is not None else 'n.d.'} % < {seuil:g} % (critères b, c)"
        else:
            ts = datetime.combine(d, datetime.max.time()).replace(microsecond=0)
            prev = [r for r in manual.get(s, []) if ts - timedelta(days=30) <= r["ts"] <= ts and r.get("litres_declares") is not None
                    and r["methode"] in ("RELEVE_CM", "RELEVE_LITRES")]
            if not prev and V.derogation(month, p):
                sans_concordance, motif = True, ("(d) non vérifiable : aucun relevé manuel des 30 derniers jours — sonde admise "
                                                 "par dérogation du mois, confiance ≤ B")
            elif not prev:
                ok, motif = False, "(d) aucun relevé manuel des 30 derniers jours pour vérifier la concordance"
            else:
                last = max(prev, key=lambda r: r["ts"])
                tol = max(p["PARAM_SENSOR_AGREE_ABS_L"], p["PARAM_SENSOR_AGREE_REL_CAP"] * (caps.get(s) or 0))
                if abs(float(last["litres_declares"]) - lvl) > tol:
                    ok, motif = False, (f"(d) écart {abs(float(last['litres_declares']) - lvl):.0f} L avec le relevé manuel du "
                                        f"{last['ts']:%d/%m} (> {tol:.0f} L)")
        out.setdefault(s, []).append({
            "reading_id": f"FMS-{s}-{d.isoformat()}", "ts": datetime.combine(d, datetime.max.time()).replace(microsecond=0),
            "methode": "SONDE", "litres_declares": lvl, "role": "SONDE", "source_system": "SNOWFLAKE", "sonde_fiable": ok,
            "sonde_sans_concordance": sans_concordance,
            "sonde_motif": motif, "fiabilite_pct": pct})
    return out, err


# ── Faits journaliers (heures, charge, niveau Fuel Sensor) ─────────────────────────────────────────────────────────────
def daily_facts(sites: set[str], lo: date, hi: date) -> dict:
    """site → jour → {index_h, dg_on_h, kwh, rect_h, rect_slots, fms_level_l}. Plusieurs DATA_ID contradictoires : None."""
    from fuel_tracking.models import FuelSiteDailyFacts as F

    acc: dict = {}
    for row in (F.objects.filter(site_id__in=sites, date__gte=lo, date__lte=hi)
                .values_list("site_id", "date", "dg_total_running_h", "dg_on_runtime_h", "dg_production_kwh", "rectifier_active_slots",
                             "rectifier_slots", "fms_level_l", "ge5_median_kw")):
        sid, d, *vals = row
        cur = acc.setdefault(sid, {}).setdefault(d, [set() for _ in vals])
        for i, v in enumerate(vals):
            if v is not None:
                cur[i].add(float(v))
    out: dict = {}
    for sid, days in acc.items():
        for d, sets in days.items():
            one = [next(iter(x)) if len(x) == 1 else None for x in sets]
            idx, dg, kwh, ract, rslots, lvl, ge5 = one
            out.setdefault(sid, {})[d] = {
                "index_h": idx, "dg_on_h": dg if dg is not None and 0 <= dg <= 24 else None, "kwh": kwh,
                "rect_h": ract * 5 / 60 if ract is not None else None, "rect_slots": rslots, "fms_level_l": lvl,
                "ge5_median_kw": ge5}
    return out


def panel_frozen(sites: set[str], lo: date, hi: date) -> dict:
    """(site, jour) → True si l'index panel du jour est une recopie (aucune mesure panel ce jour-là, décision du 04/12)."""
    from fuel_tracking.services import stock_initial_sources as S

    pairs = {(s, lo + timedelta(days=i)) for s in sites for i in range((hi - lo).days + 1)}
    return {k: bool(v.get("index_fige")) for k, v in S.panel_freshness(pairs).items()}


# ── Mouvements ───────────────────────────────────────────────────────────────────────────────────────────────────────
def _qualified(sites, lo: date, hi: date, families):
    from django.db.models import Q
    from django.utils import timezone

    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ

    a = timezone.make_aware(datetime.combine(lo, datetime.min.time()))
    b = timezone.make_aware(datetime.combine(hi + timedelta(days=1), datetime.min.time()))
    win = Q()
    for f in ("requested_at", "actual_operation_at", "planned_at", "approved_at", "closed_at"):
        win |= Q(**{f"{f}__gte": a, f"{f}__lt": b})
    site_q = Q(site_id_resolved__in=sites) | Q(ponction_source_site_resolved__in=sites)
    return EQ.objects.filter(win, site_q, type_family__in=families)


def movements(sites: set[str], lo: date, hi: date) -> dict:
    """site → [mouvement] au format du moteur (R-14 à R-17). Statut : CLOTURE (opération enregistrée ou statut terminé),
    VALIDEE (approuvée non clôturée), autre (ignoré). Ponction : AJOUT au destinataire, RETRAIT à la source (même ticket)."""
    from fuel_tracking.models import FuelMovement
    from fuel_tracking.services import declarations_pertes_enoc as DP
    from fuel_tracking.services import stock_initial_sources as S

    out: dict = {}
    rows = _qualified(sites, lo, hi, (*S.REFUEL_FAMILIES, "PONCTION")).values(
        "id", "site_id_resolved", "ponction_source_site_resolved", "ponction_source_site_id", "enoc_reference", "type_family",
        "raw_status", "actual_operation_at", "closed_at", "planned_at", "approved_at", "actual_quantity_l", "approved_quantity_l",
        "tank_level_before_l", "tank_level_after_l", "tank_level_before_cm", "tank_level_after_cm")
    for m in rows:
        st = str(m["raw_status"] or "").lower()
        if st in S.REFUEL_REJECTED:
            continue
        t_op = _naive(m["actual_operation_at"])
        if t_op is not None or st in CLOSED:
            statut, ts = "CLOTURE", t_op or _naive(m["closed_at"])
        elif st in S.REFUEL_APPROVED:
            statut, ts = "VALIDEE", _naive(m["planned_at"] or m["approved_at"])
        else:
            continue
        if ts is None:
            continue
        base = {"ticket": m["enoc_reference"] or f"ENOC-{m['id']}", "ts": ts, "statut": statut, "qte_reelle_l": _f(m["actual_quantity_l"]),
                "qte_approuvee_l": _f(m["approved_quantity_l"]), "source_system": "ENOC"}
        if m["type_family"] == "PONCTION":
            src = m["ponction_source_site_resolved"]
            dst = m["site_id_resolved"]
            if dst:
                out.setdefault(dst, []).append({**base, "movement_id": f"{m['id']}:IN", "type": "AJOUT", "site_id": dst,
                                                "site_contrepartie_id": src, "apparie": bool(src)})
            if src:
                out.setdefault(src, []).append({**base, "movement_id": f"{m['id']}:OUT", "type": "RETRAIT", "site_id": src,
                                                "site_contrepartie_id": dst, "apparie": bool(dst)})
        elif m["site_id_resolved"]:
            out.setdefault(m["site_id_resolved"], []).append({
                **base, "movement_id": str(m["id"]), "type": "LIVRAISON", "site_id": m["site_id_resolved"],
                "niveau_avant_l": _f(m["tank_level_before_l"]), "niveau_apres_l": _f(m["tank_level_after_l"])})
    for fm in (DP.filtrer(FuelMovement.objects).filter(site_id__in=sites, movement_type__in=("THEFT", "DRAIN"), movement_datetime__date__gte=lo,
                                           movement_datetime__date__lte=hi)
               .exclude(status="REJECTED").values("id", "site_id", "movement_type", "movement_datetime", "quantity_l", "source_event_id",
                                                  "retained_in_stock")):
        decl = fm["source_event_id"].startswith(DP.PREFIXE)
        if fm["quantity_l"] is None or (decl and not fm["retained_in_stock"]):   # déclaration en double : comptée une seule fois
            continue
        out.setdefault(fm["site_id"], []).append({
            "movement_id": f"FM-{fm['id']}", "ticket": fm["source_event_id"], "type": "VOL" if fm["movement_type"] == "THEFT" else "PERTE",
            "ts": _naive(fm["movement_datetime"]), "statut": "CLOTURE", "qte_reelle_l": float(fm["quantity_l"]), "site_id": fm["site_id"],
            **({"mois_entier": True} if decl and fm["movement_type"] == "DRAIN" else {})})
    return out


# ── Référentiel ──────────────────────────────────────────────────────────────────────────────────────────────────────
def capacities(sites: set[str]) -> dict:
    from fuel_tracking.models import FuelTankMaster as T

    out: dict = {}
    for sid, cap in T.objects.filter(site_id__in=sites, active=True).exclude(validation_status="REJETEE").values_list("site_id", "capacity_l"):
        if cap is not None:
            out[sid] = out.get(sid, 0.0) + float(cap)
    return out


def grid_flags(sites: set[str]) -> dict:
    """site → True si raccordé au réseau ou statut inconnu (P2 interdite, HR-03), False si off-grid prouvé."""
    from fuel_tracking.models import FuelSiteInventory as INV
    from fuel_tracking.services.cph_engine import is_off_grid

    off = {s.upper(): is_off_grid(g) for s, g in INV.objects.filter(site_id__in=sites).values_list("site_id", "grid_supply")}
    return {s: off.get(s.upper()) is not True for s in sites}


def genset_models(sites: set[str]) -> dict:
    """site → {types, kva, courbes, source} (GENSET DB via ge_info)."""
    from fuel_tracking.services import ge_info as G

    try:
        info = G.sites_info(sites)
    except Exception:  # noqa: BLE001 — référentiel GE indisponible : modèle absent (CP-01), jamais inventé
        logger.exception("Référentiel GE non lu (validation v1.2)")
        return {}
    return {s: info.get(s.upper()) or {} for s in sites}


def _model(g: dict) -> tuple[dict | None, str | None]:
    types = [x for x in (g.get("type_ge") or "").split(" / ") if x]
    kva, crv = g.get("prp_kva") or [], g.get("courbes_cph") or []
    if len(types) > 1:
        return None, (f"plusieurs GE ({' / '.join(types)}) : heures Snowflake au niveau du site, non séparables par GE (§13.2) — "
                      "théorique non calculable")
    if not types or len(kva) != 1 or not crv or crv[0] is None:
        return {"modele": types[0] if types else None}, None
    a, b, c = crv[0]
    cph = lambda x: a * x * x + b * x + c  # noqa: E731
    return {"modele": types[0], "kva": kva[0], "kw": kva[0] * 0.8, "cos_phi": 0.8, "coef_a": a, "coef_b": b, "coef_c": c,
            "cph_50": round(cph(0.5), 4), "cph_75": round(cph(0.75), 4), "cph_100": round(cph(1.0), 4),
            "source": g.get("prp_source"), "points_derives_de_la_courbe": True}, None


def zones(sites: set[str]) -> dict:
    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ

    out = {}
    for s, z in EQ.objects.filter(site_id_resolved__in=sites).exclude(zone=None).values_list("site_id_resolved", "zone").distinct():
        out.setdefault(s, z)
    return out


def references(sites: set[str], first: date) -> tuple[dict, dict]:
    """(site → résultats M-1..M-3 du dernier run de chaque mois, site → stock de fin de mois publié en M-1 = run VERROUILLÉ)."""
    from fuel_tracking.models import FuelValidationRun, FuelValidationSiteResult

    refs: dict = {}
    sd: dict = {}
    m = first
    for k in range(3):
        m = (m - timedelta(days=1)).replace(day=1)
        run = FuelValidationRun.objects.filter(mois=m).order_by("-statut", "-ts").first()   # VERROUILLE avant BROUILLON
        if run is None:
            continue
        for r in FuelValidationSiteResult.objects.filter(run=run, site_id__in=sites):
            refs.setdefault(r.site_id, []).append({"mois": m.isoformat(), "statut": r.statut, "methode_reference": r.methode_reference,
                                                   "vs_l": r.vs_l, "jours": r.nb_jours_intervalle,
                                                   "valide": bool((r.detail or {}).get("valide"))})
            if k == 0 and run.statut == FuelValidationRun.Statut.VERROUILLE and r.stock_fin_mois_l is not None:
                sd[r.site_id] = r.stock_fin_mois_l
    return refs, sd


# ── Assemblage ───────────────────────────────────────────────────────────────────────────────────────────────────────
def _ser(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, dict):
        return {str(k): _ser(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [_ser(x) for x in v]
    return v


def build_inputs(month: date, sites: set[str] | None = None, p: dict | None = None, fetch: bool = True) -> tuple[dict, dict]:
    """(site → entrées du moteur, méta : erreurs de lecture, points ouverts). Entrées sérialisables (JSON) = instantané R-01."""
    from fuel_tracking.services.conso_comparison import perimeter_sites

    p = V.params(p)
    first = month.replace(day=1)
    last = V._last_day(first)
    lo, hi = window_bounds(first, last, p)
    perim = {s.upper() for s in perimeter_sites(first.strftime("%Y-%m"))}
    sites = {s.upper() for s in sites} & perim if sites else perim
    errors = []
    guards, err = guard_readings(sites, lo, hi)
    if err:
        errors.append(err)
    refuels = refuel_level_readings(sites, lo, hi)
    files = guard_file_level_readings(sites, lo, hi)
    facts = daily_facts(sites, lo - timedelta(days=1), hi)
    frozen = panel_frozen(sites, lo, hi)
    caps = capacities(sites)
    manual = {s: guards.get(s, []) + refuels.get(s, []) + files.get(s, []) for s in sites}
    sensors, err = sensor_readings(sites, lo, hi, facts, manual, caps, p, fetch, first)
    if err:
        errors.append(err)
    moves = movements(sites, lo - timedelta(days=1), hi)
    grid = grid_flags(sites)
    models_ = genset_models(sites)
    zs = zones(sites)
    refs, sd = references(sites, first)
    out = {}
    for s in sorted(sites):
        rel = sorted(manual.get(s, []) + sensors.get(s, []), key=lambda r: r["ts"])
        fl = [{"code": "TODO_SPEC", "message": TODO_METHODE_ENOC}] if any(r["methode"] == "RELEVE_LITRES" and r["source_system"] == "ENOC"
                                                                          for r in rel) else []
        model, impossible = _model(models_.get(s) or {})
        J = {d.isoformat(): {**v, "index_fige": frozen.get((s, d), False)} for d, v in (facts.get(s) or {}).items()}
        ge = {"genset_id": f"{s}-GE", "model": model, "grid_connected": grid.get(s, True), "journalier": J}
        if impossible:
            ge["theo_impossible"] = impossible
        out[s] = _ser({
            "site_id": s, "mois": first, "zone": zs.get(s) or "", "perimetre": {},
            "cuves": [{"tank_id": f"{s}-CUVES", "geometrie": "AUTRE", "capacite_l": caps.get(s), "releves": rel,
                       "note": "stock du site = somme des cuves (relevés ENOC / fichiers déjà sommés par site)"}],
            "mouvements": sorted(moves.get(s, []), key=lambda m: m["ts"]), "gensets": [ge],
            "references_m1": refs.get(s, []), "sd_publie_l": sd.get(s), "flags_entree": fl})
    return out, {"erreurs": errors, "points_ouverts": [TODO_METHODE_ENOC, TODO_VOLS,
                                                        "Spec §16.3 : pas de table de remise à zéro des compteurs GE (HR-02 sans exception).",
                                                        "Spec §16.4 / §16.5 : format ERP et prix de valorisation non arrêtés (valorisation_xof vide).",
                                                        "Spec §3.1 : cos φ par GE et date de mise en service absents du référentiel (0,8 ; vieillissement inactif).",
                                                        "Spec §3.1 / R-03 : attributs facturé / fuel géré / hub non historisés : périmètre = périmètre Suivi Carburant (18/11)."],
                 "fenetre": [lo.isoformat(), hi.isoformat()], "nb_sites": len(out),
                 "perimetre_ge": _bloc_ge(out)}   # lot R2 : « N calculés sur M sites avec GE », figé dans le run


def _bloc_ge(out) -> dict:
    from fuel_tracking.services.perimetre_ge import bloc

    return bloc(list(out), regle_ecran="Périmètre Suivi Carburant (inventaire Snowflake + clôture + Base GE)")


def parse_inputs(inp: dict) -> dict:
    """Entrées sérialisées → entrées du moteur (horodatages en datetime)."""
    def ts(x):
        return datetime.fromisoformat(x) if isinstance(x, str) else x
    inp = dict(inp)
    inp["cuves"] = [{**c, "releves": [{**r, "ts": ts(r["ts"])} for r in c.get("releves") or []]} for c in inp.get("cuves") or []]
    inp["mouvements"] = [{**m, "ts": ts(m["ts"])} for m in inp.get("mouvements") or []]
    return inp

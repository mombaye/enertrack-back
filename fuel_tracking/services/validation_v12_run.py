"""Run mensuel de validation (spec v1.2 §4 S0–S11) : paramètres, instantané, résultats, forçage, verrouillage, audit, export.

Écrit UNIQUEMENT dans les tables fuel_validation_* (résultats EnerTrack). Les données brutes ne sont jamais modifiées (R-50).
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import time
from datetime import date, datetime

from django.db import transaction
from django.utils import timezone

from fuel_tracking.services import validation_v12 as V
from fuel_tracking.services import validation_v12_inputs as I

FORCE_MOTIF_MIN = 20          # R-51
FORCE_PIECE_SEUIL_L = 200.0   # R-51 : pièce jointe obligatoire au-delà
FORCE_ROLES = {"admin", "manager"}   # rôle Energy Desk : pas de rôle dédié dans EnerTrack, rôles validateurs existants

FINANCE_FIELDS = ("site_id", "zone", "mois", "stock_debut_mois_l", "livraisons_l", "transferts_nets_l", "vols_l", "pertes_l", "conso_mois_l",
                  "stock_fin_mois_l", "statut", "finance_statut", "confiance", "methode_reference", "valorisation_xof", "source_stock",
                  "source_heures", "ecart_bouclage_l", "run_id", "param_version")


def _user(u) -> str:
    return (getattr(u, "username", None) or str(u or "")) if u else ""


def audit(user, action: str, objet: str, avant=None, apres=None) -> None:
    from fuel_tracking.models import FuelValidationAudit

    FuelValidationAudit.objects.create(utilisateur=_user(user), action=action, objet=objet, avant=avant, apres=apres)


# ── Paramètres (§2, R-54) ────────────────────────────────────────────────────────────────────────────────────────────
def current_params() -> dict:
    from fuel_tracking.models import FuelValidationParameter as P

    out = dict(V.DEFAULT_PARAMS)
    seen = set()
    for row in P.objects.order_by("code", "-valid_from", "-id"):
        if row.code in seen or row.code not in V.DEFAULT_PARAMS:
            continue
        seen.add(row.code)
        out[row.code] = row.valeur
    return out


def param_version(p: dict) -> str:
    return hashlib.sha256(json.dumps(p, sort_keys=True).encode()).hexdigest()[:12]


def set_param(code: str, valeur, user, commentaire: str = "") -> dict:
    from fuel_tracking.models import FuelValidationParameter as P

    if code not in V.DEFAULT_PARAMS:
        raise ValueError(f"Paramètre inconnu : {code}")
    ref = V.DEFAULT_PARAMS[code]
    if isinstance(ref, list) and all(isinstance(x, str) for x in ref):
        import re

        if not (isinstance(valeur, list) and all(isinstance(x, str) and re.fullmatch(r"\d{4}-\d{2}", x) for x in valeur)):
            raise ValueError(f"{code} : liste de mois AAAA-MM attendue")
    elif isinstance(ref, list):
        if not (isinstance(valeur, list) and len(valeur) == len(ref) and all(isinstance(x, (int, float)) for x in valeur)):
            raise ValueError(f"{code} : liste de {len(ref)} nombres attendue")
    elif isinstance(ref, str):
        valeur = str(valeur)
    elif not isinstance(valeur, (int, float)) or isinstance(valeur, bool):
        raise ValueError(f"{code} : nombre attendu")
    avant = current_params()[code]
    P.objects.create(code=code, valeur=valeur, unite=V.PARAM_UNITS.get(code, ""), changed_by=_user(user), commentaire=commentaire)
    audit(user, "PARAMETRE", code, {"valeur": avant}, {"valeur": valeur, "commentaire": commentaire})
    return {"code": code, "avant": avant, "apres": valeur}


# ── Run ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _snapshot_id(inputs: dict) -> str:
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, default=str).encode()).hexdigest()


def _row(res: dict, inp: dict) -> dict:
    g = (res.get("gensets") or [{}])[0] if res.get("gensets") else {}
    ts = lambda x: timezone.make_aware(datetime.fromisoformat(x)) if x else None  # noqa: E731
    return dict(
        mois=date.fromisoformat(res["mois"]), zone=inp.get("zone") or "", statut=res["statut"], statut_brut=res.get("statut_brut") or "",
        methode_reference=res.get("methode_reference") or "AUCUNE", sens_ecart=res.get("sens_ecart"), confiance=res.get("confiance"),
        reading_start_id=res.get("reading_start_id") or [], reading_end_id=res.get("reading_end_id") or [], ts_start=ts(res.get("ts_start")),
        ts_end=ts(res.get("ts_end")), nb_jours_intervalle=res.get("nb_jours_intervalle"),
        **{k: res.get(k) for k in ("stock_start_l", "stock_end_l", "livraisons_l", "ajouts_l", "retraits_l", "vols_l", "pertes_l", "vs_l",
                                   "heures_min", "heures_max", "tau", "cph_central", "cph_methode", "theo_basse_l", "theo_centrale_l",
                                   "theo_haute_l", "tolerance_l", "ecart_hors_bande_l", "conso_jour_l", "conso_mois_prorata_l",
                                   "conso_mois_l", "stock_debut_mois_l", "stock_fin_mois_l", "ecart_bouclage_l")},
        heures_sources_json=[x.get("heures") for x in res.get("gensets") or []], finance_statut=res.get("finance_statut") or "",
        force=bool(res.get("force")), force_par=res.get("force_par") or "", force_motif=res.get("force_motif") or "",
        force_piece=res.get("force_piece") or "", statut_avant_forcage=res.get("statut_avant_forcage") or "",
        detail={k: v for k, v in res.items() if k != "flags"} | {"heure_regle": (g.get("heures") or {}).get("regle")})


def _persist_flags(run, site_id: str, flags: list) -> None:
    from fuel_tracking.models import FuelValidationFlag as F

    F.objects.bulk_create([F(run=run, site_id=site_id, code=f["code"], gravite=f["gravite"], message=f["message"][:4000],
                             objet_ref=str(f.get("objet_ref") or "")[:200], action_attendue=f.get("action_attendue") or "",
                             role_cible=f.get("role_cible") or "") for f in flags])


def summary(results: list[dict], meta: dict, network: dict) -> dict:
    n = len(results)
    couverts = sum(1 for r in results if r.get("reading_start_id") and r.get("reading_end_id"))
    statuts, conf, vol_conf = {}, {}, {}
    for r in results:
        statuts[r["statut"]] = statuts.get(r["statut"], 0) + 1
        c = r.get("confiance") or "n.d."
        conf[c] = conf.get(c, 0) + 1
        vol_conf[c] = round(vol_conf.get(c, 0) + (r.get("conso_mois_l") or 0), 1)
    return {"nb_sites": n, "couverture": {"sites_debut_et_fin": couverts, "pct": round(100 * couverts / n, 1) if n else None},
            "statuts": statuts, "confiances": conf, "volume_par_confiance_l": vol_conf,
            "sites_valides_stock_calcule": sum(1 for r in results if r.get("valide") and "CALCULE" in ((r.get("source_stock") or {}).get("methodes") or [])),
            "bouclage_finance_ok": sum(1 for r in results if r.get("conso_mois_l") is not None and r.get("stock_fin_mois_l") is not None),
            "reseau_ponctions": network,
            # Lot R1 : règle unique du module Fuel, à côté du statut v1.2 (migration § 1.4)
            "certification": _cert_summary(results), **meta}


def _cert_summary(results: list[dict]) -> dict:
    cs = [r["certification"] for r in results if r.get("certification")]
    out = {k: sum(1 for c in cs if c["statut"] == k) for k in ("CERTIFIE", "NON_CERTIFIE", "NON_CALCULABLE")}
    out["regle_version"] = cs[0]["regle_version"] if cs else None
    out["changent_de_statut"] = sum(1 for r in results if r.get("certification")
                                    and (r["statut"] == V.CONFORME) != (r["certification"]["statut"] == "CERTIFIE"))
    return out


def network(inputs: dict) -> dict:
    seen, moves = set(), []
    for inp in inputs.values():
        for m in inp.get("mouvements") or []:
            if m.get("type") in ("AJOUT", "RETRAIT") and m.get("statut") == "CLOTURE" and m["movement_id"] not in seen:
                seen.add(m["movement_id"])
                moves.append(m)
    return V.network_indicator(moves)


def run_month(month: date, user=None, sites=None, fetch: bool = True) -> "FuelValidationRun":  # noqa: F821
    """S0–S10 pour un mois : lit les entrées (instantané), évalue chaque site, enregistre run + résultats + drapeaux."""
    from fuel_tracking.models import FuelValidationRun, FuelValidationSiteResult

    t0 = time.monotonic()
    p = current_params()
    inputs, meta = I.build_inputs(month, sites, p, fetch)
    results = {s: V.evaluate_site(I.parse_inputs(inp), p) for s, inp in inputs.items()}
    with transaction.atomic():
        run = FuelValidationRun.objects.create(mois=month.replace(day=1), lance_par=_user(user), param_version=param_version(p), params=p,
                                               data_snapshot_id=_snapshot_id(inputs))
        FuelValidationSiteResult.objects.bulk_create([FuelValidationSiteResult(run=run, site_id=s, entrees=inputs[s], **_row(r, inputs[s]))
                                                      for s, r in results.items()], batch_size=200)
        for s, r in results.items():
            _persist_flags(run, s, r["flags"])
        run.duree_s = round(time.monotonic() - t0, 1)
        run.resume = summary(list(results.values()), meta, network(inputs))
        run.save(update_fields=["duree_s", "resume"])
        audit(user, "RUN", f"run {run.pk} {month:%Y-%m}", None, {"param_version": run.param_version, "snapshot": run.data_snapshot_id,
                                                                 "nb_sites": len(results), "duree_s": run.duree_s})
    return run


def replay(run) -> dict:
    """R-01 / T25 : recalcule chaque site depuis l'instantané et les paramètres du run ; liste les sites qui diffèrent."""
    diff = []
    for r in run.resultats.all():
        inp = I.parse_inputs(r.entrees)
        if r.force:
            inp["force"] = {"statut": V.CONFORME, "par": r.force_par, "motif": r.force_motif, "piece": r.force_piece}
        res = V.evaluate_site(inp, run.params)
        if (res["statut"], res.get("vs_l"), res.get("conso_mois_l")) != (r.statut, r.vs_l, r.conso_mois_l):
            diff.append(r.site_id)
    return {"run_id": run.pk, "sites": run.resultats.count(), "differents": diff}


# ── Forçage et verrouillage (R-51, R-53) ─────────────────────────────────────────────────────────────────────────────
def force_site(run, site_id: str, user, motif: str, piece: str = "") -> dict:
    from fuel_tracking.models import FuelValidationFlag

    if getattr(user, "role", None) not in FORCE_ROLES:
        raise PermissionError("Forçage réservé à l'Energy Desk (rôles admin / manager).")
    if run.statut == run.Statut.VERROUILLE:
        raise ValueError("Run verrouillé : toute correction va en ajustement sur M+1 (R-53).")
    r = run.resultats.filter(site_id=site_id).first()
    if r is None:   # 14/12/2026 : site absent du run → 400 (ValueError) au lieu d'une 500
        raise ValueError(f"Site {site_id} absent de ce run de validation.")
    if r.statut not in (V.A_SURVEILLER, V.A_INSTRUIRE):
        raise ValueError(f"Seul un site A_SURVEILLER ou A_INSTRUIRE peut être forcé (statut actuel : {r.statut}).")
    motif = (motif or "").strip()
    if len(motif) < FORCE_MOTIF_MIN:
        raise ValueError(f"Motif obligatoire d'au moins {FORCE_MOTIF_MIN} caractères (R-51).")
    if (r.ecart_hors_bande_l or 0) > FORCE_PIECE_SEUIL_L and not (piece or "").strip():
        raise ValueError(f"Pièce jointe obligatoire : écart hors bande {r.ecart_hors_bande_l:.0f} L > {FORCE_PIECE_SEUIL_L:.0f} L (R-51).")
    avant = {"statut": r.statut, "conso_mois_l": r.conso_mois_l, "finance_statut": r.finance_statut}
    inp = I.parse_inputs(r.entrees)
    inp["force"] = {"statut": V.CONFORME, "par": _user(user), "motif": motif, "piece": piece}
    res = V.evaluate_site(inp, run.params)
    with transaction.atomic():
        for k, v in _row(res, r.entrees).items():
            setattr(r, k, v)
        r.save()
        FuelValidationFlag.objects.filter(run=run, site_id=site_id).delete()
        _persist_flags(run, site_id, res["flags"])
        audit(user, "FORCAGE", f"run {run.pk} {site_id}", avant, {"statut": r.statut, "conso_mois_l": r.conso_mois_l, "motif": motif,
                                                                   "piece": piece})
    return {"site_id": site_id, "statut": r.statut, "avant": avant}


def lock_run(run, user=None) -> None:
    if run.statut == run.Statut.VERROUILLE:
        return
    run.statut, run.verrouille_le = run.Statut.VERROUILLE, timezone.now()
    run.save(update_fields=["statut", "verrouille_le"])
    audit(user, "VERROUILLAGE", f"run {run.pk} {run.mois:%Y-%m}", {"statut": "BROUILLON"}, {"statut": "VERROUILLE"})


# ── Sorties Finance (§11.3) ──────────────────────────────────────────────────────────────────────────────────────────
def finance_rows(run) -> list[dict]:
    out = []
    for r in run.resultats.exclude(statut=V.HORS_PERIMETRE):
        d = r.detail or {}
        src = d.get("source_stock") or {}
        hs = [", ".join(h.get("retenues") or []) for h in r.heures_sources_json or [] if h]
        out.append({"site_id": r.site_id, "zone": r.zone, "mois": r.mois.strftime("%Y-%m"), "stock_debut_mois_l": r.stock_debut_mois_l,
                    "livraisons_l": d.get("livraisons_mois_l"), "transferts_nets_l": d.get("transferts_nets_l"), "vols_l": d.get("vols_mois_l"),
                    "pertes_l": d.get("pertes_mois_l"), "conso_mois_l": r.conso_mois_l, "stock_fin_mois_l": r.stock_fin_mois_l,
                    "statut": r.statut, "finance_statut": r.finance_statut, "confiance": r.confiance, "methode_reference": r.methode_reference,
                    "valorisation_xof": None,   # §16.5 : prix de valorisation non arrêté
                    "source_stock": " / ".join(f"{k}: {', '.join(str(x) for x in v if x)}" for k, v in src.items() if v),
                    "source_heures": " ; ".join(hs), "ecart_bouclage_l": r.ecart_bouclage_l, "run_id": run.pk,
                    "param_version": run.param_version})
    return out


def export_finance(run, fmt: str = "csv") -> tuple[bytes, str, str]:
    rows = finance_rows(run)
    name = f"finance_fuel_{run.mois:%Y-%m}_run{run.pk}"
    if fmt == "xlsx":
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.title = "Finance"
        ws.append(list(FINANCE_FIELDS))
        for r in rows:
            ws.append([r.get(k) for k in FINANCE_FIELDS])
        info = wb.create_sheet("Run")
        for k, v in (("run_id", run.pk), ("mois", run.mois.isoformat()), ("statut", run.statut), ("param_version", run.param_version),
                     ("data_snapshot_id", run.data_snapshot_id), ("lance_par", run.lance_par), ("ts", run.ts.isoformat()),
                     ("note", "Format ERP non arrêté (spec §16.4) ; valorisation vide (§16.5).")):
            info.append([k, v])
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue(), f"{name}.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=FINANCE_FIELDS, delimiter=";")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue().encode("utf-8-sig"), f"{name}.csv", "text/csv"

"""
A7 (note grid v2 du 22/12/2026, spécification v1.2.1, maquette v2 écran 2) : fiabilité de la provision.

* ``score(resultat)`` : 0 à 100 par site = base selon l'étape + ajustements ; classes A ≥ 85, B 70–84, C 50–69, D < 50.
* Indice du lot = Σ score × montant / Σ montant.
* Fourchette prudente du facturé : par classe, montant / (1 + P90) → montant / (1 + P10), où P10–P90 sont les quantiles
  de l'écart kWh estimé / facturé des lots précédents, face aux factures certifiées. Valeur centrale : montant / (1 + biais).

Barème : paramètres GRID datés FIAB_*. Vérifié sur l'export du lot n° 42 (novembre 2026) : 986 A, 94 B, 561 C, 199 D,
10 NC et indice 72, les valeurs de la maquette. Un K site égal au K réseau (plancher) compte comme un K réseau.
Lecture seule : ``noter`` remplit l'objet sans l'enregistrer.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

D0 = Decimal("0")
CLASSES = ("A", "B", "C", "D", "NC")
LIBELLES = {
    "K_SITE_3P": "K site sur 3 périodes", "K_RESEAU": "K réseau", "K_PLAFOND": "K au plafond",
    "C27_PERSISTANT": "écart C27 persistant", "COMPTEUR_ZERO": "compteur à zéro", "MESURE_PARTIELLE": "mesure partielle",
    "ECART_THEORIQUE": "écart à la théorique", "PIC": "pic", "HISTO_COURT": "historique < 3 mois",
    "ECART_HISTO": "écart > 40 % à l'historique", "HORS_NORME": "> 3 × théorique",
}


def _dec(x) -> Decimal | None:
    return None if x is None else Decimal(str(x))


def hors_norme(r, params: dict) -> bool:
    """Estimation > 3 × la conso théorique (théorique connue et non nulle)."""
    est, theo = _dec(r.conso_estimee_kwh), _dec(r.theorique_conso_kwh)
    return bool(est and theo and theo > D0 and est > Decimal(str(params["FIAB_HORS_NORME_RATIO"])) * theo)


def score(r, k_reseau, params: dict) -> tuple[int, str, list]:
    """(score 0–100, classe, [[code, points], …]) d'un EstimationResult. Fonction pure."""
    if r.etape in (None, "", "NC") or r.conso_estimee_kwh is None:
        return 0, "NC", []
    base = params["FIAB_BASE_ETAPES"]
    cle = "TARGET" if r.etape == "4" and r.load_source == "TARGET" else r.etape
    total = int(base.get(cle, 0))
    adj, flags = params["FIAB_AJUSTEMENTS"], set(r.indicateurs or [])
    codes = []
    if r.etape in ("1", "3"):
        k, kr = _dec(r.k_utilise), _dec(k_reseau)
        au_plancher = k is not None and kr is not None and abs(k - kr) < Decimal("0.000001")
        if r.k_source == "RESEAU" or au_plancher:
            codes.append("K_RESEAU")
        elif r.k_source == "SITE" and (r.k_periodes or 0) >= 3:
            codes.append("K_SITE_3P")
        if k is not None and k >= Decimal(str(params["K_SITE_MAX"])):
            codes.append("K_PLAFOND")
    if flags & {"METER_UNDER_PERSISTENT", "METER_OVER_PERSISTENT"}:
        codes.append("C27_PERSISTANT")
    for flag, code in (("ZERO_METER", "COMPTEUR_ZERO"), ("PARTIAL_COVERAGE", "MESURE_PARTIELLE"),
                       ("THEO_GAP", "ECART_THEORIQUE"), ("SPIKE", "PIC")):
        if flag in flags:
            codes.append(code)
    if r.etape in ("2a", "2b") and (r.histo_nb_mois or 0) < 3:
        codes.append("HISTO_COURT")
    est, h = _dec(r.conso_estimee_kwh), _dec(r.histo_kwh)
    if est is not None and h and abs(est / h - 1) > Decimal(str(params["FIAB_ECART_HISTO"])):
        codes.append("ECART_HISTO")
    if hors_norme(r, params):
        codes.append("HORS_NORME")
    motifs = [[c, int(adj.get(c, 0))] for c in codes]
    total = max(0, min(100, total + sum(p for _, p in motifs)))
    seuils = params["FIAB_CLASSES"]
    classe = next((c for c in ("A", "B", "C") if total >= int(seuils[c])), "D")
    return total, classe, motifs


def _params_lot(batch) -> dict:
    from datetime import date

    from ..tasks import _params
    return _params(date(batch.year, batch.month, 1))


def noter(r, batch, params: dict | None = None):
    if r.etape == "0":
        r.score_fiabilite, r.classe_fiabilite, r.motifs_fiabilite = None, "", []
    else:
        r.score_fiabilite, r.classe_fiabilite, r.motifs_fiabilite = score(r, batch.k_reseau, params or _params_lot(batch))
    return r


def resultats_notes(batch, params: dict | None = None) -> list:
    """Résultats du périmètre, notés. Un lot antérieur à A7 (score vide) est noté à la volée, sans enregistrement."""
    params = params or _params_lot(batch)
    out = list(batch.results.exclude(etape="0").select_related("site"))
    for r in out:
        if r.score_fiabilite is None:
            noter(r, batch, params)
    return out


def _quantile(valeurs: list, q: float) -> float:
    """Quantile par interpolation linéaire (comme QUARTILE/CENTILE.INCLURE d'Excel)."""
    v = sorted(valeurs)
    pos = (len(v) - 1) * q
    i = int(pos)
    return v[i] if i + 1 >= len(v) else v[i] + (v[i + 1] - v[i]) * (pos - i)


def _justesse(paires: list) -> dict:
    """paires = [(estimé, facturé)] en kWh. Biais agrégé, parts à ±5 / ±10 %, quantiles P10 / P90 des écarts."""
    paires = [(float(e), float(f)) for e, f in paires if e is not None and f and f > 0]
    if not paires:
        return {"sites_mois": 0, "part_5pct": None, "part_10pct": None, "biais": None, "p10": None, "p90": None}
    ec = [e / f - 1 for e, f in paires]
    return {
        "sites_mois": len(ec),
        "part_5pct": round(sum(abs(x) <= 0.05 + 1e-9 for x in ec) / len(ec), 4),
        "part_10pct": round(sum(abs(x) <= 0.10 + 1e-9 for x in ec) / len(ec), 4),
        "biais": round(sum(e for e, _ in paires) / sum(f for _, f in paires) - 1, 4),
        "p10": round(_quantile(ec, 0.10), 4), "p90": round(_quantile(ec, 0.90), 4),
    }


def _paires_lot(batch) -> list:
    """[(classe, estimé, facturé)] du lot face aux factures certifiées du mois."""
    from .controle import _factures_du_mois

    res = resultats_notes(batch)
    fac = _factures_du_mois([r.site for r in res if r.site_id], batch.year, batch.month)
    return [(r.classe_fiabilite, r.conso_estimee_kwh, fac[r.site_id]["kwh"]) for r in res
            if r.site_id in fac and fac[r.site_id]["nb"] and r.conso_estimee_kwh is not None]


def calibration(batch, params: dict | None = None) -> dict:
    """Justesse par classe sur les lots précédents (au plus FIAB_NB_MOIS_CALIBRATION) ayant des factures certifiées."""
    from django.db.models import Q

    from ..models import EstimationBatch

    params = params or _params_lot(batch)
    nb = int(params["FIAB_NB_MOIS_CALIBRATION"])
    par_classe, mois = defaultdict(list), []
    precedents = (EstimationBatch.objects.filter(status=EstimationBatch.Status.DONE)
                  .filter(Q(year__lt=batch.year) | Q(year=batch.year, month__lt=batch.month))
                  .order_by("-year", "-month")[:nb + 2])
    for b in precedents:
        if len(mois) >= nb:
            break
        paires = _paires_lot(b)
        if not paires:
            continue
        mois.append(b.label)
        for c, e, f in paires:
            par_classe[c].append((e, f))
    tout = [p for v in par_classe.values() for p in v]
    return {"mois": sorted(mois), "par_classe": {c: _justesse(par_classe.get(c, [])) for c in CLASSES[:4]},
            "total": _justesse(tout)}


def synthese(batch) -> dict:
    """Indice, répartition par classe et fourchette prudente du lot."""
    params = _params_lot(batch)
    res = resultats_notes(batch, params)
    cal = calibration(batch, params)
    mini = int(params["FIAB_CALIBRATION_MIN_SITES"])
    montants, sites = defaultdict(Decimal), defaultdict(int)
    pondere = total = D0
    for r in res:
        sites[r.classe_fiabilite] += 1
        m = r.montant_estime                                    # spécification : pondération par montant_estime
        if m is not None:
            montants[r.classe_fiabilite] += m
            pondere += m * r.score_fiabilite
            total += m
    classes, bas, centre, haut, complet = [], 0.0, 0.0, 0.0, bool(total)
    for c in CLASSES:
        j = cal["par_classe"].get(c) or {}
        utilise = j if j.get("sites_mois", 0) >= mini else (cal["total"] if cal["total"]["sites_mois"] >= mini else None)
        m = float(montants[c])
        if m:
            if utilise is None or min(1 + utilise["p10"], 1 + utilise["p90"], 1 + utilise["biais"]) <= 0:
                complet = False
            else:
                bas += m / (1 + utilise["p90"])
                haut += m / (1 + utilise["p10"])
                centre += m / (1 + utilise["biais"])
        classes.append({"classe": c, "sites": sites[c], "montant": round(m, 0),
                        "part": round(m / float(total), 4) if total else None,
                        **{k: j.get(k) for k in ("sites_mois", "part_5pct", "part_10pct", "biais", "p10", "p90")}})
    return {
        "indice": round(float(pondere / total), 1) if total else None,
        "provision": float(total), "nb_sites": len(res),
        "classes": classes, "calibration": cal,
        "fourchette": {"bas": round(bas, 0), "centre": round(centre, 0), "haut": round(haut, 0)} if complet else None,
        "bareme": {k: params[k] for k in ("FIAB_BASE_ETAPES", "FIAB_AJUSTEMENTS", "FIAB_CLASSES")},
        "libelles": LIBELLES,
    }


def suivi_mensuel(batch, nb: int = 6) -> list[dict]:
    """Indice et justesse mois par mois ; une ligne se complète à l'arrivée des factures certifiées."""
    from django.db.models import Q

    from ..models import EstimationBatch

    out = []
    for b in (EstimationBatch.objects.filter(status=EstimationBatch.Status.DONE)
              .filter(Q(year__lt=batch.year) | Q(year=batch.year, month__lte=batch.month)).order_by("-year", "-month")[:nb]):
        res = resultats_notes(b)
        t = sum((r.montant_estime for r in res if r.montant_estime is not None), D0)
        p = sum((r.montant_estime * r.score_fiabilite for r in res if r.montant_estime is not None), D0)
        j = _justesse([(e, f) for _, e, f in _paires_lot(b)])
        out.append({"mois": b.label, "indice": round(float(p / t), 1) if t else None, "statut_provision": b.statut_provision,
                    "sites_factures": j["sites_mois"], "part_10pct": j["part_10pct"], "biais": j["biais"]})
    return out[::-1]

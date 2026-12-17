"""Point 3 (décision du user du 17/12/2026) : estimation de la conso et du stock des sites dont la VARIATION DE STOCK n'est pas
calculable (pas de relevé ENOC / gardien / Fuel Sensor retenu, mouvements non lus…) mais où il y a une PREUVE de consommation.

Règles (affichage seulement : la variation de stock, le DELTA, l'Alerte App Fuel et les KPI Finance ne changent pas) :
  - seulement si la variation de stock est n.d. (site boosté exclu : sa variation est déjà le carburant reçu) ;
  - conso estimée = conso théorique retenue (CPH × temps de marche GE) ; à défaut, conso mesurée Fuel Sensor (baisses du niveau,
    VW_FUEL_REPORT) ; à défaut n.d. — les deux sources ne sont jamais additionnées, la source est toujours affichée ;
    GE à l'arrêt (0 h) : 0 L estimé (preuve d'absence de conso) ;
  - stock final estimé (stock final retenu n.d., stock initial retenu connu) = stock initial + EYDON + CARTE TOTAL + Ajout
    − Retrait − volé − vidangé − conso estimée ; stock initial estimé (cas inverse) = stock final − entrées + sorties + conso ;
    borné à [0 ; capacité de la cuve], borne signalée ; jamais repris comme relevé (ni pour le mois suivant) ;
  - toute donnée manquante : n.d. avec la raison, jamais 0.
Désactivable : FUEL_CONSO_ESTIMEE_SANS_VARIATION=0."""
from __future__ import annotations

SRC_THEO = "Conso théorique (CPH × temps de marche GE)"
SRC_FMS = "Conso mesurée Fuel Sensor"
ENTREES = ("eydon_l", "carte_total_l", "ajout_l")
SORTIES = ("retrait_l", "vole_retenu_l", "vidange_retenu_l")


def actif() -> bool:
    from django.conf import settings
    return bool(getattr(settings, "FUEL_CONSO_ESTIMEE_SANS_VARIATION", True))


def _f(v):
    return None if v is None else float(v)


def _l0(v: float) -> str:
    return f"{round(v):,} L".replace(",", " ")


def bloc(r: dict, cap: float | None = None) -> dict:
    """Bloc « conso_estimee » d'une ligne enrichie (analyse_variation, estimation_theorique, ravitaillement, stocks retenus)."""
    vide = {"applicable": False, "conso_l": None, "source": None, "motif": None, "stock_final_l": None, "stock_final_motif": None,
            "stock_final_calcul": None, "stock_initial_l": None, "stock_initial_motif": None, "stock_initial_calcul": None}
    if not actif():
        return vide
    av = r.get("analyse_variation") or {}
    if av.get("variation_l") is not None or av.get("site_booste") or r.get("boost"):
        return vide   # variation calculée (ou site boosté) : rien à estimer
    e = r.get("estimation_theorique") or {}
    out = {**vide, "applicable": True, "variation_motif": av.get("variation_motif")}
    theo, fms = _f(av.get("conso_theorique_retenue_l")), _f(e.get("conso_fuel_sensor_l"))
    if theo is not None:
        out["conso_l"], out["source"] = round(theo, 3), SRC_THEO
        if theo == 0:
            out["motif"] = "GE à l'arrêt sur la période (0 h) : aucune consommation"
    elif fms is not None and fms >= 0:
        out["conso_l"], out["source"] = round(fms, 3), SRC_FMS
        out["motif"] = f"conso théorique n.d. ({av.get('conso_theorique_motif') or 'n.d.'}) : conso mesurée par le Fuel Sensor"
    else:
        out["motif"] = ("aucune preuve de consommation exploitable : conso théorique n.d. ("
                        f"{av.get('conso_theorique_motif') or 'n.d.'}) et conso Fuel Sensor n.d.")
        return out
    conso = out["conso_l"]
    ini = _f((r.get("stock_initial_sources") or {}).get("retenue_l"))
    fin = _f((r.get("stock_final_sources") or {}).get("retenue_l"))
    rv = r.get("ravitaillement") or {}
    if rv.get("source") != "ENOC":
        mv = "mouvements ENOC non lus (dates de relevé absentes)"
    elif any(rv.get(k) is None for k in SORTIES[1:]):
        mv = "volé / vidangé non renseigné"
    else:
        mv = None
    ent = sum(_f(rv.get(k)) or 0 for k in ENTREES) if mv is None else None
    sor = sum(_f(rv.get(k)) or 0 for k in SORTIES) if mv is None else None

    def borne(v: float) -> tuple[float, str]:
        if v < 0:
            return 0.0, " → plancher 0 L"
        if cap and v > cap:
            return float(cap), f" → plafonné à la capacité de la cuve ({_l0(cap)})"
        return v, ""

    if fin is None and ini is not None:
        if mv:
            out["stock_final_motif"] = mv
        else:
            brut = ini + ent - sor - conso
            v, b = borne(brut)
            out["stock_final_l"] = round(v, 3)
            out["stock_final_calcul"] = (f"stock initial {_l0(ini)} + entrées {_l0(ent)} − sorties {_l0(sor)} − conso estimée "
                                         f"{_l0(conso)} = {_l0(brut)}{b}")
    elif fin is None:
        out["stock_final_motif"] = "stock initial et stock final retenus n.d."
    if ini is None and fin is not None:
        if mv:
            out["stock_initial_motif"] = mv
        else:
            brut = fin - ent + sor + conso
            v, b = borne(brut)
            out["stock_initial_l"] = round(v, 3)
            out["stock_initial_calcul"] = (f"stock final {_l0(fin)} − entrées {_l0(ent)} + sorties {_l0(sor)} + conso estimée "
                                           f"{_l0(conso)} = {_l0(brut)}{b}")
    return out


def synthese(rows: list[dict]) -> dict:
    """Résumé pour la synthèse : sites sans variation, conso estimée par source, stocks estimés."""
    blocs = [r.get("conso_estimee") or {} for r in rows]
    app = [b for b in blocs if b.get("applicable")]
    par = {}
    for src in (SRC_THEO, SRC_FMS):
        g = [b for b in app if b.get("source") == src]
        par[src] = {"sites": len(g), "conso_l": round(sum(b["conso_l"] for b in g), 1) if g else None}
    nd = [b for b in app if b.get("conso_l") is None]
    sf = [b for b in app if b.get("stock_final_l") is not None]
    return {"sites_sans_variation": len(app), "par_source": par, "sites_sans_preuve": len(nd),
            "conso_l": round(sum(b["conso_l"] for b in app if b.get("conso_l") is not None), 1) if len(app) > len(nd) else None,
            "stock_final_estime": {"sites": len(sf), "stock_l": round(sum(b["stock_final_l"] for b in sf), 1) if sf else None}}

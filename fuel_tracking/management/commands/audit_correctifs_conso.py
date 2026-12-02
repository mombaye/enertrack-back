# fuel_tracking/management/commands/audit_correctifs_conso.py
"""
AUDIT des correctifs du 01/12/2026 et de l'écart à l'objectif de conso théorique — LECTURE SEULE.

Relit le tableau du Suivi Carburant du mois tel que l'écran le calcule (mêmes fonctions), puis répond à trois questions :

  1. Les correctifs sont-ils appliqués ?
       - Targets : règle du lot « Fuel & Grid Targets » en vigueur (v2 = onglet New Target Senegal lu), sites dont le target
         vient de New Target Senegal ;
       - C1 compteur contrôleur GE, C2 compteur figé (« compteur à vérifier »), C3 RECTIFIER_REPORT (hors réseau),
         C4 0 h → 0 L : nombre de sites concernés.
  2. Où en est la conso théorique ? Total (L) comparé à l'objectif (--objectif, défaut 80 000 L) et écart.
  3. Où sont les litres manquants ? Sites classés par catégorie (calculé, compteur à vérifier, 0 L, n.d. par maillon
     bloquant), avec pour chaque catégorie deux repères MESURÉS, jamais additionnés à la conso théorique :
     conso Fuel Sensor (capteur de niveau) et variation de stock (stock initial + entrées − stock final). Ce sont des
     indicateurs pour prioriser, pas des valeurs de remplacement.
  4. D'où vient la variation de stock ? Composantes additionnées (stock initial + EYDON + CARTE TOTAL + Ajout − Retrait − Volé
     − Vidangé − stock final), puis pour les sites à variation négative : sans livraison / avec livraison, source des stocks
     (initial → final), dates des relevés, 10 sites les plus négatifs. Excel : onglet « Variation négative ».

Snowflake et ENOC sont lus en SELECT seulement (--cache-seul : aucune lecture, cache uniquement — les heures RECTIFIER_REPORT
peuvent alors manquer). Aucune synchro ni tâche de fond n'est lancée, aucune valeur n'est modifiée.

  python manage.py audit_correctifs_conso --mois 2026-10 [--objectif 80000] [--xlsx /tmp/audit_correctifs.xlsx] [--cache-seul]
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta
from unittest import mock

from django.core.management.base import BaseCommand

from fuel_tracking.management.commands.diagnose_conso_theorique import STEPS, _cell, blocking_step, screen_rows

CAT_OK = "Calculé"
CAT_FLAG = "Calculé — compteur à vérifier (C2)"
CAT_ZERO = "0 L — GE à l'arrêt (C4)"
CAT_TM_INCOHERENT = "n.d. — temps de marche : compteur(s) incohérent(s) (C2)"


def category(e: dict) -> str:
    """Catégorie d'un site pour l'analyse d'écart."""
    v = e.get("conso_theorique_l")
    if v is not None:
        if v == 0 and e.get("tm_retenu_h") == 0:
            return CAT_ZERO
        return CAT_FLAG if e.get("tm_compteur_a_verifier") else CAT_OK
    step = blocking_step(e)
    if step == STEPS[6] and e.get("tm_compteur_a_verifier"):
        return CAT_TM_INCOHERENT
    return f"n.d. — {step}"


def target_kind(src: str | None) -> str:
    s = src or ""
    if "New Target" in s:
        return "New Target Senegal"
    if "KPIs par site" in s:
        return "KPIs par site"
    if "Snowflake" in s:
        return "Snowflake (FACT_ENERGY_TARGETS_MTH)"
    if "Fuel & Grid Targets" in s:
        return "Fichier Fuel & Grid Targets (abaque)"
    return "Fichier de clôture" if s else "n.d."


def site_detail(r: dict) -> dict:
    e, at, av = r.get("estimation_theorique") or {}, r.get("analyse_target") or {}, r.get("analyse_variation") or {}
    inv = r.get("inventaire") or {}
    return {
        "site_id": r.get("site_id"), "site_name": r.get("site_name"), "region": inv.get("region"), "on_grid": inv.get("on_grid"),
        "categorie": category(e), "type_ge": e.get("type_ge"), "prp_kw": e.get("prp_kw"), "p_retenue_kw": e.get("p_retenue_kw"),
        "cph_l_h": e.get("cph_l_h"), "tm_index_fms_h": e.get("tm_index_fms_h"), "tm_controleur_h": e.get("tm_controleur_h"),
        "tm_terrain_h": e.get("tm_terrain_h"), "tm_dg_on_h": e.get("tm_dg_on_h"), "tm_rectifier_h": e.get("tm_rectifier_h"),
        "tm_rectifier_source": e.get("tm_rectifier_source"), "tm_kwh_ge": e.get("tm_kwh_ge"), "tm_retenu_h": e.get("tm_retenu_h"),
        "tm_source": e.get("tm_source"), "tm_compteur_motif": e.get("tm_compteur_motif"),
        "tm_terrain_controle": e.get("tm_terrain_controle"), "tm_terrain_controle_motif": e.get("tm_terrain_controle_motif"),
        "tm_terrain_controle_detail": e.get("tm_terrain_controle_detail"),
        "conso_theorique_l": e.get("conso_theorique_l"), "conso_theorique_motif": e.get("conso_theorique_motif"),
        "conso_fuel_sensor_l": e.get("conso_fuel_sensor_l"), "variation_l": av.get("variation_l"),
        "target_mois_l": at.get("target_mois_l"), "target_source": target_kind(at.get("target_source")),
        **stock_detail(r),
    }


def _src(s: str | None) -> str:
    """Libellé court de la source d'un stock retenu."""
    from fuel_tracking.services.stock_initial_sources import SRC_FMS, SRC_GUARD, SRC_REFUEL, SRC_TERRAIN

    return {SRC_FMS: "Fuel Sensor FMS", SRC_TERRAIN: "relevé de terrain", SRC_GUARD: "gardien ENOC", SRC_REFUEL: "refueling ENOC"}.get(s or "", s or "n.d.")


def stock_detail(r: dict) -> dict:
    """Composantes de la variation de stock telles que le calcul les prend (stock_vs_theoretical) :
    stock initial retenu + EYDON + CARTE TOTAL + Ajout − Retrait − Volé − Vidangé / Fuite − stock final retenu."""
    si, sf, rv = r.get("stock_initial_sources") or {}, r.get("stock_final_sources") or {}, r.get("ravitaillement") or {}
    f = lambda v: None if v is None else float(v)  # noqa: E731
    d = {"stock_ini_l": f(si.get("retenue_l")), "stock_ini_source": _src(si.get("source")) if si.get("retenue_l") is not None else None,
         "stock_ini_date": si.get("date"), "eydon_l": f(rv.get("eydon_l")), "carte_total_l": f(rv.get("carte_total_l")),
         "ajout_l": f(rv.get("ajout_l")), "retrait_l": f(rv.get("retrait_l")), "vole_l": f(rv.get("vole_retenu_l")),
         "vidange_l": f(rv.get("vidange_retenu_l")), "stock_fin_l": f(sf.get("retenue_l")),
         "stock_fin_source": _src(sf.get("source")) if sf.get("retenue_l") is not None else None, "stock_fin_date": sf.get("date"),
         "variation_motif": (r.get("analyse_variation") or {}).get("variation_motif")}
    d["entrees_l"] = round(sum(d[k] or 0 for k in ("eydon_l", "carte_total_l", "ajout_l")), 3)
    d["sorties_l"] = round(sum(d[k] or 0 for k in ("retrait_l", "vole_l", "vidange_l")), 3)
    return d


def _sum(items, k):
    vals = [float(d[k]) for d in items if isinstance(d.get(k), (int, float)) and not isinstance(d.get(k), bool)]
    return (round(sum(vals), 1), len(vals)) if vals else (None, 0)


def _l(v) -> str:
    return "n.d." if v is None else f"{v:,.0f} L".replace(",", " ")


def report(rows: list[dict], objectif: float, targets_batch: dict | None) -> tuple[list[str], list[dict]]:
    """Lignes du rapport + détail par site. Fonction pure (testée sans base)."""
    det = [site_detail(r) for r in rows]
    es = [r.get("estimation_theorique") or {} for r in rows]
    n = len(rows)
    out = [f"Sites du tableau : {n}"]

    out.append("\n-- 1. Correctifs appliqués ? --")
    if targets_batch is None:
        out.append("Targets : aucun fichier « Fuel & Grid Targets » applicable à ce mois")
    else:
        regle = targets_batch.get("regle")
        from fuel_tracking.services.fuel_targets_calc import RULE

        ok = regle == RULE
        out.append(f"Targets : lot #{targets_batch.get('id')} « {targets_batch.get('fichier')} », règle {regle or 'n.d.'} — "
                   + ("règle en vigueur (KPIs par site, puis New Target, puis abaque)" if ok
                      else "ANCIENNE RÈGLE : réimporter le fichier (Configuration → Targets Fuel & Grid)"))
        if ok:
            out.append(f"  Targets du fichier : KPIs par site {targets_batch.get('targets_kpis')} "
                       f"(dont {targets_batch.get('targets_kpis_sans_redevance') or 0} sans redevance fuel), New Target "
                       f"{targets_batch.get('targets_new')} (dont {targets_batch.get('targets_new_sans_redevance')} sans redevance fuel), "
                       f"abaque {targets_batch.get('targets_abaque')}")
    tk = Counter(d["target_source"] for d in det)
    out.append("  Source du target par site : " + ", ".join(f"{k} {v}" for k, v in tk.most_common()))
    deployed = any("tm_compteur_a_verifier" in e for e in es)
    if not deployed and n:
        out.append("Temps de marche : CORRECTIFS C1-C4 ABSENTS de la version en service (déploiement à vérifier)")
    else:
        off = [e for e in es if e.get("tm_rectifier_off_grid") is True]
        out += [
            f"C1 compteur contrôleur GE : valeur sur {sum(1 for e in es if e.get('tm_controleur_h') is not None)} site(s), "
            f"retenu sur {sum(1 for e in es if (e.get('tm_source') or '').startswith('Compteur contrôleur'))}",
            f"C2 compteur à vérifier    : {sum(1 for e in es if e.get('tm_compteur_a_verifier'))} site(s) "
            f"(dont {sum(1 for e in es if e.get('tm_compteur_a_verifier') and e.get('tm_retenu_h') is None)} sans autre source cohérente → n.d.)",
            f"C3 RECTIFIER_REPORT       : {sum(1 for e in off if (e.get('tm_rectifier_source') or '').startswith('GOLD'))} "
            f"site(s) hors réseau sur {len(off)} ; heures redresseur n.d. sur "
            f"{sum(1 for e in off if e.get('tm_rectifier_h') is None)}",
            f"C4 0 h → 0 L              : {sum(1 for d in det if d['categorie'] == CAT_ZERO)} site(s)",
        ]
        src = Counter(e.get("tm_source") or "n.d." for e in es)
        out.append("  Source du temps de marche retenu : " + ", ".join(f"{k} {v}" for k, v in src.most_common()))

    total, nb = _sum(det, "conso_theorique_l")
    out.append("\n-- 2. Conso théorique vs objectif --")
    out.append(f"Conso théorique : {_l(total)} sur {nb} site(s) / {n}")
    if total is not None:
        out.append(f"Objectif        : {_l(objectif)} → écart {_l(objectif - total)} ({100 * total / objectif:.0f} % atteint)"
                   if objectif else "Objectif non renseigné")
    fs, nfs = _sum(det, "conso_fuel_sensor_l")
    var, nvar = _sum(det, "variation_l")
    out.append(f"Repères mesurés (tous sites) : Fuel Sensor {_l(fs)} sur {nfs} site(s) ; variation de stock {_l(var)} sur {nvar} site(s)")

    out.append("\n-- 3. Où sont les litres manquants ? (repères mesurés : indicatifs, jamais ajoutés à la conso théorique) --")
    by = defaultdict(list)
    for d in det:
        by[d["categorie"]].append(d)

    def key(item):
        k, items = item
        return (k == CAT_OK, -(_sum(items, "variation_l")[0] or 0))

    out.append(f"{'Catégorie':<58} {'Sites':>5} {'Conso théo.':>12} {'Fuel Sensor':>12} {'Var. stock':>12} {'Target':>10}")
    for k, items in sorted(by.items(), key=key):
        out.append(f"{k[:58]:<58} {len(items):>5} {_l(_sum(items, 'conso_theorique_l')[0]):>12} "
                   f"{_l(_sum(items, 'conso_fuel_sensor_l')[0]):>12} {_l(_sum(items, 'variation_l')[0]):>12} "
                   f"{_l(_sum(items, 'target_mois_l')[0]):>10}")
    zero_mesure = [d for d in by.get(CAT_ZERO, []) if (d.get("variation_l") or 0) > 50]
    if zero_mesure:
        out.append(f"\n⚠ {len(zero_mesure)} site(s) à 0 L (GE à l'arrêt) avec une variation de stock > 50 L : "
                   "heures possiblement manquantes ou vol / fuite — " + ", ".join(d["site_id"] for d in zero_mesure[:15])
                   + (" …" if len(zero_mesure) > 15 else ""))
    bas = [d for d in by.get(CAT_OK, []) + by.get(CAT_FLAG, [])
           if d.get("variation_l") and d["variation_l"] > 100 and d["conso_theorique_l"] < 0.5 * d["variation_l"]]
    if bas:
        manque = round(sum(d["variation_l"] - d["conso_theorique_l"] for d in bas))
        out.append(f"⚠ {len(bas)} site(s) calculé(s) à moins de la moitié de la variation de stock (> 100 L) : "
                   f"écart cumulé {_l(manque)} — temps de marche ou puissance sous-estimés, ou vol / fuite (onglet « Par site »)")
    out += stock_section(det)
    out += terrain_section(det)
    return out, det


def stock_section(det: list[dict]) -> list[str]:
    """Section 4 : d'où vient la variation de stock (et pourquoi elle est négative). Sommes sur les sites dont la variation est
    calculée ; n.d. jamais compté comme 0."""
    from fuel_tracking.management.commands.diagnose_conso_theorique import _norm

    calc = [d for d in det if d.get("variation_l") is not None]
    out = ["\n-- 4. Variation de stock : détail (stock initial + entrées − sorties − stock final) --",
           f"Variation calculée sur {len(calc)} site(s) / {len(det)}"]
    nd = Counter(_norm(d.get("variation_motif")) for d in det if d.get("variation_l") is None)
    if nd:
        out.append("  Non calculée : " + " ; ".join(f"{k} ({v})" for k, v in nd.most_common(4)))
    if not calc:
        return out
    S = lambda items, k: round(sum(d.get(k) or 0 for d in items), 1)  # noqa: E731 — composantes des sites calculés

    def compo(items, titre):
        ini, fin = S(items, "stock_ini_l"), S(items, "stock_fin_l")
        ent = {k: S(items, k) for k in ("eydon_l", "carte_total_l", "ajout_l")}
        sor = {k: S(items, k) for k in ("retrait_l", "vole_l", "vidange_l")}
        return [f"{titre} ({len(items)} site(s)) :",
                f"    Stock initial retenu {_l(ini)} + EYDON {_l(ent['eydon_l'])} + CARTE TOTAL {_l(ent['carte_total_l'])} "
                f"+ Ajout {_l(ent['ajout_l'])}",
                f"    − Retrait {_l(sor['retrait_l'])} − Volé {_l(sor['vole_l'])} − Vidangé / Fuite {_l(sor['vidange_l'])} "
                f"− Stock final retenu {_l(fin)}",
                f"    = Variation {_l(S(items, 'variation_l'))}  (sites avec au moins une livraison : "
                f"{sum(1 for d in items if (d.get('entrees_l') or 0) > 0)} / {len(items)})"]

    out += compo(calc, "Tous les sites calculés")
    neg = [d for d in calc if d["variation_l"] < 0]
    if not neg:
        out.append("Aucune variation négative.")
        return out
    out += compo(neg, "Sites à variation NÉGATIVE")
    sans = [d for d in neg if (d.get("entrees_l") or 0) == 0]
    avec = [d for d in neg if (d.get("entrees_l") or 0) > 0]
    out.append(f"  - {len(sans)} site(s) sans aucune livraison enregistrée dont le stock final dépasse le stock initial "
               f"({_l(S(sans, 'variation_l'))}) : livraison absente d'ENOC, ou relevé de stock faux (début ou fin)")
    out.append(f"  - {len(avec)} site(s) avec livraison(s) mais stock final > stock initial + entrées − sorties "
               f"({_l(S(avec, 'variation_l'))}) : quantité livrée sous-saisie, livraison en double hors période, ou relevé faux")
    pairs = defaultdict(list)
    for d in neg:
        pairs[f"{d.get('stock_ini_source')} → {d.get('stock_fin_source')}"].append(d)
    out.append("  Source des stocks (initial → final) des sites négatifs : "
               + " ; ".join(f"{k} : {len(v)} site(s), {_l(S(v, 'variation_l'))}"
                            for k, v in sorted(pairs.items(), key=lambda x: S(x[1], "variation_l"))))
    tous = Counter(f"{d.get('stock_ini_source')} → {d.get('stock_fin_source')}" for d in calc)
    out.append("  Pour comparaison, tous les sites calculés : " + " ; ".join(f"{k} : {v}" for k, v in tous.most_common()))
    dates = Counter(f"{d.get('stock_ini_date') or 'n.d.'} → {d.get('stock_fin_date') or 'n.d.'}" for d in calc)
    out.append("  Dates des relevés (initial → final) : " + " ; ".join(f"{k} : {v}" for k, v in dates.most_common(4)))
    out.append("  10 sites les plus négatifs (initial [source] + entrées − sorties − final [source] = variation) :")
    for d in sorted(neg, key=lambda d: d["variation_l"])[:10]:
        out.append(f"    {d['site_id']:<10} {_l(d.get('stock_ini_l'))} [{d.get('stock_ini_source')}] + {_l(d.get('entrees_l'))} "
                   f"− {_l(d.get('sorties_l'))} − {_l(d.get('stock_fin_l'))} [{d.get('stock_fin_source')}] = {_l(d['variation_l'])}")
    return out


def terrain_section(det: list[dict]) -> list[str]:
    """Section 5 : relevé de terrain (compteur horaire relevé sur site) comparé aux autres sources de temps de marche GE
    (contrôle affiché à l'écran, tolérance max(10 h, 20 %)) ; le temps de marche retenu n'est pas modifié."""
    out = ["\n-- 5. Relevé de terrain Vs FMS (index, contrôleur, day_dg_on, day_rectifier_on hors réseau) --"]
    c = Counter(d.get("tm_terrain_controle") or "Relevé de terrain absent" for d in det)
    out.append(f"Sites : {len(det)} — " + " ; ".join(f"{k} {v}" for k, v in c.most_common()))
    par = defaultdict(lambda: Counter())
    ecart_h = defaultdict(float)
    for d in det:
        for x in d.get("tm_terrain_controle_detail") or []:
            par[x["source"]]["cohérent" if x["coherent"] else "en écart"] += 1
            if not x["coherent"]:
                ecart_h[x["source"]] += x["ecart_h"]
    for src, cc in par.items():
        out.append(f"  vs {src:<30}: {sum(cc.values())} site(s) comparé(s), {cc['cohérent']} cohérent(s), {cc['en écart']} en écart "
                   f"(terrain − source cumulé {f'{ecart_h[src]:+,.0f}'.replace(',', ' ')} h)")
    ko = [d for d in det if d.get("tm_terrain_controle") == "En écart"]
    if ko:
        ret = Counter(d.get("tm_source") or "n.d." for d in ko)
        out.append("  Sites en écart, source du temps de marche retenue : " + " ; ".join(f"{k} {v}" for k, v in ret.most_common()))
        out.append("  10 plus gros écarts :")
        big = sorted(ko, key=lambda d: -max(abs(x["ecart_h"]) for x in d["tm_terrain_controle_detail"] if not x["coherent"]))[:10]
        for d in big:
            out.append(f"    {d['site_id']:<10} {d.get('tm_terrain_controle_motif')} — retenu : {d.get('tm_source') or 'n.d.'}")
    return out


XLSX_TERRAIN = (("Site ID", "site_id"), ("Nom du site", "site_name"), ("Région", "region"), ("Raccordement", "on_grid"),
                ("Contrôle relevé de terrain", "tm_terrain_controle"), ("TM relevé de terrain (h)", "tm_terrain_h"),
                ("TM Index FMS (h)", "tm_index_fms_h"), ("TM compteur contrôleur (h)", "tm_controleur_h"), ("TM day_dg_on (h)", "tm_dg_on_h"),
                ("TM redresseur (h)", "tm_rectifier_h"), ("TM retenu (h)", "tm_retenu_h"), ("Source TM retenu", "tm_source"),
                ("Détail de l'écart", "tm_terrain_controle_motif"), ("Conso théorique (L)", "conso_theorique_l"),
                ("Variation de stock (L)", "variation_l"))


XLSX_COLS = (("Site ID", "site_id"), ("Nom du site", "site_name"), ("Région", "region"), ("Raccordement", "on_grid"),
             ("Catégorie", "categorie"), ("Type de GE", "type_ge"), ("PRP (kW)", "prp_kw"), ("Puissance retenue (kW)", "p_retenue_kw"),
             ("CPH (L/h)", "cph_l_h"), ("TM Index FMS (h)", "tm_index_fms_h"), ("TM compteur contrôleur (h)", "tm_controleur_h"),
             ("TM relevé de terrain (h)", "tm_terrain_h"), ("TM day_dg_on (h)", "tm_dg_on_h"), ("TM redresseur (h)", "tm_rectifier_h"),
             ("Source heures redresseur", "tm_rectifier_source"), ("Énergie GE (kWh)", "tm_kwh_ge"), ("TM retenu (h)", "tm_retenu_h"),
             ("Source TM retenu", "tm_source"), ("Compteur à vérifier", "tm_compteur_motif"),
             ("Contrôle relevé de terrain", "tm_terrain_controle"),
             ("Conso théorique (L)", "conso_theorique_l"), ("Motif conso théorique", "conso_theorique_motif"),
             ("Conso Fuel Sensor (L)", "conso_fuel_sensor_l"), ("Variation de stock (L)", "variation_l"),
             ("Target du mois (L)", "target_mois_l"), ("Source du target", "target_source"),
             ("Date stock initial", "stock_ini_date"), ("Stock initial retenu (L)", "stock_ini_l"), ("Source stock initial", "stock_ini_source"),
             ("EYDON (L)", "eydon_l"), ("CARTE TOTAL (L)", "carte_total_l"), ("Ajout (L)", "ajout_l"), ("Retrait (L)", "retrait_l"),
             ("Volé (L)", "vole_l"), ("Vidangé / Fuite (L)", "vidange_l"), ("Date stock final", "stock_fin_date"),
             ("Stock final retenu (L)", "stock_fin_l"), ("Source stock final", "stock_fin_source"),
             ("Motif variation n.d.", "variation_motif"))
XLSX_NEG = (("Site ID", "site_id"), ("Nom du site", "site_name"), ("Région", "region"), ("Raccordement", "on_grid"),
            ("Date stock initial", "stock_ini_date"), ("Stock initial retenu (L)", "stock_ini_l"), ("Source stock initial", "stock_ini_source"),
            ("EYDON (L)", "eydon_l"), ("CARTE TOTAL (L)", "carte_total_l"), ("Ajout (L)", "ajout_l"), ("Retrait (L)", "retrait_l"),
            ("Volé (L)", "vole_l"), ("Vidangé / Fuite (L)", "vidange_l"), ("Date stock final", "stock_fin_date"),
            ("Stock final retenu (L)", "stock_fin_l"), ("Source stock final", "stock_fin_source"), ("Variation de stock (L)", "variation_l"),
            ("Conso Fuel Sensor (L)", "conso_fuel_sensor_l"), ("Conso théorique (L)", "conso_theorique_l"))


def read_previous(path: str) -> dict[str, dict]:
    """Onglet « Par site » d'un audit précédent (même commande) : site → target, source du target, conso théorique, catégorie.
    La ligne d'en-tête est celle qui contient « Site ID » (une ligne de sous-totaux peut la précéder)."""
    import openpyxl

    ws = openpyxl.load_workbook(path, read_only=True, data_only=True)["Par site"]
    rows = list(ws.iter_rows(values_only=True))
    hi = next(i for i, r in enumerate(rows[:10]) if r and "Site ID" in r)
    ix: dict = {}
    for i, h in enumerate(rows[hi]):
        if h:
            ix.setdefault(h, i)   # première colonne de ce nom (des colonnes ajoutées à la main peuvent reprendre un en-tête)
    num = lambda v: float(v) if isinstance(v, (int, float)) else None  # noqa: E731
    out = {}
    for r in rows[hi + 1:]:
        if not r or not r[ix["Site ID"]]:
            continue
        out[str(r[ix["Site ID"]]).strip().upper()] = {
            "target": num(r[ix["Target du mois (L)"]]), "source": r[ix["Source du target"]],
            "conso": num(r[ix["Conso théorique (L)"]]), "categorie": r[ix["Catégorie"]],
            # toutes les colonnes de l'onglet « Par site » : onglet « Différences » (champ par champ)
            "_cols": {h: (r[i] if i < len(r) else None) for h, i in ix.items()}}
    return out


def _num_or_none(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None


def _blank(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


DIFF_SKIP = {"Site ID", "Nom du site", "Région"}


def field_differences(prev: dict[str, dict], det: list[dict]) -> list[dict]:
    """Onglet « Différences » : une ligne par site et par colonne de « Par site » dont la valeur a changé entre l'audit
    précédent et celui-ci (nombres : écart > 0,01 ; textes : valeur différente). Vide d'un côté = n.d., jamais 0."""
    now = {d["site_id"].upper(): d for d in det}
    out = []
    for sid in sorted(set(prev) | set(now)):
        a = (prev.get(sid) or {}).get("_cols") or {}
        d = now.get(sid)
        if not a or d is None:
            out.append({"site_id": sid, "site_name": (d or {}).get("site_name") or a.get("Nom du site"),
                        "region": (d or {}).get("region") or a.get("Région"), "champ": "(site)",
                        "avant": "présent" if a else "absent", "apres": "présent" if d is not None else "absent",
                        "ecart": None, "changement": "Nouveau site" if d is not None else "Absent maintenant"})
            continue
        for h, k in XLSX_COLS:
            if h in DIFF_SKIP or h not in a:
                continue
            va, vb = a.get(h), _cell(d.get(k))
            if _blank(va) and _blank(vb):
                continue
            na, nb = _num_or_none(va), _num_or_none(vb)
            if na is not None and nb is not None:
                if abs(nb - na) <= 0.01:
                    continue
                ch, ec = ("Hausse" if nb > na else "Baisse"), round(nb - na, 3)
            elif _blank(va):
                ch, ec = "Gagne une valeur", None
            elif _blank(vb):
                ch, ec = "Perd sa valeur", None
            elif str(va).strip() == str(vb).strip():
                continue
            else:
                ch, ec = "Modifié", None
            out.append({"site_id": sid, "site_name": d.get("site_name"), "region": d.get("region"), "champ": h,
                        "avant": va, "apres": vb, "ecart": ec, "changement": ch})
    return out


XLSX_DIFF = (("Site ID", "site_id"), ("Nom du site", "site_name"), ("Région", "region"), ("Champ", "champ"),
             ("Avant", "avant"), ("Après", "apres"), ("Écart (après − avant)", "ecart"), ("Changement", "changement"))


def _change(a, b) -> str:
    if a is None and b is None:
        return "Toujours n.d."
    if a is None:
        return "Gagne une valeur"
    if b is None:
        return "Perd sa valeur"
    if abs(b - a) <= 0.01:
        return "Inchangé"
    return "Hausse" if b > a else "Baisse"


def compare_section(prev: dict[str, dict], det: list[dict], name: str) -> tuple[list[str], list[dict]]:
    """Section 6 et onglet « Comparaison » : chaque site de l'audit précédent et de celui-ci, target et conso théorique
    avant / maintenant. Aucune valeur n'est complétée : absent d'un côté = n.d."""
    now = {d["site_id"].upper(): d for d in det}
    comp = []
    for sid in sorted(set(prev) | set(now)):
        a, d = prev.get(sid) or {}, now.get(sid) or {}
        ta, tb = a.get("target"), d.get("target_mois_l")
        ca, cb = a.get("conso"), d.get("conso_theorique_l")
        comp.append({"site_id": sid, "site_name": d.get("site_name"), "region": d.get("region"),
                     "presence": "Dans les deux audits" if a and d else ("Nouveau site" if d else "Absent maintenant"),
                     "target_avant_l": ta, "source_avant": a.get("source"), "target_l": tb, "source": d.get("target_source"),
                     "ecart_target_l": None if ta is None and tb is None else round((tb or 0) - (ta or 0), 3),
                     "changement_target": _change(ta, tb), "conso_avant_l": ca, "conso_l": cb,
                     "ecart_conso_l": None if ca is None and cb is None else round((cb or 0) - (ca or 0), 3),
                     "changement_conso": _change(ca, cb), "categorie_avant": a.get("categorie"), "categorie": d.get("categorie")})
    diffs = field_differences(prev, det)
    per_site = Counter(x["site_id"] for x in diffs if x["champ"] != "(site)")
    for c in comp:
        c["nb_champs_modifies"] = per_site.get(c["site_id"], 0)
        c["champs_modifies"] = ", ".join(x["champ"] for x in diffs if x["site_id"] == c["site_id"] and x["champ"] != "(site)") or None
    tot = lambda k: sum(c[k] or 0 for c in comp)  # noqa: E731
    cnt = lambda k: sum(1 for c in comp if c[k] is not None)  # noqa: E731
    out = [f"\n-- 6. Comparaison avec l'audit précédent ({name}) --",
           "Sites : " + " ; ".join(f"{k} {v}" for k, v in Counter(c["presence"] for c in comp).most_common()),
           f"Target du mois : {cnt('target_avant_l')} site(s), {_l(tot('target_avant_l'))} → {cnt('target_l')} site(s), "
           f"{_l(tot('target_l'))} (écart {_l(tot('target_l') - tot('target_avant_l'))})",
           "  " + " ; ".join(f"{k} {v}" for k, v in Counter(c["changement_target"] for c in comp).most_common()),
           f"Conso théorique : {cnt('conso_avant_l')} site(s), {_l(tot('conso_avant_l'))} → {cnt('conso_l')} site(s), "
           f"{_l(tot('conso_l'))} (écart {_l(tot('conso_l') - tot('conso_avant_l'))})",
           "  " + " ; ".join(f"{k} {v}" for k, v in Counter(c["changement_conso"] for c in comp).most_common()),
           f"Différences champ par champ : {sum(per_site.values())} valeur(s) modifiée(s) sur {len(per_site)} site(s) "
           "(onglet « Différences »)"]
    by_field = Counter(x["champ"] for x in diffs if x["champ"] != "(site)")
    if by_field:
        out.append("  Par champ : " + " ; ".join(f"{k} {v}" for k, v in by_field.most_common()))
    return out, comp


XLSX_COMP = (("Site ID", "site_id"), ("Nom du site", "site_name"), ("Région", "region"), ("Présence", "presence"),
             ("Target avant (L)", "target_avant_l"), ("Source du target avant", "source_avant"), ("Target maintenant (L)", "target_l"),
             ("Source du target maintenant", "source"), ("Écart target (L)", "ecart_target_l"), ("Changement target", "changement_target"),
             ("Conso théorique avant (L)", "conso_avant_l"), ("Conso théorique maintenant (L)", "conso_l"),
             ("Écart conso théorique (L)", "ecart_conso_l"), ("Changement conso théorique", "changement_conso"),
             ("Catégorie avant", "categorie_avant"), ("Catégorie maintenant", "categorie"),
             ("Nb de champs modifiés", "nb_champs_modifies"), ("Champs modifiés", "champs_modifies"))


def write_xlsx(path: str, lines: list[str], det: list[dict], comp: list[dict] | None = None,
               diffs: list[dict] | None = None) -> None:
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Synthèse"
    for line in lines:
        ws.append([line])
        if line.lstrip("\n").startswith("--"):
            ws.cell(ws.max_row, 1).font = Font(bold=True)
    ws.column_dimensions["A"].width = 140
    ws2 = wb.create_sheet("Par site")
    ws2.append([h for h, _ in XLSX_COLS])
    for d in sorted(det, key=lambda d: (d["categorie"] == CAT_OK, d["categorie"], -(d.get("variation_l") or 0))):
        ws2.append([_cell(d.get(k)) for _, k in XLSX_COLS])
    fill, font = PatternFill("solid", fgColor="1F3864"), Font(bold=True, color="FFFFFF")
    for i, c in enumerate(ws2[1], start=1):
        c.fill, c.font = fill, font
        c.alignment = Alignment(wrap_text=True, vertical="center")
        ws2.column_dimensions[get_column_letter(i)].width = 30 if i in (5, 19, 21, len(XLSX_COLS)) else 14
    ws2.freeze_panes = "B2"
    ws2.auto_filter.ref = ws2.dimensions
    ws3 = wb.create_sheet("Variation négative")
    ws3.append([h for h, _ in XLSX_NEG])
    for d in sorted((d for d in det if d.get("variation_l") is not None and d["variation_l"] < 0), key=lambda d: d["variation_l"]):
        ws3.append([_cell(d.get(k)) for _, k in XLSX_NEG])
    for i, c in enumerate(ws3[1], start=1):
        c.fill, c.font = fill, font
        c.alignment = Alignment(wrap_text=True, vertical="center")
        ws3.column_dimensions[get_column_letter(i)].width = 16
    ws3.freeze_panes = "B2"
    ws3.auto_filter.ref = ws3.dimensions
    ws4 = wb.create_sheet("Relevé terrain vs FMS")
    ws4.append([h for h, _ in XLSX_TERRAIN])
    order = {"En écart": 0, "Non comparable": 1, "Cohérent": 2}
    for d in sorted((d for d in det if d.get("tm_terrain_controle")), key=lambda d: (order.get(d["tm_terrain_controle"], 3), d["site_id"])):
        ws4.append([_cell(d.get(k)) for _, k in XLSX_TERRAIN])
    for i, c in enumerate(ws4[1], start=1):
        c.fill, c.font = fill, font
        c.alignment = Alignment(wrap_text=True, vertical="center")
        ws4.column_dimensions[get_column_letter(i)].width = 70 if i == 13 else 16
    ws4.freeze_panes = "B2"
    ws4.auto_filter.ref = ws4.dimensions
    if comp is not None:
        ws5 = wb.create_sheet("Comparaison", 1)
        ws5.append([h for h, _ in XLSX_COMP])
        for d in sorted(comp, key=lambda d: (-abs(d.get("ecart_target_l") or 0), d["site_id"])):
            ws5.append([_cell(d.get(k)) for _, k in XLSX_COMP])
        for i, c in enumerate(ws5[1], start=1):
            c.fill, c.font = fill, font
            c.alignment = Alignment(wrap_text=True, vertical="center")
            ws5.column_dimensions[get_column_letter(i)].width = 34 if i in (6, 8) else (60 if i == len(XLSX_COMP) else 16)
        ws5.freeze_panes = "B2"
        ws5.auto_filter.ref = ws5.dimensions
    if diffs is not None:
        ws6 = wb.create_sheet("Différences", 2)
        ws6.append([h for h, _ in XLSX_DIFF])
        for d in sorted(diffs, key=lambda d: (d["site_id"], d["champ"])):
            ws6.append([_cell(d.get(k)) for _, k in XLSX_DIFF])
        for i, c in enumerate(ws6[1], start=1):
            c.fill, c.font = fill, font
            c.alignment = Alignment(wrap_text=True, vertical="center")
            ws6.column_dimensions[get_column_letter(i)].width = {2: 26, 4: 30, 5: 30, 6: 30}.get(i, 16)
        ws6.freeze_panes = "B2"
        ws6.auto_filter.ref = ws6.dimensions
    for row in ws.iter_rows():   # sauts de ligne du rapport texte : retirés dans la cellule
        for c in row:
            if isinstance(c.value, str):
                c.value = c.value.lstrip("\n")
    wb.save(path)


class Command(BaseCommand):
    help = "Audit lecture seule : correctifs du 01/12/2026 appliqués ? conso théorique vs objectif, et où sont les litres manquants."

    def add_arguments(self, parser):
        prev = (date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        parser.add_argument("--mois", default=prev, help=f"AAAA-MM (défaut : mois précédent, {prev}).")
        parser.add_argument("--objectif", type=float, default=80000.0, help="Objectif de conso théorique du mois en litres (défaut 80 000).")
        parser.add_argument("--xlsx", default=None, help="Classeur Excel : Synthèse, Par site, Variation négative, Relevé terrain vs FMS.")
        parser.add_argument("--cache-seul", action="store_true", help="Aucune lecture Snowflake / ENOC : cache et base seulement.")
        parser.add_argument("--comparer", default=None,
                            help="Classeur d'un audit précédent (--xlsx) : section 6, onglet « Comparaison » (target et conso théorique avant / "
                                 "maintenant) et onglet « Différences » (chaque valeur modifiée, site par site et champ par champ).")

    def handle(self, *args, mois: str, objectif: float, xlsx: str | None, cache_seul: bool, comparer: str | None = None, **opts):
        from fuel_tracking.services import fuel_targets_calc as TC
        from fuel_tracking.services import stock_initial_sources as S

        import os

        from django.core.management.base import CommandError

        # Fichiers vérifiés AVANT les lectures Snowflake / ENOC (plusieurs minutes) : pas d'échec en toute fin d'audit.
        # Le /tmp d'un conteneur est vidé à chaque ./deploy.sh : garder les classeurs dans data_imports/ (dossier de l'hôte).
        if comparer and not os.path.isfile(comparer):
            raise CommandError(
                f"Classeur à comparer introuvable dans le conteneur : {comparer}. Le /tmp du conteneur est vidé à chaque "
                "déploiement ; produisez le classeur « avant » dans data_imports/ (conservé sur le serveur), par ex. "
                "--xlsx data_imports/audit_avant.xlsx, puis --comparer data_imports/audit_avant.xlsx.")
        if xlsx and os.path.dirname(xlsx) and not os.path.isdir(os.path.dirname(xlsx)):
            raise CommandError(f"Dossier de sortie introuvable : {os.path.dirname(xlsx)}")
        y, mo = map(int, mois.split("-"))
        d_from, d_to = date(y, mo, 1), date(y + (mo == 12), mo % 12 + 1, 1) - timedelta(days=1)
        w = self.stdout.write
        w(f"== Audit correctifs conso théorique — {mois} ({'cache seul' if cache_seul else 'Snowflake / ENOC en lecture seule'}) ==")
        # Lecture seule stricte : aucune synchro Snowflake ni rafraîchissement ENOC déclenché par l'affichage
        with mock.patch.object(S, "request_fact_days", lambda days: None), \
                mock.patch("fuel_tracking.tasks.refresh_ge_info.delay", lambda *a, **k: None, create=True):
            rows = screen_rows(d_from, d_to)
            msg = S.enrich(rows, fetch=not cache_seul)
        if msg:
            w(f"Message des sources : {msg}")
        b = TC.batch_for(mois)
        s = (b.summary or {}) if b else {}
        tb = None if b is None else {"id": b.pk, "fichier": b.file_name, "regle": s.get("regle"),
                                     **{k: s.get(k) for k in ("targets_new", "targets_new_sans_redevance", "targets_kpis",
                                                              "targets_kpis_sans_redevance", "targets_abaque")}}
        lines, det = report(rows, objectif, tb)
        comp = diffs = None
        if comparer:
            prev = read_previous(comparer)
            more, comp = compare_section(prev, det, os.path.basename(comparer))
            diffs = field_differences(prev, det)
            lines += more
        for line in lines:
            w(line)
        if xlsx:
            write_xlsx(xlsx, lines, det, comp, diffs)
            w(f"\nClasseur Excel : {xlsx} ({len(det)} sites)")

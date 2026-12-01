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
    if "Snowflake" in s:
        return "Snowflake (FACT_ENERGY_TARGETS_MTH)"
    if "Fuel & Grid Targets" in s:
        return "Fichier Fuel & Grid Targets (KPIs / abaque)"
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
        "conso_theorique_l": e.get("conso_theorique_l"), "conso_theorique_motif": e.get("conso_theorique_motif"),
        "conso_fuel_sensor_l": e.get("conso_fuel_sensor_l"), "variation_l": av.get("variation_l"),
        "target_mois_l": at.get("target_mois_l"), "target_source": target_kind(at.get("target_source")),
    }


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
        ok = regle == "target-fuel-calc-v2"
        out.append(f"Targets : lot #{targets_batch.get('id')} « {targets_batch.get('fichier')} », règle {regle or 'n.d.'} — "
                   + ("onglet New Target Senegal lu" if ok else "ANCIENNE RÈGLE : relancer ce lot (historique des imports → Relancer)"))
        if ok:
            out.append(f"  New Targets du fichier : {targets_batch.get('targets_new')} "
                       f"(dont {targets_batch.get('targets_new_sans_redevance')} sans redevance fuel)")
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
    return out, det


XLSX_COLS = (("Site ID", "site_id"), ("Nom du site", "site_name"), ("Région", "region"), ("Raccordement", "on_grid"),
             ("Catégorie", "categorie"), ("Type de GE", "type_ge"), ("PRP (kW)", "prp_kw"), ("Puissance retenue (kW)", "p_retenue_kw"),
             ("CPH (L/h)", "cph_l_h"), ("TM Index FMS (h)", "tm_index_fms_h"), ("TM compteur contrôleur (h)", "tm_controleur_h"),
             ("TM relevé de terrain (h)", "tm_terrain_h"), ("TM day_dg_on (h)", "tm_dg_on_h"), ("TM redresseur (h)", "tm_rectifier_h"),
             ("Source heures redresseur", "tm_rectifier_source"), ("Énergie GE (kWh)", "tm_kwh_ge"), ("TM retenu (h)", "tm_retenu_h"),
             ("Source TM retenu", "tm_source"), ("Compteur à vérifier", "tm_compteur_motif"),
             ("Conso théorique (L)", "conso_theorique_l"), ("Motif conso théorique", "conso_theorique_motif"),
             ("Conso Fuel Sensor (L)", "conso_fuel_sensor_l"), ("Variation de stock (L)", "variation_l"),
             ("Target du mois (L)", "target_mois_l"), ("Source du target", "target_source"))


def write_xlsx(path: str, lines: list[str], det: list[dict]) -> None:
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
        ws2.column_dimensions[get_column_letter(i)].width = 30 if i in (5, 19, 21) else 14
    ws2.freeze_panes = "B2"
    ws2.auto_filter.ref = ws2.dimensions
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
        parser.add_argument("--xlsx", default=None, help="Classeur Excel : Synthèse + Par site.")
        parser.add_argument("--cache-seul", action="store_true", help="Aucune lecture Snowflake / ENOC : cache et base seulement.")

    def handle(self, *args, mois: str, objectif: float, xlsx: str | None, cache_seul: bool, **opts):
        from fuel_tracking.services import fuel_targets_calc as TC
        from fuel_tracking.services import stock_initial_sources as S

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
        tb = None if b is None else {"id": b.pk, "fichier": b.file_name, "regle": s.get("regle"), "targets_new": s.get("targets_new"),
                                     "targets_new_sans_redevance": s.get("targets_new_sans_redevance")}
        lines, det = report(rows, objectif, tb)
        for line in lines:
            w(line)
        if xlsx:
            write_xlsx(xlsx, lines, det)
            w(f"\nClasseur Excel : {xlsx} ({len(det)} sites)")

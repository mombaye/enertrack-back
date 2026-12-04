"""
Audit LECTURE SEULE : extraction « energy_runtime » de l'équipe data (F. Paulus LOKO ROKA, une ligne par site et par jour, calculée
sur les points de 5 minutes) comparée aux puissances et temps de marche du Suivi Conso (bloc ESTIMATION), site par site, sur la
période de chaque site (lendemain de la Date initiale → Date finale, comme l'écran).

    docker compose exec web python manage.py comparer_energy_runtime /mnt/Suivi_carburant_prod/energy_runtime_oct26.csv --mois 2026-10
    docker compose exec web python manage.py comparer_energy_runtime fichier.xlsx --mois 2026-10 --csv /mnt/Suivi_carburant_prod/audit_puissances.csv
    (option --sites MBR_1582,ORG_1703 pour quelques sites)

Fichier : .csv (séparateur tabulation, « ; » ou « , », détecté) ou .xlsx ; la ligne d'en-tête (SITE_ID, LOCAL_DATE, …) est repérée
dans les 20 premières lignes. Agrégation de l'extraction sur la période du site :
  - heures : Σ GE_STATUS_1_RUNTIME_HOURS, Σ GE_ACTIVE_POWER_HOURS, Σ RECTIFIER_ACTIVE_HOURS ; énergie : Σ GE_REPORTED_ENERGY_KWH ;
  - puissance max = plus grande des max du jour ; min = plus petite des min positives du jour ;
  - médiane ≈ médiane des médianes du jour pondérée par les heures actives (l'extraction ne donne pas les points de 5 min) ;
  - % du temps : Σ durées basse (< P10 du jour) / milieu / haute (> P90 du jour) ÷ Σ heures actives.
Rien n'est écrit en base ni dans Snowflake.
"""
from __future__ import annotations

import csv
from datetime import date, datetime, timedelta
from unittest import mock

from django.core.management.base import BaseCommand, CommandError

NUM = ("GE_STATUS_1_RUNTIME_HOURS", "GE_ACTIVE_POWER_HOURS", "GE_REPORTED_ENERGY_KWH", "GE_MAX_POWER_KW", "GE_MIN_POSITIVE_POWER_KW",
       "GE_MEDIAN_ACTIVE_POWER_KW", "GE_LOW_POWER_DURATION_HOURS", "GE_MIDDLE_POWER_DURATION_HOURS", "GE_HIGH_POWER_DURATION_HOURS",
       "RECTIFIER_ACTIVE_HOURS", "RECTIFIER_MAX_POWER_KW", "RECTIFIER_MIN_POSITIVE_POWER_KW", "RECTIFIER_MEDIAN_ACTIVE_POWER_KW",
       "RECTIFIER_LOW_POWER_DURATION_HOURS", "RECTIFIER_MIDDLE_POWER_DURATION_HOURS", "RECTIFIER_HIGH_POWER_DURATION_HOURS",
       "TELEMETRY_RECEIVED_HOURS")


def _num(v):
    if v is None:
        return None
    s = str(v).strip().replace(" ", "").replace(" ", "")
    if s in ("", "-", "NULL", "None", "nan"):
        return None
    try:
        return float(s.replace(",", ".")) if s.count(",") == 1 and "." not in s else float(s)
    except ValueError:
        return None


def _day(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v or "").strip()[:10]
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def wmedian(pairs):
    """Médiane pondérée [(valeur, poids)] ; poids nuls ignorés ; aucune valeur → None."""
    xs = sorted((v, w) for v, w in pairs if v is not None and w and w > 0)
    tot = sum(w for _, w in xs)
    if not xs:
        return None
    acc = 0.0
    for v, w in xs:
        acc += w
        if acc >= tot / 2:
            return v
    return xs[-1][0]


def read_rows(path: str):
    """Lignes du fichier sous forme de dict (clé = en-tête), ligne d'en-tête repérée par SITE_ID et LOCAL_DATE."""
    import os

    if not os.path.isfile(path):
        dossier = os.path.dirname(path) or "."
        voisins = sorted(f for f in os.listdir(dossier) if f.lower().endswith((".csv", ".xlsx", ".xlsm"))) if os.path.isdir(dossier) else []
        raise CommandError(f"Fichier introuvable dans le conteneur : {path}. "
                           + (f"Fichiers .csv / .xlsx présents dans {dossier} : {', '.join(voisins[:30]) or 'aucun'}."
                              if os.path.isdir(dossier) else f"Le dossier {dossier} n'existe pas dans le conteneur."))
    if path.lower().endswith((".xlsx", ".xlsm")):
        import openpyxl

        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        it = wb.worksheets[0].iter_rows(values_only=True)
    else:
        f = open(path, newline="", encoding="utf-8-sig")
        sample = f.read(20000)
        f.seek(0)
        sep = "\t" if sample.count("\t") >= sample.count(";") and sample.count("\t") >= sample.count(",") else (
            ";" if sample.count(";") >= sample.count(",") else ",")
        it = csv.reader(f, delimiter=sep)
    head = None
    for n, row in enumerate(it):
        cells = [str(x).strip() if x is not None else "" for x in row]
        if head is None:
            if "SITE_ID" in cells and "LOCAL_DATE" in cells:
                head = cells
            elif n > 20:
                raise CommandError("Ligne d'en-tête (SITE_ID, LOCAL_DATE) introuvable dans les 20 premières lignes.")
            continue
        if any(cells):
            yield dict(zip(head, row))


def aggregate(days: list[dict]) -> dict:
    """Agrégat d'un site sur sa période (voir l'en-tête du module)."""
    s = lambda k: round(sum(d[k] for d in days if d.get(k) is not None), 2) if any(d.get(k) is not None for d in days) else None  # noqa: E731
    out = {"jours": len(days), "ge_status1_h": s("GE_STATUS_1_RUNTIME_HOURS"), "ge_actif_h": s("GE_ACTIVE_POWER_HOURS"),
           "ge_kwh": s("GE_REPORTED_ENERGY_KWH"), "rect_actif_h": s("RECTIFIER_ACTIVE_HOURS")}
    for p, act in (("GE", "GE_ACTIVE_POWER_HOURS"), ("RECTIFIER", "RECTIFIER_ACTIVE_HOURS")):
        k = "ge" if p == "GE" else "rect"
        mx = [d[f"{p}_MAX_POWER_KW"] for d in days if d.get(f"{p}_MAX_POWER_KW") is not None]
        mn = [d[f"{p}_MIN_POSITIVE_POWER_KW"] for d in days if d.get(f"{p}_MIN_POSITIVE_POWER_KW") is not None]
        out[f"{k}_max_kw"] = round(max(mx), 2) if mx else None
        out[f"{k}_min_kw"] = round(min(mn), 2) if mn else None
        med = wmedian([(d.get(f"{p}_MEDIAN_ACTIVE_POWER_KW"), d.get(act)) for d in days])
        out[f"{k}_mediane_kw"] = round(med, 2) if med is not None else None
        lo, mi, hi = (s(f"{p}_{x}_POWER_DURATION_HOURS") for x in ("LOW", "MIDDLE", "HIGH"))
        tot = sum(x for x in (lo, mi, hi) if x) or 0
        for nom, x in (("pct_bas", lo), ("pct_milieu", mi), ("pct_haut", hi)):
            out[f"{k}_{nom}"] = round(100 * x / tot, 1) if tot and x is not None else None
    return out


class Command(BaseCommand):
    help = "Audit lecture seule : extraction energy_runtime (équipe data) vs puissances et temps de marche du Suivi Conso."

    def add_arguments(self, parser):
        parser.add_argument("fichier")
        parser.add_argument("--mois", required=True, help="AAAA-MM du Suivi Conso")
        parser.add_argument("--sites", default=None)
        parser.add_argument("--csv", default=None, help="Détail par site (séparateur « ; »).")

    def handle(self, *args, fichier, mois, sites=None, csv=None, **opts):  # noqa: C901
        from fuel_tracking.management.commands.diagnose_conso_theorique import screen_rows
        from fuel_tracking.services import stock_initial_sources as S

        w = self.stdout.write
        filtre = {x.strip().upper() for x in sites.split(",")} if sites else None
        y, mo = map(int, mois.split("-"))
        d_from, d_to = date(y, mo, 1), date(y + (mo == 12), mo % 12 + 1, 1) - timedelta(days=1)
        with mock.patch.object(S, "request_fact_days", lambda days: None), \
                mock.patch("fuel_tracking.tasks.refresh_ge_info.delay", lambda *a, **k: None, create=True):
            rows = [r for r in screen_rows(d_from, d_to) if not filtre or r["site_id"].upper() in filtre]
            S.enrich(rows, fetch=False)
        ecran = {}
        for r in rows:
            a, b = (r.get("stock_initial_sources") or {}).get("date"), (r.get("stock_final_sources") or {}).get("date")
            if a and b:
                ecran[r["site_id"].upper()] = (date.fromisoformat(a), date.fromisoformat(b), r.get("estimation_theorique") or {})
        w(f"Suivi Conso {mois} : {len(ecran)} site(s) avec Date initiale et Date finale")

        par_site: dict[str, list] = {}
        lues = 0
        for x in read_rows(fichier):
            lues += 1
            sid, d = str(x.get("SITE_ID") or "").strip().upper(), _day(x.get("LOCAL_DATE"))
            if sid in ecran and d and ecran[sid][0] < d <= ecran[sid][1]:
                par_site.setdefault(sid, []).append({k: _num(x.get(k)) for k in NUM})
        w(f"Extraction : {lues} ligne(s) lue(s), {len(par_site)} site(s) du Suivi Conso couverts sur leur période")

        out = []
        for sid, (a, b, e) in sorted(ecran.items()):
            ag = aggregate(par_site.get(sid, []))
            ligne = {"site": sid, "periode": f"{a} -> {b}", "jours_periode": (b - a).days, "jours_extraction": ag["jours"],
                     "et_tm_retenu_h": e.get("tm_retenu_h"), "et_tm_source": e.get("tm_source"), "et_tm_dg_on_h": e.get("tm_dg_on_h"),
                     "data_ge_status1_h": ag["ge_status1_h"], "data_ge_actif_h": ag["ge_actif_h"],
                     "et_kwh_ge": e.get("tm_kwh_ge"), "data_kwh_ge": ag["ge_kwh"],
                     "et_tm_rect_h": e.get("tm_rectifier_h"), "data_rect_actif_h": ag["rect_actif_h"]}
            for k, pre in (("ge", "p_ge"), ("rect", "p_rect")):
                ligne.update({f"et_{k}_min_kw": e.get(f"{pre}_min_kw"), f"data_{k}_min_kw": ag[f"{k}_min_kw"],
                              f"et_{k}_mediane_kw": e.get(f"{pre}_kw"), f"data_{k}_mediane_kw": ag[f"{k}_mediane_kw"],
                              f"et_{k}_max_kw": e.get(f"{pre}_max_kw"), f"data_{k}_max_kw": ag[f"{k}_max_kw"],
                              f"et_{k}_pct_min": e.get(f"{pre}_pct_min"), f"et_{k}_pct_mediane": e.get(f"{pre}_pct_mediane"),
                              f"et_{k}_pct_crete": e.get(f"{pre}_pct_crete"), f"data_{k}_pct_bas": ag[f"{k}_pct_bas"],
                              f"data_{k}_pct_milieu": ag[f"{k}_pct_milieu"], f"data_{k}_pct_haut": ag[f"{k}_pct_haut"]})
            out.append(ligne)

        def ecart(et, da):
            return None if et is None or da is None else round(float(et) - float(da), 2)

        f = lambda v: "n.d." if v is None else f"{float(v):g}"  # noqa: E731
        w("\nSite      | Médiane GE ET / data | Max GE ET / data | Médiane redr. ET / data | Heures retenues ET / GE status 1 data")
        for x in out[:60] if not filtre else out:
            w(f"{x['site']:9} | {f(x['et_ge_mediane_kw']):>6} / {f(x['data_ge_mediane_kw']):<6} | {f(x['et_ge_max_kw']):>6} / "
              f"{f(x['data_ge_max_kw']):<6} | {f(x['et_rect_mediane_kw']):>6} / {f(x['data_rect_mediane_kw']):<6} | "
              f"{f(x['et_tm_retenu_h'])} ({x['et_tm_source'] or '-'}) / {f(x['data_ge_status1_h'])}")
        n = lambda a, b, tol: sum(1 for x in out if ecart(x[a], x[b]) is not None and abs(ecart(x[a], x[b])) > tol)  # noqa: E731
        w(f"\nÉcarts : médiane GE > 1 kW : {n('et_ge_mediane_kw', 'data_ge_mediane_kw', 1)} site(s) ; médiane redresseur > 0,5 kW : "
          f"{n('et_rect_mediane_kw', 'data_rect_mediane_kw', 0.5)} ; heures day_dg_on vs GE status 1 > 10 h : "
          f"{n('et_tm_dg_on_h', 'data_ge_status1_h', 10)} ; énergie GE > 10 kWh : {n('et_kwh_ge', 'data_kwh_ge', 10)}")
        if csv:
            with open(csv, "w", newline="", encoding="utf-8-sig") as fh:
                wr = __import__("csv").DictWriter(fh, fieldnames=list(out[0]) if out else ["site"], delimiter=";")
                wr.writeheader()
                wr.writerows(out)
            w(f"Détail écrit dans {csv} ({len(out)} site(s))")

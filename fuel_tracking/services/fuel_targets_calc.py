# fuel_tracking/services/fuel_targets_calc.py
"""
Target fuel mensuel CALCULÉ par site depuis le fichier « ESCO Senegal — Fuel & Grid Targets » (import TARGET_FUEL) :
  - onglet « Akt Inv. Senegal » : statut de paiement « Redevance Fuel facturée » (Oui / 0), Typologie facturée, Puissance Facturée,
    Date Facture ;
  - Redevance = Oui → target annuel = « KPIs par site » colonne « Genset fuel conso [L/y] » si le site y figure, sinon abaque
    « Senegal grid&fuel » (bloc « Genset fuel conso [L/yr] ») à l'intersection Typologie facturée × Puissance facturée ;
    target mensuel = annuel ÷ 12 (règle validée par l'utilisateur le 30/11/2026, contrôlée sur l'Output App Fuel d'octobre 2026) ;
  - Redevance = 0 → AUCUN target (pas de paiement de la Sonatel sur ce site) : le site est tracé avec son motif ;
  - ORDRE DE PRIORITÉ (règle v3, 01/12/2026 (après-midi) — reproduit la colonne « Reference Monthly Fuel Targets » de l'onglet Akt Inv.
    Senegal du closing d'octobre 2026, contrôlée site par site) : 1. « KPIs par site » si le site y figure, 2. sinon onglet
    « New Target Senegal » (colonne « Genset fuel conso [L/y] ») si le site y figure, ces deux onglets QUELLE QUE SOIT la
    redevance fuel ; 3. sinon, redevance « Oui » : abaque ; redevance « 0 » : pas de target. Onglet New Target facultatif.
    (v2 du 01/12/2026 : New Target avant KPIs — écartée, ne correspondait pas à la référence du closing.)
Stockage sans migration : une ligne FuelImportRow par site (raw_payload) dans le lot d'import ; FuelSiteTarget (écran
Comparaison) n'est pas touché. Lecture seule du fichier ; aucune valeur inventée (case vide ≠ 0).
"""
from __future__ import annotations

import calendar
from datetime import date

from fuel_tracking.services import stock_import_files as F

AKT, KPI, ABQ, NEW = "Akt Inv. Senegal", "KPIs par site", "Senegal grid&fuel", "New Target Senegal"
FORMAT = "Fuel & Grid Targets (calcul)"
ROWS_SHEET = "Targets fuel calculés"
RULE = "target-fuel-calc-v3"
M_KPI, M_ABQ = "KPIs par site (Genset fuel conso [L/y])", "Abaque Senegal grid&fuel (Typologie × Puissance facturées)"
M_NEW = "New Target Senegal (target annuelle à considérer dorénavant)"
SRC_CALC = "Fichier Fuel & Grid Targets — target annuel ÷ 12"
MOTIF_NON_FACTUREE = "redevance fuel non facturée (0) : pas de paiement de la Sonatel sur ce site, pas de target fuel"
CACHE_PREFIX = "fuel-si:target-calc:v3"


def _n(v) -> str:
    return " ".join(str(v if v is not None else "").replace("\n", " ").split()).strip().lower()


def _num(v) -> float | None:
    if isinstance(v, bool) or v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    x = F.parse_number(v)
    return float(x) if x is not None else None


def is_targets_file(sheet_names) -> bool:
    names = {_n(s) for s in sheet_names}
    return all(_n(s) in names for s in (AKT, KPI, ABQ))


def parse_akt(rows) -> tuple[date | None, dict[str, dict]]:
    """Onglet Akt : (Date Facture, {SITE: {redevance, typologie, puissance, row}}). En-tête : « Site ID » + « Redevance Fuel … »."""
    rows = list(rows)
    d_fact = None
    for row in rows[:10]:
        row = list(row or [])
        for i, c in enumerate(row):
            if _n(c) == "date facture":
                d_fact = next((F.parse_date(x) for x in row[i + 1:] if x not in (None, "")), None)
    for n, row in enumerate(rows[:30]):
        h = [_n(x) for x in (row or [])]
        col = lambda pref: next((i for i, x in enumerate(h) if x.startswith(pref)), None)
        i_site, i_red, i_typo, i_pui = col("site id"), col("redevance fuel"), col("typologie facturée"), col("puissance facturée")
        if i_site is None or i_red is None:
            continue
        out: dict[str, dict] = {}
        for k, r in enumerate(rows[n + 1:], start=n + 2):
            r = list(r or [])
            g = lambda i: r[i] if i is not None and i < len(r) else None
            sid = g(i_site)
            if not isinstance(sid, str) or not sid.strip():
                continue
            out.setdefault(sid.strip().upper(), {"redevance": g(i_red), "typologie": g(i_typo), "puissance": g(i_pui), "row": k,
                                                 "doublons": 0})
            if out[sid.strip().upper()]["row"] != k:
                out[sid.strip().upper()]["doublons"] += 1
        return d_fact, out
    raise ValueError(f"Onglet « {AKT} » : colonnes « Site ID » et « Redevance Fuel facturée » introuvables.")


def parse_kpis(rows) -> dict[str, float | None]:
    """Onglet « KPIs par site » : {SITE: Genset fuel conso [L/y] ou None (case vide / texte)}."""
    rows = list(rows)
    for n, row in enumerate(rows[:30]):
        h = [_n(x) for x in (row or [])]
        i_site = next((i for i, x in enumerate(h) if x == "site id"), None)
        i_fuel = next((i for i, x in enumerate(h) if x.startswith("genset fuel conso")), None)
        if i_site is None or i_fuel is None:
            continue
        out: dict[str, float | None] = {}
        for r in rows[n + 1:]:
            r = list(r or [])
            sid = r[i_site] if i_site < len(r) else None
            if isinstance(sid, str) and sid.strip():
                v = _num(r[i_fuel]) if i_fuel < len(r) else None
                out.setdefault(sid.strip().upper(), v if v is not None and v >= 0 else None)
        return out
    raise ValueError(f"Onglet « {KPI} » : colonnes « Site ID » et « Genset fuel conso [L/y] » introuvables.")


def parse_new(rows) -> dict[str, float | None]:
    """Onglet « New Target Senegal » : {SITE: target annuel [L/y] ou None}. En-tête : « CODE SITE ORANGE » (ou « Site ID ») +
    « Genset fuel conso [L/y] » (les colonnes mensuelles Juillet / Août / Septembre sont pour référence : non lues)."""
    rows = list(rows)
    for n, row in enumerate(rows[:30]):
        h = [_n(x) for x in (row or [])]
        i_site = next((i for i, x in enumerate(h) if x in ("code site orange", "site id")), None)
        i_fuel = next((i for i, x in enumerate(h) if x.startswith("genset fuel conso [l/y")), None)
        if i_site is None or i_fuel is None:
            continue
        out: dict[str, float | None] = {}
        for r in rows[n + 1:]:
            r = list(r or [])
            sid = r[i_site] if i_site < len(r) else None
            if isinstance(sid, str) and sid.strip():
                v = _num(r[i_fuel]) if i_fuel < len(r) else None
                out.setdefault(sid.strip().upper(), v if v is not None and v >= 0 else None)
        return out
    raise ValueError(f"Onglet « {NEW} » : colonnes « CODE SITE ORANGE » et « Genset fuel conso [L/y] » introuvables.")


def parse_abaque(rows) -> dict[str, dict[float, float]]:
    """Onglet « Senegal grid&fuel », bloc « Genset fuel conso [L/yr] » : {typologie normalisée: {puissance: L/an}}.
    Le bloc s'arrête au titre suivant (ex. « Grid Purchase [kWh/year] »)."""
    rows = [list(r or []) for r in rows]
    t = next((i for i, r in enumerate(rows) if any(_n(c).startswith("genset fuel conso") for c in r)), None)
    if t is None:
        raise ValueError(f"Onglet « {ABQ} » : bloc « Genset fuel conso [L/yr] » introuvable.")
    li = next((i for i in range(t, min(t + 5, len(rows)))
               if sum(1 for c in rows[i] if isinstance(c, (int, float)) and not isinstance(c, bool)) >= 3), None)
    if li is None:
        raise ValueError(f"Onglet « {ABQ} » : ligne des puissances introuvable sous le titre du bloc fuel.")
    loads = {j: float(c) for j, c in enumerate(rows[li]) if isinstance(c, (int, float)) and not isinstance(c, bool)}
    first = min(loads)
    out: dict[str, dict[float, float]] = {}
    for r in rows[li + 1:]:
        if any(isinstance(c, str) and "[" in c for c in r):
            break                                   # titre du bloc suivant
        lab = next((c for c in r[:first] if isinstance(c, str) and c.strip()), None)
        if lab is None:
            continue
        vals = {p: _num(r[j]) for j, p in loads.items() if j < len(r)}
        out.setdefault(_n(lab), {p: v for p, v in vals.items() if v is not None and v >= 0})
    return out


def compute(akt: dict, kpis: dict, abaque: dict, new: dict | None = None) -> dict[str, dict]:
    """{SITE: {redevance_fuel, typologie_facturee, puissance_facturee, target_annuel_l, target_mensuel_l, methode, motif}}.
    Ordre : KPIs par site, puis New Target Senegal (quelle que soit la redevance), puis abaque si redevance « Oui » ;
    site absent de l'onglet Akt mais présent dans New Target : ajouté (typologie / puissance facturées n.d.)."""
    new = new or {}
    out = {}
    akt = {**akt, **{sid: {"redevance": None, "typologie": None, "puissance": None, "row": 0, "doublons": 0}
                     for sid, v in new.items() if sid not in akt and v is not None}}
    for sid, a in akt.items():
        red = _n(a["redevance"])
        pui = _num(a["puissance"])
        e = {"redevance_fuel": None if a["redevance"] is None else str(a["redevance"]).strip(),
             "typologie_facturee": (str(a["typologie"]).strip() or None) if a["typologie"] is not None else None,
             "puissance_facturee": pui, "target_annuel_l": None, "target_mensuel_l": None, "methode": None, "motif": None,
             "row": a["row"], "doublons": a["doublons"]}
        if kpis.get(sid) is not None:
            e["target_annuel_l"], e["methode"] = kpis[sid], M_KPI
        elif new.get(sid) is not None:
            e["target_annuel_l"], e["methode"] = new[sid], M_NEW
        elif red in ("0", "0.0", "non"):
            e["motif"] = MOTIF_NON_FACTUREE
        elif red != "oui":
            e["motif"] = f"statut « Redevance Fuel facturée » non reconnu ({e['redevance_fuel'] or 'case vide'}) : target non calculé"
        else:
            row = abaque.get(_n(a["typologie"])) if a["typologie"] is not None else None
            if row is None:
                e["motif"] = (f"site absent de « {KPI} » et typologie facturée « {e['typologie_facturee'] or 'vide'} » "
                              f"absente de l'abaque : target non calculable")
            elif pui is None or pui not in row:
                e["motif"] = (f"site absent de « {KPI} » et puissance facturée {a['puissance'] if a['puissance'] not in (None, '') else 'vide'} "
                              f"absente de l'abaque pour « {e['typologie_facturee']} » : target non calculable")
            else:
                e["target_annuel_l"], e["methode"] = row[pui], M_ABQ
        if e["target_annuel_l"] is not None:
            e["target_mensuel_l"] = round(e["target_annuel_l"] / 12, 6)
        out[sid] = e
    return out


def process_targets_file(batch, file_bytes: bytes, file_name: str, sheets: dict) -> dict:
    """Import du fichier Fuel & Grid Targets : une ligne d'import par site de l'onglet Akt (raw_payload = calcul)."""
    from fuel_tracking.models import FuelImportRow as Row
    from fuel_tracking.services.stock_registry import SiteResolver

    d_fact, akt = parse_akt(sheets[_n(AKT)])
    if d_fact is None:
        raise ValueError(f"Onglet « {AKT} » : « Date Facture » introuvable (mois d'application des targets).")
    new = parse_new(sheets[_n(NEW)]) if _n(NEW) in sheets else {}
    res = compute(akt, parse_kpis(sheets[_n(KPI)]), parse_abaque(sheets[_n(ABQ)]), new)
    resolver = SiteResolver()
    ev = F.as_utc_datetime(d_fact)
    st = {"format": FORMAT, "regle": RULE, "date_facture": d_fact.isoformat(), "sites": len(res), "redevance_oui": 0,
          "redevance_non_facturee": 0, "targets_new": 0, "targets_new_sans_redevance": 0, "targets_kpis": 0, "targets_kpis_sans_redevance": 0, "targets_abaque": 0,
          "non_calculables": 0, "sites_inconnus": 0, "onglet_new_target": _n(NEW) in sheets}
    out = []
    for sid, e in res.items():
        resolved = resolver.resolve(sid)
        msgs = []
        if e["motif"] == MOTIF_NON_FACTUREE:
            st["redevance_non_facturee"] += 1
            msgs.append({"code": "REDEVANCE_FUEL_NON_FACTUREE", "message": f"Pas de target : {MOTIF_NON_FACTUREE}."})
        else:
            st["redevance_oui"] += _n(e["redevance_fuel"]) == "oui"
            if e["methode"] == M_NEW:
                st["targets_new"] += 1
                if _n(e["redevance_fuel"]) != "oui":
                    st["targets_new_sans_redevance"] += 1
                    msgs.append({"code": "NEW_TARGET_SANS_REDEVANCE", "message": "Target « New Target Senegal » retenu malgré une "
                                 f"redevance fuel « {e['redevance_fuel'] or 'case vide'} » (site absent de KPIs par site)."})
            elif e["methode"] == M_KPI:
                st["targets_kpis"] += 1
                if _n(e["redevance_fuel"]) != "oui":
                    st["targets_kpis_sans_redevance"] += 1
                    msgs.append({"code": "KPIS_SANS_REDEVANCE", "message": "Target « KPIs par site » retenu malgré une redevance "
                                 f"fuel « {e['redevance_fuel'] or 'case vide'} » (KPIs par site prioritaire, comme le closing)."})
            elif e["methode"] == M_ABQ:
                st["targets_abaque"] += 1
            else:
                st["non_calculables"] += 1
                msgs.append({"code": "TARGET_NON_CALCULABLE", "message": e["motif"]})
        if resolved is None:
            st["sites_inconnus"] += 1
            msgs.append({"code": "SITE_INCONNU", "message": "Site absent de Gestion des sites : target conservé sous l'identifiant brut."})
        if e["doublons"]:
            msgs.append({"code": "SITE_EN_DOUBLE", "message": f"Site présent {e['doublons'] + 1} fois dans l'onglet : première ligne retenue."})
        payload = {k: v for k, v in e.items() if k not in ("row", "doublons")}
        out.append(Row(batch=batch, sheet_name=ROWS_SHEET, row_number=e["row"], raw_payload={**payload, "date_facture": d_fact.isoformat()},
                       site_id_raw=sid[:128], site_id_resolved=resolved, event_datetime=ev,
                       validation_status=Row.ValidationStatus.WARNING if msgs else Row.ValidationStatus.ACCEPTED, messages=msgs,
                       row_fingerprint=F.fingerprint("TARGET_CALC", sid, d_fact.isoformat(), e["target_mensuel_l"])))
    Row.objects.bulk_create(out, batch_size=1000)
    return st


# ── Lecture pour le bloc « Vs TARGET » ─────────────────────────────────────────────────────────────────────────────────────────────
def current_batch():
    """Fichier Fuel & Grid Targets en vigueur : dernier lot accepté (Date Facture la plus récente, puis dernier reçu)."""
    from fuel_tracking.models import FuelImportBatch as B

    lots = list(B.objects.filter(source_type="TARGET_FUEL", status=B.Status.ACCEPTED, summary__format=FORMAT)
                .exclude(summary__has_key="annulation").only("pk", "file_name", "summary", "received_at"))
    return max(lots, key=lambda b: ((b.summary or {}).get("date_facture") or "", b.received_at), default=None)


FILTERS = {"tous", "target", "non_facturee", "non_calculable"}


def site_list(q: str = "", filtre: str = "tous") -> tuple[object, list[dict]]:
    """(lot en vigueur, lignes par site : typologie / puissance facturées, redevance fuel, méthode, targets, motif)."""
    from fuel_tracking.models import FuelImportRow as Row

    b = current_batch()
    if b is None:
        return None, []
    q = (q or "").strip().upper()
    out = []
    for raw, res, p, msgs in (Row.objects.filter(batch=b, sheet_name=ROWS_SHEET).order_by("site_id_raw")
                              .values_list("site_id_raw", "site_id_resolved", "raw_payload", "messages")):
        p = p or {}
        if q and q not in (raw or "").upper() and q not in (res or "").upper():
            continue
        kind = ("target" if p.get("target_mensuel_l") is not None else
                "non_facturee" if p.get("motif") == MOTIF_NON_FACTUREE else "non_calculable")
        if filtre in FILTERS - {"tous"} and kind != filtre:
            continue
        out.append({"site_id": res or raw, "site_id_fichier": raw, "site_connu": res is not None,
                    "typologie_facturee": p.get("typologie_facturee"), "puissance_facturee": p.get("puissance_facturee"),
                    "redevance_fuel": p.get("redevance_fuel"), "statut": kind, "methode": p.get("methode"),
                    "target_annuel_l": p.get("target_annuel_l"), "target_mensuel_l": p.get("target_mensuel_l"), "motif": p.get("motif"),
                    "alertes": [m.get("message") for m in msgs or [] if m.get("code") not in ("REDEVANCE_FUEL_NON_FACTUREE", "TARGET_NON_CALCULABLE")]})
    return b, out


def batch_for(month: str | None):
    """Dernier lot accepté du fichier Fuel & Grid Targets dont la Date Facture est ≤ fin du mois analysé (None sinon)."""
    from fuel_tracking.models import FuelImportBatch as B

    if not month:
        return None
    y, m = int(month[:4]), int(month[5:7])
    end = date(y, m, calendar.monthrange(y, m)[1]).isoformat()
    best = None
    for b in (B.objects.filter(source_type="TARGET_FUEL", status=B.Status.ACCEPTED, summary__format=FORMAT)
              .exclude(summary__has_key="annulation").only("pk", "file_name", "summary", "received_at")):
        d = (b.summary or {}).get("date_facture") or ""
        if d and d <= end and (best is None or (d, b.received_at) > ((best.summary or {}).get("date_facture"), best.received_at)):
            best = b
    return best


def targets_for(month: str | None) -> dict | None:
    """{"fichier", "date_facture", "sites": {SITE: payload}} du lot applicable au mois ; None si aucun fichier."""
    from django.core.cache import cache

    from fuel_tracking.models import FuelImportRow as Row

    b = batch_for(month)
    if b is None:
        return None
    key = f"{CACHE_PREFIX}:{b.pk}"
    hit = cache.get(key)
    if hit is not None:
        return hit
    sites: dict[str, dict] = {}
    for raw, res, p in Row.objects.filter(batch=b, sheet_name=ROWS_SHEET).values_list("site_id_raw", "site_id_resolved", "raw_payload"):
        for k in (res, raw):
            if k:
                sites.setdefault(k.strip().upper(), p)
    val = {"fichier": b.file_name, "date_facture": (b.summary or {}).get("date_facture"), "sites": sites}
    cache.set(key, val, 24 * 3600)
    return val

"""Contrôle de la valorisation grid (note du 22/12/2026, A6 ; réponse B3 proposée le 28/12/2026).

Les kWh réellement facturés par SENELEC sur un mois sont chiffrés par le moteur tarifaire d'EnerTrack (grille TariffRate
datée + paramètres GridParameter), puis comparés au montant HT de chaque facture. Si le moteur retrouve la facture à ±2 %
sur au moins 95 % des sites, la grille d'EnerTrack est celle qui fait foi (critère d'acceptation d'A6). Sinon, la ligne
TariffRate ou le paramètre en cause est à corriger — jamais le code. Lecture seule."""
from __future__ import annotations

import io
from collections import defaultdict
from datetime import date
from decimal import Decimal

SEUIL_PCT = Decimal("2")
CIBLE_PCT = 95


def _mois(m: str) -> tuple[date, date]:
    a, mm = (int(x) for x in m.split("-"))
    fin = date(a + (mm == 12), mm % 12 + 1, 1)
    return date(a, mm, 1), fin


def controler(mois: str) -> dict:
    from billing import senelec_engine as eng
    from billing.models import SonatelInvoice
    from certification.services.billing_check import compute_detail

    d1, d2 = _mois(mois)
    qs = (SonatelInvoice.objects.filter(date_debut_periode__gte=d1, date_debut_periode__lt=d2, montant_hors_tva__gt=0)
          .select_related("site").order_by("numero_compte_contrat"))
    par = defaultdict(lambda: {"factures": 0, "calculees": 0, "dans_seuil": 0, "ht_facture": Decimal(0), "ht_moteur": Decimal(0),
                               "kwh": Decimal(0), "energie_facture": Decimal(0), "cosphi_facture": Decimal(0), "cosphi_moteur": Decimal(0)})
    lignes, erreurs = [], defaultdict(int)
    for inv in qs.iterator():
        police = eng.normalize_police(inv.type_de_tarif) or "INCONNU"
        p = par[police]
        p["factures"] += 1
        res = compute_detail(inv)
        if not res.ok:
            erreurs[(res.erreur or "?")[:80]] += 1
            continue
        ht = eng.d(inv.montant_hors_tva)
        ecart = (res.htva / ht - 1) * 100
        kwh = eng.d(inv.conso_facturee)
        if kwh <= 0:
            kwh = eng.d(inv.nouvel_index_k1) - eng.d(inv.ancien_index_k1) + eng.d(inv.nouvel_index_k2) - eng.d(inv.ancien_index_k2)
        p["calculees"] += 1
        p["dans_seuil"] += abs(ecart) <= SEUIL_PCT
        p["ht_facture"] += ht
        p["ht_moteur"] += res.htva
        p["kwh"] += max(kwh, Decimal(0))
        p["energie_facture"] += eng.d(inv.montant_total_energie)
        p["cosphi_facture"] += eng.d(inv.montant_cosinus_phi)
        p["cosphi_moteur"] += res.montant_cosphi
        lignes.append({"site": inv.site.site_id if inv.site else "", "contrat": inv.numero_compte_contrat, "facture": inv.numero_facture,
                       "police": police, "kwh": float(kwh), "ht_facture": float(ht), "ht_moteur": float(res.htva), "ecart_pct": round(float(ecart), 2)})
    tot = {k: sum((v[k] for v in par.values()), Decimal(0) if k not in ("factures", "calculees", "dans_seuil") else 0)
           for k in next(iter(par.values()), {"factures": 0}).keys()} if par else {}

    def resume(v):
        c = v.get("calculees") or 0
        kwh = v.get("kwh") or Decimal(0)
        return {
            "factures": v.get("factures", 0), "calculees": c,
            "pct_dans_seuil": round(100 * v["dans_seuil"] / c, 1) if c else None,
            "ht_facture": round(float(v.get("ht_facture", 0))), "ht_moteur": round(float(v.get("ht_moteur", 0))),
            "ecart_total_pct": round(float((v["ht_moteur"] / v["ht_facture"] - 1) * 100), 2) if c and v["ht_facture"] else None,
            "prix_kwh_facture": round(float(v["ht_facture"] / kwh), 1) if kwh else None,
            "prix_kwh_moteur": round(float(v["ht_moteur"] / kwh), 1) if kwh else None,
            "cosphi_facture": round(float(v.get("cosphi_facture", 0))), "cosphi_moteur": round(float(v.get("cosphi_moteur", 0))),
        }

    t = resume(tot) if tot else None
    return {"mois": mois, "seuil": f"±{SEUIL_PCT} % sur au moins {CIBLE_PCT} % des factures",
            "par_police": {k: resume(v) for k, v in sorted(par.items())}, "total": t,
            "accepte": bool(t and t["pct_dans_seuil"] is not None and t["pct_dans_seuil"] >= CIBLE_PCT),
            "non_calculables": dict(erreurs), "lignes": sorted(lignes, key=lambda x: -abs(x["ecart_pct"]))}


def excel(r: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = "Par tarif"
    ws.append([f"Valorisation des kWh facturés de {r['mois']} par le moteur EnerTrack — critère {r['seuil']}"])
    ws["A1"].font = Font(bold=True)
    cols = ["factures", "calculees", "pct_dans_seuil", "ht_facture", "ht_moteur", "ecart_total_pct", "prix_kwh_facture",
            "prix_kwh_moteur", "cosphi_facture", "cosphi_moteur"]
    ws.append(["Tarif", "Factures", "Calculées", "% à ±2 %", "HT facturé", "HT moteur", "Écart total %", "Prix HT/kWh facturé",
               "Prix HT/kWh moteur", "Cos φ facturé", "Cos φ moteur"])
    for pol, v in list(r["par_police"].items()) + ([("TOTAL", r["total"])] if r["total"] else []):
        ws.append([pol] + [("n.d." if v[c] is None else v[c]) for c in cols])
    w = wb.create_sheet("Factures")
    w.append(["Site", "Contrat", "Facture", "Tarif", "kWh", "HT facturé", "HT moteur", "Écart %"])
    for x in r["lignes"]:
        w.append([x["site"], x["contrat"], x["facture"], x["police"], x["kwh"], x["ht_facture"], x["ht_moteur"], x["ecart_pct"]])
    if r["non_calculables"]:
        n = wb.create_sheet("Non calculables")
        n.append(["Motif", "Factures"])
        for k, v in r["non_calculables"].items():
            n.append([k, v])
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()

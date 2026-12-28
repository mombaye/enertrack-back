"""A9 de la note grid du 22/12/2026 : rejouer les batchs d'estimation d'une suite de mois et les comparer à la provision
du Grid Manager (fichier Provisions importé, ExternalEstimationUpload).

Pont mensuel EnerTrack − Grid Manager, refermé à 0 par construction (A7) :
* périmètre  : sites estimés d'un seul côté (montant entier de ce côté, signé) ;
* volume     : sites communs, (kWh EnerTrack − kWh GM) × prix moyen GM du site ;
* valorisation : sites communs, kWh EnerTrack × (prix EnerTrack − prix GM) ;
* non chiffré : sites communs dont l'un des deux montants ou kWh manque (montant EnerTrack − montant GM).
Lecture seule, sauf le relancement des batchs (qui remplace leurs résultats)."""
from __future__ import annotations

import io
import time
from decimal import Decimal

D0 = Decimal(0)


def mois_entre(de: str, a: str) -> list[tuple[int, int]]:
    y, m = (int(x) for x in de.split("-"))
    y2, m2 = (int(x) for x in a.split("-"))
    out = []
    while (y, m) <= (y2, m2):
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def totaux_batch(year: int, month: int) -> dict | None:
    from django.db.models import Count, Sum

    from estimation.models import EstimationBatch

    b = EstimationBatch.objects.filter(year=year, month=month).first()
    if b is None:
        return None
    r = b.results.filter(montant_estime__isnull=False).exclude(perimetre="HORS_SCOPE")
    agg = r.aggregate(n=Count("id"), kwh=Sum("conso_estimee_kwh"), montant=Sum("montant_estime"), cosphi=Sum("montant_cosphi"))
    return {"batch_id": b.id, "statut": b.status, "version_moteur": getattr(b, "version_moteur", ""), "sites": agg["n"],
            "kwh": float(agg["kwh"] or 0), "montant": float(agg["montant"] or 0),
            "cosphi": None if agg["cosphi"] is None else float(agg["cosphi"])}


def rejouer(year: int, month: int, attente_s: int = 30, delai_max_s: int = 3 * 3600, journal=print) -> dict:
    """Relance le batch du mois et attend sa fin (un seul batch à la fois). Retourne les totaux après rejeu."""
    from estimation.models import EstimationBatch
    from estimation.views import _reset_and_launch

    batch, _c, deja = _reset_and_launch(year, month, None)
    debut = time.monotonic()
    while deja:   # un autre batch tourne : on attend qu'il finisse, puis on relance le nôtre
        journal(f"  un autre batch est en cours ({batch.year}-{batch.month:02d}) : attente…")
        time.sleep(attente_s)
        if time.monotonic() - debut > delai_max_s:
            raise TimeoutError("autre batch toujours en cours")
        batch, _c, deja = _reset_and_launch(year, month, None)
    while True:
        batch.refresh_from_db()
        if batch.status == EstimationBatch.Status.DONE:
            return totaux_batch(year, month)
        if batch.status == EstimationBatch.Status.FAILED:
            raise RuntimeError(f"batch {year}-{month:02d} en échec")
        if time.monotonic() - debut > delai_max_s:
            raise TimeoutError(f"batch {year}-{month:02d} non terminé après {delai_max_s // 60} min")
        time.sleep(attente_s)


def pont(year: int, month: int) -> dict:
    """Pont EnerTrack − Grid Manager du mois, refermé à 0."""
    from estimation.models import EstimationBatch
    from estimation.tasks import _provision_gm

    b = EstimationBatch.objects.filter(year=year, month=month).first()
    et = {}
    if b is not None:
        for sid, kwh, mt in (b.results.exclude(perimetre="HORS_SCOPE").filter(montant_estime__isnull=False)
                             .values_list("site_id", "conso_estimee_kwh", "montant_estime")):
            et[sid] = (kwh, mt)
    prov, _ecartes = _provision_gm(year, month)
    gm = {}
    gm_sans_site = D0
    for sid, kwh, mt in prov.values_list("site_id", "conso_kwh", "montant"):
        if sid is None:
            gm_sans_site += mt or D0
            continue
        k0, m0 = gm.get(sid, (D0, D0))
        gm[sid] = (k0 + (kwh or D0), m0 + (mt or D0))
    p = {"perimetre_et_seul": D0, "perimetre_gm_seul": -gm_sans_site, "volume": D0, "valorisation": D0, "non_chiffre": D0}
    n = {"communs": 0, "et_seul": 0, "gm_seul": 0}
    for sid in set(et) | set(gm):
        e, g = et.get(sid), gm.get(sid)
        if g is None:
            p["perimetre_et_seul"] += e[1] or D0
            n["et_seul"] += 1
        elif e is None:
            p["perimetre_gm_seul"] -= g[1] or D0
            n["gm_seul"] += 1
        else:
            n["communs"] += 1
            ke, me = e[0] or D0, e[1] or D0
            kg, mg = g
            if ke > 0 and kg > 0 and mg > 0:
                pg, pe = mg / kg, me / ke
                p["volume"] += (ke - kg) * pg
                p["valorisation"] += ke * (pe - pg)
            else:
                p["non_chiffre"] += me - mg
    tot_et = sum((v[1] or D0 for v in et.values()), D0)
    tot_gm = sum((v[1] for v in gm.values()), D0) + gm_sans_site
    ecart = tot_et - tot_gm
    reste = ecart - sum(p.values(), D0)
    return {"mois": f"{year}-{month:02d}", "enertrack": float(tot_et), "grid_manager": float(tot_gm), "ecart": float(ecart),
            "ecart_pct": round(float(ecart / tot_gm * 100), 1) if tot_gm else None,
            **{k: float(v) for k, v in p.items()}, "reste": round(float(reste), 3), "sites": n,
            "provision_importee": bool(gm) or gm_sans_site != 0}


def excel(lignes: list[dict], avant: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = "Pont EnerTrack - GM"
    ws.append(["Mois", "EnerTrack (F HT)", "Grid Manager (F HT)", "Écart", "Écart %", "Périmètre : EnerTrack seul",
               "Périmètre : GM seul", "Volume", "Valorisation", "Non chiffré", "Reste (doit être 0)", "Sites communs",
               "Sites EnerTrack seul", "Sites GM seul", "EnerTrack avant rejeu"])
    for c in ws[1]:
        c.font = Font(bold=True)
    for x in lignes:
        a = avant.get(x["mois"])
        ws.append([x["mois"], x["enertrack"], x["grid_manager"], x["ecart"], x["ecart_pct"], x["perimetre_et_seul"],
                   x["perimetre_gm_seul"], x["volume"], x["valorisation"], x["non_chiffre"], x["reste"], x["sites"]["communs"],
                   x["sites"]["et_seul"], x["sites"]["gm_seul"], a["montant"] if a else "n.d."])
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()

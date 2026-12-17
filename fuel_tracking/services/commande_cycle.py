"""Lot R4 (addendum PO-1 § 4, 17/12/2026) — Commandes carburant : du fichier importé au cycle de commande.

Besoin par site (§ 4.2) :
    conso_jour = conso retenue CERTIFIÉE des 3 derniers mois complets / jours couverts      (pas la variation brute)
    besoin     = conso_jour × jours du mois + marge − stock actuel, arrondi au pas fournisseur (au-dessus)
    marge      = max(15 % × conso_jour × jours du mois ; marge minimale du site)                [À VALIDER]
  - stock inconnu (relevé absent ou de plus de 30 j) : pas de besoin, « relevé requis » ; jamais supposé nul ;
  - garde-fous : conso_jour > 99ᵉ centile du parc ou > capacité de la cuve par jour → « aberrant », exclu ;
  - stock final estimé = stock + besoin − conso du mois ≥ 0 toujours ; sinon défaut de calcul → erreur (jamais affiché).
Contrôles (§ 4.3) qui exigent une justification avant la validation Ops (étape 2) :
  SANS_CONSO (commande > 0, conso retenue = 0 sur 3 mois), SANS_GE_FIXE (site solaire seul ou sans GE fixe), ECART_20
  (écart > 20 % avec le besoin calculé ou avec la commande M-1), SANS_BESOIN (quantité sans besoin calculé), et par typologie
  facturée : écart > 20 % avec M-1.
Pendant la transition (§ 4.4), la quantité proposée est la référence Ops du mois quand elle existe, sinon le besoin calculé.
Les valeurs marquées [À VALIDER] sont des paramètres (PARAMS_DEFAUT), enregistrés dans le cycle à chaque calcul.
"""
from __future__ import annotations

import calendar
import math
from datetime import date, timedelta
from decimal import Decimal

PARAMS_DEFAUT = {
    "marge_pct": 0.15,          # [À VALIDER avec le Fuel Manager]
    "marge_min_l": 0.0,         # marge minimale du site : aucune source à ce jour → 0
    "arrondi_l": 100.0,         # pas de livraison fournisseur [À VALIDER : 100 L ?]
    "ecart_ops_pct": 0.20,      # étape 2 : écart à justifier
    "ecart_rappro_pct": 0.10,   # étape 5 : écart livré / commandé qui ouvre un ticket [À VALIDER]
    "releve_max_j": 30,
    "mois_historique": 3,
    "centile_aberrant": 0.99,
    "bascule_ecart_pct": 0.10,  # § 4.4 : bascule après 2 mois d'écart < 10 % [À VALIDER]
    "bascule_mois": 2,
}
A_VALIDER = ("marge_pct", "arrondi_l", "ecart_rappro_pct", "bascule_ecart_pct")
ETAPES = ("BESOIN", "VALIDATION_OPS", "BON_FOURNISSEUR", "LIVRAISON", "RAPPROCHEMENT")
ETAPE_LIBELLES = {"BESOIN": "1. Besoin calculé", "VALIDATION_OPS": "2. Validation Ops", "BON_FOURNISSEUR": "3. Bon fournisseur",
                  "LIVRAISON": "4. Livraison", "RAPPROCHEMENT": "5. Rapprochement"}
CONTROLES = {
    "SANS_CONSO": "Commande sans conso sur 3 mois",
    "SANS_GE_FIXE": "Site sans GE fixe (solaire seul, GE mobile…)",
    "ECART_20": "Écart de plus de 20 % (besoin calculé ou M-1)",
    "SANS_BESOIN": "Quantité sans besoin calculé",
}


class CalculIncoherent(ValueError):
    """Défaut de calcul (ex. stock final estimé négatif après commande) : doit lever une erreur, jamais s'afficher."""


def mois_bornes(mois: str) -> tuple[date, date]:
    y, m = (int(x) for x in mois.split("-"))
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def mois_precedents(mois: str, n: int) -> list[str]:
    a, _ = mois_bornes(mois)
    out = []
    for _ in range(n):
        a = (a - timedelta(days=1)).replace(day=1)
        out.append(a.strftime("%Y-%m"))
    return out


def centile(valeurs: list[float], q: float) -> float | None:
    """Centile au rang le plus proche (pas d'interpolation) ; None sans valeur."""
    v = sorted(valeurs)
    if not v:
        return None
    return v[max(0, math.ceil(q * len(v)) - 1)]


def arrondir(v: float, pas: float) -> float:
    return float(math.ceil(round(v, 6) / pas) * pas) if pas and v > 0 else max(0.0, round(v, 3))


def besoin_site(h: dict, stock: dict, jours_mois: int, p: dict, p99: float | None, aujourd_hui: date) -> dict:
    """Besoin d'un site. h = {conso_3m_l, jours_couverts, mois_certifies} (conso retenue certifiée) ; stock = {stock_l, date, capacite_l}."""
    out = {"conso_3m_l": h.get("conso_3m_l"), "jours_couverts": h.get("jours_couverts"), "mois_certifies": h.get("mois_certifies", 0),
           "conso_jour_l": None, "stock_actuel_l": stock.get("stock_l"), "date_stock": stock.get("date"), "capacite_l": stock.get("capacite_l"),
           "marge_l": None, "besoin_l": None, "stock_final_estime_l": None, "motif_calcul": ""}
    if not h.get("jours_couverts") or h.get("conso_3m_l") is None:
        return {**out, "statut_calcul": "SANS_HISTORIQUE", "motif_calcul": "aucune conso retenue certifiée sur les 3 derniers mois"}
    cj = float(h["conso_3m_l"]) / h["jours_couverts"]
    out["conso_jour_l"] = round(cj, 3)
    cap = stock.get("capacite_l")
    if (p99 is not None and cj > p99) or (cap and cj > float(cap)):
        raison = (f"conso {cj:.1f} L/j > capacité de la cuve ({float(cap):.0f} L) par jour" if cap and cj > float(cap)
                  else f"conso {cj:.1f} L/j > 99ᵉ centile du parc ({p99:.1f} L/j)")
        return {**out, "statut_calcul": "ABERRANT", "motif_calcul": raison + " : à vérifier"}
    if stock.get("stock_l") is None or stock.get("date") is None:
        return {**out, "statut_calcul": "RELEVE_REQUIS", "motif_calcul": "aucun relevé de stock"}
    age = (aujourd_hui - stock["date"]).days
    if age > p["releve_max_j"]:
        return {**out, "statut_calcul": "RELEVE_REQUIS", "motif_calcul": f"relevé de {age} j, plus de {p['releve_max_j']} j"}
    conso_mois = cj * jours_mois
    marge = max(p["marge_pct"] * conso_mois, p["marge_min_l"])
    besoin = arrondir(conso_mois + marge - float(stock["stock_l"]), p["arrondi_l"])
    final = round(float(stock["stock_l"]) + besoin - conso_mois, 3)
    if final < 0:
        raise CalculIncoherent(f"stock final estimé négatif ({final} L) après commande")
    return {**out, "statut_calcul": "CALCULE", "marge_l": round(marge, 3), "besoin_l": besoin, "stock_final_estime_l": final}


def controles_ligne(q, besoin, m1, conso_connue_3m, statut_ge: str, p: dict) -> list[dict]:
    """Contrôles levés par la quantité proposée ou validée q (L)."""
    out = []
    q = None if q is None else float(q)
    if not q or q <= 0:
        return out
    if conso_connue_3m is not None and float(conso_connue_3m) == 0:
        out.append({"code": "SANS_CONSO", "detail": f"{q:.0f} L commandés, conso retenue = 0 sur 3 mois"})
    if statut_ge != "GE_FIXE":
        out.append({"code": "SANS_GE_FIXE", "detail": f"statut GE : {statut_ge or 'non renseigné'} ; un GE mobile se commande sur une ligne GE mobile"})
    if besoin is None:
        out.append({"code": "SANS_BESOIN", "detail": f"{q:.0f} L sans besoin calculé"})
    else:
        b = float(besoin)
        if (b == 0 and q > 0) or (b > 0 and abs(q - b) / b > p["ecart_ops_pct"]):
            out.append({"code": "ECART_20", "detail": f"{q:.0f} L contre {b:.0f} L de besoin calculé"})
    if m1 and float(m1) > 0 and abs(q - float(m1)) / float(m1) > p["ecart_ops_pct"] and not any(c["code"] == "ECART_20" for c in out):
        out.append({"code": "ECART_20", "detail": f"{q:.0f} L contre {float(m1):.0f} L le mois précédent"})
    for c in out:
        c["libelle"] = CONTROLES[c["code"]]
    return out


def controles_typologie(lignes: list[dict], m1_par_typo: dict[str, float], p: dict) -> list[dict]:
    """Écart par typologie facturée de plus de 20 % par rapport à M-1 (ex. Hybrid Solar +157 %)."""
    tot: dict[str, float] = {}
    for x in lignes:
        if x.get("quantite_validee_l"):
            tot[x.get("typologie") or "—"] = tot.get(x.get("typologie") or "—", 0) + float(x["quantite_validee_l"])
    out = []
    for t, q in sorted(tot.items()):
        prev = m1_par_typo.get(t)
        if prev and prev > 0 and abs(q - prev) / prev > p["ecart_ops_pct"]:
            out.append({"typologie": t, "quantite_l": round(q, 1), "m1_l": round(prev, 1), "ecart_pct": round(100 * (q - prev) / prev, 1)})
    return out


def rapprochement(commande, livre, p: dict) -> dict:
    """Étape 5 : livré vs commandé ; écart > 10 % → ticket. Une valeur absente reste null."""
    if commande is None or livre is None:
        return {"ecart_l": None, "ecart_pct": None, "ticket": False}
    c, lv = float(commande), float(livre)
    ecart = round(lv - c, 3)
    pct = None if c == 0 else round(100 * ecart / c, 1)
    ticket = (c == 0 and lv > 0) or (pct is not None and abs(pct) > 100 * p["ecart_rappro_pct"])
    return {"ecart_l": ecart, "ecart_pct": pct, "ticket": ticket}


# ─── Lecture des données (base) ──────────────────────────────────────────────────────────────────────────────────────────

def historique_certifie(mois: list[str]) -> tuple[dict[str, dict], dict[str, float]]:
    """(site → {conso_3m_l, jours_couverts, mois_certifies}, site → conso retenue connue sur 3 mois, certifiée ou non) à partir
    des lignes de Suivis Consommations (mêmes valeurs, aucun second calcul)."""
    from fuel_tracking.services import stock_initial_sources as S
    from fuel_tracking.views_comparison import _cached_build

    cert: dict[str, dict] = {}
    connue: dict[str, float] = {}
    for m in mois:
        a, b = mois_bornes(m)
        try:
            rows = S.enriched_copy(_cached_build(a, b, {"date_debut": a.isoformat(), "date_fin": b.isoformat()})["rows"])
        except Exception:  # noqa: BLE001 — un mois sans bilan ne bloque pas le calcul (le site reste sans historique)
            continue
        for r in rows:
            sid = (r.get("site_id") or "").upper()
            av = r.get("analyse_variation") or {}
            var = av.get("variation_l")
            if var is None or not sid:
                continue
            connue[sid] = connue.get(sid, 0.0) + float(var)
            nj = S._interval_days(r)
            if (av.get("certification") or {}).get("statut") == "CERTIFIE" and nj and nj > 0:
                e = cert.setdefault(sid, {"conso_3m_l": 0.0, "jours_couverts": 0, "mois_certifies": 0})
                e["conso_3m_l"] += float(var)
                e["jours_couverts"] += nj
                e["mois_certifies"] += 1
    return cert, connue


def stocks_actuels() -> dict[str, dict]:
    """site → dernier relevé courant (le plus récent de Snowflake et ENOC), avec la capacité Snowflake."""
    from fuel_tracking.models import FuelStockSnapshot

    out = {}
    for s in FuelStockSnapshot.objects.filter(snapshot_year__isnull=True):
        cands = [(s.stock_snowflake_date, s.stock_snowflake_l), (s.stock_enoc_date, s.stock_enoc_l)]
        cands = [c for c in cands if c[0] is not None and c[1] is not None]
        d, v = max(cands, key=lambda c: c[0]) if cands else (None, None)
        out[s.site_id.upper()] = {"stock_l": None if v is None else float(v), "date": d,
                                  "capacite_l": None if s.capacity_snowflake_l is None else float(s.capacity_snowflake_l)}
    return out


def livraisons_enoc(mois: str) -> dict[str, float]:
    """Livraisons ENOC du mois par site (Truck / EYDON et cartes TOTAL), quantité réelle sinon approuvée (option G : ticket
    validé non clôturé = livraison) ; demandes rejetées exclues."""
    from django.db.models import Q

    from fuel_tracking.models import FuelEnocQualifiedMovement as M

    a, b = mois_bornes(mois)
    out: dict[str, float] = {}
    qs = (M.objects.filter(type_family__in=("TRUCK", "TOTAL_CARD")).exclude(execution_state="REJETEE")
          .filter(Q(actual_operation_at__date__range=(a, b)) | Q(actual_operation_at__isnull=True, approved_at__date__range=(a, b))))
    for sid, act, app in qs.values_list("site_id_resolved", "actual_quantity_l", "approved_quantity_l"):
        v = act if act is not None else app
        if sid and v is not None:
            out[sid.upper()] = out.get(sid.upper(), 0.0) + float(v)
    return out


def calculer(mois: str, user=None, params: dict | None = None, aujourd_hui: date | None = None,
             historique=None, stocks=None):
    """Étape 1 : (re)calcule les lignes du cycle. Les quantités et justifications saisies sont conservées. Refusé si gelé."""
    from django.db import transaction
    from django.utils import timezone

    from core.models import Site
    from fuel_tracking.models import FuelCommandeCycle, FuelCommandeLigne, FuelSuiviCommandeSite
    from fuel_tracking.services.perimetre_ge import ensemble

    p = {**PARAMS_DEFAUT, **(params or {})}
    aujourd_hui = aujourd_hui or timezone.localdate()
    cycle, _ = FuelCommandeCycle.objects.get_or_create(mois=mois)
    if cycle.gelee:
        raise ValueError("Commande gelée (bon fournisseur émis) : plus de recalcul.")
    cert, connue = historique if historique is not None else historique_certifie(mois_precedents(mois, p["mois_historique"]))
    stocks = stocks if stocks is not None else stocks_actuels()
    ge = ensemble()
    sites = {s.site_id.upper(): s for s in Site.objects.all()}
    ops = {r.site_id.upper(): r.commande_avec_marge_l for r in FuelSuiviCommandeSite.objects.filter(month_year=mois)}
    m1 = mois_precedents(mois, 1)[0]
    prev_cycle = {x.site_id: x.quantite_validee_l for x in FuelCommandeLigne.objects.filter(cycle__mois=m1)}
    m1_ops = {r.site_id.upper(): r.commande_avec_marge_l for r in FuelSuiviCommandeSite.objects.filter(month_year=m1)}
    perimetre = set(ge) if ge is not None else {k for k, v in sites.items() if (v.statut_ge or "") == "GE_FIXE"}
    perimetre |= set(ops)   # un site commandé par Ops hors GE fixe reste visible (contrôle SANS_GE_FIXE)
    jours = mois_bornes(mois)[1].day
    p99 = centile([v["conso_3m_l"] / v["jours_couverts"] for v in cert.values() if v["jours_couverts"]], p["centile_aberrant"])
    anciennes = {x.site_id: x for x in cycle.lignes.all()}
    with transaction.atomic():
        gardees = set()
        for sid in sorted(perimetre):
            site = sites.get(sid)
            b = besoin_site(cert.get(sid, {}), stocks.get(sid, {}), jours, p, p99, aujourd_hui)
            old = anciennes.get(sid)
            ref = ops.get(sid)
            m1v = prev_cycle.get(sid) if prev_cycle.get(sid) is not None else m1_ops.get(sid)
            q = old.quantite_validee_l if old and old.justifie_par else (ref if ref is not None else b["besoin_l"])
            statut_ge = (getattr(site, "statut_ge", None) or "") if site else ""
            champs = {**b, "site_name": getattr(site, "name", "") or "", "statut_ge": statut_ge,
                      "typologie": (getattr(site, "billing_typology", None) or "") if site else "",
                      "ref_ops_l": ref, "commande_m1_l": m1v, "quantite_validee_l": q, "conso_connue_3m_l": connue.get(sid),
                      "controles": controles_ligne(q, b["besoin_l"], m1v, connue.get(sid), statut_ge, p)}
            champs = {k: (Decimal(str(v)) if isinstance(v, float) else v) for k, v in champs.items()}
            FuelCommandeLigne.objects.update_or_create(cycle=cycle, site_id=sid, defaults=champs)
            gardees.add(sid)
        cycle.lignes.exclude(site_id__in=gardees).delete()
        etapes = cycle.etapes or {}
        etapes["BESOIN"] = {"statut": "FAIT", "par": getattr(user, "username", "auto"), "le": timezone.now().isoformat()}
        etapes.setdefault("VALIDATION_OPS", {"statut": "A_FAIRE"})
        cycle.etapes, cycle.parametres = etapes, p
        cycle.calcule_le, cycle.calcule_par = timezone.now(), getattr(user, "username", "auto")
        cycle.save()
    return cycle

"""
Suivis Stock — projection du stock et sites à risque, même process que le classeur
« Esco Senegal _Projection Stock & Sites a risque_v5.xlsx » (onglets 1 à 5 et Dashboard), à partir des données EnerTrack.

  1. DG RunTime Tracker       Rh par jour sur 41 jours (moteur CPH : source d'heures retenue par jour) ; Rh 7 j = base de projection.
  2. Fuel Consumption Tracker conso du jour = Rh × CPH du site ; conso retenue = Rh 7 j × CPH (repli : conso du dernier bilan).
  3. Fuel Deliveries Tracker  stock jour par jour : départ = relevé le plus récent (registre ou bilan), puis
                              veille + livraisons (Truck/EYDON, Carte Total, ponctions ±) − conso, plancher 0 ;
                              recalage sur la jauge finale d'un ticket ENOC ; écart fuel/vol = jauge avant − (veille − conso).
  4. Fuel Stock Tracker       seuil = max(plancher L ; jours d'autonomie × conso), date limite = passage sous le seuil − délai,
                              priorité selon la marge, quantité = min(cuve − stock ; N j de conso), projection 30 j sans livraison.
  5. Sites critiques / Dashboard : agrégats.

Différence assumée avec le fichier : un site sans aucun relevé a un stock INCONNU (None), jamais 0 L.
"""
from __future__ import annotations

import hashlib
import logging
import math
from dataclasses import dataclass
from datetime import date, timedelta

from django.conf import settings

logger = logging.getLogger(__name__)

FENETRE_J = 41
HORIZON_J = 30
CACHE_TTL = 600

PARAMS_DEFAUT = {
    "seuil_jours": 7.0,          # Seuil par défaut [jours d'autonomie] (onglet 4, I4)
    "seuil_min_l": 200.0,        # plancher du seuil en litres (onglet 4, col. AE)
    "delai_j": 5.0,              # Délai de ravitaillement par défaut [j] (N4)
    "commande_max_j": 30.0,      # Commande = au plus [j de conso] (AB4)
    "fraicheur_j": 15.0,         # Mesure fiable si âge ≤ [j] (AH4)
    "tolerance_target": 0.20,    # Tolérance vs target (onglet 1 AA4, onglet 2 V4)
    "jours_fms_min": 7,          # Jours FMS mini (onglet 1 AE4)
    "jours_derive": 7,           # Jours de dérive (onglet 1 AI4)
}

PRIORITES = ["1 · IMMÉDIAT", "2 · SOUS 3 J", "3 · SOUS 7 J", "4 · SOUS 14 J", "5 · > 14 J", "6 · SANS CONSO", "n.d. · STOCK INCONNU"]


def prix_litre() -> float | None:
    """Prix du litre [FCFA] : réglage FUEL_PRIX_LITRE_FCFA (le fichier v5 utilise 636). Absent → None (affiché n.d.)."""
    v = getattr(settings, "FUEL_PRIX_LITRE_FCFA", None)
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _f(v):
    return None if v is None else float(v)


def _moy(vals):
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


# ─── Onglets 1 et 2 : heures et conso ───────────────────────────────────────

def statut_ge(sans_ge: bool, rh: list, rh_moy, target_rh, p) -> str:
    """Onglet 1, col. U (sans le cas « reset compteur », que nos faits journaliers n'exposent pas)."""
    if sans_ge:
        return "SANS GE"
    n = sum(1 for v in rh if v is not None)
    if n == 0:
        return "SANS DONNÉE"
    if n < p["jours_fms_min"]:
        return "DONNÉES INSUFFISANTES"
    lim = None if not target_rh else target_rh * (1 + p["tolerance_target"])
    if lim is not None and rh_moy is not None and rh_moy > lim:
        return "CRITIQUE"
    if not target_rh or sum(1 for v in rh if v is not None and v > lim) >= p["jours_derive"]:
        return "À SURVEILLER"
    return "OK"


def statut_conso(st_ge: str, cph, target_j, conso_moy, conso_ret, conso: list, p) -> str:
    """Onglet 2, col. V."""
    if st_ge in ("SANS GE", "SANS DONNÉE", "DONNÉES INSUFFISANTES"):
        return st_ge
    if not cph:
        return "SANS CPH"
    if not target_j:
        return "À SURVEILLER"
    lim = target_j * (1 + p["tolerance_target"])
    if conso_moy is not None and conso_moy > lim:
        return "CRITIQUE"
    if (conso_ret or 0) > lim or sum(1 for v in conso if v is not None and v > lim) >= p["jours_derive"]:
        return "À SURVEILLER"
    return "OK"


# ─── Onglet 3 : grille de stock ─────────────────────────────────────────────

@dataclass
class Ticket:
    jour: date
    famille: str            # TRUCK | TOTAL_CARD | PONCTION
    quantite_l: float       # signée pour une ponction (+ entrée, − sortie)
    jauge_avant_l: float | None = None
    jauge_apres_l: float | None = None


def grille_stock(jours: list[date], conso_jour: list, ancre: tuple[date, float] | None, tickets: list[Ticket],
                 conso_ret: float | None) -> dict:
    """
    Stock en fin de journée sur la fenêtre. ancre = (date, litres) du relevé de départ. Avant la fenêtre, le stock est
    avancé avec les tickets et la conso retenue (onglet 3, col. AE). Sans ancre : tout reste None.
    """
    n = len(jours)
    vide = {"stock": [None] * n, "eydon": [0.0] * n, "total": [0.0] * n, "ponction": [0.0] * n, "ecart": [None] * n,
            "sous_zero": False, "recale_le": None}
    par_jour: dict[date, list[Ticket]] = {}
    for t in tickets:
        par_jour.setdefault(t.jour, []).append(t)
    for i, d in enumerate(jours):
        for t in par_jour.get(d, []):
            k = {"TRUCK": "eydon", "TOTAL_CARD": "total"}.get(t.famille, "ponction")
            vide[k][i] += t.quantite_l
    if ancre is None:
        return vide
    d0, s = ancre[0], float(ancre[1])
    out = vide
    debut = jours[0]
    sous_zero = False
    if d0 < debut:  # avance jusqu'à la veille de la fenêtre
        d = d0 + timedelta(days=1)
        while d < debut:
            entrees = sum(t.quantite_l for t in par_jour.get(d, []))
            brut = s + entrees - (conso_ret or 0)
            sous_zero |= brut < 0
            s = max(0.0, brut)
            apres = [t.jauge_apres_l for t in par_jour.get(d, []) if t.jauge_apres_l is not None]
            if apres:
                s, out["recale_le"] = max(apres), d
            d += timedelta(days=1)
    veille = s if d0 < debut else None
    for i, d in enumerate(jours):
        if d < d0:
            continue
        if d == d0:
            out["stock"][i] = veille = s
            continue
        c = conso_jour[i] if conso_jour[i] is not None else (conso_ret or 0)
        tk = par_jour.get(d, [])
        avant = [t.jauge_avant_l for t in tk if t.jauge_avant_l is not None]
        if avant:  # écart (v4) : niveau mesuré avant livraison − (stock veille − conso du jour) ; négatif = fuel manquant
            out["ecart"][i] = round(min(avant) - (veille - c), 0)
        brut = veille + out["eydon"][i] + out["total"][i] + out["ponction"][i] - c
        sous_zero |= brut < 0
        st = max(0.0, brut)
        apres = [t.jauge_apres_l for t in tk if t.jauge_apres_l is not None]
        if apres:  # recalage sur la jauge finale du refueling
            st, out["recale_le"] = max(apres), d
        out["stock"][i] = veille = st
    out["sous_zero"] = sous_zero
    return out


# ─── Onglet 4 : décision ────────────────────────────────────────────────────

def decision(stock, conso, capacite, d_donnees: date, date_mesure: date | None, sous_zero: bool, p) -> dict:
    """Seuil, autonomie, dates, quantité, priorité, mesure et projection sur HORIZON_J (onglet 4, col. AM à CC)."""
    r = {"seuil_l": None, "autonomie_j": None, "jours_avant_seuil": None, "date_passage_seuil": None, "date_limite_commande": None,
         "marge_j": None, "date_rupture": None, "quantite_a_commander_l": None, "priorite": None, "mesure": None,
         "alerte": None, "projection": [None] * HORIZON_J, "rang_cle": None}
    if stock is None:
        r["priorite"] = PRIORITES[6]
        r["mesure"] = "Stock inconnu"
        return r
    k = conso or 0
    r["seuil_l"] = round(max(p["seuil_min_l"], p["seuil_jours"] * k), 0)
    if k > 0:
        r["autonomie_j"] = round(stock / k, 1)
        r["jours_avant_seuil"] = 0.0 if stock <= r["seuil_l"] else round((stock - r["seuil_l"]) / k, 1)
        if stock / k <= 365:
            r["date_rupture"] = d_donnees + timedelta(days=int(max(0, stock) / k))
    elif stock <= r["seuil_l"]:
        r["jours_avant_seuil"] = 0.0
    j = r["jours_avant_seuil"]
    if j is not None:
        r["marge_j"] = round(j - p["delai_j"], 1)
        if j <= 365:
            r["date_passage_seuil"] = d_donnees + timedelta(days=math.ceil(j))
            r["date_limite_commande"] = r["date_passage_seuil"] - timedelta(days=int(p["delai_j"]))
        r["alerte"] = "À RAVITAILLER" if j <= 0 else "OK"
    m = r["marge_j"]
    r["priorite"] = (PRIORITES[5] if m is None else PRIORITES[0] if m <= 0 else PRIORITES[1] if m <= 3
                     else PRIORITES[2] if m <= 7 else PRIORITES[3] if m <= 14 else PRIORITES[4])
    if capacite:
        r["quantite_a_commander_l"] = round(max(0.0, min(capacite - max(0.0, stock), k * p["commande_max_j"])), 0)
    vieux = date_mesure is None or (d_donnees - date_mesure).days > p["fraicheur_j"]
    r["mesure"] = "À confirmer" if (vieux or sous_zero) else "Fiable"
    r["projection"] = [round(max(0.0, stock - k * (i + 1)), 0) for i in range(HORIZON_J)]
    r["rang_cle"] = (1_000_000 if m is None else m) - min(k, 999) / 1000
    return r


# ─── Lecture des données EnerTrack ──────────────────────────────────────────

def date_donnees() -> date:
    """Dernier jour couvert par les faits FMS journaliers (onglet 4, D4) ; à défaut hier."""
    from django.db.models import Max
    from django.utils import timezone

    from fuel_tracking.models import FuelSiteDailyFacts

    d = FuelSiteDailyFacts.objects.aggregate(m=Max("date"))["m"]
    hier = timezone.localdate() - timedelta(days=1)
    return min(d, hier) if d else hier


def _tickets(site_ids: set[str], debut: date, fin: date) -> dict[str, list[Ticket]]:
    """Tickets ENOC Truck, Carte Total et ponctions (rejetés exclus) ; date réelle, sinon de validation ; quantité réelle
    sinon approuvée (option G). Une ponction entre sur le site destinataire et sort du site source."""
    from django.db.models import Q

    from fuel_tracking.models import FuelEnocQualifiedMovement as M

    out: dict[str, list[Ticket]] = {}
    qs = (M.objects.filter(type_family__in=("TRUCK", "TOTAL_CARD", "PONCTION")).exclude(execution_state="REJETEE")
          .filter(Q(actual_operation_at__date__range=(debut, fin)) | Q(actual_operation_at__isnull=True, approved_at__date__range=(debut, fin))))
    for m in qs.values("site_id_resolved", "ponction_source_site_resolved", "type_family", "actual_operation_at", "approved_at",
                       "actual_quantity_l", "approved_quantity_l", "tank_level_before_l", "tank_level_after_l"):
        q = m["actual_quantity_l"] if m["actual_quantity_l"] is not None else m["approved_quantity_l"]
        quand = m["actual_operation_at"] or m["approved_at"]
        if q is None or quand is None:
            continue
        j = quand.date()
        dest = (m["site_id_resolved"] or "").upper()
        if dest in site_ids:
            out.setdefault(dest, []).append(Ticket(j, m["type_family"], float(q), _f(m["tank_level_before_l"]), _f(m["tank_level_after_l"])))
        src = (m["ponction_source_site_resolved"] or "").upper()
        if m["type_family"] == "PONCTION" and src and src in site_ids and src != dest:
            out.setdefault(src, []).append(Ticket(j, "PONCTION", -float(q)))
    return out


def _ancres(site_ids: set[str], d_donnees: date) -> dict[str, dict]:
    """Relevé de départ : le plus récent entre le stock retenu du registre et le stock final du dernier bilan."""
    from fuel_tracking.models import FuelStockBalance
    from fuel_tracking.services.stock_registry import fuel_stock_retained

    out: dict[str, dict] = {}
    for sid, r in fuel_stock_retained().items():
        k = sid.upper()
        if k in site_ids and r.get("stock_l") is not None and r.get("observation_datetime"):
            out[k] = {"date": r["observation_datetime"].date(), "stock_l": float(r["stock_l"]), "source": f"Registre ({r['source_type']})",
                      "capacite_l": r.get("capacity_l")}
    for b in (FuelStockBalance.objects.filter(stock_final_l__isnull=False, date_stock_final__isnull=False)
              .order_by("site_id", "-date_stock_final").values("site_id", "stock_final_l", "date_stock_final", "source_stock_final", "conso_journaliere_l")):
        k = (b["site_id"] or "").upper()
        if k not in site_ids:
            continue
        cur = out.get(k)
        d = b["date_stock_final"].date()
        if d <= d_donnees and (cur is None or d > cur["date"]):
            out[k] = {"date": d, "stock_l": float(b["stock_final_l"]), "source": f"Bilan ({b['source_stock_final'] or 'stock final'})",
                      "capacite_l": (cur or {}).get("capacite_l")}
        out.setdefault(k, {})["conso_bilan_l"] = out[k].get("conso_bilan_l") or _f(b["conso_journaliere_l"])
    return out


def _capacites(site_ids: set[str]) -> dict[str, float]:
    from django.db.models import Sum

    from fuel_tracking.models import FuelTankMaster

    out = {}
    for r in (FuelTankMaster.objects.filter(active=True).exclude(validation_status="REJETEE").values("site_id")
              .annotate(c=Sum("capacity_l"))):
        k = (r["site_id"] or "").upper()
        if k in site_ids and r["c"]:
            out[k] = float(r["c"])
    return out


def _targets(site_ids: set[str]) -> dict[str, float]:
    from fuel_tracking.models import FuelSiteTarget

    return {r["site_id"].upper(): float(r["target_mensuel_l"]) for r in
            FuelSiteTarget.objects.filter(is_active=True).values("site_id", "target_mensuel_l") if r["site_id"].upper() in site_ids}


def _cph_fichier(site_ids: set[str]) -> dict[str, float]:
    """CPH du fichier Base GE (dernier mois connu) : repli quand le moteur n'a pas de CPH calculée sur la fenêtre."""
    from fuel_tracking.models import FuelConsommationMonthly

    out = {}
    for sid, v in (FuelConsommationMonthly.objects.filter(cph_lph_fichier__isnull=False).order_by("site_id", "-month_year")
                   .values_list("site_id", "cph_lph_fichier")):
        out.setdefault(sid.upper(), float(v))
    return {k: v for k, v in out.items() if k in site_ids}


def calculer(d_donnees: date | None = None, params: dict | None = None) -> dict:
    from fuel_tracking.services import cph_engine as E
    from fuel_tracking.services.cph_service import compute_period

    p = {**PARAMS_DEFAUT, **(params or {})}
    D = d_donnees or date_donnees()
    jours = [D - timedelta(days=FENETRE_J - 1 - i) for i in range(FENETRE_J)]
    cph_rows = compute_period(jours[0], D, include_out_of_scope=True)
    sites = {r["site_id"].upper(): r for r in cph_rows}
    ids = set(sites)
    ancres = _ancres(ids, D)
    tickets = _tickets(ids, jours[0] - timedelta(days=92), D)
    caps = _capacites(ids)
    targets = _targets(ids)
    cph_f = _cph_fichier(ids)

    lignes = []
    for sid, r in sorted(sites.items()):
        sans_ge = r.get("perimetre") == E.PERIMETRE_SANS_GE
        daily = {x["date"]: x for x in (r.get("daily") or [])}
        rh = [_f((daily.get(d) or {}).get("runtime_h")) for d in jours]
        src_h = [(daily.get(d) or {}).get("runtime_source") for d in jours]
        cph = _f(r.get("cph_moy_l_h")) or cph_f.get(sid)
        cph_src = "Moteur CPH" if r.get("cph_moy_l_h") else ("Base GE (fichier)" if sid in cph_f else None)
        target = targets.get(sid)
        target_j = target / 30.5 if target else None
        target_rh = (target_j / cph) if (target_j and cph) else None
        rh_moy = _moy(rh)
        rh_7 = _moy(rh[-7:])
        conso = [None if (h is None or not cph) else round(h * cph, 1) for h in rh]
        a = ancres.get(sid) or {}
        conso_ret = (rh_7 * cph) if (rh_7 is not None and cph) else a.get("conso_bilan_l")
        conso_src = "Rh 7 j × CPH" if (rh_7 is not None and cph) else ("Conso du dernier bilan" if conso_ret is not None else None)
        st_ge = statut_ge(sans_ge, rh, rh_moy, target_rh, p)
        st_c = statut_conso(st_ge, cph, target_j, _moy(conso), conso_ret, conso, p)
        ancre = (a["date"], a["stock_l"]) if a.get("stock_l") is not None else None
        g = grille_stock(jours, conso, ancre, tickets.get(sid, []), conso_ret)
        stock = g["stock"][-1] if ancre else None
        cap = caps.get(sid) or a.get("capacite_l")
        date_mesure = g["recale_le"] or (a.get("date") if ancre else None)
        if g["recale_le"] and ancre and g["recale_le"] < a["date"]:
            date_mesure = a["date"]
        dec = decision(stock, conso_ret, cap, D, date_mesure, g["sous_zero"], p)
        dernier = max((t.jour for t in tickets.get(sid, []) if t.quantite_l > 0 and t.famille != "PONCTION"), default=None)
        lignes.append({
            "site_id": sid, "site_name": r.get("site_name"), "region": r.get("zone"), "type_ge": r.get("ge_label"),
            "kva": _f(r.get("ge_kva")), "sans_ge": sans_ge, "target_l_mois": target,
            # onglet 1
            "rh": [None if v is None else round(v, 2) for v in rh], "rh_sources": src_h, "jours_fms": sum(1 for v in rh if v is not None),
            "rh_moy": None if rh_moy is None else round(rh_moy, 2), "rh_7j": None if rh_7 is None else round(rh_7, 2),
            "tendance_7j": (round(rh_7 / rh_moy - 1, 3) if (rh_7 is not None and rh_moy) else None),
            "target_rh": None if target_rh is None else round(target_rh, 2), "statut_ge": st_ge,
            # onglet 2
            "cph_l_h": None if cph is None else round(cph, 3), "cph_source": cph_src, "target_l_j": None if target_j is None else round(target_j, 1),
            "conso": conso, "conso_fenetre_l": round(sum(v for v in conso if v is not None), 0) if any(v is not None for v in conso) else None,
            "conso_7j_l": None if _moy(conso[-7:]) is None else round(_moy(conso[-7:]), 1),
            "conso_retenue_l_j": None if conso_ret is None else round(conso_ret, 1), "conso_source": conso_src,
            "ecart_target_pct": (round(conso_ret / target_j - 1, 3) if (conso_ret is not None and target_j) else None), "statut_conso": st_c,
            # onglet 3
            "ancre_date": a.get("date") if ancre else None, "ancre_stock_l": a.get("stock_l") if ancre else None,
            "ancre_source": a.get("source") if ancre else None, "recale_le": g["recale_le"],
            "grille_stock": [None if v is None else round(v, 0) for v in g["stock"]], "grille_eydon": g["eydon"], "grille_total": g["total"],
            "grille_ponction": g["ponction"], "grille_ecart": g["ecart"],
            "livre_eydon_l": round(sum(g["eydon"]), 0), "livre_total_l": round(sum(g["total"]), 0), "ponctions_l": round(sum(g["ponction"]), 0),
            "ecart_total_l": round(sum(v for v in g["ecart"] if v is not None), 0) if any(v is not None for v in g["ecart"]) else None,
            "nb_ecarts_50": sum(1 for v in g["ecart"] if v is not None and v < -50),
            "jours_avec_livraison": sum(1 for i in range(FENETRE_J) if g["eydon"][i] + g["total"][i] > 0),
            "dernier_passage": dernier, "jours_depuis_passage": (D - dernier).days if dernier else None,
            # onglet 4
            "capacite_l": cap, "stock_l": None if stock is None else round(stock, 0),
            "actualisation": ("NON RENSEIGNÉ" if not ancre else "ACTUALISÉ" if (D - date_mesure).days <= p["fraicheur_j"] else "À RAFRAÎCHIR"),
            **dec,
        })
    classes = sorted((l for l in lignes if l["rang_cle"] is not None), key=lambda l: (l["rang_cle"], l["site_id"]))
    for i, l in enumerate(classes, 1):
        l["rang"] = i
    for l in lignes:
        l.setdefault("rang", None)
    return {"date_donnees": D, "jours": jours, "parametres": p, "prix_litre": prix_litre(), "lignes": lignes}


def calculer_cache(params: dict | None = None) -> dict:
    """calculer() mis en cache 10 min, versionné par les données du moteur CPH. Cache indisponible → calcul direct."""
    from django.core.cache import cache

    from fuel_tracking.services.cph_service import data_version

    D = date_donnees()
    key = "fuel_stock_proj:" + hashlib.sha1(repr((D, sorted((params or {}).items()), data_version())).encode()).hexdigest()
    try:
        res = cache.get(key)
    except Exception:
        logger.warning("[stock_projection] cache indisponible", exc_info=True)
        res = None
    if res is None:
        res = calculer(D, params)
        try:
            cache.set(key, res, CACHE_TTL)
        except Exception:
            logger.warning("[stock_projection] écriture cache impossible", exc_info=True)
    return res


# ─── Dashboard ──────────────────────────────────────────────────────────────

def tableau_de_bord(res: dict) -> dict:
    """Feuille « Dashboard » : 7 indicateurs, carte de chaleur région × jour, régions ≤ 7 j, top 15, historique, 5 phrases."""
    L = res["lignes"]
    D = res["date_donnees"]
    px = res["prix_litre"]
    connus = [l for l in L if l["stock_l"] is not None]
    pr = lambda n: [l for l in L if (l["priorite"] or "").startswith(n)]
    imm, s3, s7 = pr("1 ·"), pr("2 ·"), pr("3 ·")
    q = lambda ls: round(sum(l["quantite_a_commander_l"] or 0 for l in ls), 0)
    sec7 = [l for l in connus if l["date_rupture"] and l["date_rupture"] <= D + timedelta(days=7)]
    sec14 = [l for l in connus if l["date_rupture"] and l["date_rupture"] <= D + timedelta(days=14)]
    prio = imm + s3 + s7
    a_conf = [l for l in prio if l["mesure"] == "À confirmer"]
    stock_parc = round(sum(l["stock_l"] for l in connus), 0)
    stock_j30 = round(sum(l["projection"][-1] or 0 for l in connus), 0)
    conso_parc = round(sum(l["conso_retenue_l_j"] or 0 for l in connus), 0)
    kpis = {
        "sites_suivis": len(L), "sites_ge": sum(1 for l in L if not l["sans_ge"]), "sites_sans_ge": sum(1 for l in L if l["sans_ge"]),
        "stocks_a_confirmer": sum(1 for l in L if l["mesure"] == "À confirmer"), "stocks_inconnus": len(L) - len(connus),
        "stock_parc_l": stock_parc, "valeur_parc_fcfa": None if px is None else round(stock_parc * px, 0),
        "immediat": len(imm), "immediat_qte_l": q(imm), "immediat_stock_nul": sum(1 for l in imm if (l["stock_l"] or 0) <= 0),
        "sous_7j": len(s3) + len(s7), "sous_7j_qte_l": q(s3 + s7), "sous_3j": len(s3),
        "a_sec_7j": len(sec7), "a_sec_14j": len(sec14),
        "a_confirmer_prioritaires": len(a_conf), "prioritaires": len(prio),
        "stock_j30_l": stock_j30, "evolution_j30": (round(stock_j30 / stock_parc - 1, 3) if stock_parc else None), "conso_parc_l_j": conso_parc,
    }
    regions = sorted({l["region"] or "Sans région" for l in L})
    heat = []
    for reg in regions + ["Parc"]:
        ls = [l for l in connus if reg == "Parc" or (l["region"] or "Sans région") == reg]
        jours = [sum(1 for l in ls if l["seuil_l"] is not None and l["projection"][k] is not None and l["projection"][k] < l["seuil_l"])
                 for k in range(HORIZON_J)]
        heat.append({"region": reg, "jours": jours, "max": max(jours) if jours else 0})
    par_region = []
    for reg in regions:
        ls = [l for l in L if (l["region"] or "Sans région") == reg]
        c = {k: sum(1 for l in ls if (l["priorite"] or "").startswith(k)) for k in ("1 ·", "2 ·", "3 ·")}
        par_region.append({"region": reg, "immediat": c["1 ·"], "sous_3j": c["2 ·"], "sous_7j": c["3 ·"], "total_7j": sum(c.values())})
    top = [l for l in sorted((l for l in L if l["rang"]), key=lambda l: l["rang"])][:15]
    top_rows = [{k: l[k] for k in ("rang", "site_id", "site_name", "region", "stock_l", "seuil_l", "autonomie_j", "date_limite_commande",
                                   "date_rupture", "quantite_a_commander_l", "priorite", "mesure", "capacite_l")} for l in top]
    projection_parc = [round(sum(l["projection"][k] or 0 for l in connus), 0) for k in range(HORIZON_J)]
    sous_seuil_parc = heat[-1]["jours"] if heat else []
    hist = []
    for i, d in enumerate(res["jours"]):
        rh = [l["rh"][i] for l in L if l["rh"][i] is not None and not l["sans_ge"]]
        hist.append({"date": d, "rh_moyen": round(sum(rh) / len(rh), 2) if rh else None,
                     "conso_parc_l": round(sum(l["conso"][i] or 0 for l in L), 0),
                     "livraisons_l": round(sum(l["grille_eydon"][i] + l["grille_total"][i] for l in L), 0)})
    c7 = _moy([h["conso_parc_l"] for h in hist[-7:]])
    cf = _moy([h["conso_parc_l"] for h in hist])
    l7 = _moy([h["livraisons_l"] for h in hist[-7:]])
    expo = max(par_region, key=lambda r: r["total_7j"]) if par_region else None
    fmt = lambda v: f"{v:,.0f}".replace(",", " ")
    retenir = [
        f"Au {D:%d/%m}, {kpis['immediat']} sites sont à ravitailler immédiatement (stock déjà sous le seuil ou délai de livraison dépassé) "
        f"et {kpis['sous_7j']} autres sous 7 jours : {fmt(kpis['immediat_qte_l'] + kpis['sous_7j_qte_l'])} L à commander au total "
        f"(au plus {res['parametres']['commande_max_j']:.0f} jours de conso par site, dans la limite de la cuve).",
        (f"Région la plus exposée : {expo['region']} ({expo['total_7j']} sites à ravitailler sous 7 jours). Sans livraison, "
         f"{kpis['a_sec_7j']} sites sont ou seront à sec d'ici le {(D + timedelta(days=7)):%d/%m}.") if expo else None,
        f"{kpis['a_confirmer_prioritaires']} des {kpis['prioritaires']} sites prioritaires ont une mesure de stock à confirmer (mesure trop "
        f"ancienne ou bilan sous zéro) : faire vérifier le niveau sur place avant d'engager le camion.",
        (f"Conso du parc sur les 7 derniers jours : {fmt(c7)} L/j ({(c7 / cf - 1) * 100:+.0f} % vs la moyenne de la fenêtre) ; "
         f"livraisons : {fmt(l7 or 0)} L/j en moyenne sur 7 jours.") if (c7 and cf) else None,
        f"Sans livraison, le stock du parc passe de {fmt(stock_parc)} L à {fmt(stock_j30)} L en {HORIZON_J} jours ; "
        f"{sous_seuil_parc[-1] if sous_seuil_parc else 0} sites seraient sous leur seuil au {(D + timedelta(days=HORIZON_J)):%d/%m}.",
        (f"{kpis['stocks_inconnus']} sites n'ont aucun relevé de stock : ils sont listés à part (« stock inconnu »), jamais comptés à 0 L."
         if kpis["stocks_inconnus"] else None),
    ]
    return {"date_donnees": D, "parametres": res["parametres"], "prix_litre": px, "kpis": kpis,
            "jours_projection": [D + timedelta(days=k + 1) for k in range(HORIZON_J)], "heatmap": heat, "regions": par_region,
            "top": top_rows, "projection_parc_l": projection_parc, "historique": hist, "retenir": [r for r in retenir if r]}


# ─── Détail au clic sur les graphes du tableau de bord ──────────────────────
CHAMPS_SITE = ("site_id", "site_name", "region", "stock_l", "seuil_l", "conso_retenue_l_j", "capacite_l", "date_passage_seuil",
               "date_limite_commande", "date_rupture", "quantite_a_commander_l", "priorite", "mesure", "rang")


def _reg(l: dict) -> str:
    return l["region"] or "Sans région"


def zoom(res: dict, type_: str, jour: date | None = None, region: str | None = None, tous: bool = False) -> dict:
    """Ce qu'il y a derrière un point des graphes, toujours tiré du même calcul que le tableau de bord.

    - « seuil » (carte de chaleur, projection du parc) : sites sous leur seuil le jour projeté `jour` (région ou tout le parc) ;
    - « region » (barres par région) : sites à ravitailler sous 7 jours de la région ;
    - « jour » (historique) : mouvements du jour passé `jour` par site (livraisons EYDON / TOTAL, ponctions, conso, stock, écart) ;
      par défaut seuls les sites avec un mouvement ou un écart < −50 L, `tous` = tous les sites suivis.
    Retourne {type, titre, resume, lignes} ; lève ValueError si le jour est hors fenêtre.
    """
    L = res["lignes"]
    D = res["date_donnees"]
    if region and region != "Parc":
        L = [l for l in L if _reg(l) == region]
    portee = region if region and region != "Parc" else "tout le parc"
    z = _zoom(res, L, D, portee, type_, jour, region, tous)
    z["evolution"] = series({**res, "lignes": L})
    return z


def _zoom(res, L, D, portee, type_, jour, region, tous) -> dict:
    if type_ == "seuil":
        k = (jour - D).days - 1 if jour else -1
        if not 0 <= k < HORIZON_J:
            raise ValueError("jour hors de la projection")
        lignes = []
        for l in L:
            v = l["projection"][k] if l["stock_l"] is not None else None
            if v is None or l["seuil_l"] is None or v >= l["seuil_l"]:
                continue
            lignes.append({**{c: l[c] for c in CHAMPS_SITE}, "stock_jour_l": v, "a_sec": v <= 0})
        lignes.sort(key=lambda r: (r["stock_jour_l"], r["site_id"]))
        connus = [l for l in L if l["stock_l"] is not None]
        resume = {"sites": len(lignes), "a_sec": sum(1 for r in lignes if r["a_sec"]),
                  "stock_jour_l": round(sum(l["projection"][k] or 0 for l in connus), 0),
                  "stock_jour_sites_sous_seuil_l": round(sum(r["stock_jour_l"] for r in lignes), 0),
                  "quantite_a_commander_l": round(sum(r["quantite_a_commander_l"] or 0 for r in lignes), 0),
                  "sites_projetes": len(connus)}
        return {"type": type_, "jour": jour, "region": region or "Parc",
                "titre": f"Sites sous leur seuil le {jour:%d/%m/%Y} — {portee}", "resume": resume, "lignes": lignes}
    if type_ == "region":
        lignes = [{**{c: l[c] for c in CHAMPS_SITE}} for l in L if (l["priorite"] or "")[:1] in ("1", "2", "3")]
        lignes.sort(key=lambda r: (r["rang"] or 0, r["site_id"]))
        c = lambda p: sum(1 for r in lignes if r["priorite"].startswith(p))
        resume = {"sites": len(lignes), "immediat": c("1"), "sous_3j": c("2"), "sous_7j": c("3"),
                  "quantite_a_commander_l": round(sum(r["quantite_a_commander_l"] or 0 for r in lignes), 0),
                  "a_confirmer": sum(1 for r in lignes if r["mesure"] == "À confirmer"), "sites_region": len(L)}
        return {"type": type_, "region": region or "Parc", "titre": f"Sites à ravitailler sous 7 jours — {portee}",
                "resume": resume, "lignes": lignes}
    if type_ == "jour":
        try:
            i = res["jours"].index(jour)
        except ValueError:
            raise ValueError("jour hors de la fenêtre du tracker") from None
        tout = []
        for l in L:
            r = {"site_id": l["site_id"], "site_name": l["site_name"], "region": l["region"], "sans_ge": l["sans_ge"],
                 "rh": l["rh"][i], "rh_source": l["rh_sources"][i], "conso_l": l["conso"][i], "eydon_l": l["grille_eydon"][i],
                 "total_l": l["grille_total"][i], "ponction_l": l["grille_ponction"][i], "stock_fin_l": l["grille_stock"][i],
                 "ecart_l": l["grille_ecart"][i]}
            r["livre_l"] = r["eydon_l"] + r["total_l"]
            r["mouvement"] = bool(r["eydon_l"] or r["total_l"] or r["ponction_l"])
            tout.append(r)
        lignes = tout if tous else [r for r in tout if r["mouvement"] or (r["ecart_l"] is not None and r["ecart_l"] < -50)]
        lignes.sort(key=lambda r: (-r["livre_l"], r["ponction_l"], r["ecart_l"] if r["ecart_l"] is not None else 0, r["site_id"]))
        rh = [r["rh"] for r in tout if r["rh"] is not None and not r["sans_ge"]]
        resume = {"eydon_l": round(sum(r["eydon_l"] for r in tout), 0), "total_l": round(sum(r["total_l"] for r in tout), 0),
                  "ponctions_l": round(sum(r["ponction_l"] for r in tout), 0), "conso_l": round(sum(r["conso_l"] or 0 for r in tout), 0),
                  "rh_moyen": round(sum(rh) / len(rh), 2) if rh else None, "sites_rh": len(rh),
                  "sites_livres": sum(1 for r in tout if r["livre_l"] > 0), "sites_ponctionnes": sum(1 for r in tout if r["ponction_l"]),
                  "ecarts_50": sum(1 for r in tout if r["ecart_l"] is not None and r["ecart_l"] < -50), "sites": len(tout)}
        return {"type": type_, "jour": jour, "region": region or "Parc", "titre": f"Mouvements du {jour:%d/%m/%Y} — {portee}",
                "resume": resume, "lignes": lignes}
    raise ValueError("type inconnu (seuil, region ou jour)")


# ─── Filtres du tableau de bord et courbes d'évolution ──────────────────────
PERIMETRES = {"ge": "Sites avec GE", "sans_ge": "Cuves sans GE"}
MESURES = ("Fiable", "À confirmer", "Stock inconnu")


def filtrer(res: dict, region: str | None = None, perimetre: str | None = None, mesure: str | None = None) -> dict:
    """Même calcul, restreint aux sites choisis : les indicateurs et graphes du tableau de bord sont recomptés sur ces sites.
    Aucune règle n'est changée (le rang reste celui du parc entier)."""
    L = res["lignes"]
    if region:
        L = [l for l in L if _reg(l) == region]
    if perimetre == "ge":
        L = [l for l in L if not l["sans_ge"]]
    elif perimetre == "sans_ge":
        L = [l for l in L if l["sans_ge"]]
    if mesure:
        L = [l for l in L if l["mesure"] == mesure]
    return {**res, "lignes": L}


def series(res: dict) -> dict:
    """Évolution jour par jour des sites de `res` : 41 jours passés (stock, conso, livraisons, Rh) puis 30 jours projetés."""
    L = res["lignes"]
    D = res["date_donnees"]
    hist = []
    for i, d in enumerate(res["jours"]):
        st = [l["grille_stock"][i] for l in L if l["grille_stock"][i] is not None]
        rh = [l["rh"][i] for l in L if l["rh"][i] is not None and not l["sans_ge"]]
        hist.append({"date": d, "stock_l": round(sum(st), 0) if st else None, "sites_stock": len(st),
                     "conso_l": round(sum(l["conso"][i] or 0 for l in L), 0),
                     "eydon_l": round(sum(l["grille_eydon"][i] for l in L), 0), "total_l": round(sum(l["grille_total"][i] for l in L), 0),
                     "ponctions_l": round(sum(l["grille_ponction"][i] for l in L), 0),
                     "rh_moyen": round(sum(rh) / len(rh), 2) if rh else None})
    connus = [l for l in L if l["stock_l"] is not None]
    proj = []
    for k in range(HORIZON_J):
        vals = [(l["projection"][k], l["seuil_l"]) for l in connus if l["projection"][k] is not None]
        proj.append({"date": D + timedelta(days=k + 1), "stock_l": round(sum(v for v, _ in vals), 0),
                     "sous_seuil": sum(1 for v, s in vals if s is not None and v < s), "a_sec": sum(1 for v, _ in vals if v <= 0)})
    return {"historique": hist, "projection": proj, "sites": len(L), "sites_projetes": len(connus)}


def fiche_site(res: dict, site_id: str) -> dict | None:
    """Tout ce que le calcul sait d'un site : décision du jour et courbes (41 jours passés + 30 jours projetés)."""
    l = next((x for x in res["lignes"] if x["site_id"].upper() == site_id.upper()), None)
    if l is None:
        return None
    D = res["date_donnees"]
    hist = [{"date": d, "rh": l["rh"][i], "rh_source": l["rh_sources"][i], "conso_l": l["conso"][i], "eydon_l": l["grille_eydon"][i],
             "total_l": l["grille_total"][i], "ponction_l": l["grille_ponction"][i], "stock_l": l["grille_stock"][i],
             "ecart_l": l["grille_ecart"][i]} for i, d in enumerate(res["jours"])]
    proj = [{"date": D + timedelta(days=k + 1), "stock_l": l["projection"][k]} for k in range(HORIZON_J)]
    champs = ("site_id", "site_name", "region", "type_ge", "kva", "sans_ge", "capacite_l", "stock_l", "ancre_date", "ancre_stock_l",
              "ancre_source", "recale_le", "actualisation", "alerte", "seuil_l", "cph_l_h", "cph_source", "rh_7j", "rh_moy", "statut_ge",
              "target_rh", "conso_retenue_l_j", "conso_source", "statut_conso", "autonomie_j", "jours_avant_seuil", "date_passage_seuil",
              "date_limite_commande", "marge_j", "date_rupture", "quantite_a_commander_l", "priorite", "mesure", "rang",
              "livre_eydon_l", "livre_total_l", "ponctions_l", "nb_ecarts_50", "ecart_total_l", "dernier_passage")
    return {**{c: l.get(c) for c in champs}, "date_donnees": D, "parametres": res["parametres"], "historique": hist, "projection": proj}

"""Lot R4 (addendum PO-1 § 4, 17/12/2026) — Commandes carburant : du fichier importé au cycle de commande.

Besoin par site — méthode du fichier « Commande FUEL ESCO SENEGAL » du Fuel Manager (21/12/2026), avec nos données :
    conso_jour       = conso retenue CERTIFIÉE du dernier mois complet / jours couverts (repli : moyenne des 3 derniers mois)
    stock début      = dernier relevé − conso_jour × jours jusqu'à la fin du mois précédent (≥ 0)
                       + quantité commandée le mois précédent et non livrée (commande M-1 − livraisons ENOC du mois M-1)
    besoin rationnel = conso_jour × jours du mois commandé
    sans marge       = besoin rationnel − stock début, arrondi au pas le plus proche (≥ 0) ; conso nulle → aucune commande
    avec marge       = besoin rationnel + marge du site − stock début, arrondi (≥ 0) si le besoin net atteint 25 L (sinon = sans
                       marge), plafonné à la capacité − stock début
    marge du site    = marge fixe relevée dans les fichiers Ops importés (avec − sans marge), sinon % paramétré   [À VALIDER]
    stock final      = stock début + avec marge − besoin rationnel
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
    "seuil_marge_l": 25.0,      # fichier du Fuel Manager : marge ajoutée seulement si besoin net ≥ 25 L (3 371 sites sur 3 405, déc. 2026)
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


# Typologie facturée « résumée » de la Synthèse Commande du Fuel Manager : déduite des sources d'énergie installées (colonne
# « Typo opérations » des fichiers Ops). Règle relevée sur le fichier de décembre 2026 (3 256 sites sur 3 405 classés ainsi).
TYPO_RESUMEE = {"SECTEUR+SOLAIRE": "GG-SO", "SECTEUR+SOLAIRE+GE": "GG-WG-SO", "SOLAIRE+GE": "Hybrid Solar", "SECTEUR+GE": "GG-WG",
                "SOLAIRE": "PS", "SECTEUR": "GG-NG", "GE": "HGB"}
ORDRE_TYPO_RESUMEE = ["PS", "Hybrid Solar", "GG-SO", "GG-WG-SO", "GG-WG", "GG-NG", "HGB"]
# Lignes d'ajustement de la Synthèse Commande (saisies par le Fuel Manager, comme dans son fichier).
AJUSTEMENTS = {"stock_exces_l": "Stock Fuel en excès", "rattrapage_l": "Rattrapage commande", "plafond_cartes_l": "Plafond CARTES",
               "anticipee_l": "Commande anticipée"}
SEUIL_EXCES_L = 500.0   # fichier : « Stock Fuel utilisable de plus de 500 litres »


def typo_resumee(typo_operations: str | None) -> str:
    return TYPO_RESUMEE.get(" ".join(str(typo_operations or "").upper().split()).replace(" ", ""), "")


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
    """Arrondi au pas le plus proche, comme ARRONDI(x; -2) du fichier du Fuel Manager (40 L → 0, 52 L → 100) ; jamais négatif."""
    return float(math.floor(round(v, 6) / pas + 0.5) * pas) if pas and v > 0 else max(0.0, round(v, 3))


def besoin_site(h: dict, stock: dict, jours_mois: int, p: dict, p99: float | None, aujourd_hui: date,
                ref: dict | None = None, fin_mois_prec: date | None = None, non_livre: float | None = None,
                marge_site: float | None = None) -> dict:
    """Besoin d'un site (méthode du Fuel Manager). h = {conso_3m_l, jours_couverts, mois_certifies} (conso retenue certifiée,
    3 mois) ; ref = {mois, conso_l, jours} (dernier mois complet certifié) ; stock = {stock_l, date, capacite_l}."""
    out = {"conso_3m_l": h.get("conso_3m_l"), "jours_couverts": h.get("jours_couverts"), "mois_certifies": h.get("mois_certifies", 0),
           "conso_jour_l": None, "stock_actuel_l": stock.get("stock_l"), "date_stock": stock.get("date"), "capacite_l": stock.get("capacite_l"),
           "marge_l": None, "besoin_l": None, "stock_final_estime_l": None, "motif_calcul": "", "mois_ref": "", "conso_mois_ref_l": None,
           "conso_fin_mois_l": None, "non_livre_l": non_livre, "stock_debut_l": None, "besoin_rationnel_l": None,
           "commande_sans_marge_l": None, "marge_prevue_l": None, "capacite_exploitable_l": None, "plafonne_cuve": False}
    if ref and ref.get("jours") and ref.get("conso_l") is not None:
        cj = float(ref["conso_l"]) / ref["jours"]
        out.update(mois_ref=ref["mois"], conso_mois_ref_l=round(float(ref["conso_l"]), 3))
    elif h.get("jours_couverts") and h.get("conso_3m_l") is not None:
        cj = float(h["conso_3m_l"]) / h["jours_couverts"]
        out["mois_ref"] = "moyenne 3 mois"
    else:
        return {**out, "statut_calcul": "SANS_HISTORIQUE", "motif_calcul": "aucune conso retenue certifiée sur les 3 derniers mois"}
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
    pas = p["arrondi_l"]
    # Stock au début de la livraison : relevé projeté jusqu'à la fin du mois précédent, + commandé non livré.
    # Jour du relevé inclus, comme dans le fichier (relevé du 30/10 → 32 jours jusqu'au 30/11).
    jours_proj = (fin_mois_prec - stock["date"]).days + 1 if fin_mois_prec and stock["date"] <= fin_mois_prec else 0
    conso_proj = cj * jours_proj
    debut = max(0.0, float(stock["stock_l"]) - conso_proj) + float(non_livre or 0)
    rationnel = cj * jours_mois
    marge = float(marge_site) if marge_site is not None else max(p["marge_pct"] * rationnel, p["marge_min_l"])
    # Pas de conso, pas de commande (fichier du Fuel Manager : la marge seule ne déclenche pas de commande).
    sans = arrondir(rationnel - debut, pas) if rationnel > 0 else 0.0
    net = rationnel - debut
    avec = arrondir(net + marge, pas) if rationnel > 0 and net >= p.get("seuil_marge_l", 0) else sans
    cap = stock.get("capacite_l")
    exploitable = None if not cap else max(0.0, math.floor(round(float(cap) - debut, 6) / pas) * pas if pas else float(cap) - debut)
    plafonne = exploitable is not None and avec > exploitable
    motif = ""
    if plafonne:
        motif = f"commande plafonnée à la place libre de la cuve ({exploitable:.0f} L)"
        avec, sans = exploitable, min(sans, exploitable)
    final = round(debut + avec - rationnel, 3)
    # L'arrondi au plus proche (comme le fichier) peut laisser jusqu'à un demi-pas de manque : au-delà, défaut de calcul.
    if final < -(pas / 2 if pas else 0) - 1e-6 and not plafonne:
        raise CalculIncoherent(f"stock final estimé négatif ({final} L) après commande")
    return {**out, "statut_calcul": "CALCULE", "motif_calcul": motif, "marge_l": round(avec - sans, 3), "besoin_l": avec,
            "stock_final_estime_l": final, "conso_fin_mois_l": round(conso_proj, 3), "stock_debut_l": round(debut, 3),
            "besoin_rationnel_l": round(rationnel, 3), "commande_sans_marge_l": sans, "marge_prevue_l": round(marge, 3),
            "capacite_exploitable_l": exploitable, "plafonne_cuve": plafonne}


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

def historique_certifie(mois: list[str]) -> tuple[dict[str, dict], dict[str, float], dict[str, dict]]:
    """(site → {conso_3m_l, jours_couverts, mois_certifies}, site → conso retenue connue sur 3 mois, certifiée ou non) à partir
    des lignes de Suivis Consommations (mêmes valeurs, aucun second calcul)."""
    from fuel_tracking.services import stock_initial_sources as S
    from fuel_tracking.views_comparison import _cached_build

    cert: dict[str, dict] = {}
    connue: dict[str, float] = {}
    par_mois: dict[str, dict] = {}   # mois → site → {conso_l, jours} (certifié)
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
                par_mois.setdefault(m, {})[sid] = {"mois": m, "conso_l": float(var), "jours": nj}
    return cert, connue, par_mois


def marges_sites() -> dict[str, float]:
    """Marge fixe par site relevée dans les fichiers Ops importés (« Ne pas changer la marge d'un site au cours du temps ») :
    plus grand écart « avec marge − sans marge » observé."""
    from django.db.models import F, Max

    from fuel_tracking.models import FuelSuiviCommandeSite

    qs = (FuelSuiviCommandeSite.objects.annotate(m=F("commande_avec_marge_l") - F("commande_sans_marge_l")).filter(m__gt=0)
          .values("site_id").annotate(marge=Max("m")))
    return {r["site_id"].upper(): float(r["marge"]) for r in qs}


def batches_sites() -> dict[str, str]:
    """Catégorie / batch par site : dernier fichier Ops importé."""
    from fuel_tracking.models import FuelSuiviCommandeSite

    out: dict[str, str] = {}
    for sid, b in FuelSuiviCommandeSite.objects.exclude(batch__isnull=True).order_by("month_year").values_list("site_id", "batch"):
        out[sid.upper()] = b
    return out


def typos_operations_sites() -> dict[str, str]:
    """Typo opérations (sources d'énergie installées) par site : dernier fichier Ops importé."""
    from fuel_tracking.models import FuelSuiviCommandeSite

    out: dict[str, str] = {}
    for sid, t in (FuelSuiviCommandeSite.objects.exclude(typo_operations__isnull=True).order_by("month_year")
                   .values_list("site_id", "typo_operations")):
        out[sid.upper()] = t
    return out


def zones_sites() -> dict[str, str]:
    """Zone de livraison par site : zone du mouvement ENOC le plus récent."""
    from fuel_tracking.models import FuelEnocQualifiedMovement as M

    out: dict[str, str] = {}
    for sid, z in (M.objects.exclude(zone__isnull=True).exclude(zone="").exclude(site_id_resolved__isnull=True)
                   .order_by("approved_at").values_list("site_id_resolved", "zone")):
        out[sid.upper()] = z.strip().upper()
    return out


def livraisons_detail(mois: str) -> dict[str, dict]:
    """Suivi des livraisons du mois (onglet « Database_cmde » du fichier) : site → {livre_l, nb}."""
    from django.db.models import Q

    from fuel_tracking.models import FuelEnocQualifiedMovement as M

    a, b = mois_bornes(mois)
    out: dict[str, dict] = {}
    qs = (M.objects.filter(type_family__in=("TRUCK", "TOTAL_CARD")).exclude(execution_state="REJETEE")
          .filter(Q(actual_operation_at__date__range=(a, b)) | Q(actual_operation_at__isnull=True, approved_at__date__range=(a, b))))
    for sid, act, app in qs.values_list("site_id_resolved", "actual_quantity_l", "approved_quantity_l"):
        v = act if act is not None else app
        if sid and v is not None:
            e = out.setdefault(sid.upper(), {"livre_l": 0.0, "nb": 0})
            e["livre_l"] += float(v)
            e["nb"] += 1
    return out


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


# Jour du mois M-1 où le Fuel Manager arrête sa commande du mois M (fichier « Commande FUEL » : relevés et livraisons connus au
# 25 du mois précédent). Sert au calcul d'un mois PASSÉ, pour le refaire comme il a été fait à l'époque.
JOUR_ARRETE_COMMANDE = 25


def date_calcul(mois: str, aujourd_hui: date) -> tuple[date, bool]:
    """(date de calcul, rétroactif ?) : un mois PASSÉ (terminé) est recalculé au 25 du mois précédent, avec les seules données
    connues à cette date ; le mois en cours et les mois à venir sont calculés à la date du jour, comme jusqu'ici."""
    debut, fin = mois_bornes(mois)
    if aujourd_hui <= fin:
        return aujourd_hui, False
    fin_prec = debut - timedelta(days=1)
    return fin_prec.replace(day=min(JOUR_ARRETE_COMMANDE, fin_prec.day)), True


def stocks_a_date(d: date) -> dict[str, dict]:
    """site → dernier relevé de cuve en litres connu au jour d (registre des relevés, rejetés et non exploitables exclus),
    avec la capacité de la cuve au moment du relevé, sinon celle de Snowflake."""
    from fuel_tracking.models import FuelStockObservation as O
    from fuel_tracking.models import FuelStockSnapshot

    caps = {s.upper(): c for s, c in FuelStockSnapshot.objects.filter(snapshot_year__isnull=True).values_list("site_id", "capacity_snowflake_l")}
    out: dict[str, dict] = {}
    qs = (O.objects.filter(observation_datetime__date__lte=d, level_liters__isnull=False)
          .exclude(validation_status__in=(O.ValidationStatus.REJECTED, O.ValidationStatus.NON_EXPLOITABLE))
          .order_by("site_id", "-observation_datetime").values_list("site_id", "observation_datetime", "level_liters", "capacity_l"))
    for sid, dt, litres, cap in qs:
        k = sid.upper()
        if k in out:
            continue
        cap = cap if cap is not None else caps.get(k)
        out[k] = {"stock_l": float(litres), "date": timezone_localdate(dt), "capacite_l": None if cap is None else float(cap)}
    return out


def timezone_localdate(dt) -> date:
    from django.utils import timezone

    return timezone.localtime(dt).date() if timezone.is_aware(dt) else dt.date()


def livraisons_enoc(mois: str, jusqu_au: date | None = None) -> dict[str, float]:
    """Livraisons ENOC du mois par site (Truck / EYDON et cartes TOTAL), quantité réelle sinon approuvée (option G : ticket
    validé non clôturé = livraison) ; demandes rejetées exclues."""
    from django.db.models import Q

    from fuel_tracking.models import FuelEnocQualifiedMovement as M

    a, b = mois_bornes(mois)
    b = min(b, jusqu_au) if jusqu_au else b
    out: dict[str, float] = {}
    qs = (M.objects.filter(type_family__in=("TRUCK", "TOTAL_CARD")).exclude(execution_state="REJETEE")
          .filter(Q(actual_operation_at__date__range=(a, b)) | Q(actual_operation_at__isnull=True, approved_at__date__range=(a, b))))
    for sid, act, app in qs.values_list("site_id_resolved", "actual_quantity_l", "approved_quantity_l"):
        v = act if act is not None else app
        if sid and v is not None:
            out[sid.upper()] = out.get(sid.upper(), 0.0) + float(v)
    return out


def calculer(mois: str, user=None, params: dict | None = None, aujourd_hui: date | None = None,
             historique=None, stocks=None, livraisons_m1=None, marges=None, batches=None, typos_ops=None, zones=None):
    """Étape 1 : (re)calcule les lignes du cycle. Les quantités et justifications saisies sont conservées. Refusé si gelé."""
    from django.db import transaction
    from django.utils import timezone

    from core.models import Site
    from fuel_tracking.models import FuelCommandeCycle, FuelCommandeLigne, FuelSuiviCommandeSite
    from fuel_tracking.services.perimetre_ge import ensemble

    p = {**PARAMS_DEFAUT, **(params or {})}
    retro = False
    if aujourd_hui is None:
        aujourd_hui, retro = date_calcul(mois, timezone.localdate())
    cycle, _ = FuelCommandeCycle.objects.get_or_create(mois=mois)
    if cycle.gelee:
        raise ValueError("Commande gelée (bon fournisseur émis) : plus de recalcul.")
    hist_mois = mois_precedents(mois, p["mois_historique"])
    cert, connue, *reste = historique if historique is not None else historique_certifie(hist_mois)
    par_mois = reste[0] if reste else {}
    # Mois de référence : le plus récent des mois complets (terminés) ; par site, le premier certifié.
    complets = [m for m in hist_mois if mois_bornes(m)[1] < aujourd_hui]
    stocks = stocks if stocks is not None else (stocks_a_date(aujourd_hui) if retro else stocks_actuels())
    ge = ensemble()
    sites = {s.site_id.upper(): s for s in Site.objects.all()}
    ops = {r.site_id.upper(): r.commande_avec_marge_l for r in FuelSuiviCommandeSite.objects.filter(month_year=mois)}
    m1 = mois_precedents(mois, 1)[0]
    prev_cycle = {x.site_id: x.quantite_validee_l for x in FuelCommandeLigne.objects.filter(cycle__mois=m1)}
    m1_ops = {r.site_id.upper(): r.commande_avec_marge_l for r in FuelSuiviCommandeSite.objects.filter(month_year=m1)}
    livre_m1 = livraisons_m1 if livraisons_m1 is not None else livraisons_enoc(m1, aujourd_hui if retro else None)
    marges = marges if marges is not None else marges_sites()
    batches = batches if batches is not None else batches_sites()
    typos_ops = typos_ops if typos_ops is not None else typos_operations_sites()
    zones = zones if zones is not None else zones_sites()
    fin_prec = mois_bornes(m1)[1]
    perimetre = set(ge) if ge is not None else {k for k, v in sites.items() if (v.statut_ge or "") == "GE_FIXE"}
    perimetre |= set(ops)   # un site commandé par Ops hors GE fixe reste visible (contrôle SANS_GE_FIXE)
    jours = mois_bornes(mois)[1].day
    p99 = centile([v["conso_3m_l"] / v["jours_couverts"] for v in cert.values() if v["jours_couverts"]], p["centile_aberrant"])
    anciennes = {x.site_id: x for x in cycle.lignes.all()}
    with transaction.atomic():
        gardees = set()
        for sid in sorted(perimetre):
            site = sites.get(sid)
            old = anciennes.get(sid)
            ref = ops.get(sid)
            m1v = prev_cycle.get(sid) if prev_cycle.get(sid) is not None else m1_ops.get(sid)
            mref = next((par_mois[m][sid] for m in complets if sid in par_mois.get(m, {})), None)
            nl = None if m1v is None else max(0.0, float(m1v) - livre_m1.get(sid, 0.0))
            b = besoin_site(cert.get(sid, {}), stocks.get(sid, {}), jours, p, p99, aujourd_hui, ref=mref, fin_mois_prec=fin_prec,
                            non_livre=nl, marge_site=marges.get(sid))
            q = old.quantite_validee_l if old and old.justifie_par else (ref if ref is not None else b["besoin_l"])
            statut_ge = (getattr(site, "statut_ge", None) or "") if site else ""
            champs = {**b, "site_name": getattr(site, "name", "") or "", "statut_ge": statut_ge,
                      "batch": batches.get(sid) or ((getattr(site, "batch_operational", None) or "") if site else ""),
                      "typologie_resumee": typo_resumee(typos_ops.get(sid)), "zone": zones.get(sid, ""),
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
        cycle.etapes, cycle.parametres = etapes, {**p, "date_calcul": aujourd_hui.isoformat(), "retroactif": retro}
        cycle.calcule_le, cycle.calcule_par = timezone.now(), getattr(user, "username", "auto")
        cycle.save()
    return cycle

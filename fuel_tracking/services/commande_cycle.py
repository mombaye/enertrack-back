"""Lot R4 (addendum PO-1 § 4, 17/12/2026) — Commandes carburant : du fichier importé au cycle de commande.

Besoin par site — règles du fichier « Commande FUEL ESCO SENEGAL » du Fuel Manager, relues et rejouées le 29/12/2026 sur ses
fichiers d'août (3 256 sites) et de décembre 2026 (3 406 sites) : seules les quantités qu'il a modifiées à la main diffèrent.
  Pour la commande du mois M, passée en M-1 (« Mois N » du fichier) :
    conso_jour       = conso retenue du dernier mois complet (M-2) / jours couverts
    stock            = stock de fin du dernier mois complet (clôture), remplacé par « avant + livré » du dernier ticket ENOC reçu depuis
    stock début      = stock − conso_jour × jours du relevé à la fin de M-1 (relevé compris) + commandé non livré, jamais < 0
    commandé non livré = tickets ENOC validés depuis ce relevé et pas encore livrés à la date de la commande
    besoin rationnel = conso_jour × jours du mois M ; besoin net = besoin rationnel − stock début
    besoin net ≤ 100 L : rien sans marge ; avec marge = besoin net + 75 L, arrondi à 100 L, si le total atteint 100 L
    besoin net > 100 L : sans marge = besoin net arrondi à 100 L ; avec marge = besoin net + 150 L, arrondi à 100 L
    besoin net arrondi ≥ 1 000 L : marge 300 L et livraison par camion, donc arrondi au millier supérieur
    stock final      = stock début + avec marge − besoin rationnel, jamais < 0
    voie             = EYDON (camion) si la quantité est un multiple de 1 000 L, sinon carte TOTAL
  Mois de démarrage de la chaîne comptable (novembre 2026), clôturé dans l'Excel : la conso (FB) et le relevé final (CK à la date CE) de
  la clôture reçue par la Finance font foi, pas le calcul « test » du même mois. Les autres mois gardent le calcul EnerTrack.
  Gardé en plus du fichier (données que le Fuel Manager vérifie à l'œil) :
  - stock inconnu (ni stock de clôture du mois de référence, ni relevé de moins de 30 j à la date de la commande) : pas de besoin,
    « relevé requis » ; jamais supposé nul ;
  - conso_jour > 2 × le 99ᵉ centile du parc ou > capacité de la cuve par jour → « aberrant », exclu ;
  - quantité plafonnée à la place libre de la cuve quand sa capacité est connue.
Contrôles (§ 4.3) qui exigent une justification avant la validation Ops (étape 2) :
  SANS_CONSO (commande > 0, conso retenue = 0 sur 3 mois), SANS_GE_FIXE (site solaire seul ou sans GE fixe), ECART_20
  (écart > 20 % avec le besoin calculé ou avec la commande M-1), SANS_BESOIN (quantité sans besoin calculé), et par typologie
  facturée : écart > 20 % avec M-1.
Pendant la transition (§ 4.4), la quantité proposée est la référence Ops du mois quand elle existe, sinon le besoin calculé.
Les valeurs marquées [À VALIDER] sont des paramètres (PARAMS_DEFAUT), enregistrés dans le cycle à chaque calcul.
"""
from __future__ import annotations

import calendar
import logging
import math
from datetime import date, timedelta
from decimal import Decimal

logger = logging.getLogger(__name__)

PARAMS_DEFAUT = {
    "arrondi_l": 100.0,         # fichier du Fuel Manager : quantités arrondies à 100 L
    "seuil_commande_l": 100.0,  # besoin net au-dessus duquel une quantité est commandée sans marge ; plus petite commande
    "palier_camion_l": 1000.0,  # à partir de 1 000 L : camion EYDON, par milliers entiers
    "marge_petite_l": 75.0,     # besoin net ≤ 100 L
    "marge_moyenne_l": 150.0,   # besoin net de 100 à 1 000 L
    "marge_grande_l": 300.0,    # besoin net de 1 000 L et plus
    "ecart_ops_pct": 0.20,      # étape 2 : écart à justifier
    "ecart_rappro_pct": 0.10,   # étape 5 : écart livré / commandé qui ouvre un ticket [À VALIDER]
    "releve_max_j": 30,
    "mois_historique": 3,
    "centile_aberrant": 0.99,
    "facteur_aberrant": 2.0,    # exclu au-delà de 2 × ce centile : le fichier commande bien ses plus gros sites (62 L/j, centile à 50)
    "bascule_ecart_pct": 0.10,  # § 4.4 : bascule après 2 mois d'écart < 10 % [À VALIDER]
    "bascule_mois": 2,
}
A_VALIDER = ("ecart_rappro_pct", "bascule_ecart_pct")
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


class BilanIllisible(ValueError):
    """Bilan du mois de référence illisible (source en panne) : aucun calcul enregistré."""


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


def quantites_fichier(net: float, p: dict) -> tuple[float, float, float]:
    """(sans marge, avec marge, marge prévue) pour un besoin net, règle du fichier du Fuel Manager (voir l'en-tête)."""
    pas, seuil, camion = p["arrondi_l"], p["seuil_commande_l"], p["palier_camion_l"]
    milliers = lambda q: float(math.ceil(q / camion) * camion)  # noqa: E731
    nominal = arrondir(net, pas) if net > seuil else 0.0
    if not nominal:
        m = p["marge_petite_l"]
        return 0.0, arrondir(net + m, pas) if net + m >= seuil else 0.0, m
    if nominal < camion:
        return nominal, arrondir(net + p["marge_moyenne_l"], pas), p["marge_moyenne_l"]
    return milliers(nominal), milliers(arrondir(net + p["marge_grande_l"], pas)), p["marge_grande_l"]


def voie(quantite, p: dict | None = None) -> str | None:
    """Voie de livraison du fichier (« Commande Via EYDON » / « Via Carte ») : milliers entiers par camion, le reste par carte."""
    q = float(quantite or 0)
    camion = (p or PARAMS_DEFAUT).get("palier_camion_l") or PARAMS_DEFAUT["palier_camion_l"]
    if q <= 0:
        return None
    return "EYDON" if q >= camion and q % camion == 0 else "CARTE"


def besoin_site(h: dict, stock: dict, jours_mois: int, p: dict, p99: float | None, aujourd_hui: date,
                ref: dict | None = None, fin_mois_prec: date | None = None, non_livre: float | None = None) -> dict:
    """Besoin d'un site (méthode du Fuel Manager). h = {conso_3m_l, jours_couverts, mois_certifies} (conso retenue certifiée,
    3 mois) ; ref = {mois, conso_l, jours, certifie} (dernier mois complet) ; stock = {stock_l, date, capacite_l, cloture ?}."""
    out = {"conso_3m_l": h.get("conso_3m_l"), "jours_couverts": h.get("jours_couverts"), "mois_certifies": h.get("mois_certifies", 0),
           "conso_jour_l": None, "stock_actuel_l": stock.get("stock_l"), "date_stock": stock.get("date"), "capacite_l": stock.get("capacite_l"),
           "marge_l": None, "besoin_l": None, "stock_final_estime_l": None, "motif_calcul": "", "mois_ref": "", "conso_mois_ref_l": None,
           "conso_fin_mois_l": None, "non_livre_l": non_livre, "stock_debut_l": None, "besoin_rationnel_l": None,
           "commande_sans_marge_l": None, "marge_prevue_l": None, "capacite_exploitable_l": None, "plafonne_cuve": False}
    motifs = []
    if ref and ref.get("jours") and ref.get("conso_l") is not None:
        cj = float(ref["conso_l"]) / ref["jours"]
        out.update(mois_ref=ref["mois"], conso_mois_ref_l=round(float(ref["conso_l"]), 3))
        if ref.get("certifie") is False:
            motifs.append("conso du mois de référence non certifiée")
    elif h.get("jours_couverts") and h.get("conso_3m_l") is not None and float(h["conso_3m_l"]) >= 0:
        cj = float(h["conso_3m_l"]) / h["jours_couverts"]
        out["mois_ref"] = "moyenne 3 mois"
    else:
        return {**out, "statut_calcul": "SANS_HISTORIQUE", "motif_calcul": "aucune conso retenue exploitable sur les 3 derniers mois"}
    out["conso_jour_l"] = round(cj, 3)
    cap = stock.get("capacite_l")
    plafond = None if p99 is None else p99 * p.get("facteur_aberrant", 1.0)
    if (plafond is not None and cj > plafond) or (cap and cj > float(cap)):
        raison = (f"conso {cj:.1f} L/j > capacité de la cuve ({float(cap):.0f} L) par jour" if cap and cj > float(cap)
                  else f"conso {cj:.1f} L/j, plus de {p.get('facteur_aberrant', 1.0):g} fois le 99ᵉ centile du parc ({p99:.1f} L/j)")
        return {**out, "statut_calcul": "ABERRANT", "motif_calcul": raison + " : à vérifier"}
    if stock.get("stock_l") is None or stock.get("date") is None:
        return {**out, "statut_calcul": "RELEVE_REQUIS", "motif_calcul": "aucun relevé de stock"}
    # Âge à la date de la commande (le 25 de M-1 au plus tard) : un stock de fin de mois reste utilisable jusqu'au bout de M-1.
    au = min(aujourd_hui, jour_arrete(fin_mois_prec)) if fin_mois_prec else aujourd_hui
    age = (au - stock["date"]).days
    if age > p["releve_max_j"] and not stock.get("cloture"):   # le stock de clôture du mois de référence sert toujours, comme au fichier
        return {**out, "statut_calcul": "RELEVE_REQUIS", "motif_calcul": f"relevé de {age} j, plus de {p['releve_max_j']} j"}
    if stock.get("a_fiabiliser"):
        motifs.append("stock de la clôture à fiabiliser")
    pas = p["arrondi_l"]
    # Stock au début de la livraison : relevé projeté jusqu'à la fin du mois précédent, + commandé non livré ; le tout ≥ 0.
    # Jour du relevé inclus, comme dans le fichier (relevé du 30/10 → 32 jours jusqu'au 30/11).
    jours_proj = (fin_mois_prec - stock["date"]).days + 1 if fin_mois_prec and stock["date"] <= fin_mois_prec else 0
    conso_proj = cj * jours_proj
    debut = max(0.0, float(stock["stock_l"]) - conso_proj + float(non_livre or 0))
    rationnel = cj * jours_mois
    net = rationnel - debut
    # Pas de conso, pas de commande (fichier du Fuel Manager : la marge seule ne déclenche pas de commande).
    sans, avec, marge = quantites_fichier(net, p) if rationnel > 0 else (0.0, 0.0, 0.0)
    exploitable = None if not cap else max(0.0, math.floor(round(float(cap) - debut, 6) / pas) * pas if pas else float(cap) - debut)
    plafonne = exploitable is not None and avec > exploitable
    if plafonne:
        motifs.append(f"commande plafonnée à la place libre de la cuve ({exploitable:.0f} L)")
        avec, sans = exploitable, min(sans, exploitable)
    final = round(debut + avec - rationnel, 3)
    # L'arrondi au plus proche (comme le fichier) peut laisser jusqu'à un demi-pas de manque : au-delà, défaut de calcul.
    if final < -(pas / 2 if pas else 0) - 1e-6 and not plafonne:
        raise CalculIncoherent(f"stock final estimé négatif ({final} L) après commande")
    return {**out, "statut_calcul": "CALCULE", "motif_calcul": " ; ".join(motifs), "marge_l": round(avec - sans, 3), "besoin_l": avec,
            "stock_final_estime_l": final if plafonne else max(0.0, final), "conso_fin_mois_l": round(conso_proj, 3),
            "stock_debut_l": round(debut, 3), "besoin_rationnel_l": round(rationnel, 3), "commande_sans_marge_l": sans,
            "marge_prevue_l": round(marge, 3), "capacite_exploitable_l": exploitable, "plafonne_cuve": plafonne}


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

CLOTURE, CALCUL = "CLOTURE", "CALCUL"   # source de la conso et du stock d'une ligne


def libelle_cloture(mois: str) -> str:
    from fuel_tracking.services.chaine_comptable import MOIS_FR

    nom = MOIS_FR[mois_bornes(mois)[0].month - 1]
    return ("clôture d'" if nom[0] in "ao" else "clôture de ") + f"{nom} {mois[:4]} reçue par la Finance"


def cloture_recue(mois: str, au: date | None = None) -> dict[str, dict]:
    """Clôture Excel du mois de démarrage, reçue par la Finance : site → {conso ?, stock ?}, vide pour tout autre mois.
    Conso = FB sur les jours du mois (absente : pas de clé, le calcul EnerTrack reste). Stock = relevé final CK à sa date CE, jamais le stock
    figé CM, qui n'est pas un relevé ; ni pour un site sans cuve, ni pour un relevé fait après le jour `au` où la commande est arrêtée.
    `certifie` reste None : reçu par la Finance ne veut pas dire certifié."""
    from fuel_tracking.models import DemarrageChaineStock as Dem
    from fuel_tracking.services import chaine_comptable as CC
    from fuel_tracking.services.import_cloture_s5 import ck_estimee

    if mois != CC.mois_demarrage():
        return {}
    jours = mois_bornes(mois)[1].day
    out: dict[str, dict] = {}
    for d in Dem.objects.filter(mois_cloture=mois):
        x = out.setdefault(d.site_id.upper(), {})
        if d.conso_finance_l is not None:
            fb = float(d.conso_finance_l)       # moins d'un demi-litre : reste d'arrondi du classeur (−0,001 L), pas une conso négative
            x["conso"] = {"mois": mois, "conso_l": 0.0 if abs(fb) < 0.5 else fb, "jours": jours, "certifie": None, "source": CLOTURE}
        if not CC.sans_cuve(d) and (au is None or d.date_releve <= au):
            x["stock"] = {"stock_l": float(d.stock_releve_l), "date": d.date_releve, "source": CLOTURE, "a_fiabiliser": ck_estimee(d)}
    return out


def historique_certifie(mois: list[str], au: date | None = None) -> tuple[dict[str, dict], dict[str, float], dict[str, dict], dict[str, dict]]:
    """Lignes de Suivis Consommations (mêmes valeurs, aucun second calcul), pour chaque mois demandé :
    (site → {conso_3m_l, jours_couverts, mois_certifies} des mois certifiés, site → conso retenue connue, certifiée ou non,
     mois → site → {conso_l, jours, certifie}, mois → site → {stock_l, date} de fin de mois).
    Le mois clôturé reçu par la Finance passe devant le calcul (voir cloture_recue) ; il sert d'historique sans compter comme certifié."""
    from fuel_tracking.services import stock_initial_sources as S
    from fuel_tracking.views_comparison import _cached_build

    cert: dict[str, dict] = {}
    connue: dict[str, float] = {}
    par_mois: dict[str, dict] = {}
    fins: dict[str, dict] = {}
    for m in mois:
        a, b = mois_bornes(m)
        try:
            rows = S.enriched_copy(_cached_build(a, b, {"date_debut": a.isoformat(), "date_fin": b.isoformat()})["rows"])
        except Exception as e:  # noqa: BLE001
            logger.exception("Commande : bilan de %s illisible", m)
            if m == mois[0]:   # mois de référence : sans lui, tous les besoins seraient faux ; la commande déjà calculée est gardée
                raise BilanIllisible(f"bilan de {m} illisible ({type(e).__name__}) : commande non calculée, rien n'a été modifié. Réessayer.") from e
            rows = []          # mois de repli : le calcul continue sans lui
        recus = cloture_recue(m, au)
        for r in rows:
            sid = (r.get("site_id") or "").upper()
            if not sid:
                continue
            fin = r.get("stock_final_sources") or {}
            if fin.get("retenue_l") is not None and S._day(fin.get("date")):
                fins.setdefault(m, {})[sid] = {"stock_l": float(fin["retenue_l"]), "date": S._day(fin["date"])}
            if "conso" in recus.get(sid, {}):
                continue
            av = r.get("analyse_variation") or {}
            var = av.get("variation_l")
            if var is None:
                continue
            connue[sid] = connue.get(sid, 0.0) + float(var)
            nj = S._interval_days(r)
            if not nj or nj <= 0:
                continue
            ok = (av.get("certification") or {}).get("statut") == "CERTIFIE"
            par_mois.setdefault(m, {})[sid] = {"mois": m, "conso_l": float(var), "jours": nj, "certifie": ok}
            if ok:
                e = cert.setdefault(sid, {"conso_3m_l": 0.0, "jours_couverts": 0, "mois_certifies": 0})
                e["conso_3m_l"] += float(var)
                e["jours_couverts"] += nj
                e["mois_certifies"] += 1
        for sid, x in recus.items():   # sites absents du calcul EnerTrack compris
            if "stock" in x:
                fins.setdefault(m, {})[sid] = x["stock"]
            if "conso" in x:
                c = x["conso"]
                par_mois.setdefault(m, {})[sid] = c
                connue[sid] = connue.get(sid, 0.0) + c["conso_l"]
                if c["conso_l"] >= 0:
                    e = cert.setdefault(sid, {"conso_3m_l": 0.0, "jours_couverts": 0, "mois_certifies": 0})
                    e["conso_3m_l"] += c["conso_l"]
                    e["jours_couverts"] += c["jours"]
    return cert, connue, par_mois, fins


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


# Jour du mois M-1 où le Fuel Manager arrête sa commande du mois M (fichiers « Commande FUEL » : relevés et livraisons connus au
# 25 du mois précédent).
JOUR_ARRETE_COMMANDE = 25


def jour_arrete(fin_mois_prec: date) -> date:
    return fin_mois_prec.replace(day=min(JOUR_ARRETE_COMMANDE, fin_mois_prec.day))


def date_calcul(mois: str, aujourd_hui: date) -> tuple[date, bool]:
    """(date de calcul, arrêtée ?) : la commande d'un mois commencé ou passé est calculée comme elle a été passée, au 25 du mois
    précédent, avec les seules données connues à cette date ; celle d'un mois à venir, encore en préparation, à la date du jour."""
    debut, _ = mois_bornes(mois)
    if aujourd_hui < debut:
        return aujourd_hui, False
    return jour_arrete(debut - timedelta(days=1)), True


def mois_complets(mois: str, au: date, n: int) -> list[str]:
    """Les n derniers mois terminés à la date `au`, du plus récent au plus ancien (le premier est le mois de référence)."""
    return [m for m in mois_precedents(mois, n + 12) if mois_bornes(m)[1] < au][:n]


def stocks_commande(au: date, fins: dict[str, dict], complets: list[str]) -> tuple[dict[str, dict], dict[str, float]]:
    """(site → {stock_l, date, capacite_l}, site → commandé non livré), à la date `au`, comme dans le fichier du Fuel Manager :
    stock de fin du dernier mois complet, puis « avant + livré » de chaque ticket ENOC livré depuis (sinon niveau après, sinon
    quantité ajoutée) et ponctions faites depuis. Sans stock de fin de mois : dernier relevé connu à cette date. Non livré :
    tickets validés depuis ce relevé et pas livrés à la date `au` ; un ticket resté ouvert à côté d'une livraison clôturée de même
    quantité, à quelques jours près, est la même livraison saisie deux fois (réglage FUEL_ENOC_VALIDEES_DOUBLON_JOURS, 0 = désactivé)."""
    from fuel_tracking.services import chaine_comptable as CC
    from fuel_tracking.services import chaines_stock as cs
    from fuel_tracking.services import stock_initial_sources as SI

    out: dict[str, dict] = {}
    for m in reversed(complets):   # le mois le plus récent l'emporte
        out.update({s: {**x, "cloture": m == complets[0]} for s, x in (fins.get(m) or {}).items()})
    releves = stocks_a_date(au)
    for s, x in releves.items():
        if s not in out or (not out[s]["cloture"] and x["date"] > out[s]["date"]):      # stock d'un mois plus ancien : un relevé fait depuis passe devant
            out[s] = {"stock_l": x["stock_l"], "date": x["date"]}
    livres: dict[str, list] = {}
    ouverts: dict[str, list] = {}
    for sid, _m, t in CC.tickets_enoc():
        if t.statut not in ("TERMINEE", "VALIDEE"):
            continue
        base = out.get(sid)
        q = t.realise_l if t.realise_l is not None else t.approuve_l
        fait = t.realise_le or (t.valide_le or t.demande_le if t.statut == "TERMINEE" else None)
        if fait is not None and fait <= au:
            if base is None or fait > base["date"]:
                livres.setdefault(sid, []).append((fait, t.ref, t, q))
        elif (t.type == cs.LIVRAISON and t.approuve_l and t.valide_le and t.valide_le <= au
              and (base is None or t.valide_le > base["date"])):
            ouverts.setdefault(sid, []).append((t.valide_le, abs(float(t.approuve_l)), t.statut))
    ndbl = SI.enoc_validees_doublon_jours()
    attente: dict[str, float] = {}
    for sid, lst in ouverts.items():
        faits = [(j, abs(q)) for j, _ref, t, q in livres.get(sid, ()) if t.type == cs.LIVRAISON and q]
        for jour, q, statut in lst:
            if statut == "VALIDEE" and ndbl and any(abs((jour - j).days) <= ndbl and abs(q - x) <= 0.1 * q for j, x in faits):
                continue
            attente[sid] = attente.get(sid, 0.0) + q
    for sid, lst in livres.items():
        x = out.get(sid)
        garde = {"cloture": True} if x and x.get("cloture") else {}      # un ticket fait après la clôture n'est pas moins bien accepté qu'elle
        for jour, _ref, t, q in sorted(lst, key=lambda e: (e[0], e[1])):
            signe = -1 if t.type == cs.RETRAIT else 1
            if t.avant_l is not None and q is not None:
                x = {"stock_l": max(0.0, t.avant_l + signe * abs(q)), "date": jour, **garde}
            elif t.apres_l is not None:
                x = {"stock_l": float(t.apres_l), "date": jour, **garde}
            elif q is not None and x is not None:
                # quantité ajoutée au relevé : ce n'est plus le chiffre de la clôture
                x = {**{k: v for k, v in x.items() if k != "source"}, "stock_l": max(0.0, x["stock_l"] + signe * abs(q))}
        if x is not None:
            out[sid] = x
    caps = {s: x["capacite_l"] for s, x in releves.items() if x.get("capacite_l") is not None}
    caps.update(CC._capacites(set(out)))   # Base cuves d'abord
    for s, x in out.items():
        x["capacite_l"] = caps.get(s)
    return out, attente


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


# ─── Calcul en tâche de fond (mois de référence pas encore calculés : trop long pour une requête web, coupée à 180 s) ────────

DUREE_MAX_CALCUL_S = 30 * 60


def _cle_calcul(mois: str) -> str:
    return f"fuel-commande-cycle:{mois}"


def etat_calcul(mois: str) -> dict | None:
    """{statut: EN_COURS | ERREUR, detail} du calcul lancé en tâche de fond ; None s'il n'y en a pas."""
    from django.core.cache import cache

    try:
        return cache.get(_cle_calcul(mois))
    except Exception:  # noqa: BLE001 — cache indisponible : aucun suivi, le calcul est fait directement
        return None


def noter_calcul(mois: str, statut: str | None, detail: str = "") -> None:
    from django.core.cache import cache

    try:
        if statut is None:
            cache.delete(_cle_calcul(mois))
        else:
            cache.set(_cle_calcul(mois), {"statut": statut, "detail": detail}, DUREE_MAX_CALCUL_S)
    except Exception:  # noqa: BLE001
        logger.warning("Commande %s : état du calcul non enregistré", mois)


def mois_a_preparer(mois: str, aujourd_hui: date | None = None) -> list[str]:
    """Mois de référence dont le bilan n'est pas en cache (à calculer d'abord) ; cache indisponible : aucun."""
    from django.core.cache import cache
    from django.utils import timezone

    from fuel_tracking import views_comparison as V

    au, _ = date_calcul(mois, aujourd_hui or timezone.localdate())
    out = []
    try:
        for m in mois_complets(mois, au, PARAMS_DEFAUT["mois_historique"]):
            a, b = mois_bornes(m)
            if cache.get(V._build_key(a, b, V._build_params({"date_debut": a.isoformat(), "date_fin": b.isoformat()}))) is None:
                out.append(m)
    except Exception:  # noqa: BLE001
        return []
    return out


COMMANDE_GELEE = "Commande gelée (bon fournisseur émis) : plus de recalcul."


def validation_a_refaire(cycle, par: str, motif: str) -> None:
    """La validation Ops ne vaut que pour les quantités vues : un changement fait après elle la remet « à faire », avec son motif."""
    from django.utils import timezone

    etapes = cycle.etapes or {}
    if (etapes.get("VALIDATION_OPS") or {}).get("statut") == "FAIT":
        etapes["VALIDATION_OPS"] = {"statut": "A_FAIRE", "par": par, "le": timezone.now().isoformat(), "note": f"à refaire : {motif}"}
    cycle.etapes = etapes


def recalcul_requis(cycle, aujourd_hui: date | None = None) -> str | None:
    """Commande pas encore gelée, calculée avant que la clôture de son mois de référence soit prise en compte : ses quantités viennent
    d'un autre chiffre que celui reçu par la Finance. Rend le motif, à lever par un nouveau calcul."""
    from django.utils import timezone

    from fuel_tracking.services.chaine_comptable import mois_demarrage

    dem = mois_demarrage()
    if cycle.gelee or cycle.calcule_le is None or not dem:
        return None
    if ((cycle.parametres or {}).get("sources_cloture") or {}).get("mois") == dem:
        return None
    au, _ = date_calcul(cycle.mois, aujourd_hui or timezone.localdate())
    if mois_complets(cycle.mois, au, 1) != [dem]:
        return None
    return f"commande calculée avant la prise en compte de la {libelle_cloture(dem)} : relancer le calcul du besoin"


def calculer(mois: str, user=None, params: dict | None = None, aujourd_hui: date | None = None,
             historique=None, stocks=None, batches=None, typos_ops=None, zones=None):
    """Étape 1 : (re)calcule les lignes du cycle. Les quantités et justifications saisies sont conservées, la validation Ops est à
    refaire. Refusé si gelé."""
    from django.db import transaction
    from django.utils import timezone

    from core.models import Site
    from fuel_tracking.models import FuelCommandeCycle, FuelCommandeLigne, FuelSuiviCommandeSite
    from fuel_tracking.services.chaine_comptable import mois_demarrage
    from fuel_tracking.services.perimetre_ge import ensemble

    p = {**PARAMS_DEFAUT, **(params or {})}
    retro = False
    if aujourd_hui is None:
        aujourd_hui, retro = date_calcul(mois, timezone.localdate())
    if FuelCommandeCycle.objects.filter(mois=mois, gelee=True).exists():
        raise ValueError(COMMANDE_GELEE)
    # Mois terminés à la date de la commande ; le plus récent est le mois de référence du fichier (« Mois N-1 »).
    complets = mois_complets(mois, aujourd_hui, p["mois_historique"])
    cert, connue, par_mois, fins = historique if historique is not None else historique_certifie(complets, aujourd_hui)
    stocks, non_livres = stocks if stocks is not None else stocks_commande(aujourd_hui, fins, complets)
    ge = ensemble()
    sites = {s.site_id.upper(): s for s in Site.objects.all()}
    ops = {r.site_id.upper(): r.commande_avec_marge_l for r in FuelSuiviCommandeSite.objects.filter(month_year=mois)}
    m1 = mois_precedents(mois, 1)[0]
    prev_cycle = {x.site_id: x.quantite_validee_l for x in FuelCommandeLigne.objects.filter(cycle__mois=m1)}
    m1_ops = {r.site_id.upper(): r.commande_avec_marge_l for r in FuelSuiviCommandeSite.objects.filter(month_year=m1)}
    batches = batches if batches is not None else batches_sites()
    typos_ops = typos_ops if typos_ops is not None else typos_operations_sites()
    zones = zones if zones is not None else zones_sites()
    fin_prec = mois_bornes(m1)[1]
    perimetre = set(ge) if ge is not None else {k for k, v in sites.items() if (v.statut_ge or "") == "GE_FIXE"}
    perimetre |= set(ops)   # un site commandé par Ops hors GE fixe reste visible (contrôle SANS_GE_FIXE)
    # comme dans le fichier : un site hors GE fixe qui a consommé le mois de référence est commandé lui aussi (même contrôle)
    perimetre |= {s for m in complets[:1] for s, x in par_mois.get(m, {}).items() if x["conso_l"] > 0}
    jours = mois_bornes(mois)[1].day
    p99 = centile([v["conso_3m_l"] / v["jours_couverts"] for v in cert.values() if v["jours_couverts"] and v["conso_3m_l"] > 0],
                  p["centile_aberrant"])
    with transaction.atomic():
        FuelCommandeCycle.objects.get_or_create(mois=mois)
        cycle = FuelCommandeCycle.objects.select_for_update().get(mois=mois)
        if cycle.gelee:   # gelée pendant la lecture des sources (calcul en tâche de fond) : le bon émis ne change plus
            raise ValueError(COMMANDE_GELEE)
        anciennes = {x.site_id: x for x in cycle.lignes.all()}
        gardees = set()
        src = {"conso": [], "stock": []}   # sites dont la valeur vient de la clôture reçue par la Finance
        for sid in sorted(perimetre):
            site = sites.get(sid)
            old = anciennes.get(sid)
            ref = ops.get(sid)
            m1v = prev_cycle.get(sid) if prev_cycle.get(sid) is not None else m1_ops.get(sid)
            # dernier mois complet du site ; une conso négative (relevé à corriger) n'est pas une base de commande
            mref = next((par_mois[m][sid] for m in complets if par_mois.get(m, {}).get(sid, {}).get("conso_l", -1) >= 0), None)
            b = besoin_site(cert.get(sid, {}), stocks.get(sid, {}), jours, p, p99, aujourd_hui, ref=mref, fin_mois_prec=fin_prec,
                            non_livre=non_livres.get(sid, 0.0))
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
            for k, v in (("conso", mref), ("stock", stocks.get(sid))):
                if (v or {}).get("source") == CLOTURE:
                    src[k].append(sid)
        cycle.lignes.exclude(site_id__in=gardees).delete()
        validation_a_refaire(cycle, getattr(user, "username", "auto"), "besoin recalculé après la validation")
        etapes = cycle.etapes
        etapes["BESOIN"] = {"statut": "FAIT", "par": getattr(user, "username", "auto"), "le": timezone.now().isoformat()}
        etapes.setdefault("VALIDATION_OPS", {"statut": "A_FAIRE"})
        cycle.etapes, cycle.parametres = etapes, {**p, "date_calcul": aujourd_hui.isoformat(), "retroactif": retro,
                                                      "sources_cloture": {"mois": mois_demarrage(), **src}}
        cycle.calcule_le, cycle.calcule_par = timezone.now(), getattr(user, "username", "auto")
        cycle.save()
    return cycle

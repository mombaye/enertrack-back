"""
Redevance Grid facturée par Aktivco, site par site (30/12/2026) : onglet « Akt Inv. Senegal » des fichiers déjà importés dans la partie
Fuel (targets et closings, les plus récents). Elle est gardée dans RedevanceFacturee puis comparée à la redevance de l'Évaluation
financière. Les fichiers et les données du Fuel ne sont pas modifiés ; seul le lot reçoit la marque « déjà lu ».

Une facture vaut pour son mois et les suivants, jusqu'à la prochaine. Un site facturé une partie du mois (prorata) est ramené au mois
entier, comme la redevance de l'Évaluation financière. 0 = site non facturé pour le Grid ; site absent du fichier = donnée absente.

Deux formes de fichier. Les closings donnent le montant (colonne « Grid »). Le fichier « Fuel & Grid Targets » dit seulement si le site est
facturé (« Redevance Grid facturée » : Oui ou 0) : le montant est alors recalculé avec le catalogue Redevance et cible Aktivco, pour la
typologie, la configuration et la puissance facturées, et toujours signalé comme recalculé. Contrôle du 30/12/2026 sur la facture
d'octobre 2026, dont le montant est connu par ailleurs : 1 965 sites sur 1 971 retrouvent le même montant.
"""
from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path

logger = logging.getLogger(__name__)

ONGLET = "Akt Inv. Senegal"
MARQUE = "facture_aktivco_v2"      # v2 (30/12/2026) : colonne « Redevance Grid facturée » (Oui / 0) lue aussi ; tout est relu une fois
COLONNES = {"typologie": "typologie facturée", "configuration": "configuration", "load_w": "puissance facturée", "prorata": "prorata grid",
            "redevance": "grid", "cible_kwh": "reference monthly grid targets"}
SEUIL_FCFA = Decimal("1")
CENT = Decimal("0.001")

# Causes d'un écart, puis cas où la comparaison est impossible
LOAD, TYPOLOGIE, LES_DEUX, MONTANT = "LOAD", "TYPOLOGIE", "LES_DEUX", "MONTANT"
EGAL, NON_FACTURE, ABSENT_FACTURE, SANS_REDEVANCE = "EGAL", "NON_FACTURE", "ABSENT_FACTURE", "SANS_REDEVANCE"
MONTANT_INCONNU = "MONTANT_INCONNU"            # facturé (« Oui »), mais hors catalogue : montant non recalculable


def _n(v) -> str:
    return " ".join(str(v if v is not None else "").split()).lower()


def _cle(v) -> str:
    """Typologie ou configuration, sans tenir compte de la casse, des espaces et des tirets bas."""
    return re.sub(r"[\s_]+", " ", str(v or "")).strip().upper()


def _nombre(v) -> Decimal | None:
    from fuel_tracking.services.stock_import_files import parse_number

    if v is None or isinstance(v, bool) or v == "":
        return None
    x = v if isinstance(v, (int, float)) else parse_number(v)
    return Decimal(str(x)) if x is not None and x >= 0 else None


def _statut(v) -> tuple[bool, Decimal | None]:
    """Case « Redevance Grid facturée » : (lisible, redevance). Oui : montant inconnu (None) ; 0 ou Non : 0 ; vide ou autre texte : illisible."""
    t = _n(v)
    return (True, None) if t == "oui" else (True, Decimal("0")) if t in ("0", "0.0", "non") else (False, None)


def lire_onglet(rows) -> tuple[date | None, dict, bool]:
    """(Date Facture, {CODE: {typologie, configuration, load_w, prorata, redevance, cible_kwh}}, montants). montants : False si le fichier dit
    seulement Oui ou 0 ; redevance None veut alors dire « facturé, montant à recalculer ». Onglet sans « Site ID », sans date ou sans
    colonne Grid : (None, {}, True)."""
    from fuel_tracking.services.stock_import_files import parse_date

    rows = [list(r or []) for r in rows]
    jour = None
    for r in rows[:10]:
        for i, c in enumerate(r):
            if _n(c) == "date facture":
                jour = next((parse_date(x) for x in r[i + 1:] if x not in (None, "")), None)
    k = next((i for i, r in enumerate(rows[:30]) if any(_n(c) == "site id" for c in r)), None)
    if jour is None or k is None:
        return None, {}, True
    h = [_n(c) for c in rows[k]]
    i_statut = None if "grid" in h else next((i for i, t in enumerate(h) if t.startswith("redevance grid")), None)
    if "grid" not in h and i_statut is None:
        return None, {}, True
    i_site, cols, out = h.index("site id"), {c: h.index(t) for c, t in COLONNES.items() if t in h}, {}
    for r in rows[k + 1:]:
        code = r[i_site] if i_site < len(r) else None
        if not isinstance(code, str) or "_" not in code:
            continue
        lu = {c: (r[j] if j < len(r) else None) for c, j in cols.items()}
        if i_statut is not None:
            lisible, lu["redevance"] = _statut(r[i_statut] if i_statut < len(r) else None)
            if not lisible:                                     # statut vide : donnée absente, jamais « facturé » ni « 0 »
                continue
        out.setdefault(code.strip().upper(), {
            **{c: (str(lu.get(c)).strip() or None) if lu.get(c) not in (None, "") else None for c in ("typologie", "configuration")},
            **{c: _nombre(lu.get(c)) for c in ("load_w", "prorata", "redevance", "cible_kwh")}})
    return jour, out, i_statut is None


def _lots():
    from fuel_tracking.models import FuelImportBatch as B

    return (B.objects.filter(source_type__in=("TARGET_FUEL", "CLOSING"), status__in=(B.Status.ACCEPTED, B.Status.VALIDATION_REQUIRED))
            .exclude(summary__has_key="annulation"))


def synchroniser(tout: bool = False) -> list[dict]:
    """Lit les fichiers du Fuel pas encore lus, du plus ancien au plus récent (à date de facture égale, le dernier reçu l'emporte), et
    retire les lignes d'un fichier annulé. Un fichier illisible n'arrête pas les autres. Renvoie un compte rendu par fichier lu."""
    from django.db import transaction

    from financial.models import RedevanceFacturee as F
    from fuel_tracking.models import FuelImportBatch
    from fuel_tracking.services.stock_import_files import iter_sheets

    lots, rapport, perdus = list(_lots().order_by("received_at", "pk").only("pk", "file_name", "archive_path", "stored_path", "summary")), [], []
    F.objects.exclude(lot__in=[b.pk for b in lots]).delete()
    for b in lots:
        vu = (b.summary or {}).get(MARQUE)
        if vu is not None and not tout and (not vu["sites"] or F.objects.filter(date_facture=vu["date_facture"]).exists()):
            continue
        chemin = next((p for p in (b.archive_path, b.stored_path) if p and Path(p).is_file()), None)
        if chemin is None:
            perdus.append((b, {"lot": b.pk, "fichier": b.file_name, "erreur": "fichier introuvable sur le serveur",
                               "chemin": b.archive_path or b.stored_path}))
            continue
        try:
            jour, sites, montants = next((lire_onglet(rows) for _nom, rows in iter_sheets(Path(chemin).read_bytes(), b.file_name, only={ONGLET})),
                                         (None, {}, True))
        except Exception as e:
            logger.exception("[facture aktivco] lot %s illisible", b.pk)
            rapport.append({"lot": b.pk, "fichier": b.file_name, "erreur": f"lecture impossible ({type(e).__name__})"})
            continue
        with transaction.atomic():
            # Un fichier « Oui / 0 » ne remplace pas les vrais montants déjà lus pour la même facture.
            if sites and (montants or not F.objects.filter(date_facture=jour, redevance__gt=0).exists()):
                F.objects.filter(date_facture=jour).delete()
                F.objects.bulk_create([F(date_facture=jour, site_code=s, lot=b, **{**v, "load_w": int(v["load_w"]) if v["load_w"] else None})
                                       for s, v in sites.items()], batch_size=1000)
            frais = FuelImportBatch.objects.select_for_update().get(pk=b.pk)
            frais.summary = {**(frais.summary or {}), MARQUE: {"sites": len(sites), "date_facture": jour.isoformat() if sites else None, "montants": montants}}
            frais.save(update_fields=["summary"])
        rapport.append({"lot": b.pk, "fichier": b.file_name, "sites": len(sites), "date_facture": jour if sites else None, "montants": montants,
                        "factures_grid": sum(1 for v in sites.values() if v["redevance"] or (not montants and v["redevance"] is None))})
    # Copie disparue d'un fichier de targets dont la facture a été lue dans un autre envoi : rien à redemander.
    lues = {d.isoformat() for d in F.objects.values_list("date_facture", flat=True).distinct()}
    return rapport + [x for b, x in perdus if (b.summary or {}).get("date_facture") not in lues]


def _catalogue(cles) -> dict:
    """{(typologie, configuration, load): redevance} du catalogue Aktivco, pour les seules combinaisons demandées (load exact)."""
    from financial.models import FinancialFeeRule
    from financial.views import _norm_config

    cles, out = set(cles), {}
    for t, c, w, r in FinancialFeeRule.objects.filter(load_w__in={w for _t, _c, w in cles}).values_list("typology", "configuration", "load_w", "redevance"):
        k = (_cle(t), _norm_config(c), w)
        if k in cles and r:
            out[k] = r
    return out


def factures_du_mois(year: int, month: int, codes=None) -> dict:
    """{"date_facture", "fichier", "montants", "sites": {CODE: {typologie, configuration, load_w, prorata, redevance, mois_entier, cible_kwh,
    recalcule}}} de la dernière facture datée au plus tard du mois ; sans facture : date_facture None et aucun site.
    montants : FICHIER, ou CATALOGUE si le fichier dit seulement Oui ou 0 (montant recalculé, None si hors catalogue)."""
    from financial.models import RedevanceFacturee as F
    from financial.views import _norm_config

    fin = date(year + month // 12, month % 12 + 1, 1)
    d = F.objects.filter(date_facture__lt=fin).select_related("lot").order_by("-date_facture").first()
    if d is None:
        return {"date_facture": None, "fichier": None, "montants": None, "sites": {}}
    qs = F.objects.filter(date_facture=d.date_facture)
    if codes is not None:
        qs = qs.filter(site_code__in={c.strip().upper() for c in codes})
    lignes = list(qs.values("site_code", "typologie", "configuration", "load_w", "prorata", "redevance", "cible_kwh"))
    dans_fichier = ((d.lot.summary or {}).get(MARQUE) or {}).get("montants", True)
    cle = lambda x: (_cle(x["typologie"]), _norm_config(x["configuration"]), x["load_w"])  # noqa: E731
    prix = {} if dans_fichier else _catalogue(cle(x) for x in lignes if x["redevance"] is None and x["load_w"])
    sites = {}
    for x in lignes:
        plein, recalcule = x["redevance"], not dans_fichier and x["redevance"] is None
        if recalcule:
            plein = prix.get(cle(x))
            x["redevance"] = None if plein is None else plein if x["prorata"] is None else (plein * x["prorata"]).quantize(CENT)
        elif plein and x["prorata"] and 0 < x["prorata"] < 1:
            plein = (plein / x["prorata"]).quantize(CENT)
        sites[x.pop("site_code")] = {**x, "mois_entier": plein, "recalcule": recalcule}
    return {"date_facture": d.date_facture, "fichier": d.lot.file_name, "montants": "FICHIER" if dans_fichier else "CATALOGUE", "sites": sites}


def comparer(ev, facture: dict | None) -> dict:
    """Écart d'un site : redevance de l'Évaluation financière − redevance facturée (mois entier), et sa cause.
    `ev` : redevance, typology, configuration, load_w."""
    from financial.views import _norm_config

    out = {"ecart": None, "cause": None}
    if facture is None or facture["redevance"] is None:
        return {**out, "cause": MONTANT_INCONNU if facture and facture["recalcule"] else ABSENT_FACTURE}
    if not facture["redevance"]:
        return {**out, "cause": NON_FACTURE}
    if ev is None or ev["redevance"] is None:
        return {**out, "cause": SANS_REDEVANCE}
    ecart = Decimal(ev["redevance"]) - facture["mois_entier"]
    if abs(ecart) < SEUIL_FCFA:
        return {"ecart": Decimal("0"), "cause": EGAL}
    typo = (_cle(ev["typology"]) != _cle(facture["typologie"])
            or (_norm_config(ev["configuration"]) or "") != (_norm_config(facture["configuration"]) or ""))
    load = (ev["load_w"] or 0) != (facture["load_w"] or 0)
    return {"ecart": ecart.quantize(CENT), "cause": LES_DEUX if typo and load else TYPOLOGIE if typo else LOAD if load else MONTANT}


def fichier_non_lu(year: int, month: int, jour: date | None) -> dict | None:
    """Fichier de targets en vigueur pour le mois (Configuration du Fuel) dont la facture, plus récente que celle déjà lue, n'est pas encore
    enregistrée ici. L'import des targets ne garde que la partie Fuel : la redevance Grid se lit dans la copie du fichier.
    copie : False = la copie n'est plus sur le serveur, le fichier est à renvoyer une fois. sans_grid : True = fichier lu, mais sans colonne Grid."""
    from fuel_tracking.services.fuel_targets_calc import batch_for

    b = batch_for(f"{year:04d}-{month:02d}")
    d = (b.summary or {}).get("date_facture") if b else None
    if not d or (jour and d <= jour.isoformat()):
        return None
    return {"fichier": b.file_name, "date_facture": d, "copie": any(p and Path(p).is_file() for p in (b.archive_path, b.stored_path)),
            "sans_grid": ((b.summary or {}).get(MARQUE) or {}).get("sites") == 0}


def raisons_sans_evaluation(codes) -> dict[str, str]:
    """Pourquoi un site n'a pas d'évaluation financière : les conditions de `_run_financial_evaluation` qu'il ne remplit pas, avec les noms
    de la Gestion des sites. 155 sites facturés étaient dans ce cas en octobre 2026 (constat du 31/12/2026)."""
    from billing.models import ContractSiteLink
    from core.models import Site

    if not codes:
        return {}
    lies = {s.strip().upper() for s in ContractSiteLink.objects.values_list("site__site_id", flat=True)}
    out = {}
    for sid, payeur, grid in Site.objects.values_list("site_id", "invoice_payment", "grid_fee"):
        code, payeur = sid.strip().upper(), (payeur or "").strip()
        if code not in codes:
            continue
        m = ([] if code in lies else ["aucun contrat Senelec lié"]) + (
            [] if payeur.lower() == "aktivco" else [f"« Paiement facture » = {payeur}, pas Aktivco" if payeur else "« Paiement facture » non renseigné"]) + (
            [] if grid is True else ["« Redevance Grid » à Non" if grid is False else "« Redevance Grid » non renseignée"])
        out[code] = " ; ".join(m) or "évaluation du mois à relancer"
    return out


def raison_sans_redevance(e: dict | None, sans_evaluation: str | None) -> str:
    """Raison affichée pour un site facturé sans redevance dans EnerTrack. `e` : son évaluation du mois, s'il en a une."""
    if e is None:
        return sans_evaluation or "site absent de la Gestion des sites"
    return "typologie absente" if not e["typology"] else "aucun load connu" if not e["load_w"] else "combinaison absente du catalogue"


def ecarts_du_mois(year: int, month: int) -> dict:
    """Écart de redevance de chaque site du mois. Les totaux ne portent que sur les sites comparables (une redevance des deux côtés)."""
    from core.models import Site
    from financial.models import FinancialEvaluation

    f = factures_du_mois(year, month)
    evs = {e["site__site_id"].strip().upper(): e for e in FinancialEvaluation.objects.filter(year=year, month=month).values(
        "site__site_id", "site__name", "site__zone", "typology", "configuration", "load_w", "load_origine", "load_mois", "redevance")}
    factures = {c for c, x in f["sites"].items() if x["redevance"] or x["recalcule"]}
    noms = {s.strip().upper(): (s, n, z) for s, n, z in Site.objects.values_list("site_id", "name", "zone")} if factures - set(evs) else {}
    raisons = raisons_sans_evaluation(factures - set(evs))
    lignes, causes = [], defaultdict(lambda: [0, Decimal("0")])
    for code in sorted(set(evs) | factures) if f["date_facture"] else []:
        e, x = evs.get(code), f["sites"].get(code)
        c = comparer(e, x)
        causes[c["cause"]][0] += 1
        causes[c["cause"]][1] += c["ecart"] or 0
        sid, nom, zone = (e["site__site_id"], e["site__name"], e["site__zone"]) if e else noms.get(code, (code, None, None))
        lignes.append({"site_id": sid, "site_name": nom, "zone": zone, "cause": c["cause"], "ecart": c["ecart"], "evalue": e is not None,
                       "connu": e is not None or code in noms, "raison": raison_sans_redevance(e, raisons.get(code)) if c["cause"] == SANS_REDEVANCE else None,
                       "enertrack": {"redevance": e["redevance"], "typologie": e["typology"], "configuration": e["configuration"],
                                     "load_w": e["load_w"], "load_origine": e["load_origine"], "load_mois": e["load_mois"]} if e else None,
                       "aktivco": {k: x[k] for k in ("typologie", "configuration", "load_w", "prorata", "redevance", "mois_entier", "cible_kwh", "recalcule")}
                       if x else None})
    lignes.sort(key=lambda l: (l["ecart"] is None, -abs(l["ecart"] or 0), l["site_id"]))
    comparables = [l for l in lignes if l["ecart"] is not None]
    return {
        "periode": f"{year:04d}-{month:02d}", "date_facture": f["date_facture"], "fichier": f["fichier"], "montants": f["montants"],
        "non_lu": fichier_non_lu(year, month, f["date_facture"]),
        "sites_compares": len(comparables), "sites_en_ecart": sum(1 for l in comparables if l["ecart"]),
        "redevance_enertrack": sum((l["enertrack"]["redevance"] for l in comparables), Decimal("0")),
        "redevance_facturee": sum((l["aktivco"]["mois_entier"] for l in comparables), Decimal("0")),
        "ecart_plus": sum((l["ecart"] for l in comparables if l["ecart"] > 0), Decimal("0")),
        "ecart_moins": sum((l["ecart"] for l in comparables if l["ecart"] < 0), Decimal("0")),
        "causes": {k: {"sites": n, "ecart": v} for k, (n, v) in causes.items()},
        "loads": dict(Counter(l["enertrack"]["load_origine"] or "MOIS" for l in lignes if l["enertrack"] and l["enertrack"]["load_w"])),
        "lignes": lignes,
    }

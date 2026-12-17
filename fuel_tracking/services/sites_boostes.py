"""Sites facturés SANS GE qui reçoivent du carburant (Pure Solar boostés, Good Grid en manque secteur…) — décision du user du 17/12/2026.

Ces sites ne déclarent aucun GE dans la Base GE (colonne « Statut Site facturé avec ou sans GE » = sans GE) : ils n'étaient donc
pas dans le tableau Suivi Carburant, et le carburant qu'on leur apporte (GE mobile pour recharger les batteries) n'était compté
nulle part (novembre 2026 : 57 sites, 4 546 L).

Règles :
  - un site facturé sans GE, sans GE déclaré, entre au tableau dès qu'il reçoit du carburant dans la période ;
  - carburant reçu = livraisons ENOC clôturées (quantité réalisée) + tickets VALIDÉS non clôturés (quantité approuvée, règle G,
    à partir de FUEL_APP_STOCK_START) + ponctions dont il est le destinataire (validées ou faites ; faites seulement si
    FUEL_PONCTION_FAITES_SEULEMENT) ; tickets rejetés jamais comptés ;
  - SANS cuve connue : rien n'est stocké sur le site, tout le carburant reçu est brûlé par le GE mobile → Variation de stock
    = carburant reçu ;
  - AVEC une cuve : calcul normal (relevés de stock), aucune substitution ;
  - Conso théorique : NON DISPONIBLE (GE mobile non suivi : ni CPH, ni temps de marche) — choix du user du 17/12/2026 ;
    DELTA donc non disponible. Jamais 0.
Désactivable : FUEL_SITES_BOOSTES=0."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta

AVEC, SANS, HORS, ND = "Site facturé avec GE", "Site facturé sans GE", "Site Hors Scope ESCO", "Statut non renseigné"
SP_GE, SP_PS, SP_GG, SP_AUTRE, SP_RIEN = ("GE installé non facturé", "Pure Solar boosté", "Good Grid en manque secteur",
                                         "Autre sans GE avec carburant", "Sans carburant")
ABSENT = "Absent de la Base GE"

THEO_MOTIF = ("Site sans GE fixe ({sp}) : le GE mobile utilisé pour le boost n'est pas suivi (ni CPH, ni temps de marche) — "
              "conso théorique non disponible")
VAR_SOURCE = "Carburant reçu (site sans cuve)"


def actif() -> bool:
    from django.conf import settings
    return bool(getattr(settings, "FUEL_SITES_BOOSTES", True))


def palier(statut) -> str:
    """Palier de facturation lu dans la colonne « Statut Site facturé avec ou sans GE » de la Base GE."""
    t = " ".join(str(statut or "").split()).lower()
    if "hors scope" in t:
        return HORS
    if "avec ge" in t:
        return AVEC
    if "sans ge" in t:
        return SANS
    return ND


def sous_palier(pal: str, details, ge_declare: bool, carburant: bool) -> str | None:
    """Sous-palier d'un site facturé sans GE (None pour les autres paliers)."""
    if pal != SANS:
        return None
    if ge_declare:
        return SP_GE
    if not carburant:
        return SP_RIEN
    d = " ".join(str(details or "").split()).lower()
    if "pure solar" in d:
        return SP_PS
    if "good grid" in d:
        return SP_GG
    return SP_AUTRE


def qte(ferme: bool, actual, integ, appr, req) -> float | None:
    """Quantité d'un ticket : clôturé → réalisée (sinon intégrée, sinon approuvée) ; non clôturé → approuvée, sinon demandée."""
    for v in ((actual, integ, appr) if ferme else (appr, req)):
        if v is not None and float(v) > 0:
            return float(v)
    return None


def base_ge_sites() -> tuple[dict, str | None]:
    """site → {statut, details, typo, ge, nom} pour TOUS les sites du dernier fichier Base GE (première occurrence)."""
    from fuel_tracking.models import FuelImportBatch as B, FuelImportRow as Row
    from fuel_tracking.services.base_ge import declare_ge

    b = B.objects.filter(source_type="BASE_GE").exclude(status__in=("REJECTED", "FAILED")).order_by("-received_at").first()
    if b is None:
        return {}, None
    out = {}
    for res, brut, raw in (Row.objects.filter(batch=b).exclude(validation_status="REJECTED").order_by("row_number")
                           .values_list("site_id_resolved", "site_id_raw", "raw_payload")):
        k = (res or brut or "").strip().upper()
        if not k or k in out:
            continue
        raw = raw or {}
        inv = raw.get("inventaire") or {}
        nom = raw.get("nom")
        out[k] = {"statut": inv.get("statut_facture_ge"), "details": inv.get("details_typologie_facturee_standard"),
                  "typo": inv.get("typo_simple") or raw.get("typo_simple"), "ge": declare_ge(raw),
                  "nom": str(nom).strip() if nom not in (None, "") else None}
    return out, b.file_name


def carburant_recu(d_from: date, d_to: date, sites: set[str] | None = None) -> dict[str, dict]:
    """site (MAJUSCULES) → carburant reçu sur [d_from 00:00 ; d_to 23:59:59], mêmes règles de comptage que le tableau :
    livraisons clôturées (date de l'opération), tickets validés non clôturés (règle G, date de validation), ponctions reçues."""
    from django.db.models import Q
    from django.utils import timezone

    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ
    from fuel_tracking.services import stock_initial_sources as S

    tz = timezone.get_current_timezone()
    a = timezone.make_aware(datetime.combine(d_from, datetime.min.time()), tz)
    b = timezone.make_aware(datetime.combine(d_to + timedelta(days=1), datetime.min.time()), tz)
    depuis = S.enoc_validees_depuis()
    faites_seul = S.ponctions_faites_seulement()
    out: dict = defaultdict(lambda: {"livre_clos_l": 0.0, "livre_clos_n": 0, "valide_l": 0.0, "valide_n": 0,
                                     "ponction_l": 0.0, "ponction_n": 0, "refs": []})
    qs = (EQ.objects.filter(Q(type_family__in=(*S.REFUEL_FAMILIES, "PONCTION")))
          .filter(Q(actual_operation_at__gte=a, actual_operation_at__lt=b) | Q(approved_at__gte=a, approved_at__lt=b))
          .exclude(site_id_resolved__isnull=True).exclude(site_id_resolved=""))
    if sites is not None:
        qs = qs.filter(site_id_resolved__in=sorted(sites | {s.lower() for s in sites}))
    for sid, fam, st, op_at, appr_at, qa, qi, qp, qr, ref in qs.values_list(
            "site_id_resolved", "type_family", "raw_status", "actual_operation_at", "approved_at", "actual_quantity_l",
            "integrated_quantity_l", "approved_quantity_l", "requested_quantity_l", "enoc_reference"):
        st = str(st or "").strip().lower()
        if st in S.REFUEL_REJECTED:
            continue
        ferme = st in S.PONCTION_FAITE
        if ferme:
            quand = op_at or appr_at
        elif st == "validated":
            quand = appr_at
        else:
            continue   # demande non validée : pas de carburant
        if quand is None or not a <= quand < b:
            continue
        s = out[sid.upper()]
        if fam == "PONCTION":
            if faites_seul and not ferme:
                continue
            q = qte(ferme, qa, qi, qp, qr)
            if q:
                s["ponction_l"] += q
                s["ponction_n"] += 1
                s["refs"].append(ref)
        elif ferme:
            q = qte(True, qa, qi, qp, qr)
            if q:
                s["livre_clos_l"] += q
                s["livre_clos_n"] += 1
                s["refs"].append(ref)
        elif depuis and quand.date() >= depuis:
            q = qte(False, None, None, qp, None)   # validé non clôturé : quantité approuvée seulement (règle G)
            if q:
                s["valide_l"] += q
                s["valide_n"] += 1
                s["refs"].append(ref)
    for s in out.values():
        s["recu_l"] = round(s["livre_clos_l"] + s["valide_l"] + s["ponction_l"], 3)
    return {k: v for k, v in out.items() if v["recu_l"] > 0}


def sites_boostes(d_from: date, d_to: date) -> dict[str, dict]:
    """site (MAJUSCULES) → bloc « boost » des sites facturés SANS GE, sans GE déclaré, qui ont reçu du carburant sur la période.
    Vide si la règle est désactivée ou si aucun fichier Base GE n'a la colonne de statut de facturation."""
    if not actif():
        return {}
    inv, fichier = base_ge_sites()
    cand = {k for k, v in inv.items() if palier(v["statut"]) == SANS and not v["ge"]}
    if not cand:
        return {}
    from fuel_tracking.services import stock_initial_sources as S

    recu = carburant_recu(d_from, d_to, cand)
    caps = {k.upper(): v for k, v in S.tank_capacities(sorted(recu)).items()} if recu else {}
    out = {}
    for sid, r in recu.items():
        i = inv[sid]
        sp = sous_palier(SANS, i["details"], False, True)
        out[sid] = {"palier": SANS, "sous_palier": sp, "details": i["details"], "typo": i["typo"], "nom": i["nom"],
                    "base_ge": fichier, "cuve_l": caps.get(sid),
                    "livre_clos_l": round(r["livre_clos_l"], 3), "livre_clos_n": r["livre_clos_n"],
                    "valide_l": round(r["valide_l"], 3), "valide_n": r["valide_n"],
                    "ponction_l": round(r["ponction_l"], 3), "ponction_n": r["ponction_n"], "recu_l": r["recu_l"],
                    "tickets": r["refs"][:50]}
    return out


def analyse(r: dict) -> dict | None:
    """Bloc « analyse_variation » d'un site boosté SANS cuve (None si la ligne n'est pas concernée : calcul normal)."""
    bo = r.get("boost") or {}
    if not bo or bo.get("cuve_l"):
        return None
    l0 = lambda v: f"{round(v):,} L".replace(",", " ")  # noqa: E731
    parts = [f"livré {l0(bo['livre_clos_l'])}" if bo["livre_clos_l"] else None,
             f"validé non clôturé {l0(bo['valide_l'])}" if bo["valide_l"] else None,
             f"ponctions reçues {l0(bo['ponction_l'])}" if bo["ponction_l"] else None]
    detail = ", ".join(p for p in parts if p)
    theo_motif = THEO_MOTIF.format(sp=(bo.get("sous_palier") or "site boosté").lower())
    return {"conso_theorique_retenue_l": None, "conso_theorique_motif": theo_motif,
            "variation_l": round(float(bo["recu_l"]), 3), "variation_motif": None, "variation_source": VAR_SOURCE,
            "variation_formule": f"pas de cuve sur le site : variation = carburant reçu ({detail})",
            "delta_l": None, "grande_difference": None,
            "motif": f"Conso théorique : {theo_motif}", "seuil_l": None, "tolerance_l": None, "tolerance_formule": None,
            "seuil_code": None, "alerte": None, "alerte_motif": f"Conso théorique : {theo_motif}",
            "alerte_detail": (f"Site sans GE et sans cuve ({bo.get('sous_palier') or 'boosté'}) : tout le carburant reçu sur la période "
                              f"est considéré comme consommé par le GE mobile, soit {l0(bo['recu_l'])} ({detail}). Pas de conso "
                              "théorique (GE mobile non suivi), donc pas de DELTA."),
            "site_booste": True}

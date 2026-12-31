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
Désactivable : FUEL_SITES_BOOSTES=0.

Addendum v1.1 (lot M, 17/12/2026 — l'emporte sur les règles ci-dessus) :
  - site boosté = pas de GE fixe (facturé sans GE sans GE déclaré, OU déclaré « sans GE et sans cuve » dans la clôture) ET un apport
    de carburant sur la période ; source des quantités : ENOC (choix du user du 17/12/2026), la clôture sert de contrôle ;
  - AUCUNE variation de stock (même avec un relevé) : hors « Nbre de sites avec GE », hors total de variation, hors des 3 analyses ;
  - conso boost = carburant entré (livré + ajouts/ponctions entrantes − retraits/ponctions sortantes) − carburant laissé dans le GE
    mobile (pas de source : non renseigné, compté 0) ; classée « Perte d'exploitation — site solaire défaillant » ;
  - anomalies : carburant laissé sans GE identifié, incohérence référentiel (GE dans la Base GE, « sans GE et sans cuve » dans la
    clôture), région manquante ; contrôle de vraisemblance « Non contrôlable — suivi boost absent »."""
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
CLASSEMENT = "Perte d'exploitation — site solaire défaillant"
VAR_MOTIF = ("Site sans GE fixe boosté par GE mobile : aucune variation de stock calculée (pas de cuve sur le site) — "
             "sa consommation est la « Conso boost », présentée à part (addendum v1.1 § 2.2)")
LAISSE_MOTIF = "Carburant laissé dans le GE mobile non renseigné (pas de suivi des boosts) : compté 0 L (addendum v1.1 § 2.2)"
CONTROLE_ABSENT = "Non contrôlable — suivi boost absent"
A_LAISSE, A_REFERENTIEL, A_REGION = ("carburant laissé sans GE identifié", "incohérence référentiel", "région manquante")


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
        k = (res or "").strip().upper()   # lot R2 : ligne à site inconnu en attente, jamais lue
        if not k or k in out:
            continue
        raw = raw or {}
        inv = raw.get("inventaire") or {}
        nom = raw.get("nom")
        reg = raw.get("region") or inv.get("region")
        out[k] = {"region": str(reg).strip() if reg not in (None, "") else None, "palier": palier(inv.get("statut_facture_ge")),"statut": inv.get("statut_facture_ge"), "details": inv.get("details_typologie_facturee_standard"),
                  "typo": inv.get("typo_simple") or raw.get("typo_simple"), "ge": declare_ge(raw),
                  "nom": str(nom).strip() if nom not in (None, "") else None}
    return out, b.file_name


def pure_solar_sans_ge() -> set[str]:
    """Sites Pure Solar facturés sans GE, sans GE déclaré dans la Base GE en vigueur : alimentés par GE mobile. Vide si la règle est désactivée."""
    if not actif():
        return set()
    return {k for k, v in base_ge_sites()[0].items() if sous_palier(palier(v["statut"]), v["details"], v["ge"], True) == SP_PS}


def carburant_recu(d_from: date, d_to: date, sites: set[str] | None = None) -> dict[str, dict]:
    """site (MAJUSCULES) → carburant reçu sur [d_from 00:00 ; d_to 23:59:59], mêmes règles de comptage que le tableau :
    livraisons clôturées (date de l'opération), tickets validés non clôturés (règle G, date de validation), ponctions reçues.
    À partir de décembre 2026, une ponction retrait n'est pas du carburant reçu (demande à part dans ENOC, sur le site d'où part le carburant)."""
    from django.db.models import Q
    from django.utils import timezone

    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ
    from fuel_tracking.services import moteur_unique as MU, stock_initial_sources as S

    sans_retrait = MU.concerne(d_to)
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
    for sid, fam, st, op_at, appr_at, qa, qi, qp, qr, ref, typ in qs.values_list(
            "site_id_resolved", "type_family", "raw_status", "actual_operation_at", "approved_at", "actual_quantity_l",
            "integrated_quantity_l", "approved_quantity_l", "requested_quantity_l", "enoc_reference", "raw_movement_type"):
        st = str(st or "").strip().lower()
        if st in S.REFUEL_REJECTED or (sans_retrait and fam == "PONCTION" and "RETRAIT" in str(typ or "").upper()):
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
    """site (MAJUSCULES) → bloc « boost » des sites SANS GE FIXE qui ont reçu du carburant sur la période (addendum v1.1 § 2.1) :
    facturés sans GE sans GE déclaré dans la Base GE, OU déclarés « sans GE et sans cuve » dans le dernier fichier de clôture.
    Vide si la règle est désactivée."""
    if not actif():
        return {}
    inv, fichier = base_ge_sites()
    from fuel_tracking.services.output_app_fuel import sites_without_genset

    try:
        cloture = {s.upper() for s in sites_without_genset(d_from.strftime("%Y-%m"), latest=True)}
    except Exception:  # noqa: BLE001 — la clôture n'est qu'un complément
        cloture = set()
    cand = {k for k, v in inv.items() if palier(v["statut"]) == SANS and not v["ge"]} | cloture
    if not cand:
        return {}
    from fuel_tracking.services import stock_initial_sources as S

    recu = carburant_recu(d_from, d_to, cand)
    caps = {k.upper(): v for k, v in S.tank_capacities(sorted(recu)).items()} if recu else {}
    out = {}
    for sid, r in recu.items():
        i = inv.get(sid) or {"statut": None, "details": None, "typo": None, "ge": False, "nom": None, "region": None}
        pal = palier(i["statut"]) if sid in inv else ABSENT
        sp = sous_palier(SANS, i["details"], False, True)
        anomalies = []
        if sid in cloture and (i["ge"] or pal == AVEC):
            anomalies.append(A_REFERENTIEL)
        if not i.get("region"):
            anomalies.append(A_REGION)
        out[sid] = {"palier": pal, "sous_palier": sp, "details": i["details"], "typo": i["typo"], "nom": i["nom"],
                    "region": i.get("region"), "base_ge": fichier, "cuve_l": caps.get(sid), "declare_sans_ge_cloture": sid in cloture,
                    "livre_clos_l": round(r["livre_clos_l"], 3), "livre_clos_n": r["livre_clos_n"],
                    "valide_l": round(r["valide_l"], 3), "valide_n": r["valide_n"],
                    "ponction_l": round(r["ponction_l"], 3), "ponction_n": r["ponction_n"], "recu_l": r["recu_l"],
                    "tickets": r["refs"][:50], "anomalies": anomalies, "classement": CLASSEMENT}
    return out


def conso_boost(r: dict) -> dict:
    """Conso boost d'une ligne (addendum v1.1 § 2.2) : carburant entré − carburant laissé. Carburant entré lu dans le bloc
    ravitaillement de la ligne (mêmes colonnes que le tableau : EYDON + CARTE TOTAL + Ajout − Retrait) quand il vient d'ENOC,
    sinon carburant reçu de la détection (ponctions sortantes alors inconnues : signalé)."""
    bo = r.get("boost") or {}
    rv = r.get("ravitaillement") or {}
    f = lambda v: None if v is None else float(v)  # noqa: E731
    if rv.get("source") == "ENOC":
        livre = (f(rv.get("eydon_l")) or 0) + (f(rv.get("carte_total_l")) or 0)
        ajout, retrait = f(rv.get("ajout_l")) or 0, f(rv.get("retrait_l")) or 0
        source = "ENOC (colonnes EYDON, CARTE TOTAL, Ajout et Retrait du tableau)"
    else:
        livre = float(bo.get("livre_clos_l") or 0) + float(bo.get("valide_l") or 0)
        ajout, retrait = float(bo.get("ponction_l") or 0), 0.0
        source = "ENOC (détection des sites boostés ; retraits non lus)"
    entre = round(livre + ajout - retrait, 3)
    laisse = None   # aucune source : suivi des boosts (SUIVI_BOOST) non fourni
    anomalies = list(bo.get("anomalies") or [])
    if laisse and A_LAISSE not in anomalies:
        anomalies.append(A_LAISSE)
    return {"livre_l": round(livre, 3), "ajout_l": round(ajout, 3), "retrait_l": round(retrait, 3), "fuel_entre_l": entre,
            "fuel_laisse_l": laisse, "fuel_laisse_motif": LAISSE_MOTIF, "conso_boost_l": round(entre - (laisse or 0), 3),
            "source": source, "classement": CLASSEMENT, "controle": CONTROLE_ABSENT, "anomalies": anomalies}


def analyse(r: dict) -> dict | None:
    """Bloc « analyse_variation » d'un site boosté (addendum v1.1 § 2.2) : AUCUNE variation, aucun DELTA, aucune alerte ;
    la conso boost est dans r["boost"]["conso"]. None si la ligne n'est pas un site boosté."""
    bo = r.get("boost") or {}
    if not bo:
        return None
    c = conso_boost(r)
    bo["conso"] = c
    l0 = lambda v: f"{round(v):,} L".replace(",", " ")  # noqa: E731
    nc = bo.get("tickets_non_comptes") or []
    ecartes = " Non compté : " + " ; ".join(f"{x['ref'] or 'sans numéro'}, {l0(x['litres'])}, {x['motif']}" for x in nc) + "." if nc else ""
    theo_motif = THEO_MOTIF.format(sp=(bo.get("sous_palier") or "site boosté").lower())
    return {"conso_theorique_retenue_l": None, "conso_theorique_motif": theo_motif,
            "variation_l": None, "variation_motif": VAR_MOTIF, "variation_source": None, "variation_formule": None,
            "delta_l": None, "grande_difference": None,
            "motif": VAR_MOTIF, "seuil_l": None, "tolerance_l": None, "tolerance_formule": None,
            "seuil_code": None, "alerte": None, "alerte_motif": VAR_MOTIF,
            "alerte_detail": (f"Site sans GE fixe ({bo.get('sous_palier') or 'boosté'}) : conso boost {l0(c['conso_boost_l'])} = carburant entré "
                              f"{l0(c['fuel_entre_l'])} − carburant laissé (non renseigné). Classée « {CLASSEMENT} », hors total de variation "
                              f"et hors des 3 analyses.{ecartes}"),
            "site_booste": True, "conso_boost_l": c["conso_boost_l"]}


def vue(rows: list[dict], d_from: date, d_to: date, tendance_mois: int = 6) -> dict:
    """Onglet « Sites boostés (GE mobiles) » (addendum v1.1 § 2.4) à partir des lignes ENRICHIES du tableau (sites boostés seulement) :
    KPI, répartition par région, top 10, liste et tendance sur `tendance_mois` mois (carburant reçu ENOC, détection seule)."""
    items = []
    for r in rows:
        bo = r.get("boost") or {}
        if not bo:
            continue
        c = bo.get("conso") or conso_boost(r)
        items.append({"site_id": r["site_id"], "site_name": r.get("site_name") or bo.get("nom"), "region": bo.get("region"),
                      "sous_palier": bo.get("sous_palier"), "palier": bo.get("palier"), "details": bo.get("details"),
                      "declare_sans_ge_cloture": bo.get("declare_sans_ge_cloture", False), "cuve_l": bo.get("cuve_l"),
                      "nb_apports": int(bo.get("livre_clos_n") or 0) + int(bo.get("valide_n") or 0) + int(bo.get("ponction_n") or 0),
                      "nb_boosts": None, "ge_mobiles": None, "heures": None, "kwh": None, "l_par_kwh": None, "theorique_l": None,
                      "fuel_entre_l": c["fuel_entre_l"], "fuel_laisse_l": c["fuel_laisse_l"], "conso_boost_l": c["conso_boost_l"],
                      "livre_l": c["livre_l"], "ajout_l": c["ajout_l"], "retrait_l": c["retrait_l"],
                      "statut": c["controle"], "anomalies": c["anomalies"], "classement": c["classement"], "tickets": bo.get("tickets") or []})
    items.sort(key=lambda x: (-(x["conso_boost_l"] or 0), x["site_id"]))
    tot = round(sum(x["conso_boost_l"] or 0 for x in items), 1) if items else None
    reg: dict = defaultdict(lambda: {"sites": 0, "conso_boost_l": 0.0})
    for x in items:
        g = reg[x["region"] or "(sans région)"]
        g["sites"] += 1
        g["conso_boost_l"] += x["conso_boost_l"] or 0
    regions = sorted(({"region": k, "sites": v["sites"], "conso_boost_l": round(v["conso_boost_l"], 1)} for k, v in reg.items()),
                     key=lambda g: -g["conso_boost_l"])
    anomalies: dict = defaultdict(list)
    for x in items:
        for a in x["anomalies"]:
            anomalies[a].append(x["site_id"])
    tendance = []
    m0 = date(d_to.year, d_to.month, 1)
    for i in range(tendance_mois - 1, -1, -1):
        y, mo = m0.year, m0.month - i
        while mo <= 0:
            y, mo = y - 1, mo + 12
        a = date(y, mo, 1)
        b = (date(y + (mo == 12), mo % 12 + 1, 1) - timedelta(days=1))
        try:
            sb = sites_boostes(a, b)
            tendance.append({"mois": a.strftime("%Y-%m"), "sites": len(sb), "carburant_recu_l": round(sum(v["recu_l"] for v in sb.values()), 1)})
        except Exception:  # noqa: BLE001 — un mois en échec n'empêche pas l'onglet
            tendance.append({"mois": a.strftime("%Y-%m"), "sites": None, "carburant_recu_l": None})
    return {"periode": {"debut": d_from.isoformat(), "fin": d_to.isoformat()},
            "kpis": {"sites": len(items), "nb_boosts": None, "conso_boost_l": tot, "conso_boost_fcfa": None, "part_conformes_pct": None,
                     "controle": CONTROLE_ABSENT, "classement": CLASSEMENT},
            "regions": regions, "top10": items[:10], "rows": items,
            "anomalies": [{"type": k, "sites": sorted(v)} for k, v in sorted(anomalies.items())],
            "tendance": tendance,
            "notes": ["Source des quantités : ENOC (livraisons EYDON / carte TOTAL, ajouts et ponctions entrantes − retraits et ponctions "
                      "sortantes). Carburant laissé dans le GE mobile : non renseigné (pas de suivi des boosts), compté 0.",
                      "Nombre de boosts, GE mobiles, heures, kWh, théorique et statut de vraisemblance : non disponibles tant que le "
                      "suivi des boosts (SUIVI_BOOST) n'est pas fourni.",
                      "Valeur FCFA : non disponible (aucun prix du litre dans le programme).",
                      "Tendance : carburant reçu par mois (détection ENOC), même règle de sites boostés."]}

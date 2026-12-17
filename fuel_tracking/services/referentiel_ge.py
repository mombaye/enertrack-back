"""Référentiel unique des sites et des GE (addendum PO-1, lot R2 ; règle validée par le user le 17/12/2026).

Statut GE d'un site (core.Site.statut_ge). Les fichiers importés dans la rubrique Configuration du module Carburant font foi
(décision du user du 17/12/2026 : « les données GE proviennent des fichiers importés sur la partie Configuration ») :
  0. correction manuelle (statut_ge_manuel) : l'emporte toujours, jamais écrasée ;
  1. fichier Base GE (Configuration) : GE déclaré (type, fabricant ou kVA renseigné) ou « Site facturé avec GE » → GE fixe ;
     « Site facturé sans GE » ou « Hors Scope ESCO » sans GE déclaré → sans GE ;
  2. site absent de la Base GE : fichier de clôture (Configuration) « sans GE et sans cuve » → sans GE ;
  3. en repli seulement (site absent des fichiers de Configuration) : fichier Stan, puis Snowflake (dg_count > 0) ;
  4. sinon : non renseigné (NULL, jamais « sans GE »).
  Recalcul automatique après chaque import Base GE, clôture, Fiabilité capteurs ou Base cuves (stock_import_pipeline).
  Un site « sans GE » qui a reçu du carburant sur le mois (sites boostés, addendum v1.1 lot M) → GE mobile ponctuel.
  Sources qui se contredisent : la priorité ci-dessus s'applique ET le site part dans la liste « À corriger ».

GE (FuelGenset) des sites « GE fixe » : un par GE déclaré (nombre = max des comptes Snowflake / ENOC / Base GE) ; plaque lue
dans la Base GE pour le GE 1, sinon Snowflake puis ENOC ; courbe et statut de validation = ceux de la correspondance de la plaque
(CphInventoryMapping) : valider une plaque valide tous les GE qui la portent (critère A4).
Cuves (FuelTankMaster) : statut du Fuel Sensor repris du dernier fichier « Fiabilité capteurs ».

Une source illisible (cache Snowflake vide, ENOC indisponible…) est ignorée et signalée dans le résumé, jamais remplacée par 0."""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import date, timedelta

log = logging.getLogger(__name__)

GE_FIXE, SANS_GE, GE_MOBILE = "GE_FIXE", "SANS_GE", "GE_MOBILE"
CACHE_KEY = "fuel-referentiel-ge-a-corriger-v1"
USABLE = {"AUTO_VALIDE_COMPATIBLE": "AUTO", "VALIDE_MANUELLEMENT": "VALIDE", "REJETE": "REJETE"}

# Contrôles de cohérence (§ 2.3) : code → libellé
CONTROLES = {
    "OUT_OF_SCOPE_AVEC_GE": "Site « Out of scope » avec un GE suivi",
    "GE_BASE_SANS_GE_CLOTURE": "GE dans la Base GE mais « sans GE et sans cuve » dans la clôture",
    "SOURCES_CONTRADICTOIRES": "Sources contradictoires sur la présence d'un GE",
    "GE_SEULEMENT_ENOC": "GE vu seulement par ENOC",
    "GE_SEULEMENT_SNOWFLAKE": "GE vu seulement par Snowflake",
    "MULTI_GE_SANS_COURBE": "Site multi-GE sans une courbe CPH par GE",
    "REGION_ERRONEE": "Code région différent du préfixe du site",
    "VALEURS_A_FUSIONNER": "Valeurs à fusionner (même valeur écrite de plusieurs façons, ou #N/A)",
    "SITE_INCONNU": "Site présent dans une source mais absent de Gestion des sites",
}


def _mois_bornes(mois: str) -> tuple[date, date]:
    d0 = date.fromisoformat(mois + "-01")
    d1 = (d0.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return d0, d1


def _int(v) -> int | None:
    try:
        n = int(float(str(v).strip()))
    except (TypeError, ValueError):
        return None
    return n


def _clean(v) -> str:
    return " ".join(str(v or "").split())


def norm_plaque(label) -> str:
    """Même clé que CphInventoryMapping.inventory_label_normalized (cph_engine.normalize_label)."""
    return " ".join(str(label or "").lower().split())


def norm_valeur(v) -> str:
    """Clé de rapprochement des valeurs à fusionner : « Off grid » = « Off-Grid », « A_Ax_GG S0 » = « A_Ax_GG_S0 »."""
    return re.sub(r"[\s_\-]+", "", str(v or "").lower())


# ── Règle (fonction pure, testée) ─────────────────────────────────────────────────────────────────────────────────────
def decider(stan, base_ge: bool, sf_ge: bool, cloture_sans_ge: bool, base_palier: str | None, booste: bool,
            dans_base: bool | None = None) -> tuple[str | None, str, list[str]]:
    """(statut, source, contradictions) d'un site — voir l'en-tête du module. `dans_base` : site présent dans le dernier
    fichier Base GE (par défaut : GE déclaré ou palier renseigné)."""
    contra = []
    dans_base = (base_ge or bool(base_palier)) if dans_base is None else dans_base
    sans = ("Site facturé sans GE", "Site Hors Scope ESCO")
    if dans_base and (base_ge or base_palier == "Site facturé avec GE"):
        statut = GE_FIXE
        src = "Base GE (Configuration) : " + ("GE déclaré" if base_ge else "facturé avec GE")
        if base_ge and base_palier in sans:
            src += f" (non facturé : {base_palier})"
        if cloture_sans_ge:
            contra.append("la Base GE déclare un GE, la clôture dit « sans GE et sans cuve »")
        if stan is False:
            contra.append("la Base GE déclare un GE, le fichier Stan dit « facturé sans GE »")
    elif dans_base and base_palier in sans:
        statut, src = SANS_GE, f"Base GE (Configuration) : {base_palier}"
        if stan is True:
            contra.append("la Base GE dit « sans GE », le fichier Stan dit « facturé avec GE »")
        if sf_ge:
            contra.append("la Base GE dit « sans GE », Snowflake compte un GE")
    elif cloture_sans_ge:
        statut, src = SANS_GE, "Clôture (Configuration) : sans GE et sans cuve"
        if stan is True or sf_ge:
            contra.append("la clôture dit « sans GE et sans cuve », " + " et ".join(
                n for n, v in (("le fichier Stan", stan is True), ("Snowflake", sf_ge)) if v) + " déclare un GE")
    elif stan is not None:      # repli : site absent des fichiers de Configuration
        statut, src = (GE_FIXE, "Repli — fichier Stan : facturé avec GE") if stan else (SANS_GE, "Repli — fichier Stan : facturé sans GE")
        if stan is False and sf_ge:
            contra.append("Stan dit « sans GE », Snowflake compte un GE")
    elif sf_ge:
        statut, src = GE_FIXE, "Repli — Snowflake (dg_count > 0)"
    else:
        return None, "Aucune source", contra
    if statut == SANS_GE and booste:
        statut, src = GE_MOBILE, src + " ; carburant reçu dans le mois (site boosté)"
    return statut, src, contra


# ── Lecture des sources ───────────────────────────────────────────────────────────────────────────────────────────────
def _sources(mois: str) -> dict:
    from fuel_tracking.models import FuelConsommationMonthly as C
    from fuel_tracking.views_bi import scope_q

    out, absentes = {}, []
    stan, conso = {}, {}
    C = C.objects.filter(scope_q())   # Sénégal (ou pays vide) : les autres pays ne sont pas dans Gestion des sites
    for sid, m, v in (C.filter(month_year__lte=mois, facturation_avec_ge_fichier__isnull=False)
                      .order_by("month_year").values_list("site_id", "month_year", "facturation_avec_ge_fichier")):
        stan[str(sid).upper()] = v           # ordre croissant : le dernier mois renseigné gagne
    last = C.filter(month_year__lte=mois).order_by("-month_year").values_list("month_year", flat=True).first()
    if last:
        for r in C.filter(month_year=last).values("site_id", "dg_count", "has_genset_snowflake", "has_genset_enoc", "nb_ge_enoc"):
            conso[str(r["site_id"]).upper()] = r
    out.update(stan=stan, conso=conso, conso_mois=last)

    def lire(nom, f, defaut):
        try:
            return f()
        except Exception:  # noqa: BLE001 — source indisponible : ignorée et signalée, jamais 0
            log.exception("Référentiel GE : source %s illisible", nom)
            absentes.append(nom)
            return defaut

    from fuel_tracking.services import base_ge as BG
    from fuel_tracking.services import sites_boostes as SB

    out["base"], out["base_fichier"] = lire("Base GE", SB.base_ge_sites, ({}, None))
    out["base_types"] = lire("Base GE (types)", lambda: BG.latest_types()[0], {})
    out["base_fab"] = lire("Base GE (fabricants)", BG.latest_fabricants, {})
    from fuel_tracking.services import ge_info as GI

    raw = (lire("cache GE Snowflake / ENOC", GI.cached, None) or {}).get("raw") or {}
    if not raw:
        absentes.append("cache GE Snowflake / ENOC vide")
    out["sf"] = {str(k).upper(): v for k, v in (raw.get("sf") or {}).items()}
    out["enoc"] = {str(k).upper(): v for k, v in (raw.get("enoc") or {}).items()}
    from fuel_tracking.services.output_app_fuel import sites_without_genset

    out["cloture"] = {s.upper() for s in lire("clôture", lambda: sites_without_genset(mois, latest=True), set())}
    d0, d1 = _mois_bornes(mois)
    out["boost"] = {s.upper() for s in lire("sites boostés", lambda: SB.sites_boostes(d0, d1), {})}
    from fuel_tracking.services import fiabilite_capteurs as FC

    out["fiab"] = lire("Fiabilité capteurs", FC.statuts, {})
    out["absentes"] = absentes
    return out


def _sf_count(c: dict | None) -> int:
    return max(_int((c or {}).get("dg_count")) or 0, 0)


# ── Construction ──────────────────────────────────────────────────────────────────────────────────────────────────────
def _gensets(sid: str, src: dict) -> list[dict]:
    """GE déclarés d'un site « GE fixe » (plaque, fabricant, kVA, source), dans l'ordre des numéros."""
    c = src["conso"].get(sid) or {}
    sf = sorted(src["sf"].get(sid) or [], key=lambda g: (g[0] or 0))
    en = list(src["enoc"].get(sid) or [])
    base_t = src["base_types"].get(sid) or (None, None)
    base_decl = bool((src["base"].get(sid) or {}).get("ge"))
    n = max(_sf_count(c), c.get("nb_ge_enoc") or 0, len(sf), len(en), 1 if (base_decl or _clean(base_t[0])) else 0, 1)
    out = []
    for i in range(n):
        plaque, fab, psrc, kva = "", "", "", None
        if i < len(sf):
            fab = _clean((sf[i][1] or (None,))[0])
            plaque, psrc = _clean((sf[i][2] or (None,))[0]), "Snowflake"
        if not plaque and i < len(en):
            fab = fab or _clean(en[i][0])
            plaque, psrc = _clean(en[i][1]), "ENOC"
        if i == 0 and _clean(base_t[0]):      # Base GE d'abord (décision métier), pour le GE 1
            plaque, psrc, kva = _clean(base_t[0]), f"Base GE ({src.get('base_fichier') or 'dernier fichier'})", base_t[1]
            fab = _clean(src["base_fab"].get(sid)) or fab
        out.append({"numero": i + 1, "plaque": plaque, "fabricant": fab, "source": psrc, "kva": kva})
    return out


def _mappings() -> dict:
    from fuel_tracking.models import CphInventoryMapping as M

    by = defaultdict(list)
    for m in M.objects.select_related("validated_curve", "validated_by"):
        by[m.inventory_label_normalized].append(m)
    return by


def statut_plaque(mappings: list, kva=None) -> dict:
    """Courbe et statut de validation d'un GE d'après la correspondance de sa plaque."""
    if not mappings:
        return {"statut_validation": "A_VALIDER", "statut_motif": "plaque absente de la correspondance plaque → courbe CPH",
                "courbe": None, "valide_par": "", "valide_le": None, "modele": ""}
    m = next((x for x in mappings if kva is not None and x.inventory_kva is not None and float(x.inventory_kva) == float(kva)), None)
    m = m or next((x for x in mappings if x.match_status in USABLE), mappings[0])
    st = USABLE.get(m.match_status, "A_VALIDER")
    courbe = m.validated_curve if st in ("AUTO", "VALIDE") else None
    return {"statut_validation": st, "statut_motif": f"correspondance de la plaque : {m.get_match_status_display()}",
            "courbe": courbe, "modele": courbe.model if courbe else "",
            "valide_par": getattr(m.validated_by, "username", "") if st == "VALIDE" else "",
            "valide_le": m.validated_at if st == "VALIDE" else None}


def calculer(mois: str | None = None, user: str = "", ecrire: bool = True) -> dict:
    """Recalcule le référentiel pour le mois (défaut : mois précédent) et la liste « À corriger ». Retourne le résumé."""
    from django.db import transaction
    from django.utils import timezone

    from core.models import Site
    from fuel_tracking.models import FuelGenset, FuelTankMaster

    if not mois:
        t = date.today().replace(day=1) - timedelta(days=1)
        mois = t.strftime("%Y-%m")
    repris = {}
    if ecrire:   # lignes d'import en attente (site inconnu) : reprises si le site existe maintenant
        from fuel_tracking.services.sites_en_attente import reprendre

        try:
            repris = reprendre()
        except Exception:  # noqa: BLE001 — jamais bloquant pour le référentiel
            log.exception("Référentiel GE : reprise des lignes en attente impossible")
    src = _sources(mois)
    sites = {s.site_id.upper(): s for s in Site.objects.all()}
    connus = set(src["stan"]) | {k for k, c in src["conso"].items() if c.get("has_genset_snowflake") or c.get("has_genset_enoc")} \
        | set(src["base"]) | set(src["sf"]) | set(src["cloture"])
    maps = _mappings()
    now = timezone.now()
    issues: list[dict] = []
    statuts, ges_all, a_maj = {}, [], []
    hors_gestion = 0

    def issue(code, site=None, detail=""):
        issues.append({"code": code, "libelle": CONTROLES[code], "site_id": site, "detail": detail})

    for sid in sorted(set(sites) | connus):
        c = src["conso"].get(sid)
        b = src["base"].get(sid) or {}
        sf_ge = _sf_count(c) > 0 or bool(src["sf"].get(sid))
        st, source, contra = decider(src["stan"].get(sid), bool(b.get("ge")), sf_ge, sid in src["cloture"], b.get("palier"),
                                     sid in src["boost"], dans_base=sid in src["base"])
        site = sites.get(sid)
        if site is None:
            # « À corriger » seulement si un fichier de Configuration (Base GE, clôture) cite le site : un site vu par le seul
            # fichier Stan, Snowflake ou ENOC et absent de Gestion des sites est compté à part (prod du 17/12 : 4 342 lignes).
            if sid in src["base"] or sid in src["cloture"]:
                issue("SITE_INCONNU", sid, f"cité par {'la Base GE' if sid in src['base'] else 'la clôture'} ; statut déduit : {source}")
            else:
                hors_gestion += 1
            continue
        if site.statut_ge_manuel:
            st, source = site.statut_ge, f"Correction manuelle ({site.statut_ge_maj_par or 'n.d.'})"
        if b.get("ge") and sid in src["cloture"]:
            issue("GE_BASE_SANS_GE_CLOTURE", sid, "la Base GE déclare un GE, la clôture dit « sans GE et sans cuve »")
            contra = [t for t in contra if "clôture" not in t]   # déjà signalé par ce contrôle
        for t in contra:
            issue("SOURCES_CONTRADICTOIRES", sid, t + f" → retenu : {st or 'non renseigné'}")
        if c and c.get("has_genset_enoc") and not c.get("has_genset_snowflake"):
            issue("GE_SEULEMENT_ENOC", sid, f"ENOC : {c.get('nb_ge_enoc') or '?'} GE ; Snowflake : aucun")
        elif c and c.get("has_genset_snowflake") and not c.get("has_genset_enoc"):
            issue("GE_SEULEMENT_SNOWFLAKE", sid, f"Snowflake : {c.get('dg_count')} GE ; ENOC : aucun")
        pref = sid.split("_")[0]
        zones = {z for z, _ in Site.ZONE_CHOICES}
        if pref in zones and site.zone and site.zone != pref:
            issue("REGION_ERRONEE", sid, f"région {site.zone} ; préfixe du site {pref}")
        ges = _gensets(sid, src) if st == GE_FIXE else []
        for g in ges:
            g.update(statut_plaque(maps.get(norm_plaque(g["plaque"])) or [], g["kva"]) if g["plaque"] else
                     {"statut_validation": "A_VALIDER", "statut_motif": "plaque non renseignée dans les sources", "courbe": None,
                      "valide_par": "", "valide_le": None, "modele": ""})
            g["site_id"] = sid
        if len(ges) > 1 and any(g["courbe"] is None for g in ges):
            issue("MULTI_GE_SANS_COURBE", sid, f"{sum(1 for g in ges if g['courbe'] is None)} GE sur {len(ges)} sans courbe CPH")
        if st == GE_FIXE and site.scope_status == "OUT_OF_SCOPE":
            issue("OUT_OF_SCOPE_AVEC_GE", sid, f"GE suivi ({source})")
        statuts[sid] = st
        ges_all.extend(ges)
        if not site.statut_ge_manuel:
            site.statut_ge, site.statut_ge_source = st, source[:120]
            site.statut_ge_motif = " ; ".join(contra)
        site.nb_ge = len(ges) if st == GE_FIXE else (0 if st in (SANS_GE, GE_MOBILE) else None)
        site.statut_ge_mois, site.statut_ge_maj_le = mois, now
        if not site.statut_ge_manuel:
            site.statut_ge_maj_par = user or "calcul automatique"
        a_maj.append(site)

    # Valeurs à fusionner (Gestion des sites + fabricants des GE)
    champs = {"configuration": "Configuration", "site_type": "Type de site", "installed_site_type": "Type installé",
              "installed_typology": "Typologie installée", "ordered_typology": "Typologie commandée", "billing_typology": "Typologie facturée"}
    for f, lib in champs.items():
        _fusions(issue, lib, [getattr(s, f) for s in sites.values()])
    _fusions(issue, "Fabricant GE", [g["fabricant"] for g in ges_all])
    _fusions(issue, "Plaque GE", [g["plaque"] for g in ges_all])

    resume = {"mois": mois, "sites": len(sites), "statuts": {k: sum(1 for v in statuts.values() if v == k) for k in (GE_FIXE, SANS_GE, GE_MOBILE)},
              "non_renseignes": sum(1 for v in statuts.values() if v is None), "ge": len(ges_all),
              "ge_par_statut": {k: sum(1 for g in ges_all if g["statut_validation"] == k) for k in ("AUTO", "A_VALIDER", "VALIDE", "REJETE")},
              "a_corriger": len(issues), "sources_absentes": src["absentes"], "base_ge": src.get("base_fichier"),
              "mois_conso": src.get("conso_mois"), "calcule_le": now.isoformat(), "calcule_par": user or "calcul automatique",
              "hors_gestion_des_sites": hors_gestion, "lignes_reprises": {k: len(v) for k, v in repris.items()}, "lignes_en_attente": _en_attente()}
    if not ecrire:
        return {**resume, "issues": issues}
    with transaction.atomic():
        Site.objects.bulk_update(a_maj, ["statut_ge", "nb_ge", "statut_ge_source", "statut_ge_motif", "statut_ge_mois",
                                         "statut_ge_maj_le", "statut_ge_maj_par"], batch_size=500)
        vus = set()
        exist = {g.ge_id: g for g in FuelGenset.objects.all()}
        new, upd = [], []
        for g in ges_all:
            gid = f"{g['site_id']}-GE{g['numero']}"
            vus.add(gid)
            vals = dict(site_id=g["site_id"], numero=g["numero"], fabricant=g["fabricant"][:120], plaque_lue=g["plaque"][:200],
                        plaque_normalisee=norm_plaque(g["plaque"])[:200], plaque_source=g["source"][:200], modele_valide=g["modele"][:160],
                        courbe_cph=g["courbe"], kva=g["kva"], prp_kw=g["courbe"].prp_kw if g["courbe"] else None,
                        statut_validation=g["statut_validation"], statut_motif=g["statut_motif"][:255], valide_par=g["valide_par"],
                        valide_le=g["valide_le"], actif=True)
            if gid in exist:
                o = exist[gid]
                for k, v in vals.items():
                    setattr(o, k, v)
                upd.append(o)
            else:
                new.append(FuelGenset(ge_id=gid, **vals))
        FuelGenset.objects.bulk_create(new, batch_size=500)
        if upd:
            FuelGenset.objects.bulk_update(upd, list(vals), batch_size=500)
        FuelGenset.objects.exclude(ge_id__in=vus).filter(actif=True).update(actif=False)
        # Cuves : statut du Fuel Sensor (dernier fichier « Fiabilité capteurs »)
        for t in FuelTankMaster.objects.filter(active=True).only("pk", "site_id", "fuel_sensor", "fuel_sensor_fiable"):
            v = src["fiab"].get((t.site_id or "").upper())
            fs = "" if v is None else ("NON_INSTALLE" if v.get("statut") == "NON INSTALLÉ" else
                                       {True: "OUI", False: "NON"}.get(v.get("fuel_sensor"), ""))
            fiable = None if v is None else v.get("fuel_sensor")
            if (t.fuel_sensor, t.fuel_sensor_fiable) != (fs, fiable):
                FuelTankMaster.objects.filter(pk=t.pk).update(fuel_sensor=fs, fuel_sensor_fiable=fiable)
    _memoriser({**resume, "issues": issues})
    return resume


def _en_attente() -> dict:
    """Lignes d'import en attente (site inconnu) du dernier fichier Base GE et Fiabilité capteurs."""
    from fuel_tracking.models import FuelImportBatch as B, FuelImportRow as Row
    from fuel_tracking.services.sites_en_attente import SOURCES

    out = {}
    try:
        for s in SOURCES:
            b = B.objects.filter(source_type=s).exclude(status__in=("REJECTED", "FAILED")).order_by("-received_at", "-pk").first()
            if b is not None:
                out[s] = Row.objects.filter(batch=b, site_id_resolved__isnull=True, validation_status="PENDING").count()
    except Exception:  # noqa: BLE001
        log.exception("Référentiel GE : lignes en attente non comptées")
    return out


def _fusions(issue, libelle: str, valeurs) -> None:
    groupes = defaultdict(lambda: defaultdict(int))
    for v in valeurs:
        if v is None or str(v).strip() == "":
            continue
        groupes[norm_valeur(v)][str(v).strip()] += 1
    for k, variantes in groupes.items():
        if len(variantes) > 1:
            issue("VALEURS_A_FUSIONNER", None, f"{libelle} : " + " / ".join(f"« {v} » ({n})" for v, n in sorted(variantes.items())))
        for v, n in variantes.items():
            if v.upper() in ("#N/A", "N/A", "#NA", "#REF!", "#VALUE!"):
                issue("VALEURS_A_FUSIONNER", None, f"{libelle} : « {v} » sur {n} ligne(s), valeur à corriger")


def _memoriser(data: dict) -> None:
    from django.core.cache import cache

    try:
        cache.set(CACHE_KEY, data, None)
    except Exception:  # noqa: BLE001
        log.exception("Référentiel GE : liste « À corriger » non mémorisée")


def dernier_calcul() -> dict | None:
    from django.core.cache import cache

    try:
        return cache.get(CACHE_KEY)
    except Exception:  # noqa: BLE001
        return None


def appliquer_plaque(mapping) -> list[str]:
    """Après validation ou rejet d'une plaque (Contrôle CPH) : met à jour tous les GE actifs qui portent cette plaque
    (critère A4) ; retourne les sites touchés (pour l'audit)."""
    from fuel_tracking.models import FuelGenset

    st = statut_plaque([mapping])
    ges = list(FuelGenset.objects.filter(actif=True, plaque_normalisee=mapping.inventory_label_normalized))
    for g in ges:
        g.statut_validation, g.statut_motif = st["statut_validation"], st["statut_motif"][:255]
        g.courbe_cph, g.modele_valide = st["courbe"], st["modele"][:160]
        g.prp_kw = st["courbe"].prp_kw if st["courbe"] else None
        g.valide_par, g.valide_le = st["valide_par"], st["valide_le"]
    if ges:
        FuelGenset.objects.bulk_update(ges, ["statut_validation", "statut_motif", "courbe_cph", "modele_valide", "prp_kw",
                                             "valide_par", "valide_le"])
    return sorted({g.site_id for g in ges})


def sites_avec_ge() -> set[str]:
    """Périmètre unique « sites avec GE » (§ 2.2) : statut_ge = GE fixe au référentiel (dernier calcul)."""
    from core.models import Site

    return {s.upper() for s in Site.objects.filter(statut_ge=GE_FIXE).values_list("site_id", flat=True)}

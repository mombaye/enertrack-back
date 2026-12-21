"""Diagnostic LECTURE SEULE : une base de sites unique pour GRID et Carburant — que donnerait la jointure ?

Rapproche, site par site (identifiant sans tenir compte de la casse), toutes les tables qui décrivent un site :
  GRID     : Gestion des sites (core.Site), liens contrats (billing.ContractSiteLink), Pilotage GRID (pilotage_grid_site) ;
  Carburant: périmètre GE (FuelSiteScope), inventaire Snowflake (FuelSiteInventory), targets (FuelSiteTarget actifs),
             dernier bilan de stock (FuelStockBalance), GE (FuelGenset), cuves (fuel_site_tank), gardiennage (fuel_guard_scope).

Pour chaque champ commun (nom, typologie, présence GE, zone, contrat) : valeurs concordantes, différentes ou d'un seul côté,
et la valeur qui serait retenue avec la règle proposée : la donnée Carburant (Configuration) la plus récente l'emporte,
sinon Gestion des sites, sinon Pilotage GRID. Rien n'est écrit en base.

    python manage.py audit_referentiel_sites [--exemples 10] [--csv data_imports/referentiel_sites.csv]
"""
from __future__ import annotations

import csv
import os
import re
import unicodedata
from collections import Counter, defaultdict

from datetime import date

from django.conf import settings
from django.db.models import Q
from django.core.management.base import BaseCommand

CHAMPS = ("nom", "typologie", "ge", "zone", "contrat")
# Ordre de priorité quand les dates sont égales ou absentes : Carburant d'abord (règle demandée), puis GRID.
PRIORITE = ("perimetre_ge", "targets", "bilan", "inventaire", "gestion_sites", "pilotage_grid")
FUEL = {"perimetre_ge", "targets", "bilan", "inventaire", "genset"}
LIBELLE = {
    "gestion_sites": "Gestion des sites (GRID)", "contrats": "Liens contrats (GRID)", "pilotage_grid": "Pilotage GRID",
    "perimetre_ge": "Périmètre GE (Fuel)", "inventaire": "Inventaire Snowflake (Fuel)", "targets": "Targets (Fuel)",
    "bilan": "Bilans de stock (Fuel)", "genset": "Base GE (Fuel)", "cuves": "Base cuves (Fuel)", "gardiennage": "Gardiennage (Fuel)",
}


def _sid(x) -> str:
    return str(x or "").strip().upper()


def _txt(x) -> str:
    s = unicodedata.normalize("NFKD", str(x or "")).encode("ascii", "ignore").decode().casefold()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _contrat(x) -> str:
    return re.sub(r"\D", "", str(x or "")).lstrip("0")


def _typo(x) -> str:
    return re.sub(r"\s+", "", str(x or "")).upper()


def _zone(x) -> str:
    s = _sid(x)
    return s if re.fullmatch(r"[A-Z]{3}", s) else ""


def _ge(x) -> str:
    """OUI / NON / '' à partir d'un statut GE, d'un booléen ou d'un nombre de GE."""
    if x is None or x == "":
        return ""
    if isinstance(x, bool):
        return "OUI" if x else "NON"
    if isinstance(x, (int, float)):
        return "OUI" if x > 0 else "NON"
    s = str(x).upper()
    return "NON" if s == "SANS_GE" else "OUI" if s in ("GE_FIXE", "GE_MOBILE") else ""


NORME = {"nom": _txt, "typologie": _typo, "ge": _ge, "zone": _zone, "contrat": _contrat}


def charger() -> tuple[dict, dict]:
    """→ (sites {SID: {source: {champ: valeur brute, '_date': date}}}, fraicheur {source: (nb lignes, dernière date)})."""
    from billing.models import ContractSiteLink
    from core.models import Site
    from fuel_tracking.models import (FuelGenset, FuelGuardScope, FuelSiteInventory, FuelSiteScope, FuelSiteTarget,
                                      FuelStockBalance, FuelTankMaster)
    from pilotage_grid.models import PgSite, PilotageDataset

    S: dict = defaultdict(dict)
    F: dict = {}

    def note(src, n, d):
        F[src] = (n, d)

    n, dmax = 0, None
    for s in Site.objects.all().iterator():
        n += 1
        dmax = max(filter(None, [dmax, s.updated_at]), default=None)
        S[_sid(s.site_id)]["gestion_sites"] = {"nom": s.name, "typologie": s.billing_typology or s.installed_typology,
                                               "ge": s.statut_ge, "zone": s.zone, "contrat": s.contract_number, "_date": s.updated_at,
                                               "_id": s.site_id}
    note("gestion_sites", n, dmax)

    n, dmax = 0, None
    for numero, sid, d in ContractSiteLink.objects.values_list("numero_compte_contrat", "site__site_id", "last_seen_at"):
        n += 1
        dmax = max(filter(None, [dmax, d]), default=None)
        S[_sid(sid)].setdefault("contrats", {"liste": []})["liste"].append(numero)
    note("contrats", n, dmax)

    ds = PilotageDataset.objects.filter(key="sites", is_active=True).order_by("-created_at").first()
    dpg = ds.created_at if ds else None
    n = 0
    for p in PgSite.objects.all().iterator():
        k = _sid(p.site_key)
        if not re.fullmatch(r"[A-Z]{3}_\d+", k):   # « SANS_ID… » / « SONATEL · … » : pas de Site_ID, non joignable
            continue
        n += 1
        S[k]["pilotage_grid"] = {"nom": p.name, "zone": p.region, "contrat": p.contrat, "_date": dpg}
    note("pilotage_grid", n, dpg)

    n, dmax = 0, None
    for p in FuelSiteScope.objects.all().iterator():
        n += 1
        dmax = max(filter(None, [dmax, p.updated_at]), default=None)
        S[_sid(p.site_id)]["perimetre_ge"] = {"nom": p.site_name, "typologie": p.billing_typology or p.catalogue_typology,
                                              "ge": p.has_genset, "_date": p.updated_at}
    note("perimetre_ge", n, dmax)

    n, dmax = 0, None
    for p in FuelSiteInventory.objects.order_by("synced_at").iterator():   # la plus récente écrase
        n += 1
        dmax = max(filter(None, [dmax, p.synced_at]), default=None)
        S[_sid(p.site_id)]["inventaire"] = {"nom": p.site_name, "ge": p.dg_count, "_date": p.synced_at}
    note("inventaire", n, dmax)

    n, dmax = 0, None
    for p in FuelSiteTarget.objects.filter(is_active=True).order_by("created_at").iterator():
        n += 1
        dmax = max(filter(None, [dmax, p.created_at]), default=None)
        S[_sid(p.site_id)]["targets"] = {"nom": p.site_name, "typologie": p.typologie, "_date": p.created_at}
    note("targets", n, dmax)

    n, dmax = 0, None
    for p in FuelStockBalance.objects.order_by("observation_end").only(
            "site_id", "site_name", "zone", "typologie", "observation_end").iterator():
        n += 1
        dmax = max(filter(None, [dmax, p.observation_end]), default=None)
        S[_sid(p.site_id)]["bilan"] = {"nom": p.site_name, "typologie": p.typologie, "zone": p.zone, "_date": p.observation_end}
    note("bilan", n, dmax)

    for src, qs, champ_date in (("genset", FuelGenset.objects.filter(actif=True), "maj_le"),
                                ("cuves", FuelTankMaster.objects.filter(active=True), "updated_at"),
                                ("gardiennage", FuelGuardScope.objects.filter(Q(active_to__isnull=True) | Q(active_to__gte=date.today())), "created_at")):
        compte, dmax = Counter(), None
        for sid, d in qs.values_list("site_id", champ_date):
            compte[_sid(sid)] += 1
            dmax = max(filter(None, [dmax, d]), default=None)
        for sid, c in compte.items():
            S[sid][src] = {"nb": c}
        note(src, sum(compte.values()), dmax)
    for v in S.values():
        if "genset" in v:
            v["genset"]["ge"] = v["genset"]["nb"]
    return dict(S), F


def _cle(d):
    """Clé de tri des dates, None en dernier (datetime et date mélangés : on compare la date seule)."""
    if d is None:
        return (0, "")
    return (1, d.isoformat()[:19])


def fusion(srcs: dict) -> dict:
    """Pour un site : par champ, valeurs normalisées par source, statut (concordant / différent / une seule source / absent),
    valeur retenue et sa source (Carburant le plus récent d'abord, puis Gestion des sites, puis Pilotage GRID)."""
    out = {}
    for champ in CHAMPS:
        vals: dict = {}
        for src, d in srcs.items():
            if src == "contrats":
                if champ == "contrat":
                    liste = {_contrat(c) for c in d.get("liste", []) if _contrat(c)}
                    if liste:
                        vals[src] = liste
                continue
            v = NORME[champ](d.get(champ))
            if v:
                vals[src] = v
        simples = {v for s, v in vals.items() if s != "contrats"}
        if not vals:
            statut = "absent"
        elif len(vals) == 1:
            statut = "une seule source"
        elif "contrats" in vals:   # un site peut avoir plusieurs contrats : concordant si chaque valeur est un de ses contrats
            statut = "concordant" if simples <= vals["contrats"] else "différent"
        else:
            statut = "concordant" if len(simples) == 1 else "différent"
        fuel = [s for s in vals if s in FUEL]
        if fuel:
            src = max(fuel, key=lambda s: (_cle(srcs[s].get("_date")), -PRIORITE.index(s) if s in PRIORITE else -99))
        else:
            src = next((s for s in ("gestion_sites", "pilotage_grid", "contrats") if s in vals), None)
        retenu = vals.get(src) if src else None
        if isinstance(retenu, set):
            retenu = ", ".join(sorted(retenu))
        out[champ] = {"valeurs": vals, "statut": statut, "retenu": retenu, "source": src}
    return out


def brut(srcs: dict, champ: str, src: str | None):
    """Valeur d'origine (non normalisée) à afficher pour la source retenue."""
    if not src or src not in srcs:
        return ""
    if src == "contrats":
        return ", ".join(srcs[src].get("liste", []))
    v = srcs[src].get(champ)
    if champ == "ge":
        return _ge(v)
    return "" if v is None else str(v)


class Command(BaseCommand):
    help = "Lecture seule : jointure des sites GRID et Carburant, écarts par champ et valeur retenue (Carburant récent d'abord)."

    def add_arguments(self, p):
        p.add_argument("--exemples", type=int, default=10)
        p.add_argument("--csv", default="")

    def handle(self, *a, **o):
        w = self.stdout.write
        S, F = charger()
        w(f"\nBASE DE SITES UNIQUE GRID + CARBURANT — diagnostic en lecture seule — {len(S)} identifiants distincts\n")
        w("  Sources (lignes, dernière mise à jour) :")
        for src, lib in LIBELLE.items():
            n, d = F.get(src, (0, None))
            w(f"    {lib:<32} {n:>7}   {d:%Y-%m-%d}" if d else f"    {lib:<32} {n:>7}   —")

        grid = {k for k, v in S.items() if "gestion_sites" in v}
        pg = {k for k, v in S.items() if "pilotage_grid" in v}
        fuel = {k for k, v in S.items() if FUEL & set(v) or {"cuves", "gardiennage"} & set(v)}
        w("\n  Couverture :")
        w(f"    Dans Gestion des sites                         {len(grid):>6}")
        w(f"    Sites Carburant                                {len(fuel):>6}   dont absents de Gestion des sites : {len(fuel - grid)}")
        w(f"    Sites Pilotage GRID                            {len(pg):>6}   dont absents de Gestion des sites : {len(pg - grid)}")
        w(f"    Présents partout (Gestion + Carburant + Pilotage) {len(grid & fuel & pg):>4}")
        w(f"    Gestion des sites sans Carburant ni Pilotage   {len(grid - fuel - pg):>6}")

        F_ = {k: fusion(v) for k, v in S.items()}
        w("\n  Champs communs (sites où au moins une source renseigne le champ) :")
        w(f"    {'champ':<10} {'concordant':>11} {'différent':>10} {'1 source':>9}   source retenue (Carburant récent d'abord)")
        for champ in CHAMPS:
            st = Counter(f[champ]["statut"] for f in F_.values())
            src = Counter(LIBELLE.get(f[champ]["source"], f[champ]["source"]) for f in F_.values() if f[champ]["source"])
            w(f"    {champ:<10} {st['concordant']:>11} {st['différent']:>10} {st['une seule source']:>9}   {dict(src.most_common(4))}")
            if champ == "ge":
                deb = sum(1 for k, f in F_.items() if f["ge"]["valeurs"].get("gestion_sites") and f["ge"]["retenu"]
                          and f["ge"]["valeurs"]["gestion_sites"] != f["ge"]["retenu"])
                w(f"               dont statut GE de Gestion des sites contredit par la Configuration Fuel : {deb}")

        ex = o["exemples"]
        if ex:
            for champ in CHAMPS:
                diff = [(k, f[champ]) for k, f in sorted(F_.items()) if f[champ]["statut"] == "différent"][:ex]
                if not diff:
                    continue
                w(f"\n  Exemples d'écarts — {champ} :")
                for k, x in diff:
                    det = " | ".join(f"{LIBELLE.get(s, s).split(' (')[0]}: {brut(S[k], champ, s) if s != 'contrats' else ', '.join(sorted(v))}"
                                     for s, v in x["valeurs"].items())
                    w(f"    {k:<10} → {brut(S[k], champ, x['source']) or '—'}  [{det}]")

        if o["csv"]:
            chemin = o["csv"] if os.path.isabs(o["csv"]) else os.path.join(settings.BASE_DIR, o["csv"])
            os.makedirs(os.path.dirname(chemin) or ".", exist_ok=True)
            with open(chemin, "w", newline="", encoding="utf-8") as fh:
                cw = csv.writer(fh, delimiter=";")
                cw.writerow(["site", "gestion_sites", "carburant", "pilotage_grid", "nb_ge_base", "nb_cuves", "gardiennage"]
                            + [f"{c}_{x}" for c in CHAMPS for x in ("retenu", "source", "statut", "gestion_sites")])
                for k in sorted(S):
                    v, f = S[k], F_[k]
                    cw.writerow([k, int(k in grid), int(k in fuel), int(k in pg), v.get("genset", {}).get("nb", ""),
                                 v.get("cuves", {}).get("nb", ""), v.get("gardiennage", {}).get("nb", "")]
                                + [y for c in CHAMPS for y in (brut(v, c, f[c]["source"]), LIBELLE.get(f[c]["source"], f[c]["source"] or ""),
                                                                f[c]["statut"], brut(v, c, "gestion_sites"))])
            w(f"\nCSV écrit : {chemin} ({len(S)} sites)")
        w("\nRien n'a été modifié (lecture seule).")

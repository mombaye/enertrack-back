"""Base de sites unique GRID + Carburant (demande du 21/12/2026) : Gestion des sites (core.Site) réunit ce que chaque partie sait.

On prend ce qui est commun, puis ce que l'une a et que l'autre n'a pas, et inversement :
  1. Sites : tout site connu de la Configuration Fuel (périmètre GE, inventaire Snowflake, Base GE, Base cuves) ou du
     Pilotage GRID (avec une facture de moins d'un an) mais absent de Gestion des sites est créé, marqué « à valider ».
  2. Champs communs (nom, zone, typologies, contrat) : la valeur de Gestion des sites est gardée ; un champ vide est complété
     depuis l'autre partie. Exception : un nom de remplacement « Remplace_Old_… » est remplacé par le nom de la Configuration Fuel.
     (L'audit prod du 21/12 a montré que la source la plus récente n'est pas toujours la bonne : Snowflake est recopié chaque jour
     mais écrit les noms autrement et se trompe sur 189 GE ; le périmètre GE inverse DBL_1304 / DBL_1305.)
     Typologie facturée et configuration (Indoor / Outdoor) : le dernier fichier Base GE fait foi pour TOUS les sites (décision du
     30/12/2026, « c'est le fichier qui est à jour »), sauf champ corrigé à la main ; case vide → valeur d'avant gardée. Ces deux
     champs donnent la redevance et la cible Aktivco : la typologie est écrite comme dans le catalogue (« A_Ax_GG_S0 » → « A_Ax_GG S0 »).
     Le load n'est pas dans ce fichier (sa « Puissance contractuelle » est autre chose) : il vient des loads mensuels.
  3. Champs propres à une partie : toujours la dernière valeur de cette partie —
       Pilotage GRID : tarif, tension, puissance souscrite, porteur de la facture (« ND », « Non renseigné », 0 kW = non connu) ;
       Configuration Fuel : raccordement réseau (Snowflake), nombre et capacité des cuves, Fuel Sensor, gardiennage.
  Le statut GE reste calculé par fuel_tracking.services.referentiel_ge (Base GE → clôture → Snowflake), qui tourne ensuite.
Jamais écrasé : un champ listé dans referentiel_champs_manuels. Chaque valeur écrite est journalisée (SiteReferentielChange)
et sa source datée dans referentiel_sources. Sans `appliquer=True`, rien n'est écrit (essai à blanc).
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

ZONES = {"DKR", "THS", "NDM", "KDG", "DBL", "KLK", "MBR", "ZIG", "BKL", "STL", "TMB", "KLD", "ORG"}
CODE = re.compile(r"^([A-Z]{3})_\d+$")
REMPLACE = re.compile(r"^remplace[_ ]?old", re.I)
# Valeurs de remplissage du Pilotage GRID (sites « provisions uniquement », sans facture) : non connues, jamais écrites (essai prod 21/12).
PILOTAGE_VIDE = {"ND", "NON RENSEIGNE", "NON RENSEIGNÉ", "SANS PORTEUR", "SANS_PORTEUR"}
PILOTAGE_JOURS_FACTURE = 365   # un site connu du seul Pilotage GRID n'est créé que s'il a une facture de moins d'un an

SRC = {
    "gestion": "Gestion des sites", "perimetre": "Périmètre GE (Fuel)", "inventaire": "Inventaire Snowflake (Fuel)",
    "cloture": "Clôture / bilans (Fuel)", "cuves": "Base cuves (Fuel)", "genset": "Base GE (Fuel)", "garde": "Gardiennage (Fuel)",
    "base_ge": "Base GE (Fuel)", "pilotage": "Pilotage GRID", "contrats": "Liens contrats (GRID)", "prefixe": "Préfixe du code site",
}
COMMUNS = ("name", "zone", "billing_typology", "installed_typology", "contract_number", "site_type")
CONFIGURATIONS = {"INDOOR", "OUTDOOR"}
PROPRES = ("tarif_senelec", "tension", "puissance_souscrite_kw", "porteur_facture", "raccordement_grid", "nb_cuves",
           "capacite_cuves_l", "fuel_sensor", "gardiennage")


def _sid(x) -> str:
    return str(x or "").strip().upper()


def _v(x):
    """Valeur utile : chaîne vide / espaces → None."""
    if x is None:
        return None
    if isinstance(x, str):
        x = x.strip()
        return x or None
    return x


def _egal(a, b) -> bool:
    if a is None or b is None or a == "" or b == "":
        return (a in (None, "")) and (b in (None, ""))
    if isinstance(a, (int, float, Decimal)) or isinstance(b, (int, float, Decimal)):
        try:
            return abs(float(a) - float(b)) < 0.05
        except (TypeError, ValueError):
            return False
    return str(a).strip() == str(b).strip()


def _pg(x):
    v = _v(x)
    return None if v is None or str(v).strip().upper() in PILOTAGE_VIDE else v


def configuration(x) -> str | None:
    """« Indoor », « Out door », « OUTDOOR »… → INDOOR / OUTDOOR ; toute autre valeur → None (jamais devinée)."""
    v = re.sub(r"[\s_-]+", "", str(x or "")).upper()
    return v if v in CONFIGURATIONS else None


def _cle_typologie(x) -> str:
    return re.sub(r"[\s_]+", " ", str(x or "")).strip().upper()


def orthographe(valeurs, catalogue) -> dict[str, str]:
    """
    {typologie du fichier: écriture à retenir} : la même typologie est écrite de plusieurs façons (« A_AX_GG », « A_Ax_GG_S0 »), et le
    catalogue se lit à l'écriture exacte. On prend celle du catalogue, sinon la plus fréquente du fichier. Casse, espaces et tirets bas
    seulement : deux typologies différentes ne sont jamais rapprochées.
    """
    cat: dict = defaultdict(set)
    for t in catalogue:
        cat[_cle_typologie(t)].add(t)
    n = Counter(valeurs)
    frequente: dict = {}
    for t, _ in sorted(n.items(), key=lambda x: (-x[1], x[0])):
        frequente.setdefault(_cle_typologie(t), t)
    out = {}
    for t in n:
        c = cat.get(_cle_typologie(t), set())
        out[t] = t if t in c else max(c, key=lambda x: (n[x], x)) if c else frequente[_cle_typologie(t)]
    return out


def lire() -> dict:
    """Ce que chaque partie sait de chaque site : {SID: {source: {champ: valeur}}} (lecture seule)."""
    from billing.models import ContractSiteLink
    from financial.models import FinancialFeeRule
    from fuel_tracking.models import (FuelGenset, FuelGuardScope, FuelSiteInventory, FuelSiteScope, FuelStockBalance,
                                      FuelTankMaster)
    from fuel_tracking.services.base_ge import latest_inventaire
    from pilotage_grid.models import PgSite

    S: dict = defaultdict(dict)
    base, _ = latest_inventaire()
    typos = {sid: str(i["typologie_facturee"]).strip() for sid, i in base.items() if _v(i.get("typologie_facturee")) is not None}
    ecriture = orthographe(typos.values(), FinancialFeeRule.objects.values_list("typology", flat=True).distinct())
    for sid, i in base.items():
        S[_sid(sid)]["base_ge"] = {"billing_typology": ecriture.get(typos.get(sid)),
                                   "site_type": configuration(i.get("indoor_outdoor"))}
    for p in FuelSiteScope.objects.all().iterator():
        # catalogue_typology (« PS », « HS- SX ») n'a pas le format des typologies de Gestion des sites : pas reprise.
        S[_sid(p.site_id)]["perimetre"] = {"name": _v(p.site_name), "billing_typology": _v(p.billing_typology)}
    for p in FuelSiteInventory.objects.order_by("synced_at").iterator():   # la plus récente écrase
        racc = _v(p.grid_supply)
        S[_sid(p.site_id)]["inventaire"] = {"name": _v(p.site_name),
                                            "raccordement_grid": None if str(racc or "").upper() == "BLANK" else racc}
    for sid, typo in FuelStockBalance.objects.order_by("observation_end").values_list("site_id", "typologie").iterator():
        if _v(typo):
            S[_sid(sid)]["cloture"] = {"billing_typology": _v(typo)}
    for sid in FuelGenset.objects.filter(actif=True).values_list("site_id", flat=True):
        S[_sid(sid)].setdefault("genset", {})
    cuves: dict = defaultdict(list)
    for t in FuelTankMaster.objects.filter(active=True).values("site_id", "capacity_l", "capacity_plate_l", "fuel_sensor"):
        cuves[_sid(t["site_id"])].append(t)
    for sid, ts in cuves.items():
        caps = [t["capacity_plate_l"] or t["capacity_l"] for t in ts]
        capteurs = {t["fuel_sensor"] for t in ts if t["fuel_sensor"]}
        S[sid]["cuves"] = {
            "nb_cuves": len(ts),
            # arrondie au dixième comme en base (sinon un total en …,x5 paraît changer à chaque passage)
            "capacite_cuves_l": sum((Decimal(c) for c in caps), Decimal(0)).quantize(Decimal("0.1"))
            if caps and all(c is not None for c in caps) else None,
            "fuel_sensor": "OUI" if "OUI" in capteurs else (next(iter(capteurs)) if len(capteurs) == 1 else None),
        }
    auj = date.today()
    for sid, prov in (FuelGuardScope.objects.filter(active_from__lte=auj).filter(Q(active_to__isnull=True) | Q(active_to__gte=auj))
                      .order_by("active_from").values_list("site_id", "provider")):
        S[_sid(sid)]["garde"] = {"gardiennage": prov}
    for p in PgSite.objects.all().iterator():
        k = _sid(p.site_key)
        if not CODE.match(k):   # « SANS_ID… », « SONATEL · … » : pas de code site
            continue
        zone = _sid(p.region)
        tarif = _pg(p.tarif)
        S[k]["pilotage"] = {"name": _v(p.name), "zone": zone if zone in ZONES else None, "tarif_senelec": tarif,
                            "tension": _pg(p.tension) if tarif else None,   # tension déduite par défaut (BT) quand le tarif est ND
                            "puissance_souscrite_kw": p.puissance_kw if p.puissance_kw and p.puissance_kw > 0 else None,
                            "porteur_facture": _pg(p.porteur), "derniere_facture": _v(p.derniere_facture)}
    liens: dict = defaultdict(set)
    for numero, sid in ContractSiteLink.objects.values_list("numero_compte_contrat", "site__site_id"):
        if _v(numero):
            liens[_sid(sid)].add(numero.strip())
    for sid, ns in liens.items():
        if len(ns) == 1:
            S[sid]["contrats"] = {"contract_number": next(iter(ns))}
    return dict(S)


def cible(sid: str, srcs: dict, actuel: dict | None) -> dict:
    """{champ: (valeur, source)} à écrire pour ce site (actuel = valeurs de Gestion des sites, None si site à créer)."""
    a = actuel or {}
    out = {}

    def premier(champ, ordre):
        for s in ordre:
            v = (srcs.get(s) or {}).get(champ)
            if _v(v) is not None:
                return v, s
        return None, None

    # Champs communs : Gestion des sites d'abord ; vide (ou nom de remplacement) → l'autre partie.
    nom = _v(a.get("name"))
    if nom is None or REMPLACE.match(nom):
        v, s = premier("name", ("perimetre", "pilotage", "inventaire"))
        if v and not REMPLACE.match(str(v)):
            out["name"] = (v, s)
    if _v(a.get("zone")) is None:
        m = CODE.match(sid)
        if m and m.group(1) in ZONES:
            out["zone"] = (m.group(1), "prefixe")
        else:
            v, s = premier("zone", ("pilotage",))
            if v:
                out["zone"] = (v, s)
    # Typologie facturée et configuration : le fichier Base GE fait foi (30/12/2026) ; case vide → suite des règles.
    typo, _ = premier("billing_typology", ("base_ge",))
    if typo:
        out["billing_typology"] = (typo, "base_ge")
    conf, _ = premier("site_type", ("base_ge",))
    if conf and configuration(a.get("site_type")) != conf:
        out["site_type"] = (conf, "base_ge")
    for champ, ordre in (("billing_typology", ("perimetre", "cloture")),
                         ("contract_number", ("contrats",))):
        if champ not in out and _v(a.get(champ)) is None:
            v, s = premier(champ, ordre)
            if v:
                out[champ] = (v, s)
    # Champs propres à une partie : sa dernière valeur (absente de la source → on garde l'existant, jamais d'effacement).
    for champ, s in (("tarif_senelec", "pilotage"), ("tension", "pilotage"), ("puissance_souscrite_kw", "pilotage"),
                     ("porteur_facture", "pilotage"), ("raccordement_grid", "inventaire"), ("nb_cuves", "cuves"),
                     ("capacite_cuves_l", "cuves"), ("fuel_sensor", "cuves"), ("gardiennage", "garde")):
        v = (srcs.get(s) or {}).get(champ)
        if _v(v) is not None:
            out[champ] = (v, s)
    if str(a.get("raccordement_grid") or "").upper() == "BLANK" and "raccordement_grid" not in out:
        out["raccordement_grid"] = ("", "inventaire")   # « Blank » écrit le 21/12 avant correction : remis à « non connu »
    return out


def origine(srcs: dict) -> str | None:
    """Site à créer : connu de la Configuration Fuel (prioritaire) ou du Pilotage GRID ; None si connu seulement des bilans."""
    if {"perimetre", "inventaire", "genset", "cuves"} & set(srcs):
        return "FUEL"
    df = (srcs.get("pilotage") or {}).get("derniere_facture")
    if df:
        try:
            if (date.today() - date.fromisoformat(str(df)[:10])).days <= PILOTAGE_JOURS_FACTURE:
                return "PILOTAGE_GRID"
        except ValueError:
            pass
    return None


LIMITE_CREATIONS = 300   # au-delà, pas d'écriture : Gestion des sites vide ou source anormale (forcer=True pour passer outre)


def synchroniser(appliquer: bool = False, sites: set[str] | None = None, forcer: bool = False) -> dict:
    """Calcule (et écrit si appliquer=True) la base de sites unique. Retourne les compteurs et les changements."""
    from core.models import Site, SiteReferentielChange

    S = lire()
    existants = {_sid(s.site_id): s for s in Site.objects.all()}
    lot = timezone.now().strftime("%Y%m%d-%H%M%S")
    maintenant = timezone.now()
    a_creer, a_maj, journal = [], [], []
    par_champ, par_source = Counter(), Counter()
    exemples = []
    for sid in sorted(set(S) | set(existants)):
        if sites and sid not in sites:
            continue
        srcs, site = S.get(sid, {}), existants.get(sid)
        if site is None:
            org = origine(srcs)
            m = CODE.match(sid)
            if not org or not m or m.group(1) not in ZONES:
                continue
            vals = cible(sid, srcs, None)
            obj = Site(site_id=sid, country="sen", referentiel_origine=org, referentiel_a_valider=True, referentiel_maj_le=maintenant,
                       referentiel_sources={c: {"source": SRC[s], "date": maintenant.date().isoformat()} for c, (_, s) in vals.items()})
            for c, (v, _) in vals.items():
                setattr(obj, c, v)
            a_creer.append(obj)
            journal.append(SiteReferentielChange(lot=lot, site_id=sid, champ="_création", nouveau=org, source=SRC.get(org.lower(), org)))
            par_champ["_création"] += 1
            exemples.append((sid, "_création", "", f"{org} — {vals.get('name', ('', ''))[0] or ''}", ""))
            continue
        manuels = set(site.referentiel_champs_manuels or [])
        vals = cible(sid, srcs, {c: getattr(site, c) for c in COMMUNS + ("raccordement_grid",)})
        modif = False
        for c, (v, s) in vals.items():
            if c in manuels or _egal(getattr(site, c), v):
                continue
            ancien = getattr(site, c)
            setattr(site, c, v)
            site.referentiel_sources = {**(site.referentiel_sources or {}), c: {"source": SRC[s], "date": maintenant.date().isoformat()}}
            journal.append(SiteReferentielChange(lot=lot, site_id=site.site_id, champ=c, ancien="" if ancien is None else str(ancien),
                                                 nouveau=str(v), source=SRC[s]))
            par_champ[c] += 1
            par_source[SRC[s]] += 1
            exemples.append((site.site_id, c, "" if ancien is None else str(ancien), str(v), SRC[s]))
            modif = True
        if modif:
            site.referentiel_maj_le = maintenant
            a_maj.append(site)
    bloque = appliquer and not forcer and len(a_creer) > LIMITE_CREATIONS
    if bloque:
        appliquer = False
    if appliquer:
        with transaction.atomic():
            Site.objects.bulk_create(a_creer, batch_size=500)   # bulk : pas de signaux de facturation (aucun contrat touché)
            Site.objects.bulk_update(a_maj, list(COMMUNS + PROPRES) + ["referentiel_sources", "referentiel_maj_le"], batch_size=500)
            SiteReferentielChange.objects.bulk_create(journal, batch_size=1000)
    return {"applique": appliquer, "bloque": bloque, "lot": lot if appliquer else None, "crees": len(a_creer),
            "crees_par_origine": dict(Counter(s.referentiel_origine for s in a_creer)), "sites_mis_a_jour": len(a_maj),
            "par_champ": dict(par_champ), "par_source": dict(par_source), "changements": exemples}

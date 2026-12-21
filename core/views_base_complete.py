"""Rubrique « Base complète » (21/12/2026) : la base de sites unique GRID + Carburant en lecture seule.

  GET /api/core/base-complete/sites/            liste paginée côté serveur, filtres et tri — chaque site avec ses données
                                                 Gestion des sites, Configuration Fuel et Pilotage GRID (dernière facture,
                                                 TTC du dernier mois complet du site, TTC moyen de ses mois complets
                                                 sur 12 mois — un mois de moins de 28 jours facturés est partiel) ;
  GET /api/core/base-complete/synthese/         compteurs du panneau de gauche (calculés en base, mêmes filtres) ;
  GET /api/core/base-complete/sites/<site_id>/  fiche : tous les champs, source de chaque valeur, contrats, série mensuelle
                                                 du Pilotage GRID et journal des changements de la synchro.
  GET  /api/core/base-complete/export/          le tableau filtré en Excel, toutes les colonnes, par partie ;
  POST /api/core/base-complete/import/          le fichier exporté, modifié : mise à jour seule (aperçu, puis appliquer=1).
Les GET n'écrivent rien. Valeur absente = null (jamais 0).
"""
from __future__ import annotations

from django.db.models import Avg, CharField, Count, F, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Upper
from django.shortcuts import get_object_or_404
from rest_framework.decorators import api_view, permission_classes
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .models import Site, SiteReferentielChange

CHAMPS = [
    "site_id", "name", "zone", "statut_ge", "nb_ge", "raccordement_grid", "billing_typology", "installed_typology",
    "ordered_typology", "load_band", "site_type", "configuration", "contract_number", "meter_number", "tarif_senelec", "tension", "puissance_souscrite_kw",
    "porteur_facture", "invoice_payment", "grid_fee", "scope_status", "nb_cuves", "capacite_cuves_l", "fuel_sensor",
    "gardiennage", "referentiel_origine", "referentiel_a_valider", "referentiel_maj_le", "updated_at",
    # autres champs de Gestion des sites (22/12/2026 : tableau « au complet »)
    "ordered_site_type", "installed_site_type", "analysis_load", "batch_operational", "modernized", "transformer_capacity",
    "indoor_billed_outdoor", "not_yet_solarized", "solarization_date", "target_mapping_key", "load_comment_category",
    "energy_desk_comment", "meter_status",
]
PG_TRI = {"pg_derniere_facture", "pg_mois_complet", "pg_ttc_dernier_mois", "pg_ht_dernier_mois", "pg_kwh_dernier_mois",
          "pg_ttc_moyen_12m", "pg_region", "pg_contrat"}
TRI = {c for c in CHAMPS} | PG_TRI

# Colonnes lues en direct dans la Configuration Fuel, comme le Suivi Conso (pas stockées dans core.Site, donc ni tri ni filtre) :
# bloc INVENTAIRE du dernier fichier Base GE, GE du même fichier, statut de fiabilité du Fuel Sensor (fichier « Fiabilité capteurs »).
INVENTAIRE_FUEL = (
    "statut_facturation", "batch_operationnel", "ville", "zone_urbain_rural", "type_site", "region", "typologie_reelle",
    "typo_simple", "typologie_facturee", "typologie_facturee_standard", "details_typologie_facturee_standard",
    "statut_facture_ge", "typologie_cible", "puissance_contractuelle", "indoor_outdoor", "on_grid", "priorite", "categorie",
    "site_class",
)
FUEL_CALCULES = tuple(f"inv_{c}" for c in INVENTAIRE_FUEL) + (
    "fuel_sensor_fiable", "ge_type", "ge_fabricant", "ge_puissance_kva", "batterie_ah", "base_ge_fichier")
_CACHE_FUEL: dict = {}


def _donnees_fuel() -> dict:
    """site (majuscules) → colonnes Fuel lues dans les derniers fichiers de la Configuration (Base GE, Fiabilité capteurs).
    Gardé en mémoire tant que ces fichiers ne changent pas (clé = lots importés). Lecture seule ; case vide → None (jamais 0)."""
    from fuel_tracking.models import FuelImportBatch as B
    from fuel_tracking.services import base_ge as BG, fiabilite_capteurs as FC

    lots = tuple(B.objects.filter(source_type=t).exclude(status__in=("REJECTED", "FAILED")).order_by("-received_at", "-pk")
                 .values_list("pk", flat=True).first() for t in ("BASE_GE", FC.SOURCE_TYPE))
    if lots in _CACHE_FUEL:
        return _CACHE_FUEL[lots]
    inv, fichier = BG.latest_inventaire()
    types, _ = BG.latest_types()
    fab = BG.latest_fabricants()
    batt, _ = BG.latest_batteries()
    st = FC.statuts()
    out: dict = {}
    for k in set(inv) | set(types) | set(batt) | set(st):
        i = inv.get(k) or {}
        t = types.get(k) or (None, None)
        out[k] = {**{f"inv_{c}": i.get(c) for c in INVENTAIRE_FUEL},
                  "fuel_sensor_fiable": FC.champs_site(st, k)["fuel_sensor_fiable"] if k in st else None,
                  "ge_type": t[0], "ge_fabricant": fab.get(k), "ge_puissance_kva": t[1], "batterie_ah": batt.get(k),
                  "base_ge_fichier": fichier if (k in inv or k in types or k in batt) else None}
    _CACHE_FUEL.clear()
    _CACHE_FUEL[lots] = out
    return out


def _enrichir(lignes: list[dict]) -> list[dict]:
    fuel = _donnees_fuel()
    vide = dict.fromkeys(FUEL_CALCULES)
    for d in lignes:
        d.update(fuel.get(d["site_id"].upper(), vide))
    return lignes


MOIS_COMPLET_JOURS = 28


class Pagination(PageNumberPagination):
    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 500


def _base(request):
    return Site.objects.filter(country=request.user.pays)


def _filtrer(qs, p):
    q = (p.get("search") or "").strip()
    if q:
        qs = qs.filter(Q(site_id__icontains=q) | Q(name__icontains=q) | Q(contract_number__icontains=q)
                       | Q(meter_number__icontains=q))
    for param, champ in (("zone", "zone__iexact"), ("statut_ge", "statut_ge"), ("tarif", "tarif_senelec__iexact"),
                         ("porteur", "porteur_facture__iexact"), ("raccordement", "raccordement_grid__iexact"),
                         ("gardiennage", "gardiennage__iexact"), ("fuel_sensor", "fuel_sensor__iexact"),
                         ("scope", "scope_status"), ("origine", "referentiel_origine")):
        v = (p.get(param) or "all").strip()
        if v == "all":
            continue
        if v == "none":   # « non renseigné »
            base = champ.split("__")[0]
            qs = qs.filter(Q(**{f"{base}__isnull": True}) | Q(**{base: ""}))
        else:
            qs = qs.filter(**{champ: v})
    if p.get("a_valider") in ("1", "true"):
        qs = qs.filter(referentiel_a_valider=True)
    if p.get("avec_cuves") in ("1", "true"):
        qs = qs.filter(nb_cuves__gt=0)
    if p.get("avec_pilotage") in ("1", "true"):
        qs = qs.filter(tarif_senelec__gt="")
    return qs


def _avec_pilotage(qs):
    """Ajoute les données du Pilotage GRID (jointure sur le code site, sans tenir compte de la casse)."""
    from pilotage_grid.models import PgSite, PgSiteMonth

    dernier = PgSiteMonth.objects.order_by("-month").values_list("month", flat=True).first()
    # Code exact ou en majuscules : les deux passent par l'index unique de site_key (UPPER(site_key) ne le pouvait pas :
    # chaque site parcourait les ~74 000 mois, l'export de toute la base ne finissait pas).
    pg = PgSite.objects.filter(Q(site_key=OuterRef("site_id")) | Q(site_key=Upper(OuterRef("site_id")))).order_by("pk")
    qs = qs.annotate(pg_pk=Subquery(pg.values("pk")[:1]))
    pg_ = PgSite.objects.filter(pk=OuterRef("pg_pk"))
    qs = qs.annotate(pg_region=Subquery(pg_.values("region")[:1]), pg_changement_contrat=Subquery(pg_.values("changement_contrat")[:1]))
    mois = PgSiteMonth.objects.filter(site_id=OuterRef("pg_pk")).annotate(k=F("site_id"))
    qs = qs.annotate(pg_derniere_facture=Subquery(pg_.values("derniere_facture")[:1], output_field=CharField()),
                     pg_contrat=Subquery(pg_.values("contrat")[:1]))
    if dernier:
        y, m = map(int, dernier.split("-"))
        y, m = (y - 1, m + 1) if m < 12 else (y, 1)   # 12 mois glissants jusqu'au dernier mois du jeu
        debut = f"{y:04d}-{m:02d}"
        # Le dernier mois du jeu est souvent partiel (ex. 1 jour facturé) : on ne retient que les mois complets du site.
        complets = mois.filter(jours__gte=MOIS_COMPLET_JOURS)
        qs = qs.annotate(
            pg_ttc_dernier_mois=Subquery(complets.order_by("-month").values("ttc")[:1]),
            pg_ht_dernier_mois=Subquery(complets.order_by("-month").values("ht")[:1]),
            pg_kwh_dernier_mois=Subquery(complets.order_by("-month").annotate(kwh=F("k1") + F("k2")).values("kwh")[:1]),
            pg_mois_complet=Subquery(complets.order_by("-month").values("month")[:1], output_field=CharField()),
            pg_ttc_moyen_12m=Subquery(complets.filter(month__gte=debut, month__lte=dernier).values("k")
                                      .annotate(a=Avg("ttc")).values("a")[:1]),
        )
    return qs, dernier


def _ligne(s, dernier) -> dict:
    d = {c: getattr(s, c) for c in CHAMPS}
    for c in ("capacite_cuves_l",):
        d[c] = float(d[c]) if d[c] is not None else None
    d["pg_derniere_facture"] = getattr(s, "pg_derniere_facture", None) or None
    d["pg_contrat"] = getattr(s, "pg_contrat", None)
    d["pg_ttc_dernier_mois"] = getattr(s, "pg_ttc_dernier_mois", None)
    m = getattr(s, "pg_ttc_moyen_12m", None)
    d["pg_ttc_moyen_12m"] = round(float(m)) if m is not None else None
    d["pg_mois"] = dernier
    d["pg_mois_complet"] = getattr(s, "pg_mois_complet", None)
    for c in ("pg_ht_dernier_mois", "pg_kwh_dernier_mois", "pg_region"):
        d[c] = getattr(s, c, None) or None
    d["pg_changement_contrat"] = getattr(s, "pg_changement_contrat", None)
    return d


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def base_complete_sites(request):
    p = request.query_params
    qs, dernier = _avec_pilotage(_filtrer(_base(request), p))
    tri = (p.get("ordering") or "site_id").strip()
    champ = tri.lstrip("-")
    if champ not in TRI or (champ in ("pg_ttc_dernier_mois", "pg_ht_dernier_mois", "pg_kwh_dernier_mois", "pg_mois_complet", "pg_ttc_moyen_12m") and not dernier):
        champ, tri = "site_id", "site_id"
    ordre = F(champ).desc(nulls_last=True) if tri.startswith("-") else F(champ).asc(nulls_last=True)
    qs = qs.order_by(ordre, "site_id")
    pag = Pagination()
    page = pag.paginate_queryset(qs, request)
    return pag.get_paginated_response(_enrichir([_ligne(s, dernier) for s in page]))


def _compte(qs, champ, vide="Non renseigné"):
    out = {}
    for v, n in qs.values_list(champ).annotate(n=Count("id")).order_by("-n"):
        k = vide if v in (None, "") else str(v)
        out[k] = out.get(k, 0) + n
    return out


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def base_complete_synthese(request):
    qs = _filtrer(_base(request), request.query_params)
    agg = qs.aggregate(
        total=Count("id"), a_valider=Count("id", filter=Q(referentiel_a_valider=True)),
        avec_cuves=Count("id", filter=Q(nb_cuves__gt=0)), capacite_totale_l=Sum("capacite_cuves_l"),
        avec_pilotage=Count("id", filter=Q(tarif_senelec__gt="")), avec_contrat=Count("id", filter=Q(contract_number__gt="")),
        avec_gardiennage=Count("id", filter=Q(gardiennage__gt="")),
    )
    agg["capacite_totale_l"] = float(agg["capacite_totale_l"]) if agg["capacite_totale_l"] is not None else None
    base = _base(request)
    derniere_synchro = SiteReferentielChange.objects.order_by("-cree_le").values("lot", "cree_le").first()
    return Response({
        **agg,
        "par_zone": _compte(qs, "zone"), "par_statut_ge": _compte(qs, "statut_ge"), "par_raccordement": _compte(qs, "raccordement_grid"),
        "par_tarif": _compte(qs, "tarif_senelec"), "par_porteur": _compte(qs, "porteur_facture"), "par_tension": _compte(qs, "tension"),
        "par_fuel_sensor": _compte(qs, "fuel_sensor"), "par_gardiennage": _compte(qs, "gardiennage"),
        "par_scope": _compte(qs, "scope_status"), "par_origine": _compte(qs, "referentiel_origine", "Gestion des sites"),
        "zones": sorted(z for z in base.values_list("zone", flat=True).distinct() if z),
        "tarifs": sorted(t for t in base.values_list("tarif_senelec", flat=True).distinct() if t),
        "porteurs": sorted(t for t in base.values_list("porteur_facture", flat=True).distinct() if t),
        "derniere_synchro": derniere_synchro,
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def base_complete_fiche(request, site_id: str):
    from billing.models import ContractSiteLink
    from pilotage_grid.models import PgSite

    s = get_object_or_404(_base(request), site_id__iexact=site_id)
    qs, dernier = _avec_pilotage(_base(request).filter(pk=s.pk))
    d = _enrichir([_ligne(qs.first(), dernier)])[0]
    d.update({"sources": s.referentiel_sources or {}, "champs_manuels": s.referentiel_champs_manuels or [],
              "ordered_typology": s.ordered_typology, "load_band": s.load_band, "analysis_load": s.analysis_load,
              "energy_desk_comment": s.energy_desk_comment, "statut_ge_source": s.statut_ge_source,
              "statut_ge_motif": s.statut_ge_motif})
    d["contrats"] = list(ContractSiteLink.objects.filter(site=s).order_by("-last_seen_at")
                         .values("numero_compte_contrat", "first_seen_at", "last_seen_at", "source_filename"))
    pg = PgSite.objects.filter(site_key__iexact=s.site_id).first()
    d["pilotage"] = None if pg is None else {
        "nom": pg.name, "region": pg.region, "tarif": pg.tarif, "tension": pg.tension, "puissance_kw": pg.puissance_kw,
        "porteur": pg.porteur, "contrat": pg.contrat, "derniere_facture": pg.derniere_facture or None,
        "changement_contrat": pg.changement_contrat,
        "mois": list(pg.months.order_by("-month").values("month", "ht", "ttc", "k1", "k2", "jours")[:24]),
    }
    d["journal"] = list(SiteReferentielChange.objects.filter(site_id__iexact=s.site_id)
                        .values("lot", "champ", "ancien", "nouveau", "source", "cree_le")[:50])
    return Response(d)


class EstAdmin(IsAuthenticated):
    message = "Import réservé aux administrateurs."

    def has_permission(self, request, view):
        return super().has_permission(request, view) and getattr(request.user, "role", None) == "admin"


EXPORT_MAX = 20000


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def base_complete_export(request):
    """Le tableau filtré (mêmes filtres et tri que la liste), toutes les colonnes, en Excel par partie."""
    from django.http import HttpResponse

    from .base_complete_excel import exporter

    p = request.query_params
    qs, dernier = _avec_pilotage(_filtrer(_base(request), p))
    tri = (p.get("ordering") or "site_id").strip()
    champ = tri.lstrip("-")
    if champ not in TRI or (champ in ("pg_ttc_dernier_mois", "pg_ht_dernier_mois", "pg_kwh_dernier_mois", "pg_mois_complet", "pg_ttc_moyen_12m") and not dernier):
        champ, tri = "site_id", "site_id"
    ordre = F(champ).desc(nulls_last=True) if tri.startswith("-") else F(champ).asc(nulls_last=True)
    lignes = _enrichir([_ligne(s, dernier) for s in qs.order_by(ordre, "site_id")[:EXPORT_MAX]])
    rep = HttpResponse(exporter(lignes), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    from django.utils import timezone
    rep["Content-Disposition"] = f'attachment; filename="base_complete_{timezone.localdate():%Y%m%d}.xlsx"'
    return rep


@api_view(["POST"])
@permission_classes([EstAdmin])
def base_complete_import(request):
    """Fichier exporté puis modifié → mise à jour seule. Sans appliquer=1 : aperçu, rien n'est écrit."""
    from .base_complete_excel import importer

    f = request.FILES.get("fichier")
    if not f:
        return Response({"detail": "Aucun fichier reçu (champ « fichier »)."}, status=400)
    if f.size > 20 * 1024 * 1024:
        return Response({"detail": "Fichier trop gros (20 Mo au plus)."}, status=400)
    appliquer = str(request.data.get("appliquer", "")).lower() in ("1", "true", "oui")
    res = importer(f, request.user, appliquer=appliquer)
    if res.get("erreur"):
        return Response({"detail": res["erreur"]}, status=400)
    return Response(res)

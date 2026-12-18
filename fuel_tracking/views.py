# fuel_tracking/views.py
#
# Module suivi-carburant : automatisé, plus d'import manuel de fichier.
# 4 sous-parties construites étape par étape (Dashboard résumé, Consommation,
# Stock, Commande) — chacune alimentée par sa propre synchronisation
# (Snowflake/ENOC pour l'instant, voir fuel_tracking/services/). Les anciens
# modèles liés à l'import manuel (FuelCommandeSynthese, FuelSuiviCommandeSite)
# restent en base pour l'historique mais ne sont plus exposés via l'API.

import logging

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

logger = logging.getLogger(__name__)


def _file_site_ids():
    """
    Site_id des sites présents dans les fichiers de référence partagés
    (Base GE.xlsx / Base août 26 validée, superset/sous-ensemble l'un de
    l'autre — voir import_base_ge.py). fichier_source n'est écrit QUE par
    import_base_ge, sur le(s) mois où la commande a été lancée — interroger
    sur TOUT l'historique (pas juste le mois demandé) rend le périmètre de
    sites indépendant du mois filtré, sinon changer de mois dans l'UI
    renverrait 0 site pour tout mois où l'import fichier n'a pas tourné.
    Utilisé à la fois par FuelConsommationListView et
    FuelConsommationDashboardView pour qu'ils partagent EXACTEMENT le même
    périmètre de sites.
    """
    from fuel_tracking.models import FuelConsommationMonthly

    return list(
        FuelConsommationMonthly.objects.filter(fichier_source__isnull=False)
        .values_list("site_id", flat=True)
        .distinct()
    )


def _file_ge_site_ids():
    """
    Site_id des sites du fichier de référence (Base GE.xlsx) dont la colonne
    "Typo simple" mentionne GE (ex: "SOLAIRE+GE", "SECTEUR+SOLAIRE+GE",
    "SECTEUR+GE") — demande explicite (2026-08) : ne plus considérer TOUS
    les sites du fichier comme des sites GE par défaut, se fier au contenu
    réel de Typo simple. Un site du fichier dont Typo simple ne mentionne
    PAS GE compterait Sans GE malgré sa présence dans le fichier (aucun cas
    de ce type sur les 469 lignes actuelles — vérifié 2026-08 — mais la
    règle reste celle-ci, pas "présent dans le fichier = GE").
    Découpage sur "+" (pas un simple "GE" in typo) pour éviter un faux
    positif sur un futur libellé qui contiendrait la sous-chaîne "GE" sans
    que ce soit le token GE lui-même.
    """
    from fuel_tracking.models import FuelConsommationMonthly

    rows = (
        FuelConsommationMonthly.objects.filter(fichier_source__isnull=False, typo_simple_fichier__isnull=False)
        .values_list("site_id", "typo_simple_fichier")
        .distinct()
    )
    return {
        site_id for site_id, typo in rows
        if "GE" in [p.strip() for p in typo.split("+")]
    }


def _compute_ge_detection(month):
    """
    Recoupement Snowflake/ENOC/fichiers pour un mois donné — factorisé pour
    être partagé entre FuelConsommationListView (panneau interactif,
    cliquable) et FuelConsommationDashboardView (même panneau, lecture
    seule, voir DashboardSheet). Toujours calculé sur TOUT le mois, avant
    tout filtre search/country/has_genset.
    """
    from django.db.models import Count, Q

    from fuel_tracking.models import FuelConsommationMonthly

    from fuel_tracking.services.site_referential import restrict

    file_site_ids = set(_file_site_ids())
    detection_base, _ = restrict(FuelConsommationMonthly.objects.filter(month_year=month))
    detection_agg = detection_base.aggregate(
        total_sites=Count("id"),
        avec_ge=Count("id", filter=Q(has_genset=True)),
        sans_ge=Count("id", filter=Q(has_genset=False)),
        avec_ge_snowflake=Count("id", filter=Q(has_genset_snowflake=True)),
        avec_ge_enoc=Count("id", filter=Q(has_genset_enoc=True)),
        vus_seulement_enoc=Count("id", filter=Q(has_genset_enoc=True, has_genset_snowflake=False)),
        vus_seulement_snowflake=Count("id", filter=Q(has_genset_snowflake=True, has_genset_enoc=False)),
        vus_par_les_deux=Count("id", filter=Q(has_genset_snowflake=True, has_genset_enoc=True)),
    )
    ge_site_ids = set(detection_base.filter(has_genset=True).values_list("site_id", flat=True))
    return {
        **detection_agg,
        "sites_dans_fichier": len(file_site_ids),
        "dans_fichier_et_ge": len(file_site_ids & ge_site_ids),
        "dans_fichier_sans_ge": len(file_site_ids - ge_site_ids),
        "ge_hors_fichier": len(ge_site_ids - file_site_ids),
    }


def _effective_ge_q(file_ge_site_ids):
    """
    Condition "site avec GE" à utiliser pour tout ce qui touche à
    Suivis Consommation / Dashboard.

    Priorité : fichier Stan (facturation_avec_ge_fichier=True) — référentiel
    contractuel officiel Ops, 463 sites Sénégal sept. 2026. Pour les sites
    dont le champ Stan n'a pas encore été importé (NULL), repli sur
    Snowflake/ENOC (has_genset=True) OU Typo simple Base GE.xlsx contient
    "GE". Ainsi, un site marqué facturation_avec_ge_fichier=False est
    définitivement exclu même si Snowflake dit has_genset=True.

    Lot R2 (17/12/2026) : dès que le référentiel GE est calculé, la condition
    est « site au statut GE fixe du référentiel » (fichiers de Configuration),
    la même pour les 7 écrans Fuel ; la règle ci-dessus n'est plus qu'un repli.
    """
    from django.db.models import Q

    from fuel_tracking.services.perimetre_ge import ensemble, identifiants_bruts

    ref = ensemble()
    if ref is not None:
        return Q(site_id__in=identifiants_bruts(ref))

    # Stan authoritative when imported
    stan_yes = Q(facturation_avec_ge_fichier=True)
    # Legacy fallback for rows not yet in Stan import (NULL = not imported)
    legacy_yes = Q(facturation_avec_ge_fichier__isnull=True) & (
        Q(has_genset=True) | Q(site_id__in=file_ge_site_ids)
    )
    return stan_yes | legacy_yes


class FuelConsommationListView(APIView):
    """
    GET /api/fuel-tracking/consommation/?month=YYYY-MM&search=&country=&has_genset=&page=&limit=

    Liste paginée de la Consommation carburant mensuelle par site
    (FuelConsommationMonthly) — automatisée (Snowflake + ENOC), voir
    sync_fuel_consommation. Sans mois demandé, retourne le mois le plus
    récent disponible. `search` filtre sur site_id/site_name (icontains).
    `has_genset=true|false` filtre les sites avec/sans groupe électrogène
    (seuls ceux avec GE peuvent avoir une conso fuel) ; omis, retourne tous
    les sites du pays.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from datetime import timedelta

        from django.db.models import Count, Max, Q, Sum
        from django.db.models.functions import Coalesce
        from django.utils import timezone

        from billing.models import SonatelInvoice
        from fuel_tracking.models import (
            FuelConsommationMonthly,
            FuelConsommationSyncRun,
            FuelEnocMovement,
            FuelEnocSyncRun,
            FuelSiteDailyFacts,
        )

        available_months = list(
            FuelConsommationMonthly.objects.order_by("-month_year")
            .values_list("month_year", flat=True)
            .distinct()
        )

        # Une synchro « en cours » n'est pas une panne : on lit la dernière synchro TERMINÉE. Mais des synchros restées RUNNING
        # depuis plus d'une heure (processus tué / bloqué, jamais terminées) sont une vraie panne : voyant rouge + message explicite.
        last_sf_run = FuelConsommationSyncRun.objects.exclude(status=FuelConsommationSyncRun.Status.RUNNING).order_by("-started_at").first()
        orphan_qs = FuelConsommationSyncRun.objects.filter(status=FuelConsommationSyncRun.Status.RUNNING, started_at__lt=timezone.now() - timedelta(hours=1))
        if last_sf_run is not None:
            orphan_qs = orphan_qs.filter(started_at__gt=last_sf_run.started_at)
        sf_orphans = orphan_qs.count()
        sf_orphan_since = orphan_qs.order_by("started_at").values_list("started_at", flat=True).first()
        last_enoc_run = FuelEnocSyncRun.objects.exclude(status=FuelEnocSyncRun.Status.RUNNING).order_by("-started_at").first()

        # Date de la donnée elle-même (pas l'heure d'exécution de la synchro,
        # qui ne dit rien sur la fraîcheur réelle de la source) — ex: la
        # synchro peut tourner toutes les 5 min et toujours "réussir", alors
        # que la source Snowflake (GFMS_DATA_TRACKER_NC) n'a plus publié de
        # nouvelle ligne depuis des jours (coupure repérée le 2026-09 sur
        # août : dernière ligne le 20/08 alors que la synchro, elle, tourne
        # bien tous les jours). Les faits journaliers CPH sont la donnée
        # Snowflake la plus fine disponible ici, donc le signal le plus révélateur.
        snowflake_last_data = FuelSiteDailyFacts.objects.aggregate(v=Max("date"))["v"]
        enoc_last_data = FuelEnocMovement.objects.aggregate(v=Max("operation_date"))["v"]

        sources = {
            "snowflake": {
                "connected": bool(last_sf_run and last_sf_run.status == FuelConsommationSyncRun.Status.SUCCESS and sf_orphans == 0),
                "last_status": last_sf_run.status if last_sf_run else None,
                "last_run_at": (last_sf_run.finished_at or last_sf_run.started_at) if last_sf_run else None,
                "last_data_date": snowflake_last_data,
                "error": (f"{sf_orphans} synchronisation(s) démarrée(s) depuis le {sf_orphan_since:%d/%m/%Y %H:%M} ne se sont jamais terminées "
                          "(processus interrompu ou bloqué).") if sf_orphans else (last_sf_run.error_message if last_sf_run else None),
            },
            "enoc": {
                "connected": bool(last_enoc_run and last_enoc_run.status == FuelEnocSyncRun.Status.SUCCESS and last_enoc_run.rows_fetched > 0),
                "last_status": last_enoc_run.status if last_enoc_run else None,
                "last_run_at": (last_enoc_run.finished_at or last_enoc_run.started_at) if last_enoc_run else None,
                "last_data_date": enoc_last_data,
                "error": last_enoc_run.error_message if last_enoc_run else None,
            },
        }

        month = request.query_params.get("month")
        if not month:
            if not available_months:
                return Response({"month_year": None, "data": [], "pagination": None, "available_months": [], "kpis": None, "sources": sources, "ge_detection": None})
            month = available_months[0]
        import re as _re

        if not _re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):   # 14/12/2026 : 400 au lieu d'une 500 (?month=202609)
            return Response({"detail": "month au format AAAA-MM requis."}, status=400)

        # Suivis Consommation (2026-08) — périmètre à nouveau TOUT le réseau
        # (retour arrière explicite sur la restriction "sites du fichier
        # uniquement" : 59 sites reconnus GE par Snowflake/ENOC étaient
        # exclus car absents des fichiers, demande "on veut toutes les
        # données selon le filtre"). Les filtres Avec GE/Sans GE/Avec GE mais
        # pas de données portent donc à nouveau sur le plein effectif — voir
        # `ge_detection` plus bas pour le détail Snowflake/ENOC/fichier.
        from fuel_tracking.services.site_referential import in_referential, referential_upper_ids, restrict

        # Base de sites commune : les sites absents de Gestion des sites sont affichés et signalés.
        ref_ids = referential_upper_ids()
        qs, sites_hors_referentiel = restrict(
            FuelConsommationMonthly.objects.filter(month_year=month).order_by("site_id"), ref_ids)

        # Recoupement Snowflake/ENOC/fichiers — voir _compute_ge_detection,
        # partagé avec FuelConsommationDashboardView pour que les 2 panneaux
        # (interactif ici, lecture seule sur le Dashboard) affichent
        # exactement les mêmes chiffres.
        file_site_ids = set(_file_site_ids())
        file_ge_site_ids = _file_ge_site_ids()
        ge_detection = _compute_ge_detection(month)

        # KPIs Stan — calculés sur le mois complet AVANT tout filtre utilisateur.
        # Dénominateur : facturation_avec_ge_fichier=True (fichier Stan, 463 en sept. 2026).
        # Si le mois sélectionné n'a pas encore été importé (0 sites Stan), on
        # cherche le mois le plus récent avec données Stan pour fallback.
        _stan_base, _ = restrict(FuelConsommationMonthly.objects.filter(month_year=month), ref_ids)
        _stan_total = _stan_base.filter(facturation_avec_ge_fichier=True).count()
        # Supervision / disponibilité DSE / CPH calculés : voir l'onglet
        # Contrôle CPH (calcul au grain site/jour sur la plage exacte).
        stan_kpis = {
            "sites_ge_valides_stan": _stan_total,
            "stan_importe": _stan_total > 0,
        }

        # Filtre "détection" — clic sur une case du panneau GeDetectionPanel
        # (2026-08) : affiche directement dans le tableau les sites qui
        # composent ce chiffre, plutôt que de laisser deviner. Mêmes clés
        # que ge_detection ci-dessus (sauf total_sites = pas de filtre).
        # Exclusif du filtre has_genset (Tous/Avec GE/Sans GE/Avec GE mais
        # aucune donnée) — les 2 filtres ne sont jamais combinés.
        detection_filters = {
            "avec_ge": Q(has_genset=True),
            "sans_ge": Q(has_genset=False),
            "avec_ge_snowflake": Q(has_genset_snowflake=True),
            "avec_ge_enoc": Q(has_genset_enoc=True),
            "vus_seulement_enoc": Q(has_genset_enoc=True, has_genset_snowflake=False),
            "vus_seulement_snowflake": Q(has_genset_snowflake=True, has_genset_enoc=False),
            "vus_par_les_deux": Q(has_genset_snowflake=True, has_genset_enoc=True),
            "sites_dans_fichier": Q(site_id__in=file_site_ids),
            "dans_fichier_et_ge": Q(site_id__in=file_site_ids, has_genset=True),
            "dans_fichier_sans_ge": Q(site_id__in=file_site_ids, has_genset=False),
            "ge_hors_fichier": Q(has_genset=True) & ~Q(site_id__in=file_site_ids),
        }
        detection_param = (request.query_params.get("detection") or "").strip()
        if detection_param in detection_filters:
            qs = qs.filter(detection_filters[detection_param])

        search = (request.query_params.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(site_id__icontains=search) | Q(site_name__icontains=search))

        country = (request.query_params.get("country") or "").strip()
        if country:
            qs = qs.filter(country=country)

        # "Avec GE" utilise effective_ge_q (Snowflake/ENOC OU Typo simple du
        # fichier Base GE.xlsx mentionne GE — voir _effective_ge_q/
        # _file_ge_site_ids). "Avec GE mais aucune donnée" = avec GE ET Conso
        # estimée ET Conso mesurée vue (Snowflake OU gardiennage, voir
        # conso_mesuree_source de serialize()) sont TOUTES LES DEUX
        # manquantes — demande explicite (2026-08 : "cela doit prendre parmi
        # les GE ceux qui n'ont pas de données de Conso estimée (L) / Conso
        # mesurée vue (L)"). Running Time n'entre plus dans ce critère.
        effective_ge_q = _effective_ge_q(file_ge_site_ids)
        incomplete_q = effective_ge_q & Q(conso_snowflake_l__isnull=True) & Q(conso_gardien_l__isnull=True)
        has_genset_param = (request.query_params.get("has_genset") or "").strip().lower()

        # Filtres combinables (has_genset, configuration) — chaque badge
        # affiché au frontend compte « si je choisis cette option, sachant les
        # AUTRES filtres déjà actifs », jamais le total brut du mois.
        CONFIGURATION_FILTERS = {
            "indoor": Q(configuration_fichier="Indoor"),
            "outdoor": Q(configuration_fichier="Outdoor"),
            "none": Q(configuration_fichier__isnull=True),
        }
        configuration_param = (request.query_params.get("configuration") or "").strip().lower()

        def _apply_combinable_filters(base_qs, *, skip):
            """Applique has_genset/configuration sauf `skip` — sert à calculer le
            compte d'une option de filtre compte tenu des AUTRES filtres déjà actifs."""
            out = base_qs
            if skip != "has_genset":
                if has_genset_param in ("true", "1"):
                    out = out.filter(effective_ge_q)
                elif has_genset_param in ("false", "0"):
                    out = out.filter(~effective_ge_q)
                elif has_genset_param == "incomplete":
                    out = out.filter(incomplete_q)
            if skip != "configuration" and configuration_param in CONFIGURATION_FILTERS:
                out = out.filter(CONFIGURATION_FILTERS[configuration_param])
            return out

        configuration_counts = _apply_combinable_filters(qs, skip="configuration").aggregate(**{
            key: Count("id", filter=cond) for key, cond in CONFIGURATION_FILTERS.items()
        })
        ge_counts = _apply_combinable_filters(qs, skip="has_genset").aggregate(
            sites_avec_ge=Count("id", filter=effective_ge_q),
            sites_sans_ge=Count("id", filter=~effective_ge_q),
            sites_ge_enoc_only=Count("id", filter=Q(has_genset_enoc=True, has_genset_snowflake=False)),
            sites_avec_ge_incomplet=Count("id", filter=incomplete_q),
        )

        # Filtre effectif de la liste retournée : les filtres combinés.
        qs = _apply_combinable_filters(qs, skip=None)

        agg = qs.aggregate(
            total_sites=Count("id"),
            sites_avec_conso=Count("id", filter=Q(conso_snowflake_l__isnull=False)),
            # Sites ayant au moins un relevé brut dans VW_FUEL_REPORT (raw_point_count > 0)
            # — correspond à la définition de couverture utilisée par Power BI, sans
            # le filtre DROP_DETECTED=TRUE que sites_avec_conso exige.
            sites_avec_donnees_brutes=Count("id", filter=Q(raw_point_count__gt=0)),
            sites_avec_estimation=Count("id", filter=Q(conso_estimee_snowflake_l__isnull=False) | Q(conso_estimee_enoc_l__isnull=False)),
            total_conso_snowflake_l=Sum("conso_snowflake_l"),
            total_enoc_qte_ajoutee_l=Sum("enoc_qte_ajoutee_l"),
            total_enoc_nb_demandes=Sum("enoc_nb_demandes"),
        )

        # Statut de paiement des factures Sonatel (module billing) pour les
        # sites actuellement affichés ici (même scope que les autres KPIs :
        # respecte has_genset/runtime_source/configuration/recherche déjà
        # appliqués à qs) et le mois consulté — même convention de date que
        # le tableau de bord Facturation (BillingTrackingPage) :
        # date_comptable_facture, ou à défaut date_fin_période, pour situer
        # une facture dans un mois. Remplace le KPI "Demandes ENOC" (demande
        # explicite 2026-09 : la question opérationnelle qui compte ici n'est
        # pas le nombre de demandes ENOC mais l'état de facturation du site).
        year_str, month_str = month.split("-")
        invoice_summary = SonatelInvoice.objects.filter(
            site__site_id__in=qs.values_list("site_id", flat=True)
        ).annotate(
            ref_date=Coalesce("date_comptable_facture", "date_fin_periode")
        ).filter(
            ref_date__year=int(year_str), ref_date__month=int(month_str)
        ).aggregate(
            total=Count("id"),
            paid=Count("id", filter=Q(payment_status=SonatelInvoice.PaymentStatus.PAID)),
            unpaid=Count("id", filter=Q(payment_status=SonatelInvoice.PaymentStatus.UNPAID)),
        )

        kpis = {
            "total_sites": agg["total_sites"],
            "sites_avec_ge": ge_counts["sites_avec_ge"],
            "sites_sans_ge": ge_counts["sites_sans_ge"],
            "sites_ge_enoc_only": ge_counts["sites_ge_enoc_only"],
            "sites_avec_ge_incomplet": ge_counts["sites_avec_ge_incomplet"],
            "sites_avec_conso": agg["sites_avec_conso"],
            "sites_avec_donnees_brutes": agg["sites_avec_donnees_brutes"],
            "sites_avec_estimation": agg["sites_avec_estimation"],
            "total_conso_snowflake_l": float(agg["total_conso_snowflake_l"]) if agg["total_conso_snowflake_l"] is not None else None,   # absent ≠ 0 (14/12/2026)
            "total_enoc_qte_ajoutee_l": float(agg["total_enoc_qte_ajoutee_l"]) if agg["total_enoc_qte_ajoutee_l"] is not None else None,   # absent ≠ 0 (14/12/2026)
            "total_enoc_nb_demandes": agg["total_enoc_nb_demandes"] or 0,
            "configuration_counts": configuration_counts,
            "factures_payees": invoice_summary["paid"] or 0,
            "factures_impayees": invoice_summary["unpaid"] or 0,
            "factures_total": invoice_summary["total"] or 0,
            # KPIs Stan — dénominateur = fichier "ESCO SN Facturation par site"
            # colonne "Facturation avec GE oui|Non = Oui" (463 en sept. 2026).
            # stan_importe=False indique que import_facturation_par_site n'a pas
            # encore été lancé pour ce mois (afficher un avertissement au frontend).
            **stan_kpis,
        }

        try:
            page = max(1, int(request.query_params.get("page", 1)))
        except ValueError:
            page = 1
        try:
            limit = min(200, max(1, int(request.query_params.get("limit", 50))))
        except ValueError:
            limit = 50

        total = agg["total_sites"]
        total_pages = max(1, (total + limit - 1) // limit)
        start = (page - 1) * limit
        rows = qs[start:start + limit]

        def serialize(row):
            # Running Time / Conso estimée / CPH / rapprochement : onglet
            # Contrôle CPH (services/cph_engine.py, grain site/jour).
            # Conso mesurée vue : Snowflake (capteur automatisé, priorité 1)
            # > relevé de gardiennage (jauge physique relevée manuellement,
            # priorité 2) — pour les sites sans capteur Snowflake fiable
            # (demande explicite 2026-08 : "pouvons-nous prendre les valeurs
            # de ce fichier pour les sites avec aucune supervision"). Fichier
            # importé mois par mois (import_gardien_conso) : vide sur les
            # mois où aucun fichier de gardiennage n'a encore été fourni.
            if row.conso_snowflake_l is not None:
                conso_mesuree, mesuree_source = row.conso_snowflake_l, "snowflake"
            elif row.conso_gardien_l is not None:
                conso_mesuree, mesuree_source = row.conso_gardien_l, "gardiennage"
            else:
                conso_mesuree, mesuree_source = None, None

            # Commentaire — explique en clair, pour les valeurs manquantes de
            # CETTE ligne, pourquoi (aucune des sources disponibles ne l'a
            # fournie), plutôt que de laisser deviner depuis une cellule
            # vide. Rien à dire quand tout est renseigné.
            comment_parts = []
            if conso_mesuree is None:
                comment_parts.append("Conso mesurée vue : aucune baisse de niveau de cuve fiable détectée par Snowflake (VW_FUEL_REPORT), et aucun relevé de gardiennage disponible pour ce site ce mois-ci.")
            commentaire = " ".join(comment_parts) or None

            # Demande explicite (2026-08) : pour les sites du fichier, se
            # fier à Typo simple ("SOLAIRE+GE", etc.) plutôt qu'à la seule
            # présence dans le fichier. has_genset_snowflake/_enoc restent
            # les valeurs brutes (transparence, voir ge_detection), mais le
            # has_genset AFFICHÉ inclut aussi les sites dont Typo simple
            # mentionne GE — 45 sites du fichier n'ont ni DG_COUNT>0 ni fiche
            # ENOC, et comptent quand même Avec GE ici (leur Typo simple
            # mentionne bien GE).
            has_genset_effective = bool(row.has_genset) or row.site_id in file_ge_site_ids

            return {
                "site_id": row.site_id,
                "hors_referentiel": not in_referential(row.site_id, ref_ids),
                "site_name": row.site_name,
                "typology": row.typology_fichier or row.typology,
                "typologie_simple": row.typo_simple_fichier,
                "site_type": row.site_type_fichier or row.site_type,
                "type_ge": row.type_ge_fichier,
                "dg_count": row.dg_count,
                "power_supply": row.power_supply,
                "has_genset": has_genset_effective,
                "has_genset_snowflake": row.has_genset_snowflake,
                "has_genset_enoc": row.has_genset_enoc,
                "nb_ge_enoc": row.nb_ge_enoc,
                "conso_snowflake_l": float(row.conso_snowflake_l) if row.conso_snowflake_l is not None else None,
                "nb_jours_data": row.nb_jours_data,
                "conso_estimee_snowflake_l": float(row.conso_estimee_snowflake_l) if row.conso_estimee_snowflake_l is not None else None,
                "conso_estimee_snowflake_nb_releves": row.conso_estimee_snowflake_nb_releves,
                "conso_estimee_enoc_l": float(row.conso_estimee_enoc_l) if row.conso_estimee_enoc_l is not None else None,
                "conso_estimee_nb_releves": row.conso_estimee_nb_releves,
                "conso_specifique_moy_l_kwh": float(row.conso_specifique_moy_l_kwh) if row.conso_specifique_moy_l_kwh is not None else None,
                "ge_prod_kwh": float(row.ge_prod_kwh) if row.ge_prod_kwh is not None else None,
                "sensor_status": row.sensor_status,
                # Colonnes qualité VW_FUEL_REPORT — audit (spec 2026-08).
                "quality_status": row.quality_status,
                "raw_point_count": row.raw_point_count,
                "valid_point_count": row.valid_point_count,
                "isolated_spike_count": row.isolated_spike_count,
                "over_capacity_point_count": row.over_capacity_point_count,
                "refill_detected": row.refill_detected,
                "estimated_refill_volume_l": float(row.estimated_refill_volume_l) if row.estimated_refill_volume_l is not None else None,
                "enoc_qte_demandee_l": float(row.enoc_qte_demandee_l),
                "enoc_qte_validee_l": float(row.enoc_qte_validee_l),
                "enoc_qte_ajoutee_l": float(row.enoc_qte_ajoutee_l),
                "enoc_nb_demandes": row.enoc_nb_demandes,
                "ecart_conso_vs_enoc_l": float(row.ecart_conso_vs_enoc_l) if row.ecart_conso_vs_enoc_l is not None else None,
                # Fichier métier validé (Base GE.xlsx), jamais fusionné avec
                # conso_snowflake_l.
                "conso_fichier_l": float(row.conso_fichier_l) if row.conso_fichier_l is not None else None,
                "fichier_source": row.fichier_source,
                # Valeurs brutes Base GE.xlsx (audit uniquement).
                "pge_kva_fichier": float(row.pge_kva_fichier) if row.pge_kva_fichier is not None else None,
                "ge_load_pct_fichier": float(row.ge_load_pct_fichier) if row.ge_load_pct_fichier is not None else None,
                "cph_lph_fichier": float(row.cph_lph_fichier) if row.cph_lph_fichier is not None else None,
                "conso_mesuree_fichier_l": float(conso_mesuree) if conso_mesuree is not None else None,
                "conso_mesuree_source": mesuree_source,
                "gardien_statut": row.gardien_statut,
                "commentaire": commentaire,
                # Facturation (ESCO SN — Facturation par site, mensuel, voir
                # import_facturation_par_site) — facturation_active_fichier =
                # statut du mois en cours ; facturation_avec_ge_fichier =
                # même statut croisé avec la présence GE, déjà calculé par Ops.
                "facturation_active_fichier": row.facturation_active_fichier,
                "facturation_avec_ge_fichier": row.facturation_avec_ge_fichier,
                "configuration_fichier": row.configuration_fichier,
            }

        return Response({
            "month_year": month,
            "data": [serialize(r) for r in rows],
            "pagination": {
                "page": page,
                "limit": limit,
                "total": total,
                "totalPages": total_pages,
                "hasNext": page < total_pages,
                "hasPrev": page > 1,
            },
            "available_months": available_months,
            "sources": sources,
            "kpis": kpis,
            "sites_hors_referentiel": sites_hors_referentiel,
            "ge_detection": ge_detection,
        })


class FuelConsommationDashboardView(APIView):
    """
    GET /api/fuel-tracking/consommation/dashboard/?month=YYYY-MM&from_month=YYYY-MM&to_month=YYYY-MM

    Alimente l'onglet Dashboard. Périmètre IDENTIQUE à Suivis Consommation
    (FuelConsommationListView) : _effective_ge_q (Snowflake/ENOC OU site du
    fichier Base GE.xlsx) — sinon les 2 onglets afficheraient des totaux
    décalés (demande explicite : "les données de la partie Dashboard
    doivent être les mêmes que sur Suivis Consommations"). La consommation
    estimée CPH n'est pas agrégée ici : elle se calcule sur une plage exacte
    dans l'onglet Contrôle CPH.

    Portée de `months`/`monthly`/`top_sites` (priorité dans cet ordre,
    spec 2026-08) :
      1. `from_month` + `to_month` fournis ensemble → cette plage exacte.
      2. sinon `month` seul (même sélecteur que l'onglet Suivis
         Consommations) fourni et explicitement choisi par l'utilisateur
         → ce seul mois.
      3. sinon (aucun paramètre) → les 3 derniers mois disponibles par
         défaut (comparatif), jamais tout l'historique.
    """
    permission_classes = [IsAuthenticated]

    @staticmethod
    def _month_stats(qs, month_year, file_ge_site_ids):
        from django.db.models import Count, Q, Sum

        # nb_sites_incomplet : même définition que le filtre « Avec GE mais
        # aucune donnée » de FuelConsommationListView (incomplete_q).
        incomplete_q = _effective_ge_q(file_ge_site_ids) & Q(conso_snowflake_l__isnull=True) & Q(conso_gardien_l__isnull=True)

        agg = qs.aggregate(
            nb_sites_ge=Count("id"),
            nb_sites_avec_conso=Count("id", filter=Q(conso_snowflake_l__isnull=False)),
            nb_sites_monitored=Count("id", filter=Q(sensor_status="MONITORED")),
            total_conso_snowflake_l=Sum("conso_snowflake_l"),
            total_enoc_qte_ajoutee_l=Sum("enoc_qte_ajoutee_l"),
            total_enoc_nb_demandes=Sum("enoc_nb_demandes"),
            nb_sites_enoc_ajoutee=Count("id", filter=Q(enoc_qte_ajoutee_l__gt=0)),
            # Ratio pondéré (pas une moyenne de ratios) — seulement les lignes
            # où les 2 valeurs existent, même principe que le calcul par site
            # (cf. fuel_consommation_snowflake.py).
            specif_num=Sum("conso_snowflake_l", filter=Q(conso_snowflake_l__isnull=False, ge_prod_kwh__isnull=False)),
            specif_den=Sum("ge_prod_kwh", filter=Q(conso_snowflake_l__isnull=False, ge_prod_kwh__isnull=False)),
            nb_sites_incomplet=Count("id", filter=incomplete_q),
        )
        specif_num = agg["specif_num"]
        specif_den = agg["specif_den"]
        conso_specifique = (
            float(specif_num) / float(specif_den)
            if specif_num is not None and specif_den not in (None, 0)
            else None
        )
        return {
            "month_year": month_year,
            "nb_sites_ge": agg["nb_sites_ge"],
            "nb_sites_avec_conso": agg["nb_sites_avec_conso"],
            "nb_sites_monitored": agg["nb_sites_monitored"],
            "total_conso_snowflake_l": float(agg["total_conso_snowflake_l"]) if agg["total_conso_snowflake_l"] is not None else None,   # absent ≠ 0 (14/12/2026)
            "total_enoc_qte_ajoutee_l": float(agg["total_enoc_qte_ajoutee_l"]) if agg["total_enoc_qte_ajoutee_l"] is not None else None,   # absent ≠ 0 (14/12/2026)
            "total_enoc_nb_demandes": agg["total_enoc_nb_demandes"] or 0,
            "nb_sites_enoc_ajoutee": agg["nb_sites_enoc_ajoutee"],
            "conso_specifique_moy_l_kwh": conso_specifique,
            "nb_sites_incomplet": agg["nb_sites_incomplet"],
        }

    @staticmethod
    def _top_sites(qs, limit=20):
        from django.db.models import Count, Sum

        rows = (
            qs.exclude(conso_snowflake_l__isnull=True)
            .values("site_id", "site_name")
            .annotate(
                total_conso_l=Sum("conso_snowflake_l"),
                nb_mois_avec_conso=Count("id"),
            )
            .order_by("-total_conso_l")[:limit]
        )
        return [
            {
                "site_id": r["site_id"],
                "site_name": r["site_name"],
                "total_conso_l": float(r["total_conso_l"] or 0),
                "nb_mois_avec_conso": r["nb_mois_avec_conso"],
            }
            for r in rows
        ]

    def get(self, request):
        from fuel_tracking.models import FuelConsommationMonthly

        # effective_ge_q (Snowflake/ENOC OU Typo simple du fichier Base
        # GE.xlsx mentionne GE, voir _effective_ge_q/_file_ge_site_ids) —
        # même périmètre que FuelConsommationListView pour que les 2 onglets
        # affichent des totaux identiques. Pas le réseau entier (3 356
        # sites) : les sites sans GE n'ont structurellement aucune conso
        # fuel possible, ça diluerait le sens de cette page.
        from fuel_tracking.services.site_referential import referential_upper_ids, restrict

        file_ge_site_ids = _file_ge_site_ids()
        ref_ids = referential_upper_ids()
        base_qs, sites_hors_referentiel = restrict(
            FuelConsommationMonthly.objects.filter(_effective_ge_q(file_ge_site_ids)), ref_ids)
        all_months = list(
            base_qs.order_by("month_year").values_list("month_year", flat=True).distinct()
        )
        total_ge_sites = base_qs.filter(month_year=all_months[-1]).count() if all_months else 0
        from fuel_tracking.services.perimetre_ge import bloc as _bloc_ge

        _mois_ge = (request.query_params.get("to_month") or request.query_params.get("month") or "").strip() or (all_months[-1] if all_months else None)
        perimetre_ge = _bloc_ge(base_qs.filter(month_year=_mois_ge).values_list("site_id", flat=True) if _mois_ge else [],
                                regle_ecran="Fichier Stan, sinon Snowflake / ENOC ou Base GE")

        requested_month = (request.query_params.get("month") or "").strip()
        from_month = (request.query_params.get("from_month") or "").strip()
        to_month = (request.query_params.get("to_month") or "").strip()

        if from_month and to_month:
            trend_months = [m for m in all_months if from_month <= m <= to_month]
        elif requested_month:
            trend_months = [m for m in all_months if m == requested_month]
        else:
            trend_months = all_months[-3:]

        trend_qs = base_qs.filter(month_year__in=trend_months)

        monthly = [
            self._month_stats(trend_qs.filter(month_year=my), my, file_ge_site_ids)
            for my in trend_months
        ]
        top_sites = self._top_sites(trend_qs)

        # Même panneau "Détection GE" que Suivis Consommation (voir
        # _compute_ge_detection), en lecture seule ici — scope sur le
        # DERNIER mois de la plage affichée, comme le camembert "Couverture
        # des sites" (lastStats côté frontend).
        ge_detection = _compute_ge_detection(trend_months[-1]) if trend_months else None

        # Stan KPIs sur le dernier mois de la plage
        dashboard_stan_kpis = None
        if trend_months:
            from django.db.models import Count, Q as _Q
            _last = trend_months[-1]
            _sb, _ = restrict(FuelConsommationMonthly.objects.filter(month_year=_last), ref_ids)
            _sk = _sb.aggregate(
                sites_ge_valides_stan=Count("id", filter=_Q(facturation_avec_ge_fichier=True)),
            )
            _st = _sk["sites_ge_valides_stan"] or 0
            dashboard_stan_kpis = {
                "month_year": _last,
                "sites_ge_valides_stan": _st,
                "stan_importe": _st > 0,
            }

        return Response({
            "months": trend_months,
            "monthly": monthly,
            "top_sites": top_sites,
            "total_ge_sites": total_ge_sites,
            "available_months": all_months,
            "ge_detection": ge_detection,
            "stan_kpis": dashboard_stan_kpis,
            "sites_hors_referentiel": sites_hors_referentiel,
            "perimetre_ge": perimetre_ge,
        })


class FuelCommandeView(APIView):
    """
    GET /api/fuel-tracking/commandes/?month=YYYY-MM&search=&page=&limit=

    Commande carburant mensuelle — import mensuel brut (pas de synchro
    automatisée : commande décidée par l'équipe Ops dans un fichier Excel,
    voir import_commande_fuel), lecture seule ici, aucun upload sur cette
    page. Combine :
      - FuelCommandeSynthese : 2 blocs de synthèse (par catégorie/batch, par
        typologie facturée), mois courant vs précédent + écart déjà
        calculés dans le fichier source.
      - FuelSuiviCommandeSite : détail par site (conso moyenne, commande
        sans/avec marge, stock final estimé).
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from django.db.models import Count, Q, Sum

        from fuel_tracking.models import FuelCommandeSynthese, FuelSuiviCommandeSite

        available_months = list(
            FuelSuiviCommandeSite.objects.order_by("-month_year").values_list("month_year", flat=True).distinct()
        )

        month = (request.query_params.get("month") or "").strip()
        if not month:
            if not available_months:
                return Response({
                    "month_year": None, "available_months": [], "synthese": {"categorie": [], "typologie": []},
                    "sites": {"data": [], "pagination": None, "kpis": None}, "totaux": None,
                })
            month = available_months[0]

        def serialize_synthese(row):
            return {
                "label": row.label,
                "is_total_row": row.is_total_row,
                "nb_sites": float(row.nb_sites),
                "commande_normale_l": float(row.commande_normale_l),
                "commande_hivernale_l": float(row.commande_hivernale_l),
                "total_l": float(row.total_l),
                "nb_sites_prev": float(row.nb_sites_prev),
                "commande_normale_prev_l": float(row.commande_normale_prev_l),
                "commande_hivernale_prev_l": float(row.commande_hivernale_prev_l),
                "total_prev_l": float(row.total_prev_l),
                "ecart_sites": float(row.ecart_sites),
                "ecart_qte_l": float(row.ecart_qte_l),
                "commentaires": row.commentaires,
            }

        synth_qs = FuelCommandeSynthese.objects.filter(month_year=month).order_by("group_type", "order_index")
        prev_month_year = synth_qs.values_list("prev_month_year", flat=True).first()
        synthese = {
            "categorie": [serialize_synthese(r) for r in synth_qs.filter(group_type=FuelCommandeSynthese.GroupType.CATEGORIE)],
            "typologie": [serialize_synthese(r) for r in synth_qs.filter(group_type=FuelCommandeSynthese.GroupType.TYPOLOGIE)],
        }

        from fuel_tracking.services.site_referential import in_referential, referential_upper_ids, restrict

        ref_ids = referential_upper_ids()
        sites_qs, sites_hors_referentiel = restrict(
            FuelSuiviCommandeSite.objects.filter(month_year=month).order_by("site_id"), ref_ids)

        search = (request.query_params.get("search") or "").strip()
        if search:
            sites_qs = sites_qs.filter(Q(site_id__icontains=search) | Q(site_name__icontains=search))

        # "Rupture de stock prévue" — estimation_stock_final_l < 0, calculée
        # AVANT le filtre search pour un KPI stable qu'une recherche soit
        # active ou non (même principe que ge_counts ailleurs dans ce fichier).
        kpis_qs, _ = restrict(FuelSuiviCommandeSite.objects.filter(month_year=month), ref_ids)
        kpis = kpis_qs.aggregate(
            total_sites=Count("id"),
            total_commande_avec_marge_l=Sum("commande_avec_marge_l"),
            total_commande_sans_marge_l=Sum("commande_sans_marge_l"),
            nb_sites_commande_positive=Count("id", filter=Q(commande_avec_marge_l__gt=0)),
            nb_sites_stock_negatif=Count("id", filter=Q(estimation_stock_final_l__lt=0)),
        )
        kpis = {
            "total_sites": kpis["total_sites"],
            "total_commande_avec_marge_l": float(kpis["total_commande_avec_marge_l"] or 0),
            "total_commande_sans_marge_l": float(kpis["total_commande_sans_marge_l"] or 0),
            "nb_sites_commande_positive": kpis["nb_sites_commande_positive"],
            "nb_sites_stock_negatif": kpis["nb_sites_stock_negatif"],
        }
        # Lot R2 (17/12/2026) : la liste reste celle du fichier Ops (on ne masque aucune commande) ; le bloc dit combien de
        # sites du fichier sont parmi les sites avec GE du référentiel, et chaque ligne hors de cet ensemble est marquée.
        from fuel_tracking.services.perimetre_ge import bloc as _bloc_ge, ensemble as _ensemble_ge, garder

        _ref = _ensemble_ge()
        perimetre_ge = _bloc_ge(kpis_qs.values_list("site_id", flat=True), _ref, "Sites du fichier Ops")

        try:
            page = max(1, int(request.query_params.get("page", 1)))
        except ValueError:
            page = 1
        try:
            limit = min(200, max(1, int(request.query_params.get("limit", 50))))
        except ValueError:
            limit = 50

        total = sites_qs.count()
        total_pages = max(1, (total + limit - 1) // limit)
        start = (page - 1) * limit
        rows = sites_qs[start:start + limit]

        def serialize_site(row):
            return {
                "site_id": row.site_id,
                "hors_referentiel": not in_referential(row.site_id, ref_ids),
                "hors_perimetre_ge": not garder(_ref, row.site_id),
                "site_name": row.site_name,
                "typologie_contractuelle": row.typologie_contractuelle,
                "load_commande": float(row.load_commande),
                "indoor_outdoor": row.indoor_outdoor,
                "batch": row.batch,
                "typologie_facturee": row.typologie_facturee,
                "typo_operations": row.typo_operations,
                "conso_moy_jour_l": float(row.conso_moy_jour_l),
                "commande_sans_marge_l": float(row.commande_sans_marge_l),
                "commande_avec_marge_l": float(row.commande_avec_marge_l),
                "estimation_stock_final_l": float(row.estimation_stock_final_l),
            }

        return Response({
            "month_year": month,
            "prev_month_year": prev_month_year,
            "available_months": available_months,
            "synthese": synthese,
            "sites": {
                "data": [serialize_site(r) for r in rows],
                "pagination": {
                    "page": page,
                    "limit": limit,
                    "total": total,
                    "totalPages": total_pages,
                    "hasNext": page < total_pages,
                    "hasPrev": page > 1,
                },
                "kpis": kpis,
                "sites_hors_referentiel": sites_hors_referentiel,
            },
            "perimetre_ge": perimetre_ge,
            # Lot R4 § 4.3 : plafond cartes sans site à part + CHECK de bouclage, même bloc pour le Dashboard et Commandes
            "totaux": _totaux_commande(synthese["categorie"], kpis["total_commande_avec_marge_l"], kpis["total_sites"]),
        })


def _totaux_commande(categorie, sites_l, nb_sites):
    from fuel_tracking.services.commande_totaux import totaux

    return totaux(categorie, sites_l, nb_sites)


class FuelCommandeEstimationView(APIView):
    """
    GET /api/fuel-tracking/commandes/estimation/?marge=0.15

    Estimation carburant du mois suivant — indépendante de l'import manuel
    Ops (FuelSuiviCommandeSite) : calculée à partir des données automatisées
    déjà en base (FuelConsommationMonthly, FuelStockSnapshot), pas d'un
    fichier Excel décidé à la main.

    Logique d'estimateur (pas juste une moyenne brute) :
      1. Conso/jour "meilleure valeur" par mois — même priorité que
         FuelConsommationListView.serialize() : mesurée (Snowflake, puis
         gardiennage) > consommation théorique CPH du mois complet
         (services/cph_engine.py, uniquement si tous les jours du mois sont
         qualifiés) > estimée fichier "Base août 26". Jamais deux sources
         mélangées dans un même mois.
      2. Moyenne PONDÉRÉE sur les mois disponibles (le plus récent pèse le
         plus), calculée en L/JOUR (pas en L/mois) pour ne pas fausser la
         projection entre un mois de 28 et un mois de 31 jours.
      3. Niveau de confiance par site — un estimateur communique une
         incertitude, pas juste un chiffre : "Élevée" (≥2 mois de conso
         MESURÉE, variation raisonnable entre mois), "Moyenne" (1 mois
         mesuré, ou ≥2 mois mais volatils, ou repli CPH/fichier), "Faible"
         (un seul mois et non mesuré, ou aucun stock actuel connu).
      4. Projection = conso/jour pondérée × nb jours du mois cible.
      5. Commande = besoin (projection − stock actuel), plafonnée par la
         place réellement disponible dans la cuve (jamais plus que
         capacité − stock).
      6. Repère de validation : comparaison à la dernière commande décidée
         par Ops (FuelSuiviCommandeSite) quand elle existe, pour juger si le
         modèle est dans le bon ordre de grandeur.
    """
    permission_classes = [IsAuthenticated]

    MARGIN_DEFAULT = 0.15
    # Poids décroissants du mois le plus récent au plus ancien — normalisés
    # au nombre de mois réellement disponibles pour ce site (voir _weighted_rate).
    WEIGHTS_BY_HISTORY_LEN = {1: [1.0], 2: [0.6, 0.4], 3: [0.5, 0.3, 0.2]}
    MAX_MONTHS_HISTORY = 3
    HIGH_VARIANCE_THRESHOLD = 0.35  # coefficient de variation au-delà duquel on rétrograde la confiance

    def get(self, request):
        import calendar
        from datetime import date

        from django.db.models import Q
        from django.utils import timezone

        from fuel_tracking.models import FuelConsommationMonthly, FuelStockSnapshot, FuelSuiviCommandeSite

        try:
            marge = float(request.query_params.get("marge", self.MARGIN_DEFAULT))
        except ValueError:
            marge = self.MARGIN_DEFAULT
        marge = max(0.0, marge)

        # Exclut le mois calendaire EN COURS, même s'il a déjà quelques
        # lignes (alimentées en continu par la synchro Celery du mois
        # courant) : tant qu'il n'est pas terminé, ce n'est pas un mois de
        # référence fiable pour la moyenne pondérée, et il fausserait la
        # cible (mois suivant le dernier mois COMPLET, pas le mois suivant
        # "aujourd'hui") — ex. le 2026-09-02, la cible doit être 2026-09
        # (juste après août, dernier mois complet), pas 2026-10.
        current_month = timezone.now().strftime("%Y-%m")
        available_months = sorted(
            FuelConsommationMonthly.objects.filter(month_year__lt=current_month)
            .order_by("-month_year")
            .values_list("month_year", flat=True).distinct()
        )[-self.MAX_MONTHS_HISTORY:]

        if not available_months:
            return Response({
                "target_month": None, "source_months": [], "marge_pct": marge,
                "kpis": None, "sites": [],
            })

        latest_year, latest_month = (int(x) for x in available_months[-1].split("-"))
        target_year, target_month_num = (latest_year + 1, 1) if latest_month == 12 else (latest_year, latest_month + 1)
        target_month = f"{target_year:04d}-{target_month_num:02d}"
        nb_jours_cible = calendar.monthrange(target_year, target_month_num)[1]

        from fuel_tracking.services.site_referential import restrict

        from fuel_tracking.views_bi import scope_q

        # Périmètre Sénégal (demande métier 2026-11) : mêmes sites que les vues BI.
        # Lot R2 (17/12/2026) : sites avec GE = statut GE fixe du référentiel (même ensemble que les 6 autres écrans Fuel) ;
        # has_genset (Snowflake / ENOC) seulement si le référentiel n'a jamais été calculé.
        from django.db.models import Q

        from fuel_tracking.services.perimetre_ge import bloc as _bloc_ge, ensemble as _ensemble_ge, identifiants_bruts

        _ref = _ensemble_ge()
        _ge_q = Q(site_id__in=identifiants_bruts(_ref)) if _ref is not None else Q(has_genset=True)
        rows, _ = restrict(FuelConsommationMonthly.objects.filter(
            _ge_q, scope_q(), month_year__in=available_months,
        ))
        rows = rows.values(
            "site_id", "site_name", "month_year", "year", "month",
            "conso_snowflake_l", "conso_gardien_l",
            "conso_estimee_aout26_l",
        )
        rows = list(rows)

        from fuel_tracking.services.cph_service import compute_period

        cph_by_month: dict[str, dict[str, float]] = {}
        for my in available_months:
            y, m = (int(x) for x in my.split("-"))
            results = compute_period(date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1]), include_out_of_scope=False)
            cph_by_month[my] = {r["site_id"]: r["conso_theorique_l"] for r in results if r["conso_theorique_l"] is not None}

        by_site: dict[str, dict] = {}
        for r in rows:
            entry = by_site.setdefault(r["site_id"], {"site_name": r["site_name"], "months": {}})
            if r["conso_snowflake_l"] is not None:
                conso, source, measured = r["conso_snowflake_l"], "snowflake", True
            elif r["conso_gardien_l"] is not None:
                conso, source, measured = r["conso_gardien_l"], "gardiennage", True
            elif r["site_id"] in cph_by_month.get(r["month_year"], {}):
                conso, source, measured = cph_by_month[r["month_year"]][r["site_id"]], "cph", False
            elif r["conso_estimee_aout26_l"] is not None:
                conso, source, measured = r["conso_estimee_aout26_l"], "fichier", False
            else:
                continue
            nb_j = calendar.monthrange(r["year"], r["month"])[1]
            entry["months"][r["month_year"]] = {
                "conso_l": float(conso), "conso_jour_l": float(conso) / nb_j,
                "source": source, "measured": measured,
            }

        stock_by_site = {
            # Stock COURANT uniquement : les snapshots fin de mois archivés (snapshot_year renseigné) sont dans la même table.
            s.site_id: s for s in FuelStockSnapshot.objects.filter(site_id__in=by_site.keys(), snapshot_year__isnull=True)
            if _ref is not None or s.has_genset   # référentiel calculé : le site est déjà dans le périmètre GE
        }

        last_ops_month = FuelSuiviCommandeSite.objects.order_by("-month_year").values_list("month_year", flat=True).first()
        ops_ref = {}
        if last_ops_month:
            ops_ref = {
                s.site_id: float(s.commande_avec_marge_l)
                for s in FuelSuiviCommandeSite.objects.filter(month_year=last_ops_month)
            }

        results = []
        for site_id, entry in by_site.items():
            months_sorted = sorted(entry["months"].items())  # chronologique, du plus ancien au plus récent
            history = [m for _, m in months_sorted][-self.MAX_MONTHS_HISTORY:]
            if not history:
                continue

            weights = self.WEIGHTS_BY_HISTORY_LEN.get(len(history), self.WEIGHTS_BY_HISTORY_LEN[1])
            # weights[0] = poids du plus récent → on parcourt l'historique à l'envers
            rates = [h["conso_jour_l"] for h in reversed(history)]
            conso_jour_ponderee = sum(w * r for w, r in zip(weights, rates))

            nb_measured = sum(1 for h in history if h["measured"])
            moyenne = sum(rates) / len(rates)
            variance_cv = (
                (sum((r - moyenne) ** 2 for r in rates) / len(rates)) ** 0.5 / moyenne
                if moyenne > 0 and len(rates) > 1 else 0.0
            )

            stock_row = stock_by_site.get(site_id)
            stock_l = float(stock_row.stock_snowflake_l) if stock_row and stock_row.stock_snowflake_l is not None else (
                float(stock_row.stock_enoc_l) if stock_row and stock_row.stock_enoc_l is not None else None
            )
            capacity_l = float(stock_row.capacity_snowflake_l) if stock_row and stock_row.capacity_snowflake_l is not None else None

            if len(history) >= 2 and nb_measured >= 2 and variance_cv <= self.HIGH_VARIANCE_THRESHOLD and stock_l is not None:
                confiance = "Élevée"
            elif stock_l is None or (len(history) == 1 and not history[0]["measured"]):
                confiance = "Faible"
            else:
                confiance = "Moyenne"

            conso_proj_l = conso_jour_ponderee * nb_jours_cible
            stock_connu = stock_l if stock_l is not None else 0.0
            commande_sans_marge_l = max(0.0, conso_proj_l - stock_connu)
            commande_avec_marge_l = commande_sans_marge_l * (1 + marge)
            place_disponible = max(0.0, capacity_l - stock_connu) if capacity_l is not None else None
            commande_finale_l = min(commande_avec_marge_l, place_disponible) if place_disponible is not None else commande_avec_marge_l
            stock_final_estime_l = stock_connu + commande_finale_l - conso_proj_l

            results.append({
                "site_id": site_id,
                "site_name": entry["site_name"],
                "nb_mois_historique": len(history),
                "sources_historique": [h["source"] for h in history],
                "conso_jour_ponderee_l": round(conso_jour_ponderee, 2),
                "conso_projetee_l": round(conso_proj_l, 1),
                "stock_actuel_l": round(stock_l, 1) if stock_l is not None else None,
                "stock_connu": stock_l is not None,
                "capacite_cuve_l": round(capacity_l, 1) if capacity_l is not None else None,
                "commande_sans_marge_l": round(commande_sans_marge_l, 1),
                "commande_avec_marge_l": round(commande_finale_l, 1),
                "plafonnee_par_capacite": place_disponible is not None and commande_avec_marge_l > place_disponible,
                "stock_final_estime_l": round(stock_final_estime_l, 1),
                "confiance": confiance,
                "commande_ops_reference_l": ops_ref.get(site_id),
            })

        results.sort(key=lambda r: r["commande_avec_marge_l"], reverse=True)

        search = (request.query_params.get("search") or "").strip().lower()
        if search:
            results = [r for r in results if search in r["site_id"].lower() or search in (r["site_name"] or "").lower()]

        total_commande_l = sum(r["commande_avec_marge_l"] for r in results)
        total_ops_ref_l = sum(v for v in ops_ref.values()) if ops_ref else None
        kpis = {
            "nb_sites": len(results),
            "total_commande_estimee_l": round(total_commande_l, 0),
            "nb_sites_rupture_prevue": sum(1 for r in results if r["stock_final_estime_l"] < 0),
            "nb_sites_confiance_faible": sum(1 for r in results if r["confiance"] == "Faible"),
            "nb_sites_confiance_elevee": sum(1 for r in results if r["confiance"] == "Élevée"),
            "total_commande_ops_reference_l": round(total_ops_ref_l, 0) if total_ops_ref_l else None,
            "ops_reference_month": last_ops_month,
        }

        return Response({
            "target_month": target_month,
            "source_months": available_months,
            "marge_pct": marge,
            "kpis": kpis,
            "sites": results,
            "perimetre_ge": _bloc_ge([r["site_id"] for r in results], _ref, "Snowflake / ENOC (has_genset), Sénégal"),
        })


class FuelStockListView(APIView):
    """
    GET /api/fuel-tracking/stock/?search=&has_genset=&page=&limit=

    Stock carburant ACTUEL par site (FuelStockSnapshot) — jointure Snowflake
    (VW_FUEL_REPORT) + ENOC (fuel_level_readings), voir sync_fuel_stock. Pas
    de notion de mois : une seule ligne par site, remplacée à chaque sync.
    `has_genset=true|false` filtre les sites avec/sans GE (seuls les sites
    avec GE consomment/stockent du fuel) ; omis, retourne tous les sites.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from django.db.models import Count, Q

        from fuel_tracking.models import FuelStockSnapshot, FuelStockSyncRun, FuelEnocSyncRun

        last_sf_run = FuelStockSyncRun.objects.exclude(status=FuelStockSyncRun.Status.RUNNING).order_by("-started_at").first()
        last_enoc_run = FuelEnocSyncRun.objects.exclude(status=FuelEnocSyncRun.Status.RUNNING).order_by("-started_at").first()
        sources = {
            "snowflake": {
                "connected": bool(last_sf_run and last_sf_run.status == FuelStockSyncRun.Status.SUCCESS),
                "last_status": last_sf_run.status if last_sf_run else None,
                "last_run_at": (last_sf_run.finished_at or last_sf_run.started_at) if last_sf_run else None,
                "error": last_sf_run.error_message if last_sf_run else None,
            },
            "enoc": {
                "connected": bool(last_enoc_run and last_enoc_run.status == FuelEnocSyncRun.Status.SUCCESS and last_enoc_run.rows_fetched > 0),
                "last_status": last_enoc_run.status if last_enoc_run else None,
                "last_run_at": (last_enoc_run.finished_at or last_enoc_run.started_at) if last_enoc_run else None,
                "error": last_enoc_run.error_message if last_enoc_run else None,
            },
        }

        from fuel_tracking.services.site_referential import in_referential, referential_upper_ids, restrict

        ref_ids = referential_upper_ids()
        # Stock COURANT uniquement : les snapshots fin de mois (M-1, M) archivés toutes les 5 min par la synchro conso
        # sont dans la même table — sans ce filtre chaque site apparaissait jusqu'à 3 fois et tous les compteurs triplaient.
        qs, sites_hors_referentiel = restrict(FuelStockSnapshot.objects.filter(snapshot_year__isnull=True).order_by("site_id"), ref_ids)

        search = (request.query_params.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(site_id__icontains=search) | Q(site_name__icontains=search))

        # Calculés AVANT le filtre has_genset (comme ge_counts) : ces 3
        # compteurs décrivent toujours le périmètre "avec GE" réel, qu'un
        # filtre has_genset=false soit demandé ou non — évite qu'ils
        # retombent à 0 par contradiction avec le filtre actif. Seuils
        # identiques à FillBar (StockSheet.tsx) : critique <15%, alerte <40%.
        # Lot R2 (17/12/2026) : « avec GE » = statut GE fixe du référentiel (fichiers de Configuration), le même ensemble que
        # les 6 autres écrans Fuel ; has_genset (Snowflake / ENOC) seulement si le référentiel n'a jamais été calculé.
        from fuel_tracking.services.perimetre_ge import bloc as _bloc_ge, ensemble as _ensemble_ge, identifiants_bruts

        _ref = _ensemble_ge()
        ge_q = Q(site_id__in=identifiants_bruts(_ref)) if _ref is not None else Q(has_genset=True)
        sans_ge_q = ~ge_q if _ref is not None else Q(has_genset=False)
        ge_counts = qs.aggregate(
            sites_avec_ge=Count("id", filter=ge_q),
            sites_sans_ge=Count("id", filter=sans_ge_q),
            sites_stock_critique=Count("id", filter=ge_q & Q(stock_snowflake_pct__lt=15)),
            sites_stock_alerte=Count("id", filter=ge_q & Q(stock_snowflake_pct__gte=15, stock_snowflake_pct__lt=40)),
            sites_sans_aucun_stock=Count("id", filter=ge_q & Q(stock_snowflake_l__isnull=True, stock_enoc_l__isnull=True)),
        )
        perimetre_ge = _bloc_ge(qs.filter(ge_q).filter(Q(stock_snowflake_l__isnull=False) | Q(stock_enoc_l__isnull=False))
                                .values_list("site_id", flat=True), _ref, "Snowflake / ENOC (has_genset)")

        has_genset_param = (request.query_params.get("has_genset") or "").strip().lower()
        if has_genset_param in ("true", "1"):
            qs = qs.filter(ge_q)
        elif has_genset_param in ("false", "0"):
            qs = qs.filter(sans_ge_q)

        agg = qs.aggregate(
            total_sites=Count("id"),
            sites_avec_stock_snowflake=Count("id", filter=Q(stock_snowflake_l__isnull=False)),
            sites_avec_stock_enoc=Count("id", filter=Q(stock_enoc_l__isnull=False)),
        )
        kpis = {
            "total_sites": agg["total_sites"],
            "sites_avec_ge": ge_counts["sites_avec_ge"],
            "sites_sans_ge": ge_counts["sites_sans_ge"],
            "sites_avec_stock_snowflake": agg["sites_avec_stock_snowflake"],
            "sites_avec_stock_enoc": agg["sites_avec_stock_enoc"],
            "sites_stock_critique": ge_counts["sites_stock_critique"],
            "sites_stock_alerte": ge_counts["sites_stock_alerte"],
            "sites_sans_aucun_stock": ge_counts["sites_sans_aucun_stock"],
        }

        try:
            page = max(1, int(request.query_params.get("page", 1)))
        except ValueError:
            page = 1
        try:
            limit = min(200, max(1, int(request.query_params.get("limit", 50))))
        except ValueError:
            limit = 50

        total = agg["total_sites"]
        total_pages = max(1, (total + limit - 1) // limit)
        start = (page - 1) * limit
        rows = qs[start:start + limit]

        def serialize(row):
            # Commentaire — explique en clair pourquoi le stock manque pour
            # ce site, plutôt que de laisser deviner depuis une cellule
            # vide (même principe que Suivis Consommation, 2026-08).
            comment_parts = []
            if row.stock_snowflake_l is None:
                comment_parts.append(
                    "Stock Snowflake : aucun relevé de niveau de cuve physiquement valide sur la fenêtre glissante de 30 jours "
                    "(VW_FUEL_REPORT) — capteur absent, en panne, ou site jamais couvert par ce flux."
                )
            if row.stock_enoc_l is None:
                comment_parts.append(
                    "Stock ENOC : aucun relevé disponible pour ce site (collecte historique ponctuelle, pas un flux continu — "
                    "seuls certains sites ont été relevés au moins une fois)."
                )
            commentaire = " ".join(comment_parts) or None

            return {
                "site_id": row.site_id,
                "hors_referentiel": not in_referential(row.site_id, ref_ids),
                "site_name": row.site_name,
                "typology": row.typology,
                "site_type": row.site_type,
                "dg_count": row.dg_count,
                "power_supply": row.power_supply,
                "has_genset": row.has_genset,
                "has_genset_snowflake": row.has_genset_snowflake,
                "has_genset_enoc": row.has_genset_enoc,
                "nb_ge_enoc": row.nb_ge_enoc,
                "stock_snowflake_l": float(row.stock_snowflake_l) if row.stock_snowflake_l is not None else None,
                "capacity_snowflake_l": float(row.capacity_snowflake_l) if row.capacity_snowflake_l is not None else None,
                "stock_snowflake_pct": float(row.stock_snowflake_pct) if row.stock_snowflake_pct is not None else None,
                "stock_snowflake_date": row.stock_snowflake_date,
                "quality_status": row.quality_status,
                "stock_enoc_l": float(row.stock_enoc_l) if row.stock_enoc_l is not None else None,
                "stock_enoc_date": row.stock_enoc_date,
                "commentaire": commentaire,
            }

        return Response({
            "data": [serialize(r) for r in rows],
            "pagination": {
                "page": page,
                "limit": limit,
                "total": total,
                "totalPages": total_pages,
                "hasNext": page < total_pages,
                "hasPrev": page > 1,
            },
            "sources": sources,
            "kpis": kpis,
            "sites_hors_referentiel": sites_hors_referentiel,
            "perimetre_ge": perimetre_ge,   # lot R2 : « N avec un stock connu sur M sites avec GE »
        })

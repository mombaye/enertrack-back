# fuel_tracking/views_enoc.py
"""
Mouvements Fuel & GE ENOC qualifiés (contrat canonique + qualification + rapprochement) — onglet Stock.

  GET  stock/enoc/mouvements/                   liste paginée, filtres, totaux SÉPARÉS (jamais mélangés)
  GET  stock/enoc/mouvements/<id>/              détail : canonique, sources des champs, brut ENOC, contexte de rapprochement
  POST stock/enoc/mouvements/<id>/rapprocher/   {decision: rapprocher | rejeter | acquitter, reason, evidence} (admin, manager)
"""
from __future__ import annotations

from datetime import datetime

from django.conf import settings
from django.db.models import Q, Sum
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from fuel_tracking.services.enoc_canonical import CAUSE_LABEL
from fuel_tracking import droits_fuel as D
from fuel_tracking.views_cph import IsCphValidator

DEMAND_STATES = ("DEMANDE", "APPROUVEE")
DECLARED_STATES = ("A_RAPPROCHER", "TERMINEE", "PREUVE_MANQUANTE", "QUANTITE_REELLE_MANQUANTE")
TOTALS = {
    "integres": ("Intégrés au stock eGrid (Truck / Carte Total : quantité réelle)",
                 Q(integration_status="INTEGRE") & ~Q(type_family="PONCTION")),
    "demandes": ("Demandes (non exécutées)",
                 Q(execution_state__in=DEMAND_STATES) | Q(business_classification="DEMANDE_CARTE_TOTAL")),
    "declares": ("Exécutés non intégrables (donnée minimale absente)",
                 Q(execution_state__in=DECLARED_STATES, integration_status="NON_INTEGRABLE")
                 & ~Q(business_classification="DEMANDE_CARTE_TOTAL")),
    "historiques": ("Historiques non vérifiables (ancienne API sans statut)", Q(integration_status="HISTORIQUE_NON_VERIFIABLE")),
    "eligibles": ("Intégrés et rapprochés", Q(execution_state="ELIGIBLE_STOCK_REEL", reconciliation_status="RAPPROCHE")),
    "certifies": ("Certifiés (rapprochés + preuve fournisseur)", Q(execution_state="ELIGIBLE_STOCK_REEL", reconciliation_status="CERTIFIE")),
    "transferts": ("Ponctions intégrées (transferts inter-sites, volume approuvé)", Q(transfer_status="COMPTABILISE")),
    "transferts_a_completer": ("Ponctions non intégrables (aucune écriture)", Q(transfer_status="TRANSFERT_A_COMPLETER")),
    "a_qualifier": ("Nature à qualifier (type inconnu)", Q(execution_state="NATURE_A_QUALIFIER")),
    "rejetes": ("Rejetés", Q(execution_state="REJETEE")),
}

def _peut_valider(user) -> bool:   # lot R7 : matrice des droits Fuel
    return D.peut(user, D.VALIDER_QUANTITE)


def _peut_importer(user) -> bool:
    return D.peut(user, D.IMPORTER)



def _f(v):
    return float(v) if v is not None else None


def enoc_link(reference: str | None) -> str | None:
    tpl = getattr(settings, "ENOC_REQUEST_URL_TEMPLATE", "") or ""
    return tpl.replace("{reference}", reference) if (tpl and reference) else None


def row(q) -> dict:
    return {
        "id": q.pk, "enoc_reference": q.enoc_reference, "enoc_request_id": q.enoc_request_id, "lien_enoc": enoc_link(q.enoc_reference),
        "site_id": q.site_id_resolved or q.site_id, "site_id_brut": q.site_id, "site_connu": q.site_id_resolved is not None,
        "site_name": q.site_name, "country": q.country, "zone": q.zone,
        "type_brut": q.raw_movement_type, "type_famille": q.type_family, "statut_brut": q.raw_status,
        "qualification": q.business_classification, "etat": q.execution_state, "rapprochement": q.reconciliation_status,
        "impact_stock": q.stock_impact, "impact_conso": q.consumption_impact, "motif": q.reason,
        "conditions_manquantes": q.missing_conditions, "alertes": q.alerts, "bloquant": q.blocking,
        "date_reelle": q.actual_operation_at, "date_prevue": q.planned_at, "date_demande": q.requested_at,
        "date_approbation": q.approved_at, "date_cloture": q.closed_at,
        "quantite_demandee_l": _f(q.requested_quantity_l), "quantite_approuvee_l": _f(q.approved_quantity_l),
        "quantite_reelle_l": _f(q.actual_quantity_l), "unite": q.quantity_unit,
        "niveau_avant_l": _f(q.tank_level_before_l), "niveau_apres_l": _f(q.tank_level_after_l),
        "niveau_avant_cm": _f(q.tank_level_before_cm), "niveau_apres_cm": _f(q.tank_level_after_cm),
        "compteur_avant_h": _f(q.generator_hourmeter_before_h), "compteur_apres_h": _f(q.generator_hourmeter_after_h),
        "technicien": q.technician_name, "valideur": q.validator_name, "cloture_par": q.closer_name, "commentaire": q.comment,
        "nb_preuves": q.proof_count, "preuves": q.proof_urls_or_ids[:10], "fournisseur": q.supplier_name,
        "bon_livraison": q.delivery_note_number, "camion": q.vehicle_or_truck_reference, "nb_operations": q.operations_count,
        "rapproche_par": getattr(q.reconciled_by, "username", None), "rapproche_le": q.reconciled_at,
        "motif_rapprochement": q.reconciliation_reason, "element_rapprochement": q.reconciliation_evidence,
        "synchronise_le": q.synced_at,
        # Ponction : site_id principal = destinataire, « Site source » = source ; volume = quantité approuvée
        "transfer_id": q.transfer_id, "statut_transfert": q.transfer_status,
        "site_source": q.ponction_source_site_resolved or q.ponction_source_site_id,
        "site_source_connu": q.ponction_source_site_resolved is not None,
        "site_destinataire": (q.site_id_resolved or q.site_id) if q.type_family == "PONCTION" else None,
        "niveau_source_avant_l": _f(q.source_level_before_l), "niveau_source_apres_l": _f(q.source_level_after_l),
        "niveau_source_avant_cm": _f(q.source_level_before_cm), "niveau_source_apres_cm": _f(q.source_level_after_cm),
        "variation_source_l": _f(q.source_variation_l), "ecart_controle_l": _f(q.control_gap_l),
        "impact_source_l": -_f(q.approved_quantity_l) if q.transfer_status == "COMPTABILISE" and q.approved_quantity_l else None,
        "impact_destinataire_l": _f(q.approved_quantity_l) if q.transfer_status == "COMPTABILISE" else None,
        "bon_transfert": q.transfer_note, "alerte_fuel_manager": q.fuel_manager_alert,
        "fm_traite_par": getattr(q.fuel_manager_reviewed_by, "username", None), "fm_traite_le": q.fuel_manager_reviewed_at,
        "fm_commentaire": q.fuel_manager_comment,
        # Intégration eGrid sur données minimales + qualité (non bloquante)
        "statut_integration": q.integration_status, "cause_non_integration": q.non_integration_cause,
        "cause_non_integration_libelle": CAUSE_LABEL.get(q.non_integration_cause or ""),
        "qualite": q.quality_status, "qualite_manquant": q.quality_missing,
        "date_comptable": q.accounting_at, "date_source": q.date_source_used,
        "quantite_integree_l": _f(q.integrated_quantity_l),
        **_corrections(q),
    }


# Vue « Suivi refueling » (22/12/2026, décision utilisateur : AFFICHAGE SEULEMENT). Champs que l'Energy Desk peut corriger,
# clé de l'API → (champ de FuelEnocCorrection, champ ENOC d'origine, type, réservé aux Ponctions). Aucun calcul ne lit ces
# corrections ; la copie ENOC n'est jamais modifiée.
CORRIGEABLES = {
    "niveau_avant_l": ("tank_level_before_l", "tank_level_before_l", "litres", False),
    "niveau_apres_l": ("tank_level_after_l", "tank_level_after_l", "litres", False),
    "niveau_avant_cm": ("tank_level_before_cm", "tank_level_before_cm", "cm", False),
    "niveau_apres_cm": ("tank_level_after_cm", "tank_level_after_cm", "cm", False),
    "quantite_reelle_l": ("actual_quantity_l", "actual_quantity_l", "litres", False),
    "compteur_avant_h": ("generator_hourmeter_before_h", "generator_hourmeter_before_h", "heures", False),
    "compteur_apres_h": ("generator_hourmeter_after_h", "generator_hourmeter_after_h", "heures", False),
    "niveau_source_avant_l": ("source_level_before_l", "source_level_before_l", "litres", True),
    "niveau_source_apres_l": ("source_level_after_l", "source_level_after_l", "litres", True),
    "niveau_source_avant_cm": ("source_level_before_cm", "source_level_before_cm", "cm", True),
    "niveau_source_apres_cm": ("source_level_after_cm", "source_level_after_cm", "cm", True),
    "site_source": ("ponction_source_site_id", "ponction_source_site_id", "site", True),
    "ticket_fms": ("fms_ticket", None, "texte", False),
    "explication": ("explication", None, "texte", False),
}


def _valeur_api(v):
    from decimal import Decimal
    return float(v) if isinstance(v, Decimal) else v


def _corrections(q) -> dict:
    """Corrections de suivi du ticket : {clé: valeur corrigée} (seulement les champs corrigés), auteur et date."""
    from django.core.exceptions import ObjectDoesNotExist
    try:
        c = q.correction_suivi
    except ObjectDoesNotExist:
        return {"corrections": {}, "corrige_par": None, "corrige_le": None}
    vals = {k: _valeur_api(getattr(c, champ)) for k, (champ, _, _, _) in CORRIGEABLES.items() if getattr(c, champ) not in (None, "")}
    return {"corrections": vals, "corrige_par": getattr(c.updated_by, "username", None) if vals else None,
            "corrige_le": c.updated_at if vals else None}


def _date(v):
    try:
        return datetime.strptime(v, "%Y-%m-%d").date() if v else None
    except ValueError:
        return None


def filtered(params):
    from fuel_tracking.models import FuelEnocQualifiedMovement as M

    qs = M.objects.select_related("reconciled_by", "fuel_manager_reviewed_by", "correction_suivi__updated_by")
    p = params
    if p.get("type_brut"):
        v = p["type_brut"]
        qs = qs.filter(Q(type_family=v) | Q(raw_movement_type__iexact=v))
    if p.get("statut_enoc"):
        v = p["statut_enoc"]
        qs = qs.filter(raw_status__isnull=True) if v == "(aucun)" else qs.filter(raw_status__iexact=v)
    if p.get("qualification"):
        v = p["qualification"]
        qs = qs.filter(Q(business_classification=v) | Q(execution_state=v))
    if p.get("impact") in ("OUI", "NON"):
        qs = qs.filter(stock_impact=p["impact"] == "OUI")
    if p.get("preuve") == "AVEC":
        qs = qs.filter(proof_count__gt=0)
    elif p.get("preuve") == "SANS":
        qs = qs.filter(proof_count=0)
    ponction = p.get("ponction")
    if ponction:
        qs = qs.filter(type_family="PONCTION")
        if ponction == "avec_ecart":
            qs = qs.filter(fuel_manager_alert__in=["EN_ATTENTE", "TRAITEE"])
        elif ponction == "a_completer":
            qs = qs.filter(transfer_status="TRANSFERT_A_COMPLETER")
        elif ponction == "comptabilisees":
            qs = qs.filter(transfer_status="COMPTABILISE")
        elif ponction == "attente_fm":
            qs = qs.filter(fuel_manager_alert="EN_ATTENTE")
    if p.get("a_rapprocher") in ("1", "true"):
        qs = qs.filter(integration_status="INTEGRE", reconciliation_status="A_RAPPROCHER")
    if p.get("integration"):
        qs = qs.filter(integration_status=p["integration"])
    if p.get("qualite"):
        qs = qs.filter(quality_status=p["qualite"])
    if p.get("cause"):
        qs = qs.filter(non_integration_cause=p["cause"])
    if p.get("anomalie"):
        code = p["anomalie"]
        ids = [x.pk for x in qs.only("id", "alerts") if (any(a.get("code") == code for a in (x.alerts or [])) if code != "1" else bool(x.alerts))]
        qs = qs.filter(pk__in=ids)
    d1, d2 = _date(p.get("date_debut")), _date(p.get("date_fin"))
    if d1:
        qs = qs.filter(Q(actual_operation_at__date__gte=d1) | Q(actual_operation_at__isnull=True, requested_at__date__gte=d1))
    if d2:
        qs = qs.filter(Q(actual_operation_at__date__lte=d2) | Q(actual_operation_at__isnull=True, requested_at__date__lte=d2))
    if p.get("pays"):
        qs = qs.filter(country__iexact=p["pays"])
    if p.get("zone"):
        qs = qs.filter(zone__iexact=p["zone"])
    if p.get("site"):
        s = p["site"].strip()
        qs = qs.filter(Q(site_id_resolved__icontains=s) | Q(site_id__icontains=s) | Q(site_name__icontains=s) | Q(enoc_reference__icontains=s))
    return qs


FACETS_TTL_S = 5 * 60


def enoc_facets() -> dict:
    """Listes des filtres de l'écran ENOC (valeurs distinctes de toute la table). 14/12/2026 : DISTINCT en base au lieu de
    rapatrier chaque colonne entière à chaque page, et résultat en cache 5 min (codes d'alerte lus dans le JSON)."""
    from django.core.cache import cache

    from fuel_tracking.models import FuelEnocQualifiedMovement as M

    key = "fuel_tracking:enoc:facettes:v1"
    try:
        cached = cache.get(key)
    except Exception:
        cached = None
    if cached is not None:
        return cached

    def distinct(field):
        return sorted(v for v in M.objects.order_by().values_list(field, flat=True).distinct() if v)

    facets = {
        "types_bruts": distinct("raw_movement_type"),
        "statuts_enoc": distinct("raw_status"),
        "qualifications": [{"key": k, "label": lbl} for k, lbl in M.ExecutionState.choices],
        "classifications": distinct("business_classification"),
        "anomalies": sorted({a.get("code") for al in M.objects.exclude(alerts=[]).exclude(alerts__isnull=True)
                             .values_list("alerts", flat=True) for a in (al or []) if a.get("code")}),
        "zones": distinct("zone"),
        "pays": distinct("country"),
        "integrations": [{"key": k, "label": lbl} for k, lbl in M.IntegrationStatus.choices],
        "qualites": distinct("quality_status"),
        "causes": [{"key": k, "label": CAUSE_LABEL[k]} for k in CAUSE_LABEL
                   if M.objects.filter(non_integration_cause=k).exists()],
    }
    try:
        cache.set(key, facets, FACETS_TTL_S)
    except Exception:
        pass
    return facets


class EnocMovementListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.models import FuelEnocQualifiedMovement as M
        from fuel_tracking.views_stock import _page, _pagination

        qs = filtered(request.query_params)
        totals = {}
        for key, (label, cond) in TOTALS.items():
            sub = qs.filter(cond)
            field = "approved_quantity_l" if key.startswith("transferts") else "actual_quantity_l"  # Ponction : volume approuvé
            agg = sub.aggregate(s=Sum(field))
            totals[key] = {"label": label, "count": sub.count(), "quantite_reelle_l": _f(agg["s"]),
                           "sans_quantite": sub.filter(**{f"{field}__isnull": True}).count(),
                           "base": "quantité approuvée" if field == "approved_quantity_l" else "quantité réelle"}
        page, limit = _page(request, default=25, maximum=100)
        total = qs.count()
        start = (page - 1) * limit
        data = [row(q) for q in qs.order_by("-actual_operation_at", "-requested_at", "-id")[start:start + limit]]
        facets = enoc_facets()
        return Response({"data": data, "pagination": _pagination(page, limit, total), "totaux": totals, "facettes": facets,
                         "can_validate": _peut_valider(request.user),
                         "regles": [
                             "Truck validé : intégré si site identifié, quantité réellement introduite > 0 L et date réelle.",
                             "Carte Total validée : intégrée si site identifié, quantité déclarée > 0 L et date (réelle, sinon validation).",
                             "Ponction validée : intégrée si site source, site destinataire, quantité approuvée > 0 L et date de validation ; "
                             "−approuvé au site source, +approuvé au site de la demande, transfer_id commun, somme = 0.",
                             "Niveaux, photo, bon et compteur ne bloquent pas : ils donnent le niveau de qualité (COMPLET, NIVEAUX_MANQUANTS, "
                             "PREUVE_MANQUANTE, CONTROLE_PARTIEL, ECART_NIVEAU).",
                             "Date comptable : date réelle, sinon date de validation, sinon aucune (non intégrable dans un bilan).",
                             "Une valeur absente reste vide (jamais 0) ; rien n'est inventé.",
                         ]})


class EnocMovementDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk: int):
        from fuel_tracking.models import FuelEnocQualifiedMovement as M, FuelRegistryCorrection
        from fuel_tracking.services.enoc_canonical import reconciliation_context

        q = M.objects.select_related("enoc_movement", "reconciled_by", "fuel_manager_reviewed_by").filter(pk=pk).first()
        if q is None:
            return Response({"detail": "Mouvement introuvable."}, status=404)
        raw = q.enoc_movement.raw_payload or {}
        hist = [{"date": c.created_at, "action": c.action, "champ": c.field, "ancien": c.old_value, "nouveau": c.new_value,
                 "motif": c.reason, "auteur": c.author.username if c.author_id else c.author_label}
                for c in FuelRegistryCorrection.objects.filter(entity="ENOC_MOVEMENT", entity_id=q.pk).select_related("author")[:50]]
        return Response({**row(q), "sources_champs": q.field_sources, "contexte_rapprochement": reconciliation_context(q),
                         "brut": {"demande": raw.get("request"), "operation": raw.get("operation"),
                                  "operations": raw.get("operations")}, "historique": hist,
                         "can_validate": _peut_valider(request.user)})


class EnocMovementReconcileView(APIView):
    permission_classes = [IsCphValidator]
    parser_classes = [JSONParser]

    def post(self, request, pk: int):
        from fuel_tracking.models import FuelEnocQualifiedMovement as M
        from fuel_tracking.services.enoc_canonical import ReconciliationError, reconcile
        from fuel_tracking.services.stock_enoc import sync_enoc_to_registry

        q = M.objects.select_related("enoc_movement").filter(pk=pk).first()
        if q is None:
            return Response({"detail": "Mouvement introuvable."}, status=404)
        try:
            reconcile(q, request.user, str(request.data.get("decision") or ""), str(request.data.get("reason") or ""),
                      request.data.get("evidence"))
        except ReconciliationError as e:
            return Response({"detail": str(e)}, status=400)
        sync_enoc_to_registry(only_ids=[q.enoc_movement_id])  # le registre reflète immédiatement l'éligibilité (tracé)
        q.refresh_from_db()
        return Response(row(q))


class EnocMovementCorrectionView(APIView):
    """POST stock/enoc/mouvements/<id>/corriger/ {champ, valeur, motif} — correction de SUIVI (vue Suivi refueling).
    Affichage seulement : rien n'est renvoyé dans ENOC, aucun calcul ne la lit. valeur vide / null = retour à la valeur ENOC.
    Motif obligatoire ; chaque changement est tracé (ancienne valeur affichée → nouvelle, auteur, date)."""

    permission_classes = [IsCphValidator]
    parser_classes = [JSONParser]

    def post(self, request, pk: int):
        from decimal import Decimal, InvalidOperation

        from django.db import transaction

        from fuel_tracking.models import FuelEnocCorrection, FuelEnocQualifiedMovement as M, FuelRegistryCorrection

        q = M.objects.select_related("correction_suivi__updated_by").filter(pk=pk).first()
        if q is None:
            return Response({"detail": "Mouvement introuvable."}, status=404)
        cle = str(request.data.get("champ") or "")
        if cle not in CORRIGEABLES:
            return Response({"detail": "Ce champ ne peut pas être corrigé."}, status=400)
        champ, origine, genre, ponction_seule = CORRIGEABLES[cle]
        if ponction_seule and q.type_family != "PONCTION":
            return Response({"detail": "Ce champ ne concerne que les Ponctions."}, status=400)
        motif = str(request.data.get("motif") or "").strip()
        if not motif:
            return Response({"detail": "Le motif est obligatoire."}, status=400)
        brut = request.data.get("valeur")
        brut = None if brut is None else str(brut).strip()
        valeur = None
        if brut:
            if genre in ("litres", "cm", "heures"):
                try:
                    valeur = Decimal(brut.replace(" ", "").replace("\u202f", "").replace(",", "."))
                except InvalidOperation:
                    return Response({"detail": "Saisir un nombre."}, status=400)
                if not valeur.is_finite() or valeur < 0:
                    return Response({"detail": "Saisir un nombre positif ou nul."}, status=400)
            elif genre == "site":
                valeur = brut.upper()[:64]
            else:
                valeur = brut[:64] if cle == "ticket_fms" else brut
        with transaction.atomic():
            c, _ = FuelEnocCorrection.objects.select_for_update().get_or_create(movement=q)
            avant = getattr(c, champ)
            if avant in (None, "") and origine:
                avant = getattr(q, origine)
            setattr(c, champ, valeur)
            c.updated_by = request.user
            c.save()
            apres = valeur if valeur is not None else (getattr(q, origine) if origine else None)
            FuelRegistryCorrection.objects.create(
                entity="ENOC_MOVEMENT", entity_id=q.pk, site_id=q.site_id_resolved or q.site_id, action="CORRECT",
                field=f"suivi:{cle}", old_value=None if avant in (None, "") else str(avant),
                new_value=None if apres in (None, "") else str(apres), reason=motif, author=request.user)
        q = M.objects.select_related("reconciled_by", "fuel_manager_reviewed_by", "correction_suivi__updated_by").get(pk=pk)
        return Response(row(q))


class StockSiteBalanceView(APIView):
    """GET stock/registre/<site>/bilan/?debut=YYYY-MM-DD&fin=YYYY-MM-DD — bilan stock réel (NULL si composante inconnue)."""

    permission_classes = [IsAuthenticated]

    def get(self, request, site_id: str):
        from datetime import timedelta

        from django.utils import timezone

        from fuel_tracking.services.stock_balance import site_balance
        from fuel_tracking.services.stock_registry import SiteResolver

        sid = SiteResolver().resolve(site_id)
        if sid is None:
            return Response({"detail": "Site inconnu."}, status=404)
        end = _date(request.query_params.get("fin")) or timezone.localdate()
        start = _date(request.query_params.get("debut")) or (end - timedelta(days=30))
        if start > end:
            return Response({"detail": "La date de début est postérieure à la date de fin."}, status=400)
        return Response(site_balance(sid, start, end))

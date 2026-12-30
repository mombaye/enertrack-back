# ─────────────────────────────────────────────────────────────────────────────
# estimation/views.py
# ─────────────────────────────────────────────────────────────────────────────

from billing.params import int_param
from rest_framework import viewsets, mixins, status
from enertrack_backend.pagination import PageSizePagination
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from django.db.models import DecimalField, ExpressionWrapper, F, Q, Value
from django.utils import timezone
from rest_framework.views import APIView
from .models import EstimationBatch, EstimationResult, ExternalEstimationUpload
from .serializers import EstimationBatchSerializer, EstimationResultSerializer
from .tasks import ACTIFS, arreter_batch, est_bloque, launch_estimation_batch
from rest_framework.parsers import MultiPartParser
import logging

logger = logging.getLogger(__name__)


def _lot_actif_en_cours(exclure_id=None):
    """Lot « En attente » / « En cours » qui avance réellement (les lots bloqués ne comptent pas)."""
    for b in EstimationBatch.objects.filter(status__in=ACTIFS).exclude(pk=exclure_id):
        if not est_bloque(b):
            return b
    return None


class LotVerrouille(Exception):
    """Provision validée ou transmise : le lot ne se recalcule plus (A7)."""


def _reset_and_launch(year: int, month: int, user):
    """(Re)lance l'estimation programme d'un mois. Retourne (batch, created, already_running).

    14/12/2026 : un seul lot calculé à la fois (≈ 1 900 tâches par lot) ; un lot bloqué (sans activité depuis
    45 min) est arrêté puis relancé au lieu de refuser la relance indéfiniment.
    """
    user = user if user and user.is_authenticated else None
    existant = EstimationBatch.objects.filter(year=year, month=month).first()
    if existant and existant.verrouille:
        raise LotVerrouille(f"La provision {existant.label} est validée par le Grid Manager : rouvrez-la avant de la recalculer.")
    autre = _lot_actif_en_cours(exclure_id=existant.pk if existant else None)
    if autre:
        return autre, False, True
    batch, created = EstimationBatch.objects.get_or_create(
        year=year, month=month,
        defaults={"created_by": user, "status": EstimationBatch.Status.PENDING},
    )
    if not created:
        if batch.status in ACTIFS:
            if not est_bloque(batch):
                return batch, False, True
            arreter_batch(batch, "bloqué, relancé depuis la page")
        from .services.validation import reinitialiser_pour_recalcul
        reinitialiser_pour_recalcul(batch, user)
        batch.results.all().delete()
        batch.status      = EstimationBatch.Status.PENDING
        batch.finished_at = None
        batch.celery_task_id = None
        batch.total = 0
        batch.count_acm = 0
        batch.count_grid = 0
        batch.count_senelec = 0
        batch.count_target = 0
        batch.count_theorique = 0
        batch.count_histo = 0
        batch.count_nc = 0
        batch.count_hors_scope = 0
        batch.s_brut, batch.s_periode, batch.s_hors_bornes = None, "", False
        batch.s_valide_par = batch.s_valide_le = None
        batch.rapport, batch.lance_auto, batch.alerte_envoyee_le = {}, False, None
        batch.created_by = user
        batch.save()

    task = launch_estimation_batch.delay(batch.id)
    batch.celery_task_id = task.id
    batch.save(update_fields=["celery_task_id"])
    return batch, created, False


def _parse_provisions_file(file_bytes: bytes):
    """
    Lit un fichier Provisions (Feuil1 : site_ID | Site_Name | Conso_Kwh | Montant | Source | Mois).
    Retourne ({(year, month): [row, ...]}, total_parsed, skipped_invalid_dates).
    Lève ValueError si le fichier est illisible.
    """
    import io
    import openpyxl
    from collections import defaultdict
    from datetime import datetime
    from decimal import Decimal, InvalidOperation

    try:
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    except Exception as e:
        raise ValueError(f"Impossible de lire le fichier : {e}") from e

    ws = wb["Feuil1"] if "Feuil1" in wb.sheetnames else wb.worksheets[0]
    by_month: dict[tuple, list] = defaultdict(list)
    skipped_date = 0
    total_parsed = 0

    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row or not row[0]:
            continue
        row = tuple(row) + (None,) * (6 - len(row))
        date_raw = row[5]
        if date_raw is None:
            skipped_date += 1
            continue
        if hasattr(date_raw, "year"):
            year, month = date_raw.year, date_raw.month
        else:
            try:
                dt = datetime.strptime(str(date_raw)[:7], "%Y-%m")
                year, month = dt.year, dt.month
            except ValueError:
                skipped_date += 1
                continue

        try:
            conso   = Decimal(str(row[2])) if row[2] is not None else None
            montant = Decimal(str(row[3])) if row[3] is not None else None
        except (InvalidOperation, ValueError):
            conso = montant = None

        by_month[(year, month)].append({
            "site_id_raw":   str(row[0]).strip(),
            "site_name_raw": str(row[1]).strip() if row[1] else "",
            "conso":         conso,
            "montant":       montant,
            "source_raw":    str(row[4]).strip() if row[4] else "",
        })
        total_parsed += 1

    wb.close()
    return by_month, total_parsed, skipped_date


def _store_external(by_month: dict, user) -> tuple[int, list[str], int]:
    """
    Remplace atomiquement les ExternalEstimationUpload de chaque (year, month) du fichier.
    Retourne (lignes importées, périodes "YYYY-MM", lignes dont le site est inconnu).
    """
    from django.db import transaction
    from core.models import Site

    site_map = {s.site_id: s for s in Site.objects.only("id", "site_id")}
    imported = 0
    unknown_sites = 0
    periods = []

    with transaction.atomic():
        for (year, month), rows in sorted(by_month.items()):
            ExternalEstimationUpload.objects.filter(year=year, month=month).delete()
            objs = []
            seen_site_pks = set()
            for item in rows:
                site = site_map.get(item["site_id_raw"])
                if site is None:
                    unknown_sites += 1
                elif site.pk in seen_site_pks:
                    continue
                else:
                    seen_site_pks.add(site.pk)
                objs.append(ExternalEstimationUpload(
                    year=year,
                    month=month,
                    site=site,
                    site_id_raw=item["site_id_raw"],
                    site_name_raw=item["site_name_raw"],
                    conso_kwh=item["conso"],
                    montant=item["montant"],
                    source_raw=item["source_raw"],
                    uploaded_by=user,
                ))
            ExternalEstimationUpload.objects.bulk_create(objs, batch_size=1000)
            imported += len(objs)
            periods.append(f"{year}-{month:02d}")

    return imported, periods, unknown_sites


class EstimationBatchViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """
    list   GET  /estimation/batches/
    detail GET  /estimation/batches/{id}/
    delete DELETE /estimation/batches/{id}/   (lots « Échoué » seulement, avec leurs résultats)
    launch POST /estimation/batches/launch/
    status GET  /estimation/batches/{id}/status/
    """
    pagination_class = PageSizePagination
    serializer_class   = EstimationBatchSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = EstimationBatch.objects.all().order_by("-year", "-month")
        year  = self.request.query_params.get("year")
        month = self.request.query_params.get("month")
        if year:  qs = qs.filter(year=int_param(year, "year"))
        if month: qs = qs.filter(month=int_param(month, "month"))
        return qs

    @action(detail=False, methods=["post"], url_path="launch")
    def launch(self, request):
        year  = request.data.get("year")
        month = request.data.get("month")

        if not year or not month:
            return Response(
                {"detail": "year et month sont requis."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            year, month = int(year), int(month)
        except (ValueError, TypeError):
            return Response(
                {"detail": "year et month doivent être des entiers."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            batch, created, already_running = _reset_and_launch(year, month, request.user)
        except LotVerrouille as e:
            return Response({"detail": str(e)}, status=status.HTTP_409_CONFLICT)
        if already_running:
            meme_mois = (batch.year, batch.month) == (year, month)
            return Response(
                {"detail": "Une estimation est déjà en cours pour ce mois." if meme_mois else
                           f"Une estimation est déjà en cours ({batch.label}) : attendez sa fin ou arrêtez-la.",
                 "batch_id": batch.id},
                status=status.HTTP_409_CONFLICT,
            )

        return Response(
            {
                "batch_id":       batch.id,
                "celery_task_id": batch.celery_task_id,
                "status":         batch.status,
                "label":          batch.label,
                "detail":         "Estimation lancée." if created else "Estimation re-lancée.",
            },
            status=status.HTTP_202_ACCEPTED,
        )

    def destroy(self, request, *args, **kwargs):
        """14/12/2026 : seul un lot « Échoué » se supprime (un lot terminé alimente les provisions)."""
        batch = self.get_object()
        if batch.status != EstimationBatch.Status.FAILED:
            return Response({"detail": "Seul un lot « Échoué » peut être supprimé. Arrêtez-le d'abord s'il est en cours."},
                            status=status.HTTP_409_CONFLICT)
        label, n = batch.label, batch.results.count()
        batch.delete()                                              # résultats supprimés en cascade
        logger.warning("[estimation] lot %s supprimé (%d résultats) par %s", label, n,
                       getattr(request.user, "email", None) or "un utilisateur")
        return Response({"detail": f"Lot {label} supprimé ({n} résultats).", "label": label},
                        status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="arreter")
    def arreter(self, request, pk=None):
        """Arrête un lot « En attente » / « En cours » : il passe « Échoué » et peut être relancé."""
        batch = self.get_object()
        if batch.status not in ACTIFS:
            return Response({"detail": "Ce lot n'est pas en cours."}, status=status.HTTP_409_CONFLICT)
        user = request.user if request.user and request.user.is_authenticated else None
        arreter_batch(batch, f"arrêté par {getattr(user, 'email', None) or 'un utilisateur'}")
        batch.refresh_from_db()
        return Response({"batch_id": batch.id, "label": batch.label, "status": batch.status,
                         "detail": f"Estimation {batch.label} arrêtée."})

    @action(methods=["get"], detail=True, url_path="status")
    def batch_status(self, request, pk=None):
        batch = self.get_object()
        return Response({
            "batch_id":     batch.id,
            "label":        batch.label,
            "status":       batch.status,
            "bloque":       est_bloque(batch),
            "created_at":   batch.created_at,
            "finished_at":  batch.finished_at,
           "counters": {
                "total": batch.total,
                "count_acm": batch.count_acm,
                "count_grid": batch.count_grid,
                "count_senelec": batch.count_senelec,
                "count_target": batch.count_target,
                "count_theorique": batch.count_theorique,
                "count_histo": batch.count_histo,
                "count_nc": batch.count_nc,
                "count_hors_scope": batch.count_hors_scope,
            },
            "repartition_etapes": batch.repartition_etapes,
            "calibrage": {
                "k": batch.k_reseau, "k_nb_sites": batch.k_nb_sites, "k_origine": batch.k_origine,
                "s": batch.s_saison, "s_nb_sites": batch.s_nb_sites, "s_origine": batch.s_origine,
                "version_algo": batch.version_algo, "version_moteur": batch.version_moteur,
                "fms_erreur": batch.fms_erreur,
            },
        })


    @action(detail=True, methods=["post"], url_path="valider-s")
    def valider_s(self, request, pk=None):
        """A3 : un S brut hors [0,90 ; 1,10] est validé par l'Energy Desk (rôle ESCO NRJ Desk) ou un admin."""
        batch = self.get_object()
        u = request.user
        if not (getattr(u, "role", "") == "admin" or u.is_superuser or getattr(u, "role_esco", "") in ("NRJ_DESK", "ADMIN")):
            return Response({"detail": "Validation réservée à l'Energy Desk (NRJ Desk) ou à un administrateur."},
                            status=status.HTTP_403_FORBIDDEN)
        if not batch.s_hors_bornes:
            return Response({"detail": "Le coefficient S de ce lot est dans ses bornes : rien à valider."},
                            status=status.HTTP_409_CONFLICT)
        if batch.s_valide_le:
            return Response({"detail": "Coefficient S déjà validé."}, status=status.HTTP_409_CONFLICT)
        batch.s_valide_par, batch.s_valide_le = u, timezone.now()
        rapport = dict(batch.rapport or {})
        rapport.setdefault("s", {})["valide"] = True
        batch.rapport = rapport
        if batch.statut_provision == EstimationBatch.Provision.A_VALIDER:
            batch.statut_provision = EstimationBatch.Provision.CALCULE
        batch.save(update_fields=["s_valide_par", "s_valide_le", "rapport", "statut_provision"])
        return Response(EstimationBatchSerializer(batch).data)

    @action(methods=["get"], detail=True, url_path="controle")
    def controle(self, request, pk=None):
        """ES-11 / C25 : provision du mois face aux factures certifiées attribuées au mois."""
        from .services.controle import controle_a_posteriori
        return Response(controle_a_posteriori(self.get_object()))

    @action(methods=["get"], detail=True, url_path="nouveau-calcul")
    def nouveau_calcul(self, request, pk=None):
        """Nouveau calcul (v1.2) à côté de l'estimation en vigueur, face aux factures certifiées. Lecture seule."""
        from .services.nouveau_calcul import comparaison
        batch = self.get_object()
        if batch.status != EstimationBatch.Status.DONE:
            return Response({"detail": "Le lot n'est pas terminé."}, status=status.HTTP_409_CONFLICT)
        return Response(comparaison(batch))

    @action(methods=["get"], detail=True, url_path="sources")
    def sources(self, request, pk=None):
        """Par source (ACM, Grid, historique, cible, théorique) : sites qui ont la donnée, sites estimés avec. Lecture seule."""
        from .services.cibles import sources_lot
        return Response(sources_lot(self.get_object()))

    @action(methods=["get", "post"], detail=True, url_path="sans-source")
    def sans_source(self, request, pk=None):
        """GET : sites « Aucune source disponible » et résultat du dernier calcul. POST : lance leur calcul (tâche de fond)."""
        from .services import sans_source as S
        from .tasks import calculer_sans_source
        batch = self.get_object()
        if request.method == "GET":
            return Response(S.etat(batch))
        try:
            batch = S.demander(batch.pk, request.user)
        except S.Refus as e:
            return Response({"detail": str(e)}, status=status.HTTP_409_CONFLICT)
        calculer_sans_source.delay(batch.pk, request.user.pk)
        return Response(S.etat(batch), status=status.HTTP_202_ACCEPTED)

    @action(methods=["get"], detail=False, url_path="justesse")
    def justesse(self, request):
        """Calcul en vigueur et nouveau calcul face aux factures certifiées, mois par mois. Lecture seule."""
        from .services.nouveau_calcul import justesse_par_mois
        return Response(justesse_par_mois())

    @action(methods=["get"], detail=False, url_path="factures-m1")
    def factures_m1(self, request):
        """?year=&month= : sites du périmètre qui ont, ou non, leur facture du mois précédent (à lire avant de lancer)."""
        from .services.nouveau_calcul import factures_m1
        from .tasks import perimetre_batch
        try:
            year, month = int(request.query_params["year"]), int(request.query_params["month"])
            if not (1 <= month <= 12 and 2020 <= year <= 2100):
                raise ValueError
        except (KeyError, ValueError):
            return Response({"detail": "Paramètres year et month requis."}, status=status.HTTP_400_BAD_REQUEST)
        return Response(factures_m1(perimetre_batch(year, month)["sites"], year, month))

    # ── A7 : fiabilité et circuit de validation du Grid Manager ──────────────
    def _circuit(self, action_, *args):
        from .services import validation as V
        try:
            batch = action_(*args)
        except V.CircuitErreur as e:
            return Response({"detail": str(e)}, status=e.statut)
        return Response(V.etat(batch, self.request.user))

    @action(methods=["get"], detail=True, url_path="fiabilite")
    def fiabilite(self, request, pk=None):
        """Indice, classes, fourchette prudente, calibration sur les factures certifiées, suivi mois par mois."""
        from .services import fiabilite as F
        batch = self.get_object()
        if batch.status != EstimationBatch.Status.DONE:
            return Response({"detail": "Le lot n'est pas terminé."}, status=status.HTTP_409_CONFLICT)
        return Response({"batch_id": batch.id, "label": batch.label, **F.synthese(batch), "suivi": F.suivi_mensuel(batch)})

    @action(methods=["get"], detail=True, url_path="validation")
    def validation(self, request, pk=None):
        """Statut du circuit, totaux, garde-fous, journal du lot."""
        from .services import validation as V
        batch = self.get_object()
        if batch.status != EstimationBatch.Status.DONE:
            return Response({"detail": "Le lot n'est pas terminé."}, status=status.HTTP_409_CONFLICT)
        return Response(V.etat(batch, request.user))

    @action(methods=["post"], detail=True, url_path="statut")
    def statut(self, request, pk=None):
        """{action: OUVRIR_REVUE | VALIDER | ROUVRIR | TRANSMETTRE, commentaire}"""
        from .services import validation as V
        return self._circuit(V.changer_statut, self.get_object().pk, request.user, str(request.data.get("action") or ""),
                             str(request.data.get("commentaire") or ""))

    @action(methods=["post"], detail=True, url_path="derogation")
    def derogation(self, request, pk=None):
        """{code: HORS_NORME | SITES_ABSENTS, motif} : lève un garde-fou bloquant, avec trace."""
        from .services import validation as V
        return self._circuit(V.lever_garde_fou, self.get_object().pk, request.user, str(request.data.get("code") or ""),
                             str(request.data.get("motif") or ""))

    @action(methods=["get"], detail=True, url_path="sites-absents")
    def sites_absents(self, request, pk=None):
        from .services import validation as V
        return Response({"sites": V.sites_absents(self.get_object())})

    @action(methods=["get"], detail=True, url_path="export-provision")
    def export_provision(self, request, pk=None):
        """Excel : provision par site, composantes, fiabilité, décisions du Grid Manager, journal."""
        from django.http import HttpResponse
        from .services import validation as V
        batch = self.get_object()
        rep = HttpResponse(V.export_excel(batch),
                           content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        rep["Content-Disposition"] = f'attachment; filename="provision_grid_{batch.label}.xlsx"'
        return rep


class EstimationResultViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """
    list   GET /estimation/results/
    detail GET /estimation/results/{id}/

    Filtres : ?batch= ?source= ?site= ?fiabilite_grid= ?etape= ?confiance= ?indicateur=
    """
    pagination_class = PageSizePagination
    serializer_class   = EstimationResultSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = EstimationResult.objects.select_related("batch", "site", "decision_auteur").order_by("-computed_at")

        batch          = self.request.query_params.get("batch")
        source         = self.request.query_params.get("source")
        site           = self.request.query_params.get("site")
        fiabilite_grid = self.request.query_params.get("fiabilite_grid")
        year           = self.request.query_params.get("year")
        month          = self.request.query_params.get("month")

        if batch:          qs = qs.filter(batch_id=batch)
        if source:         qs = qs.filter(source_utilisee=source.upper())
        if site:           qs = qs.filter(site__site_id=site)
        if fiabilite_grid: qs = qs.filter(fiabilite_grid=fiabilite_grid.upper())
        if year:           qs = qs.filter(batch__year=int_param(year, "year"))
        if month:          qs = qs.filter(batch__month=int_param(month, "month"))
        etape      = self.request.query_params.get("etape")
        confiance  = self.request.query_params.get("confiance")
        indicateur = self.request.query_params.get("indicateur")
        if etape:          qs = qs.filter(etape=etape)
        if confiance:      qs = qs.filter(confiance=confiance.upper())
        if indicateur:     qs = qs.filter(indicateurs__contains=[indicateur.upper()])

        # A7 : filtres de la revue du Grid Manager
        q = self.request.query_params
        if q.get("classe"):       qs = qs.filter(classe_fiabilite__in=q["classe"].upper().split(","))
        if q.get("decision"):
            qs = qs.filter(decision_gm="" if q["decision"].upper() == "AUCUNE" else q["decision"].upper())
        if q.get("motif"):        qs = qs.filter(motifs_fiabilite__contains=[[q["motif"].upper()]])
        if q.get("sans_montant") == "1":
            qs = qs.filter(montant_estime__isnull=True, montant_valide__isnull=True).exclude(etape="0")
        if q.get("recherche"):
            qs = qs.filter(Q(site__site_id__icontains=q["recherche"]) | Q(site__name__icontains=q["recherche"]))
        if q.get("tri") == "risque":                      # montant à risque = montant × (1 − score / 100)
            qs = qs.exclude(etape="0").annotate(_risque=ExpressionWrapper(
                F("montant_estime") * (Value(100) - F("score_fiabilite")), output_field=DecimalField(max_digits=24, decimal_places=3))
            ).order_by(F("_risque").desc(nulls_first=True), "id")

        return qs

    @action(methods=["post"], detail=True, url_path="decision")
    def decision(self, request, pk=None):
        """A7 : {decision: VALIDE | AJUSTE | REVUE_TERRAIN, kwh, montant, commentaire}"""
        from .services import validation as V
        d = request.data
        try:
            r = V.decider(self.get_object(), request.user, str(d.get("decision") or ""), d.get("kwh"), d.get("montant"),
                          str(d.get("commentaire") or ""))
        except V.CircuitErreur as e:
            return Response({"detail": str(e)}, status=e.statut)
        return Response(EstimationResultSerializer(r).data)

    @action(methods=["get"], detail=True, url_path="journal")
    def journal(self, request, pk=None):
        from .services import validation as V
        r = self.get_object()
        return Response({"journal": [V.ligne_journal(j) for j in r.batch.journal.filter(site=r.site)[:50]]})


 
class EstimationHistoryImportView(APIView):
    """
    POST /estimation/history/import/
    Fichier Provisions_GRID_Conso.xlsx (Feuil1 : site_ID | Site_Name | Conso_Kwh | Montant | Source | Mois).

    1. Les valeurs du fichier sont enregistrées comme estimation de référence
       (ExternalEstimationUpload) pour chaque mois trouvé — elles n'écrasent plus
       les résultats calculés par le programme.
    2. L'estimation programme est relancée pour le mois le plus récent du fichier.
    3. Le front affiche ensuite la comparaison programme ↔ fichier pour ce mois.
    """
    parser_classes     = [MultiPartParser]
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        f = request.FILES.get("file")
        if not f:
            return Response({"detail": "Aucun fichier fourni."}, status=400)

        try:
            by_month, total_parsed, skipped_date = _parse_provisions_file(f.read())
        except ValueError as e:
            return Response({"detail": str(e)}, status=400)
        if not by_month:
            return Response({"detail": "Aucune ligne valide trouvée."}, status=400)

        imported, periods, unknown_sites = _store_external(by_month, request.user)

        year, month = max(by_month)
        try:
            batch, _, already_running = _reset_and_launch(year, month, request.user)
        except LotVerrouille as e:                       # fichier enregistré, mais la provision validée n'est pas recalculée
            return Response({"message": f"Import terminé. {e}", "total_parsed": total_parsed, "imported": imported,
                             "periods": periods, "skipped_unknown_sites": unknown_sites,
                             "skipped_invalid_dates": skipped_date, "relaunched": None}, status=status.HTTP_201_CREATED)

        return Response(
            {
                "message":               "Import terminé — estimation relancée.",
                "total_parsed":          total_parsed,
                "imported":              imported,
                "periods":               periods,
                "skipped_unknown_sites": unknown_sites,
                "skipped_invalid_dates": skipped_date,
                "relaunched": {
                    "batch_id":        batch.id,
                    "year":            year,
                    "month":           month,
                    "label":           batch.label,
                    "status":          batch.status,
                    "already_running": already_running,
                },
            },
            status=status.HTTP_201_CREATED,
        )


class ExternalEstimationImportView(APIView):
    """
    POST /estimation/external/import/
    Importe un fichier d'estimation externe (même format que l'historique :
    site_ID | Site_Name | Conso_Kwh | Montant | Source | Mois).
    Remplace atomiquement les données externes existantes pour chaque
    (year, month) trouvé dans le fichier.
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser]

    def post(self, request, *args, **kwargs):
        f = request.FILES.get("file")
        if not f:
            return Response({"detail": "Aucun fichier fourni."}, status=400)

        try:
            by_month, _, skipped_date = _parse_provisions_file(f.read())
        except ValueError as e:
            return Response({"detail": str(e)}, status=400)
        if not by_month:
            return Response({"detail": "Aucune ligne valide trouvée."}, status=400)

        imported, periods, _ = _store_external(by_month, request.user)

        return Response({
            "imported": imported,
            "periods": periods,
            "skipped_invalid_dates": skipped_date,
        }, status=status.HTTP_201_CREATED)


class EstimationCompareView(APIView):
    """
    GET /estimation/compare/?year=&month=
    Compare les EstimationResult du programme (batch EnerTrack) avec les
    données importées via ExternalEstimationImportView pour le même mois.
    """
    permission_classes = [IsAuthenticated]

    MATCH_THRESHOLD_PCT = 5.0

    def get(self, request, *args, **kwargs):
        year  = request.query_params.get("year")
        month = request.query_params.get("month")

        if not year or not month:
            return Response({"detail": "Paramètres year et month requis."}, status=400)
        try:
            year, month = int(year), int(month)
        except ValueError:
            return Response({"detail": "year et month doivent être des entiers."}, status=400)

        # EnerTrack batch results
        try:
            batch = EstimationBatch.objects.get(year=year, month=month)
        except EstimationBatch.DoesNotExist:
            return Response({"detail": "Aucun batch EnerTrack pour cette période."}, status=404)

        et_results = {
            r.site.site_id: r
            for r in EstimationResult.objects.filter(batch=batch).select_related("site")
            if r.site and r.site.site_id
        }

        # External results
        ext_rows = ExternalEstimationUpload.objects.filter(year=year, month=month)
        has_external = ext_rows.exists()
        ext_by_site_id = {e.site_id_raw: e for e in ext_rows}

        rows = []
        matched = 0
        total_ext = len(ext_by_site_id)

        # All site IDs from both sources
        all_site_ids = set(et_results.keys()) | set(ext_by_site_id.keys())

        for sid in sorted(all_site_ids):
            et = et_results.get(sid)
            ext = ext_by_site_id.get(sid)

            et_conso   = float(et.conso_estimee_kwh)   if et and et.conso_estimee_kwh   is not None else None
            et_montant = float(et.montant_estime)       if et and et.montant_estime       is not None else None
            et_source  = et.source_utilisee if et else None
            et_name    = et.site.name if et and et.site else sid

            ext_conso   = float(ext.conso_kwh) if ext and ext.conso_kwh   is not None else None
            ext_montant = float(ext.montant)    if ext and ext.montant     is not None else None
            ext_source  = ext.source_raw if ext else None
            ext_name    = ext.site_name_raw if ext else ""

            site_name = et_name or ext_name or sid

            ecart_conso     = (et_conso   - ext_conso)   if et_conso   is not None and ext_conso   is not None else None
            ecart_montant   = (et_montant - ext_montant) if et_montant is not None and ext_montant is not None else None
            ecart_conso_pct = (ecart_conso / ext_conso * 100)   if ecart_conso   is not None and ext_conso   != 0 else None
            ecart_montant_pct = (ecart_montant / ext_montant * 100) if ecart_montant is not None and ext_montant != 0 else None

            is_match = (
                ecart_conso_pct is not None
                and abs(ecart_conso_pct) <= self.MATCH_THRESHOLD_PCT
            )
            if is_match:
                matched += 1

            rows.append({
                "site_id":            sid,
                "site_name":          site_name,
                "enertrack_conso":    et_conso,
                "enertrack_montant":  et_montant,
                "enertrack_source":   et_source,
                "external_conso":     ext_conso,
                "external_montant":   ext_montant,
                "external_source":    ext_source,
                "ecart_conso":        ecart_conso,
                "ecart_conso_pct":    round(ecart_conso_pct, 2) if ecart_conso_pct is not None else None,
                "ecart_montant":      ecart_montant,
                "ecart_montant_pct":  round(ecart_montant_pct, 2) if ecart_montant_pct is not None else None,
                "match":              is_match,
            })

        comparable = sum(1 for r in rows if r["external_conso"] is not None and r["enertrack_conso"] is not None)

        return Response({
            "year":         year,
            "month":        month,
            "has_external": has_external,
            "score": {
                "total_enertrack":  len(et_results),
                "total_external":   total_ext,
                "comparable":       comparable,
                "matched":          matched,
                # 14/12/2026 : aucun site comparable → non calculable (null), pas « 0 % de correspondance »
                "match_pct":        round(matched / comparable * 100, 1) if comparable else None,
                "threshold_pct":    self.MATCH_THRESHOLD_PCT,
            },
            "rows": rows,
        })
 
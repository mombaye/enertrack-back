# certification/views.py
# PATCH v4.1 — 3 corrections :
#   (1) batch_status() : mesure_alert ajouté dans counters
#   (2) launch() reset block : mesure_alert = 0 + update_fields
#   (3) CertificationResultViewSet : filtre flag_mesure_alert

import logging
from enertrack_backend.pagination import PageSizePagination
from datetime import timedelta
from django.utils import timezone
from billing.params import int_param
from rest_framework import viewsets, mixins, status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView
from billing.models import ImportBatch
from .models import STATUS_COUNTER_FIELDS, CertificationBatch, CertificationResult, EfmsConnectionLog
from .serializers import (
    CertificationBatchSerializer,
    CertificationBatchDetailSerializer,
    CertificationResultSerializer,
    EfmsConnectionLogSerializer,
)
from .tasks import get_progress, launch_certification_batch
from .services.snowflake_efms import SnowflakeEfmsService as EfmsService

logger = logging.getLogger(__name__)


# Au-delà de ce délai, une campagne encore « RUNNING » est considérée bloquée : on autorise sa suppression.
STUCK_RUNNING_AFTER = timedelta(hours=2)


class CertificationBatchViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    permission_classes = [IsAuthenticated]
    pagination_class = PageSizePagination

    def destroy(self, request, *args, **kwargs):
        """Supprime une campagne de certification et ses résultats, y compris pendant un calcul (qui s'arrête alors).

        Les factures importées sont conservées : la campagne peut être relancée depuis le même import.
        Calcul en cours : les sous-tâches encore en file ne trouvent plus leur résultat et se terminent aussitôt
        (certify_single_invoice / finalize gèrent l'absence), rien n'est recréé.
        """
        cert_batch = self.get_object()
        logger.info(
            "[certification] campagne #%s (%s, %s, %s résultats) supprimée par %s",
            cert_batch.id, cert_batch.echeance_label, cert_batch.status, cert_batch.total, request.user,
        )
        cert_batch.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"], url_path="resume")
    def resume(self, request, pk=None):
        """Reprend une campagne arrêtée ou bloquée : seules les factures encore « En attente » sont calculées.

        Rien n'est supprimé. Refusé (409) pendant un calcul réellement en cours (lancé ou repris il y a moins de 2 h).
        """
        from enertrack_backend.task_dispatch import NoWorkerAvailable, enqueue
        from .tasks import resume_certification_batch

        cert_batch = self.get_object()
        if (cert_batch.status in (CertificationBatch.Status.RUNNING, CertificationBatch.Status.PENDING)
                and timezone.now() - cert_batch.launched_at < STUCK_RUNNING_AFTER):
            return Response({"detail": "Calcul en cours : la reprise sera possible s'il reste bloqué plus de 2 h."},
                            status=status.HTTP_409_CONFLICT)
        pending = cert_batch.results.filter(status=CertificationResult.Status.PENDING_CERTIFICATION).count()
        try:
            task = enqueue(resume_certification_batch, args=(cert_batch.id,), preferred="interactive")
        except NoWorkerAvailable as exc:
            logger.error("[certification] reprise #%s impossible : %s", cert_batch.id, exc)
            return Response({"detail": "Le service de traitement est arrêté : reprise impossible. Contactez l'administrateur."},
                            status=status.HTTP_503_SERVICE_UNAVAILABLE)
        logger.info("[certification] campagne #%s (%s) reprise par %s — %d facture(s) en attente",
                    cert_batch.id, cert_batch.echeance_label, request.user, pending)
        CertificationBatch.objects.filter(pk=cert_batch.id).update(celery_task_id=task.id)
        return Response({"cert_batch_id": cert_batch.id, "pending": pending, "celery_task_id": task.id},
                        status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=["get"], url_path="summary")
    def summary(self, request, pk=None):
        """Résumé d'une campagne : statuts, montants, rattachement des sites, factures à traiter en priorité."""
        from .services.summary import build_summary
        return Response(build_summary(self.get_object()))

    @action(detail=True, methods=["get"], url_path="kpis")
    def kpis(self, request, pk=None):
        """Indicateurs de pilotage (cahier des charges v4 §3.1 et partie 4)."""
        from .services.suivi import kpis
        return Response(kpis(self.get_object()))

    @action(detail=True, methods=["get"], url_path="controles")
    def controles(self, request, pk=None):
        """Synthèse des contrôles v1.1 (C01…C27) de la campagne : comptes par contrôle et anomalies."""
        from .services.controles_synthese import synthese_controles
        return Response(synthese_controles(self.get_object()))

    @action(detail=True, methods=["get"], url_path="sites")
    def sites(self, request, pk=None):
        """Monitoring des sites sur l'échéance : monitorés, avec / sans facture, dernière facture (§2.4)."""
        from .services.suivi import site_monitoring
        only = request.query_params.get("only_missing") in ("1", "true")
        return Response(site_monitoring(self.get_object(), only_missing=only))

    def get_queryset(self):
        qs = CertificationBatch.objects.select_related(
            "import_batch", "launched_by"
        ).order_by("-launched_at")

        batch_status = self.request.query_params.get("status")
        year  = self.request.query_params.get("year")
        month = self.request.query_params.get("month")

        if batch_status:
            qs = qs.filter(status=batch_status.upper())
        if year:
            qs = qs.filter(echeance_year=int_param(year, "year"))
        if month:
            qs = qs.filter(echeance_month=int_param(month, "month"))

        return qs

    def get_serializer_class(self):
        if self.action == "retrieve":
            return CertificationBatchDetailSerializer
        return CertificationBatchSerializer

    @action(detail=False, methods=["post"], url_path="launch")
    def launch(self, request):
        import_batch_id = request.data.get("import_batch_id")
        if not import_batch_id:
            return Response(
                {"detail": "import_batch_id est requis."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            import_batch = ImportBatch.objects.get(pk=import_batch_id)
        except ImportBatch.DoesNotExist:
            return Response(
                {"detail": f"ImportBatch #{import_batch_id} introuvable."},
                status=status.HTTP_404_NOT_FOUND,
            )

        task_status   = getattr(import_batch, "task_status", None)
        task_progress = getattr(import_batch, "task_progress", None)
        task_message  = getattr(import_batch, "task_message", None)

        try:
            success_value = ImportBatch.TaskStatus.SUCCESS
        except Exception:
            success_value = "SUCCESS"

        if task_status != success_value:
            return Response(
                {
                    "detail": "L'import des factures n'est pas encore terminé pour ce batch.",
                    "import_batch_id": import_batch.id,
                    "task_status": task_status,
                    "task_progress": task_progress,
                    "task_message": task_message,
                },
                status=status.HTTP_409_CONFLICT,
            )

        if not import_batch.rows.exists():
            return Response(
                {
                    "detail": "Ce batch ne contient aucune facture importée.",
                    "import_batch_id": import_batch.id,
                },
                status=status.HTTP_409_CONFLICT,
            )

        echeance_year  = request.data.get("echeance_year")
        echeance_month = request.data.get("echeance_month")

        if not echeance_year or not echeance_month:
            first_invoice = (
                import_batch.rows
                .filter(echeance__isnull=False)
                .values("echeance")
                .first()
            )
            if first_invoice and first_invoice["echeance"]:
                d = first_invoice["echeance"]
                echeance_year  = d.year
                echeance_month = d.month

        if not echeance_year or not echeance_month:
            first_invoice = (
                import_batch.rows
                .filter(date_debut_periode__isnull=False)
                .values("date_debut_periode")
                .first()
            )
            if first_invoice and first_invoice["date_debut_periode"]:
                d = first_invoice["date_debut_periode"]
                echeance_year  = d.year
                echeance_month = d.month

        try:
            echeance_year  = int(echeance_year)  if echeance_year  else None
            echeance_month = int(echeance_month) if echeance_month else None
        except (ValueError, TypeError):
            echeance_year  = None
            echeance_month = None

        if not echeance_year or not echeance_month:
            return Response(
                {
                    "detail": "Impossible de déterminer l'échéance du batch.",
                    "import_batch_id": import_batch.id,
                },
                status=status.HTTP_409_CONFLICT,
            )

        cert_batch, created = CertificationBatch.objects.get_or_create(
            import_batch=import_batch,
            defaults={
                "launched_by":   request.user if request.user.is_authenticated else None,
                "echeance_year": echeance_year,
                "echeance_month": echeance_month,
                "status": CertificationBatch.Status.PENDING,
            },
        )

        if not created:
            # 14/12/2026 : une campagne « En attente » lancée il y a peu (tâche encore en file) est aussi en cours :
            # la relancer supprimait ses résultats et démarrait un second calcul en parallèle.
            en_attente_recente = (cert_batch.status == CertificationBatch.Status.PENDING and cert_batch.launched_at
                                  and timezone.now() - cert_batch.launched_at < STUCK_RUNNING_AFTER)
            if cert_batch.status == CertificationBatch.Status.RUNNING or en_attente_recente:
                return Response(
                    {
                        "detail": "Une certification est déjà en cours pour ce batch.",
                        "cert_batch_id": cert_batch.id,
                        "status": cert_batch.status,
                    },
                    status=status.HTTP_409_CONFLICT,
                )

            cert_batch.results.all().delete()
            cert_batch.status          = CertificationBatch.Status.PENDING
            cert_batch.finished_at     = None
            cert_batch.celery_task_id  = None
            cert_batch.reset_counters()
            cert_batch.launched_by     = request.user if request.user.is_authenticated else None
            cert_batch.echeance_year   = echeance_year
            cert_batch.echeance_month  = echeance_month
            # 14/12/2026 : la relance repart de maintenant (garde-fous « bloquée » de la reprise et du watchdog).
            cert_batch.launched_at     = timezone.now()

            cert_batch.save(
                update_fields=[
                    "status", "finished_at", "celery_task_id", "total", *STATUS_COUNTER_FIELDS.values(),
                    "launched_by", "echeance_year", "echeance_month", "launched_at",
                ]
            )

        from enertrack_backend.task_dispatch import NoWorkerAvailable, enqueue
        try:
            task = enqueue(launch_certification_batch, args=(cert_batch.id,), preferred="interactive")
        except NoWorkerAvailable as exc:
            # Sans worker, la campagne resterait « en attente » indéfiniment : on le dit tout de suite.
            logger.error("[certification] campagne #%s non lancée : %s", cert_batch.id, exc)
            cert_batch.status = CertificationBatch.Status.FAILED
            cert_batch.finished_at = timezone.now()
            cert_batch.save(update_fields=["status", "finished_at"])
            return Response(
                {"detail": "Le service de traitement est arrêté : certification non lancée. "
                           "Contactez l'administrateur puis relancez.",
                 "cert_batch_id": cert_batch.id},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        cert_batch.celery_task_id = task.id
        cert_batch.save(update_fields=["celery_task_id"])

        return Response(
            {
                "cert_batch_id":  cert_batch.id,
                "celery_task_id": task.id,
                "status":         cert_batch.status,
                "echeance":       cert_batch.echeance_label,
                "detail": "Certification lancée." if created else "Certification re-lancée.",
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @action(methods=["get"], detail=True, url_path="status")
    def batch_status(self, request, pk=None):
        """Polling de progression d'un batch."""
        batch = self.get_object()
        return Response(
            {
                "cert_batch_id":  batch.id,
                "status":         batch.status,
                "echeance":       batch.echeance_label,
                "launched_at":    batch.launched_at,
                "finished_at":    batch.finished_at,
                "celery_task_id": batch.celery_task_id,
                # Phase en cours (préchargement / calcul du lot i sur n, ou échec avec factures en attente).
                "progress":       get_progress(batch.id),
                "counters": {"total": batch.total,
                             **{f: getattr(batch, f) or 0 for f in STATUS_COUNTER_FIELDS.values()}},
            }
        )


class CertificationResultPagination(PageNumberPagination):
    """20 par défaut (inchangé) ; ?page_size= permet à l'écran et à l'export de demander plus (max 500)."""
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 500


class CertificationResultViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class   = CertificationResultSerializer
    permission_classes = [IsAuthenticated]
    pagination_class   = CertificationResultPagination

    def get_queryset(self):
        from .services.suivi import TRIS, apply_filters

        # « -id » départage les résultats calculés au même instant : ordre stable d'une page à l'autre.
        qs = CertificationResult.objects.select_related(
            "cert_batch", "invoice", "site", "decision_by"
        ).order_by(*TRIS.get(self.request.query_params.get("tri") or "", TRIS[""]))
        # Filtres du cahier des charges v4 §3.3 : statut (liste), catégorie, site, période, décision,
        # variation montant, alerte mesure, incohérence index.
        return apply_filters(qs, self.request.query_params)

    @action(detail=True, methods=["post"], url_path="decision")
    def decision(self, request, pk=None):
        """Approuver / Rejeter une facture en anomalie ou en alerte mesure (§3.2). Irréversible."""
        from .services.suivi import DecisionError, decide

        self.get_object()
        try:
            r = decide(int(pk), request.data.get("decision"), request.user, request.data.get("comment"))
        except DecisionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        logger.info("[certification] facture %s : %s → %s par %s", r.invoice.numero_facture,
                    r.status_avant_decision, r.status, request.user)
        return Response(self.get_serializer(CertificationResult.objects.select_related(
            "cert_batch", "invoice", "site", "decision_by").get(pk=r.pk)).data)

    @action(detail=True, methods=["get"], url_path="history")
    def history(self, request, pk=None):
        """Historique horodaté des statuts de la facture."""
        r = self.get_object()
        return Response([
            {"from_status": h.from_status, "to_status": h.to_status, "source": h.source,
             "changed_at": h.changed_at, "changed_by": h.changed_by.username if h.changed_by else None,
             "comment": h.comment}
            for h in r.history.select_related("changed_by")
        ])

    @action(detail=False, methods=["get"], url_path="export")
    def export(self, request):
        """Export CSV ou Excel des résultats filtrés (§3.4) : CERTIFICATION_GRID_{mois}_{annee}_{statut}_{horodatage}."""
        from django.http import HttpResponse
        from .services.suivi import apply_filters, build_export, export_filename

        p = request.query_params
        if not p.get("cert_batch"):
            return Response({"detail": "cert_batch est requis."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            cert_batch = CertificationBatch.objects.get(pk=p["cert_batch"])
        except (CertificationBatch.DoesNotExist, ValueError):
            return Response({"detail": "Campagne introuvable."}, status=status.HTTP_404_NOT_FOUND)
        fmt = "csv" if (p.get("fmt") or "").lower() == "csv" else "xlsx"
        body = build_export(apply_filters(CertificationResult.objects.all(), p), fmt)
        resp = HttpResponse(body, content_type="text/csv; charset=utf-8" if fmt == "csv" else
                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        name = export_filename(cert_batch, p, fmt)
        resp["Content-Disposition"] = f'attachment; filename="{name}"'
        resp["Access-Control-Expose-Headers"] = "Content-Disposition"
        return resp


class EfmsConnectionLogViewSet(
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class   = EfmsConnectionLogSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = EfmsConnectionLog.objects.select_related("cert_batch").order_by("-attempted_at")

        log_status = self.request.query_params.get("status")
        cert_batch = self.request.query_params.get("cert_batch")

        if log_status:
            qs = qs.filter(status=log_status.upper())
        if cert_batch:
            qs = qs.filter(cert_batch_id=cert_batch)

        return qs


class EfmsHealthCheckView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        efms    = EfmsService()
        verbose = request.query_params.get("verbose") in ("1", "true", "yes")

        # 14/12/2026 : plus aucun identifiant de connexion (compte Snowflake, utilisateur, base) ni texte d'erreur brut
        # dans la réponse (CLAUDE.md §3). Le diagnostic détaillé reste réservé aux administrateurs, sans identifiants.
        if verbose and getattr(request.user, "role", None) == "admin":
            result = efms.diagnose()
            if result.get("error"):
                logger.warning("[efms-health] diagnostic en échec : %s", result["error"])
            return Response(
                {
                    "efms_reachable": result["query_ok"],
                    "tcp_reachable":  result["tcp_reachable"],
                    "odbc_connected": result["odbc_connected"],
                    "query_ok":       result["query_ok"],
                    "row_count_test": result["row_count_test"],
                    "error":          "Échec de la connexion (détail dans les logs serveur)" if result.get("error") else None,
                    "checked_at":     timezone.now().isoformat(),
                },
                status=status.HTTP_200_OK if result["query_ok"] else status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        ok = efms.check_connection()
        return Response(
            {
                "efms_reachable": ok,
                "checked_at":     timezone.now().isoformat(),
            },
            status=status.HTTP_200_OK if ok else status.HTTP_503_SERVICE_UNAVAILABLE,
        )
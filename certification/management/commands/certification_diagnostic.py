"""
Diagnostic d'une campagne de certification bloquée (LECTURE SEULE, sauf --reprendre) :
  - statut, lancement, compteurs par statut, dernière activité du calcul (battement de cœur) ;
  - workers Celery joignables et tâches actives sur la file « interactive » ;
  - test de préchargement Snowflake sur 5 factures de la campagne (durée, erreur éventuelle).

    docker compose exec web python manage.py certification_diagnostic            (toutes les campagnes RUNNING / PENDING)
    docker compose exec web python manage.py certification_diagnostic 106
    docker compose exec web python manage.py certification_diagnostic 106 --reprendre   (relance les factures « En attente »)
"""
import time
from collections import Counter

from django.core.management.base import BaseCommand
from django.utils import timezone


class Command(BaseCommand):
    help = "Diagnostic d'une campagne de certification bloquée."

    def add_arguments(self, parser):
        parser.add_argument("batch_id", nargs="?", type=int)
        parser.add_argument("--reprendre", action="store_true", help="Relancer les factures encore « En attente » (rien n'est supprimé).")
        parser.add_argument("--sans-snowflake", action="store_true", help="Ne pas tester le préchargement Snowflake.")

    def handle(self, *args, batch_id=None, reprendre=False, sans_snowflake=False, **opts):
        from certification.models import CertificationBatch as B, CertificationResult as R
        from certification.tasks import CERT_STALL_AFTER, get_progress, resume_certification_batch, stalled_batches

        w = self.stdout.write
        batches = [B.objects.get(pk=batch_id)] if batch_id else list(B.objects.filter(status__in=("RUNNING", "PENDING")).order_by("-id"))
        if not batches:
            w("Aucune campagne RUNNING / PENDING.")
        stalled = {b.id for b in stalled_batches()}
        for b in batches:
            counts = Counter(R.objects.filter(cert_batch=b).values_list("status", flat=True))
            prog = get_progress(b.id)
            w(f"\n== Campagne #{b.id} — échéance {b.echeance_label} — {b.status} ==")
            w(f"  lancée / reprise le : {timezone.localtime(b.launched_at):%d/%m/%Y %H:%M}  (il y a {timezone.now() - b.launched_at})")
            w(f"  total : {b.total} ; résultats : " + ", ".join(f"{k} {v}" for k, v in counts.most_common()))
            w(f"  dernière activité du calcul : {prog or 'aucune (cache vide : calcul arrêté ou jamais démarré)'}")
            w(f"  orpheline (aucune activité depuis {CERT_STALL_AFTER}) : {'OUI → sera reprise par le watchdog' if b.id in stalled else 'non'}")
            if not sans_snowflake and counts.get("PENDING_CERTIFICATION"):
                self._test_prefetch(b, w)
            if reprendre and counts.get("PENDING_CERTIFICATION"):
                t = resume_certification_batch.delay(b.id)
                w(f"  → reprise envoyée (tâche {t.id})")
        self._workers(w)

    def _workers(self, w):
        try:
            from enertrack_backend.celery import app
            insp = app.control.inspect(timeout=5)
            ping = insp.ping() or {}
            w(f"\nWorkers Celery joignables : {', '.join(ping) or 'AUCUN'}")
            for name, tasks in (insp.active() or {}).items():
                certs = [t for t in tasks if str(t.get("name", "")).startswith("certification.")]
                w(f"  {name} : {len(tasks)} tâche(s) active(s), dont certification : "
                  + (", ".join(f"{t['name']} {t.get('args')}" for t in certs) or "aucune"))
            for name, tasks in (insp.reserved() or {}).items():
                if tasks:
                    w(f"  {name} : {len(tasks)} tâche(s) réservée(s) en attente")
        except Exception as e:
            w(f"\nWorkers Celery : inspection impossible ({type(e).__name__}: {e})")

    def _test_prefetch(self, b, w):
        from certification.models import CertificationResult as R
        from certification.services.snowflake_efms import SnowflakeEfmsService

        rows = list(R.objects.filter(cert_batch=b, status="PENDING_CERTIFICATION").exclude(site__isnull=True)
                    .values_list("site__site_id", "invoice__date_debut_periode", "invoice__date_fin_periode")[:5])
        groups = [([s], d1, d2) for s, d1, d2 in rows if s and d1 and d2]
        if not groups:
            w("  test Snowflake : aucune facture en attente avec site et période")
            return
        t0 = time.monotonic()
        try:
            acm, grid = SnowflakeEfmsService(cert_batch=b).prefetch_pairs(groups)
            w(f"  test Snowflake (5 factures) : OK en {time.monotonic() - t0:.1f} s — ACM {len(acm)}, Grid {len(grid)}")
        except Exception as e:
            w(f"  test Snowflake (5 factures) : ÉCHEC après {time.monotonic() - t0:.1f} s — {type(e).__name__}: {str(e)[:300]}")

"""Suivi Conso : une lecture FMS / ENOC en tâche de fond n'est jamais relancée en double pendant qu'elle tourne (02/12/2026)."""
from datetime import date
from unittest import mock

from django.core.cache import cache
from django.test import TestCase

from fuel_tracking.services import stock_initial_sources as S

A, B, C = ("DKR_0001", date(2026, 11, 1)), ("DKR_0002", date(2026, 11, 1)), ("DKR_0003", date(2026, 11, 1))


class WarmInflightTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_paires_en_cours_non_relancees(self):
        self.assertEqual(S.claim_pairs({A, B}), [A, B])
        self.assertEqual(S.claim_pairs({A, B}), [])            # rafraîchissement de la page : pas de 2e lecture
        self.assertEqual(S.claim_pairs({A, B, C}), [C])        # seule la nouvelle paire est lue

    def test_liberees_apres_succes_gardees_30_min_apres_erreur(self):
        """11/12/2026 : une lecture en erreur (Snowflake lent) n'est plus relancée à chaque rafraîchissement ; une réussie, si."""
        from fuel_tracking.tasks import warm_stock_initial_sources

        S.claim_pairs({A, B})
        with mock.patch.object(S, "warm_pairs", side_effect=RuntimeError("Snowflake")):
            with self.assertRaises(RuntimeError):
                warm_stock_initial_sources.apply(args=[[[A[0], A[1].isoformat()]]]).get()
        self.assertEqual(S.claim_pairs({A}), [])                # attente après échec
        with mock.patch.object(S, "warm_pairs", return_value=1):
            warm_stock_initial_sources.apply(args=[[[B[0], B[1].isoformat()]]]).get()
        self.assertEqual(S.claim_pairs({B}), [B])               # succès : relançable
        self.assertGreaterEqual(S.INFLIGHT_TTL, 30 * 60)

    def test_expiration_apres_la_duree_maximale_de_la_tache(self):
        import time

        S.claim_pairs({A})
        with mock.patch.object(time, "time", return_value=time.time() + S.INFLIGHT_TTL + 1):
            self.assertEqual(S.claim_pairs({A}), [A])


class WorkerOrganisationTests(TestCase):
    """11/12/2026 : files séparées carburant / GRID, délai Snowflake des tâches de fond, verrou du fabricant / type de GE."""

    def setUp(self):
        cache.clear()

    def test_routes_des_files(self):
        from celery.app.routes import MapRoute
        from django.conf import settings

        route = MapRoute(settings.CELERY_TASK_ROUTES)
        q = lambda name: (route(name) or {}).get("queue", "celery")  # noqa: E731
        for name in ("fuel_tracking.warm_stock_initial_sources", "fuel_tracking.refresh_ge_info", "fuel_tracking.warm_conso_cache",
                     "fuel_tracking.process_closing_upload", "fuel_tracking.recompute_after_guard_import"):
            self.assertEqual(q(name), "fuel", name)
        for name in ("fuel_tracking.sync_fuel_consommation_current_month", "fuel_tracking.auto_compute_stock_balances",
                     "fuel_tracking.sync_fact_days", "fuel_tracking.process_fuel_import_incoming"):
            self.assertEqual(q(name), "fuel_sync", name)
        self.assertEqual(q("certification.launch_certification_batch"), "interactive")
        self.assertEqual(q("certification.certify_single_invoice"), "celery")
        self.assertEqual(q("estimation.launch_estimation_batch"), "celery")
        self.assertEqual(q("estimation.estimate_single_site"), "celery")
        self.assertEqual(q("billing.import_invoices"), "interactive")

    def test_workers_du_docker_compose(self):
        from pathlib import Path

        from django.conf import settings

        dc = (Path(settings.BASE_DIR) / "docker-compose.yml").read_text()
        for q in ("-Q celery,interactive", "-Q interactive ", "-Q fuel ", "-Q fuel_sync "):
            self.assertIn(q, dc)
        deploy = (Path(settings.BASE_DIR) / "deploy.sh").read_text()
        self.assertIn("celery-fuel celery-fuel-sync", deploy)

    def test_delai_reseau_snowflake_raccourci_dans_le_bloc(self):
        from fuel_tracking.services import fuel_consommation_snowflake as F

        seen = []
        with mock.patch("snowflake.connector.connect", side_effect=lambda **kw: seen.append(kw)):
            F._connect()
            with F.network_timeout(240):
                F._connect()
            F._connect()
        self.assertEqual([kw["network_timeout"] for kw in seen], [600, 240, 600])
        self.assertLessEqual(seen[1]["login_timeout"], 240)

    def test_verrou_ge_info_leve_seulement_apres_succes(self):
        from fuel_tracking.services import ge_info as G
        from fuel_tracking.tasks import refresh_ge_info

        with mock.patch("fuel_tracking.tasks.refresh_ge_info.delay") as d:
            G.request_refresh()
            G.request_refresh()                                  # verrou : une seule lecture
            self.assertEqual(d.call_count, 1)
            with mock.patch.object(G, "refresh", side_effect=RuntimeError("Snowflake lent")):
                refresh_ge_info.apply().get()
            G.request_refresh()                                  # échec : pas de relance avant 30 min
            self.assertEqual(d.call_count, 1)
            with mock.patch.object(G, "refresh", return_value={"sites": 1}):
                refresh_ge_info.apply().get()
            G.request_refresh()                                  # succès : verrou levé
            self.assertEqual(d.call_count, 2)

    def test_lecture_de_page_envoyee_par_paquets(self):
        from fuel_tracking import views_comparison as V

        pairs = {(f"DKR_{i:04d}", date(2026, 11, 1)) for i in range(S.WARM_CHUNK * 2 + 5)}
        with mock.patch.object(S, "row_pairs", return_value=pairs), mock.patch.object(S, "enrich", return_value=None), \
                mock.patch("fuel_tracking.tasks.warm_stock_initial_sources.delay") as d, \
                mock.patch("fuel_tracking.services.ge_info.is_stale", return_value=False):
            V._enrich_page([])
        self.assertEqual(d.call_count, 3)
        self.assertEqual(sum(len(c.args[0]) for c in d.call_args_list), len(pairs))


class ProjetWorkersTests(TestCase):
    """14/12/2026 : aucune tâche du projet ne garde un worker indéfiniment ; déploiement sans tâche tuée en 10 s."""

    def test_filet_de_securite_et_limites_par_tache(self):
        from django.conf import settings

        from enertrack_backend.celery import app

        app.loader.import_default_modules()
        self.assertLessEqual(settings.CELERY_TASK_SOFT_TIME_LIMIT, settings.CELERY_TASK_TIME_LIMIT)
        self.assertLessEqual(settings.CELERY_TASK_TIME_LIMIT, 2 * 3600)
        for name in ("certification.launch_certification_batch", "certification.resume_certification_batch"):
            t = app.tasks[name]
            self.assertTrue(t.soft_time_limit < t.time_limit, name)

    def test_import_factures_route_et_fichier_serialisable(self):
        import base64
        import json

        from celery.app.routes import MapRoute
        from django.conf import settings

        self.assertEqual((MapRoute(settings.CELERY_TASK_ROUTES)("invoices.import_factures") or {}).get("queue"), "interactive")
        json.dumps([base64.b64encode(b"\x00\xffPK").decode("ascii")])           # accepté par le sérialiseur JSON

    def test_calcul_de_certification_bloque_arrete(self):
        import subprocess

        from certification import tasks as C

        with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("x", 1)):
            out = C._run_in_subprocess("lancer", 999999)
        self.assertEqual(out["status"], "FAILED")

    def test_delai_d_arret_des_workers(self):
        from pathlib import Path

        from django.conf import settings

        dc = (Path(settings.BASE_DIR) / "docker-compose.yml").read_text()
        self.assertEqual(dc.count("stop_grace_period: 2m"), 4)

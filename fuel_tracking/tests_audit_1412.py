"""Audit du 14/12/2026 — Suivi carburant : plus de 500 sur paramètres invalides, absent ≠ 0, statuts jamais bloqués, verrous."""
import shutil
import tempfile
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from fuel_tracking.models import FuelConsommationMonthly, FuelImportBatch, FuelStockSnapshot


def client(role="admin"):
    c = APIClient()
    U = get_user_model()
    u = U.objects.filter(username=f"audit_{role}").first() or U.objects.create_user(f"audit_{role}", f"{role}@x.sn", "p", role=role)
    c.force_authenticate(u)
    return c


class ParametresInvalidesTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)   # verrous posés par les tests : ne jamais les laisser aux suites suivantes

    def test_periode_trop_longue_400(self):
        r = client().get("/api/fuel-tracking/consommations/", {"date_debut": "2025-01-01", "date_fin": "2026-03-31"})   # > 366 j (limite 92 j levée le 23/12/2026)
        self.assertEqual(r.status_code, 400)
        self.assertIn("jours", r.json()["detail"])

    def test_mois_mal_forme_400(self):
        FuelConsommationMonthly.objects.create(month_year="2026-10", year=2026, month=10, site_id="A", has_genset=True)
        self.assertEqual(client().get("/api/fuel-tracking/consommation/", {"month": "202610"}).status_code, 400)
        self.assertEqual(client().get("/api/fuel-tracking/validation/runs/", {"mois": "abc"}).status_code, 400)
        self.assertEqual(client().get("/api/fuel-tracking/bi/conso/", {"from_month": "2026-xx", "to_month": "2026-10"}).status_code, 400)

    def test_forcage_site_absent_du_run_400(self):
        from fuel_tracking.services import validation_v12_run as R

        run = mock.Mock(statut="BROUILLON", Statut=mock.Mock(VERROUILLE="VERROUILLE"))
        run.resultats.filter.return_value.first.return_value = None
        user = mock.Mock(role="admin")
        with self.assertRaises(ValueError):
            R.force_site(run, "XXX", user, "motif suffisamment long pour passer", "")

    def test_cache_indisponible_le_calcul_passe_quand_meme(self):
        from datetime import date

        from fuel_tracking import views_comparison as V

        with mock.patch("django.core.cache.cache.get", side_effect=ConnectionError("redis")), \
                mock.patch("django.core.cache.cache.set", side_effect=ConnectionError("redis")), \
                mock.patch.object(V.C, "build", return_value={"rows": [], "periode": {}}) as b:
            data = V._cached_build(date(2026, 11, 1), date(2026, 11, 30), {})
        b.assert_called_once()
        self.assertEqual(data["rows"], [])


class AbsentNestPasZeroTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)   # verrous posés par les tests : ne jamais les laisser aux suites suivantes

    def test_totaux_conso_null_sans_mesure(self):
        FuelConsommationMonthly.objects.create(month_year="2026-10", year=2026, month=10, site_id="A", has_genset=True,
                                               conso_snowflake_l=None)
        k = client().get("/api/fuel-tracking/consommation/", {"month": "2026-10"}).json()["kpis"]
        self.assertIsNone(k["total_conso_snowflake_l"])

    def test_remplissage_sur_les_memes_sites(self):
        FuelStockSnapshot.objects.create(site_id="A", has_genset=True, stock_snowflake_l=1000, capacity_snowflake_l=2000, stock_snowflake_pct=50)
        FuelStockSnapshot.objects.create(site_id="B", has_genset=True, stock_snowflake_l=1000, capacity_snowflake_l=None)
        b = client().get("/api/fuel-tracking/bi/stock/").json()
        self.assertEqual(b["kpis"]["remplissage_pct"], 50.0)      # 1 000 / 2 000, et non 2 000 / 2 000
        self.assertEqual(b["kpis"]["stock_total_l"], 2000.0)      # le stock total reste celui de tous les sites
        self.assertEqual(b["by_zone"][0]["remplissage_pct"], 50.0)

    def test_autonomie_non_calculable_sans_jours_mesures(self):
        FuelStockSnapshot.objects.create(site_id="A", has_genset=True, stock_snowflake_l=100, capacity_snowflake_l=1000, stock_snowflake_pct=10)
        FuelConsommationMonthly.objects.create(month_year="2026-10", year=2026, month=10, site_id="A", has_genset=True,
                                               conso_snowflake_l=310, nb_jours_data=0)
        b = client().get("/api/fuel-tracking/bi/stock/", {"month": "2026-10"}).json()
        self.assertIsNone(b["top_critique"][0]["autonomie_j"])

    def test_heures_zone_null_sans_temps_de_marche(self):
        from fuel_tracking import views_bi as V

        rows = [{"site_id": "A", "perimetre": "GE", "cph_status": "PARTIEL", "conso_theorique_l": None, "runtime_total_h": None,
                 "comparaison": {}, "country": "SN", "zone": "DKR"}]
        with mock.patch("fuel_tracking.services.cph_service.compute_period_summary", return_value=rows):
            out = V.compute_cph({"month": "2026-10"})
        zone = next(z for z in out["by_zone"] if z["label"] == "DKR")
        self.assertIsNone(zone["runtime_h"])


class StatutsJamaisBloquesTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)   # verrous posés par les tests : ne jamais les laisser aux suites suivantes

    def test_recalcul_en_erreur_passe_echec(self):
        from datetime import date

        from fuel_tracking.services import closing_upload as CU
        from fuel_tracking.views_stock import _upload_step

        b = FuelImportBatch.objects.create(source_type="CLOSING", file_name="c.xlsb", file_hash="a" * 64, file_size=1, status="ACCEPTED")
        with mock.patch("fuel_tracking.services.stock_period_balance.compute_balances", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                CU.recompute_months([(date(2026, 10, 1), date(2026, 10, 31))], [b])
        b.refresh_from_db()
        rec = b.summary[CU.RECALC_KEY]
        self.assertEqual(rec["statut"], "ECHEC")
        self.assertEqual(_upload_step(b, rec), "ECHEC")

    def test_recalcul_en_cours_depuis_trop_longtemps_affiche_echec(self):
        from fuel_tracking.views_stock import _upload_step

        b = FuelImportBatch.objects.create(source_type="CLOSING", file_name="c.xlsb", file_hash="b" * 64, file_size=1, status="ACCEPTED")
        vieux = {"statut": "EN_COURS", "debut": (timezone.now() - timedelta(hours=3)).isoformat()}
        recent = {"statut": "EN_COURS", "debut": timezone.now().isoformat()}
        self.assertEqual(_upload_step(b, vieux), "ECHEC")
        self.assertEqual(_upload_step(b, recent), "RECALCUL")

    def test_lot_processing_interrompu_repris(self):
        from fuel_tracking.services import stock_import_pipeline as P

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        with override_settings(FUEL_IMPORT_ROOT=tmp):
            r = P.ensure_dirs()
            (r / "processing" / "Closing_oct.xlsb").write_bytes(b"x")
            vieux = FuelImportBatch.objects.create(source_type="CLOSING", file_name="Closing_oct.xlsb", file_hash="c" * 64, file_size=1,
                                                   status="PROCESSING", received_at=timezone.now() - timedelta(hours=3))
            recent = FuelImportBatch.objects.create(source_type="CLOSING", file_name="autre.xlsb", file_hash="d" * 64, file_size=1,
                                                    status="PROCESSING")
            self.assertEqual(P.recover_stale_processing(r), [vieux.pk])
            vieux.refresh_from_db()
            recent.refresh_from_db()
            self.assertEqual((vieux.status, recent.status), ("FAILED", "PROCESSING"))
            self.assertTrue((r / "incoming" / "closing" / "Closing_oct.xlsb").exists())
            self.assertIsNone(P.find_duplicate("c" * 64, "CLOSING"))   # le lot en échec ne bloque pas le retraitement


class VerrousTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)   # verrous posés par les tests : ne jamais les laisser aux suites suivantes

    def test_traiter_dossier_refuse_si_traitement_en_cours(self):
        cache.add("fuel_tracking:lock:process_fuel_import_incoming", "x", 60)
        with mock.patch("fuel_tracking.services.stock_import_pipeline.scan_incoming") as scan:
            r = client("admin").post("/api/fuel-tracking/stock/imports/traiter-dossier/")
        self.assertEqual(r.status_code, 409)
        scan.assert_not_called()

    def test_traiter_dossier_libere_le_verrou(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        with override_settings(FUEL_IMPORT_ROOT=tmp), \
                mock.patch("fuel_tracking.services.stock_import_pipeline.scan_incoming", return_value=[]):
            self.assertEqual(client("admin").post("/api/fuel-tracking/stock/imports/traiter-dossier/").status_code, 200)
        self.assertIsNone(cache.get("fuel_tracking:lock:process_fuel_import_incoming"))

    def test_run_validation_pas_de_doublon(self):
        with mock.patch("fuel_tracking.tasks.validation_conso_v12_run.delay") as d:
            d.return_value.id = "t"
            r1 = client("admin").post("/api/fuel-tracking/validation/runs/", {"mois": "2026-11"}, format="json")
            r2 = client("admin").post("/api/fuel-tracking/validation/runs/", {"mois": "2026-11"}, format="json")
        self.assertEqual((r1.status_code, r2.status_code), (202, 409))
        self.assertEqual(d.call_count, 1)

    def test_fin_du_run_libere_le_verrou(self):
        from fuel_tracking import tasks as T

        key = T.VALIDATION_V12_LOCK.format(mois="2026-11")
        cache.add(key, "x", 60)
        with mock.patch("fuel_tracking.services.validation_v12_run.run_month", side_effect=RuntimeError("Snowflake")):
            with self.assertRaises(RuntimeError):
                T.validation_conso_v12_run.apply(args=["2026-11"]).get()
        self.assertIsNone(cache.get(key))


class FacettesEnocTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)   # verrous posés par les tests : ne jamais les laisser aux suites suivantes

    def test_facettes_distinctes_et_en_cache(self):
        from fuel_tracking import views_enoc as V

        f1 = V.enoc_facets()
        self.assertIn("zones", f1)
        with mock.patch("fuel_tracking.models.FuelEnocQualifiedMovement.objects") as m:
            f2 = V.enoc_facets()
        m.order_by.assert_not_called()       # 2e appel servi par le cache
        self.assertEqual(f1, f2)

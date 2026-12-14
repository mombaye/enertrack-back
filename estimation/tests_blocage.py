"""14/12/2026 — un lot d'estimation ne reste plus « En cours » indéfiniment : arrêt, lot bloqué, un lot à la fois."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from core.models import Site
from estimation import tasks as T
from estimation.models import EstimationBatch, EstimationResult

S = EstimationBatch.Status


class BlocageTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(username="u", email="u@x.sn", password="x")
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        self.site = Site.objects.create(site_id="DKR_0001", name="S1")

    def lot(self, month, status, vivant=False):
        b = EstimationBatch.objects.create(year=2026, month=month, status=status, total=1)
        if vivant:
            T.signe_de_vie(b.id)
        return b

    def test_lot_sans_activite_est_bloque(self):
        b = self.lot(12, S.RUNNING)
        self.assertTrue(T.est_bloque(b))
        T.signe_de_vie(b.id)
        self.assertFalse(T.est_bloque(b))
        self.assertFalse(T.est_bloque(self.lot(6, S.DONE)))

    def test_un_resultat_calcule_recemment_n_est_pas_bloque(self):
        b = self.lot(12, S.RUNNING)
        EstimationResult.objects.create(batch=b, site=self.site, source_utilisee="NC")
        self.assertFalse(T.est_bloque(b))

    def test_arreter_depuis_l_api(self):
        b = self.lot(12, S.RUNNING, vivant=True)
        r = self.api.post(f"/api/estimation/batches/{b.id}/arreter/")
        self.assertEqual(r.status_code, 200, r.content)
        b.refresh_from_db()
        self.assertEqual(b.status, S.FAILED)
        self.assertEqual(self.api.post(f"/api/estimation/batches/{b.id}/arreter/").status_code, 409)

    def test_lot_bloque_relance_au_lieu_d_un_refus(self):
        b = self.lot(12, S.RUNNING)                                    # bloqué : aucun signe de vie
        with mock.patch("estimation.views.launch_estimation_batch.delay") as d:
            d.return_value.id = "t1"
            r = self.api.post("/api/estimation/batches/launch/", {"year": 2026, "month": 12}, format="json")
        self.assertEqual(r.status_code, 202, r.content)
        b.refresh_from_db()
        self.assertEqual(b.status, S.PENDING)
        d.assert_called_once_with(b.id)

    def test_lot_vivant_non_relance_et_un_seul_lot_a_la_fois(self):
        self.lot(12, S.RUNNING, vivant=True)
        with mock.patch("estimation.views.launch_estimation_batch.delay") as d:
            r1 = self.api.post("/api/estimation/batches/launch/", {"year": 2026, "month": 12}, format="json")
            r2 = self.api.post("/api/estimation/batches/launch/", {"year": 2026, "month": 9}, format="json")
        self.assertEqual((r1.status_code, r2.status_code), (409, 409))
        self.assertIn("2026-12", r2.json()["detail"])
        d.assert_not_called()

    def test_lots_bloques_ne_bloquent_pas_un_autre_mois(self):
        self.lot(7, S.RUNNING)
        self.lot(8, S.PENDING)
        with mock.patch("estimation.views.launch_estimation_batch.delay") as d:
            d.return_value.id = "t1"
            r = self.api.post("/api/estimation/batches/launch/", {"year": 2026, "month": 12}, format="json")
        self.assertEqual(r.status_code, 202, r.content)

    def test_liste_expose_bloque(self):
        self.lot(12, S.RUNNING)
        rows = self.api.get("/api/estimation/batches/").json()["results"]
        self.assertTrue(rows[0]["bloque"])

    def test_taches_d_un_lot_arrete_ne_calculent_rien(self):
        b = self.lot(12, S.FAILED)
        res = EstimationResult.objects.create(batch=b, site=self.site, source_utilisee="NC")
        with mock.patch.object(T, "estimer_site") as e:
            out = T.estimate_single_site.apply(args=[res.id]).get()
        self.assertEqual(out["status"], "SKIPPED")
        e.assert_not_called()
        self.assertEqual(T.finalize_estimation_batch([], b.id)["status"], S.FAILED)   # reste « Échoué »
        with mock.patch.object(T, "preparer_batch") as p:
            T.launch_estimation_batch.apply(args=[b.id]).get()                       # tâche restée en file
        p.assert_not_called()
        b.refresh_from_db()
        self.assertEqual(b.status, S.FAILED)

    def test_erreur_definitive_sur_un_site_ne_bloque_pas_le_lot(self):
        b = self.lot(12, S.RUNNING)
        res = EstimationResult.objects.create(batch=b, site=self.site, source_utilisee="NC")
        with mock.patch.object(T, "estimer_site", side_effect=RuntimeError("Snowflake")), \
                mock.patch.object(T.estimate_single_site, "max_retries", 0):
            out = T.estimate_single_site.apply(args=[res.id]).get()
        self.assertEqual(out["status"], "ERROR")
        res.refresh_from_db()
        self.assertEqual(res.source_utilisee, "NC")
        self.assertIn("Snowflake", res.error_message)
        T.finalize_estimation_batch([out], b.id)
        b.refresh_from_db()
        self.assertEqual((b.status, b.count_nc), (S.DONE, 1))

    def test_limites_de_temps(self):
        self.assertEqual(T.launch_estimation_batch.time_limit, T.LAUNCH_HARD_S)
        self.assertLess(T.launch_estimation_batch.soft_time_limit, T.launch_estimation_batch.time_limit)
        self.assertLess(T.estimate_single_site.soft_time_limit, T.estimate_single_site.time_limit)
        self.assertGreater(T.HEARTBEAT_TTL, T.LAUNCH_SOFT_S)          # la préparation n'est pas prise pour un blocage

    def test_seul_un_lot_echoue_se_supprime(self):
        echoue = self.lot(7, S.FAILED)
        EstimationResult.objects.create(batch=echoue, site=self.site, source_utilisee="NC")
        termine = self.lot(6, S.DONE)
        en_cours = self.lot(12, S.RUNNING, vivant=True)
        self.assertEqual(self.api.delete(f"/api/estimation/batches/{termine.id}/").status_code, 409)
        self.assertEqual(self.api.delete(f"/api/estimation/batches/{en_cours.id}/").status_code, 409)
        r = self.api.delete(f"/api/estimation/batches/{echoue.id}/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(EstimationBatch.objects.filter(pk=echoue.pk).exists())
        self.assertFalse(EstimationResult.objects.filter(batch_id=echoue.pk).exists())
        self.assertTrue(EstimationBatch.objects.filter(pk=termine.pk).exists())

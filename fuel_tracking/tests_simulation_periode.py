"""Suivis Consommations — simulation sur toute période (23/12/2026) : 366 jours au plus, calcul en tâche de fond au-delà de 92 jours."""
from datetime import date
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from fuel_tracking import views_comparison as V
from fuel_tracking.services import cph_engine as E
from fuel_tracking.services import cph_service as S


class PeriodeTests(TestCase):
    def test_limites(self):
        self.assertEqual(V._period({"date_debut": "2026-01-01", "date_fin": "2026-12-31"})[:2], (date(2026, 1, 1), date(2026, 12, 31)))
        with self.assertRaisesMessage(ValueError, "366 jours"):
            V._period({"date_debut": "2025-01-01", "date_fin": "2026-03-01"})
        with self.assertRaisesMessage(ValueError, "92 jours"):   # écran Contrôle CPH : limite inchangée
            S.compute_period(date(2026, 1, 1), date(2026, 6, 30))


class SimulationTests(TestCase):
    def setUp(self):
        cache.clear()
        U = get_user_model()
        self.c = APIClient()
        self.c.force_authenticate(U.objects.create_user(username="a", email="a@ex.sn", password="x", role="admin"))

    def tearDown(self):
        cache.clear()

    def test_periode_longue_en_tache_de_fond_puis_servie(self):
        url = "/api/fuel-tracking/consommations/?date_debut=2026-01-01&date_fin=2026-06-30"
        with mock.patch("fuel_tracking.tasks.simulation_conso_periode.delay") as delay, \
                mock.patch.object(V.C, "build") as build:
            r = self.c.get(url)
            self.assertEqual(r.status_code, 202)
            self.assertTrue(r.json()["calcul_en_cours"])
            build.assert_not_called()                       # rien de lourd dans la requête web
            self.assertEqual(delay.call_count, 1)
            self.c.get(url)
            self.assertEqual(delay.call_count, 1)           # une seule tâche par période
            args = delay.call_args[0]
        # la tâche range le résultat sous la clé de l'écran : l'appel suivant le sert directement
        with mock.patch.object(V.C, "build", return_value={"rows": [], "periode": {"bilan_disponible": True}, "kpis": None}):
            V.calculer_et_mettre_en_cache(date.fromisoformat(args[0]), date.fromisoformat(args[1]), args[2])
        with mock.patch.object(V.C, "build") as build:
            data = V._cached_build(date(2026, 1, 1), date(2026, 6, 30), {"date_debut": "2026-01-01", "date_fin": "2026-06-30"})
            build.assert_not_called()
        self.assertEqual(data["rows"], [])

    def test_periode_courte_calcul_direct(self):
        with mock.patch("fuel_tracking.tasks.simulation_conso_periode.delay") as delay, \
                mock.patch.object(V.C, "build", return_value={"rows": [], "periode": {"bilan_disponible": True}}) as build:
            V._cached_build(date(2026, 11, 1), date(2026, 11, 30), {})
            build.assert_called_once()
            delay.assert_not_called()


class PaquetsTests(TestCase):
    def test_paquets_meme_resultat(self):
        """Le calcul par paquets de sites donne les mêmes lignes qu'un seul paquet."""
        ctx = [mock.Mock(site_id=f"S{i}", country="SN", data_id=i) for i in range(5)]
        calc = lambda c, facts, a, b, obs, es: {"site_id": c.site_id, "daily": [1], "perimetre": "GE"}  # noqa: E731
        with mock.patch.object(S, "load_contexts", return_value=ctx), \
                mock.patch.object(S, "load_facts", return_value={}), mock.patch.object(S, "load_observations", return_value={}), \
                mock.patch.object(S, "engine_settings", return_value=None), mock.patch.object(E, "compute_site_period", side_effect=calc), \
                mock.patch("fuel_tracking.services.site_referential.referential_upper_ids", return_value=set()):
            un = S.compute_period(date(2026, 1, 1), date(2026, 1, 31), include_out_of_scope=False)
            with mock.patch.object(S, "SITES_PAR_PAQUET", 2):
                deux = S.compute_period(date(2026, 1, 1), date(2026, 1, 31), include_out_of_scope=False, sans_detail=True)
        self.assertEqual([r["site_id"] for r in un], [r["site_id"] for r in deux])
        self.assertNotIn("daily", deux[0])

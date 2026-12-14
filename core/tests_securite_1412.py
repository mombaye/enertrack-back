"""14/12/2026 — audit sécurité / workers : connexion exigée par défaut, suppressions réservées, synchros de démarrage sous verrou."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from core.models import Site


class AuthentificationParDefautTests(TestCase):
    def test_vues_sans_permission_explicite_fermees_aux_anonymes(self):
        api = APIClient()
        for url in ("/api/energy/", "/api/site-energy/", "/api/pq/", "/api/rectifiers/", "/api/pwm/", "/api/core/sites/",
                    "/api/invoices/"):
            self.assertIn(api.get(url).status_code, (401, 403), url)
        self.assertIn(api.post("/api/core/sites/", {"site_id": "X", "name": "X"}, format="json").status_code, (401, 403))
        self.assertFalse(Site.objects.filter(site_id="X").exists())

    def test_ping_et_connexion_restent_publics(self):
        api = APIClient()
        self.assertEqual(api.get("/api/core/ping/").status_code, 200)
        self.assertNotIn(api.post("/api/auth/login/", {"email": "x@x.sn", "password": "x"}, format="json").status_code,
                         (403,))

    def test_debug_desactive_sans_variable(self):
        import importlib
        import os

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DJANGO_DEBUG", None)
            from enertrack_backend import settings as S
            self.assertFalse(importlib.reload(S).DEBUG)


class SuppressionSiteTests(TestCase):
    def setUp(self):
        U = get_user_model()
        self.analyste = U.objects.create_user(username="a", email="a@x.sn", password="x", role="analyst")
        self.admin = U.objects.create_user(username="b", email="b@x.sn", password="x", role="admin")
        self.site = Site.objects.create(site_id="DKR_0001", name="S1")

    def test_suppression_reservee_aux_administrateurs(self):
        api = APIClient()
        api.force_authenticate(self.analyste)
        self.assertEqual(api.delete(f"/api/core/sites/{self.site.pk}/").status_code, 403)
        self.assertTrue(Site.objects.filter(pk=self.site.pk).exists())
        api.force_authenticate(self.admin)
        self.assertEqual(api.delete(f"/api/core/sites/{self.site.pk}/").status_code, 204)


class SynchroDemarrageSousVerrouTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_etape_sautee_si_la_synchro_planifiee_tourne(self):
        from fuel_tracking.management.commands import sync_recent_months as M

        cache.add(M.VERROUS["conso"], "beat", 60)
        with M.verrou("conso", attente_s=0) as ok:
            self.assertFalse(ok)
        self.assertEqual(cache.get(M.VERROUS["conso"]), "beat")          # le verrou de la tâche planifiée est intact
        cache.delete(M.VERROUS["conso"])
        with M.verrou("conso", attente_s=0) as ok:
            self.assertTrue(ok)
            self.assertEqual(cache.get(M.VERROUS["conso"]), "sync_recent_months")
        self.assertIsNone(cache.get(M.VERROUS["conso"]))                 # libéré en fin d'étape

    def test_verrous_identiques_a_ceux_des_taches(self):
        from fuel_tracking import tasks as T
        from fuel_tracking.management.commands import sync_recent_months as M

        self.assertEqual(M.VERROUS["faits"], T.DAILY_FACTS_LOCK)
        src = open(T.__file__).read()
        for nom in ("sync_fuel_consommation", "sync_enoc_fuel_movements", "sync_fuel_stock"):
            self.assertIn(f'@_exclusive("{nom}"', src)
            self.assertEqual(M.VERROUS[{"sync_fuel_consommation": "conso", "sync_enoc_fuel_movements": "enoc",
                                        "sync_fuel_stock": "stock"}[nom]], f"fuel_tracking:lock:{nom}")

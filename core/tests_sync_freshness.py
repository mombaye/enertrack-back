"""Fraîcheur des synchronisations : à jour, en retard, jamais ; accès authentifié ; contrôle horaire."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from core.sync_freshness import A_JOUR, EN_RETARD, JAMAIS, sync_freshness
from core.tasks import check_sync_freshness
from financial.models import FinancialConsoSyncRun
from fuel_tracking.models import FuelEnocSyncRun, FuelStockSyncRun


def run(model, status, minutes, **kw):
    t = timezone.now() - timedelta(minutes=minutes)
    return model.objects.create(status=status, started_at=t, finished_at=t, **kw)


class SyncFreshnessTests(TestCase):
    def etat(self, cle):
        return next(s for s in sync_freshness()["sources"] if s["cle"] == cle)

    def test_jamais_synchronise_n_est_pas_a_jour(self):
        s = self.etat("fuel_enoc")
        self.assertEqual(s["etat"], JAMAIS)
        self.assertIsNone(s["age_minutes"])
        self.assertIsNone(s["derniere_execution"])
        self.assertFalse(sync_freshness()["tout_a_jour"])

    def test_a_jour_puis_en_retard(self):
        run(FuelEnocSyncRun, "SUCCESS", 10)
        self.assertEqual(self.etat("fuel_enoc")["etat"], A_JOUR)
        FuelEnocSyncRun.objects.all().delete()
        run(FuelEnocSyncRun, "SUCCESS", 600)
        self.assertEqual(self.etat("fuel_enoc")["etat"], EN_RETARD)

    def test_echec_recent_ne_compte_pas_comme_succes(self):
        run(FuelStockSyncRun, "SUCCESS", 600)
        run(FuelStockSyncRun, "FAILED", 2, error_message="Snowflake injoignable")
        s = self.etat("fuel_stock")
        self.assertEqual(s["etat"], EN_RETARD)
        self.assertEqual(s["derniere_execution"]["statut"], "FAILED")
        self.assertEqual(s["derniere_execution"]["erreur"], "Snowflake injoignable")

    def test_connexion_snowflake(self):
        """Affichée dans l'en-tête de « Conso & estimation »."""
        self.assertIs(self.etat("financial_conso")["connecte"], False)            # jamais synchronisé
        run(FinancialConsoSyncRun, "SUCCESS", 40)
        run(FinancialConsoSyncRun, "RUNNING", 1)
        s = self.etat("financial_conso")
        self.assertEqual((s["connecte"], s["erreur_source"]), (True, None))       # une synchro en cours ne change rien
        run(FinancialConsoSyncRun, "SUCCESS", 10, snowflake_error="250001: ab12345.eu-west-1.snowflakecomputing.com injoignable")
        s = self.etat("financial_conso")
        self.assertEqual((s["etat"], s["connecte"]), (A_JOUR, False))             # exécution terminée, mais Snowflake illisible
        self.assertEqual(s["erreur_source"], "250001: [compte Snowflake] injoignable")
        FinancialConsoSyncRun.objects.all().delete()
        run(FinancialConsoSyncRun, "SUCCESS", 600)
        self.assertIs(self.etat("financial_conso")["connecte"], False)            # synchro en retard

    @override_settings(SYNC_FRESHNESS_MAX_AGE_MIN={"fuel_enoc": 1000})
    def test_delai_parametrable(self):
        run(FuelEnocSyncRun, "SUCCESS", 600)
        self.assertEqual(self.etat("fuel_enoc")["etat"], A_JOUR)

    def test_api_authentifiee(self):
        c = APIClient()
        self.assertEqual(c.get("/api/core/sync-freshness/").status_code, 401)
        c.force_authenticate(get_user_model().objects.create_user(username="u", password="x"))
        r = c.get("/api/core/sync-freshness/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()["sources"]), 5)

    def test_controle_horaire_signale_les_retards(self):
        with self.assertLogs("core.tasks", level="ERROR") as logs:
            out = check_sync_freshness()
        self.assertEqual(out["nb_en_alerte"], 5)
        self.assertTrue(any("Mouvements ENOC" in l and "JAMAIS" in l for l in logs.output))


class CompressionTests(TestCase):
    def test_reponse_json_compressee_si_le_client_l_accepte(self):
        c = APIClient()
        c.force_authenticate(get_user_model().objects.create_user(username="g", password="x"))
        r = c.get("/api/core/sync-freshness/", HTTP_ACCEPT_ENCODING="gzip")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers.get("Content-Encoding"), "gzip")
        self.assertIn("Accept-Encoding", r.headers.get("Vary", ""))


class MasquageTests(TestCase):
    @override_settings(SNOWFLAKE_ACCOUNT="ab12345.eu-west-1", SNOWFLAKE_USER="SVC_ENERTRACK")
    def test_compte_et_utilisateur_snowflake_jamais_affiches(self):
        run(FuelEnocSyncRun, "FAILED", 2, error_message=(
            "250001: Could not connect to ab12345.eu-west-1.snowflakecomputing.com:443 as SVC_ENERTRACK"))
        erreur = next(s for s in sync_freshness()["sources"] if s["cle"] == "fuel_enoc")["derniere_execution"]["erreur"]
        self.assertNotIn("ab12345", erreur)
        self.assertNotIn("SVC_ENERTRACK", erreur)
        self.assertIn("[compte Snowflake]", erreur)


class MessageConnexionSnowflakeTests(TestCase):
    def test_message_lisible_sans_texte_du_pilote(self):
        from certification.services.snowflake_service import message_connexion

        class OperationalError(Exception):
            errno = 250001

        msg = message_connexion(OperationalError("Could not connect to ab12345.snowflakecomputing.com"))
        self.assertEqual(msg, "Connexion Snowflake échouée : Snowflake injoignable (OperationalError 250001).")

    @override_settings(SNOWFLAKE_ACCOUNT="", SNOWFLAKE_USER="")
    def test_snowflake_non_configure(self):
        from certification.services.snowflake_service import SnowflakeConnectionError, SnowflakeService

        with self.assertRaisesMessage(SnowflakeConnectionError, "compte ou utilisateur non configuré"):
            SnowflakeService()._connect()

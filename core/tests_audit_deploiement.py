"""Commande audit_deploiement : lecture seule, tous les blocs s'exécutent, aucun secret affiché."""
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings

from estimation.models import EstimationBatch
from fuel_tracking.models import ClotureCarburantMois


@override_settings(FUEL_FINANCE_DESTINATAIRES=["finance-secret@example.com"], GRID_ESTIMATION_DESTINATAIRES=[])
class AuditDeploiementTests(TestCase):
    def lancer(self):
        out = StringIO()
        with mock.patch("enertrack_backend.celery.app.control.inspect") as insp:
            insp.return_value.ping.return_value = {"w1": {"ok": "pong"}}
            call_command("audit_deploiement", "--sans-esco", stdout=out)
        return out.getvalue()

    def test_tous_les_blocs_sans_ecriture_ni_secret(self):
        avant = (EstimationBatch.objects.count(), ClotureCarburantMois.objects.count())
        txt = self.lancer()
        for titre in ("1. Migrations", "2. Suivi Conso", "3. Clôture carburant", "4. Estimation GRID", "5. Tâches planifiées"):
            self.assertIn(titre, txt)
        self.assertNotIn("bloc en échec", txt)
        self.assertIn("période maximale : 366 jours", txt)
        self.assertIn("algorithme 1.1.1", txt)
        self.assertIn("destinataires Finance renseignés : 1 adresse(s)", txt)
        self.assertNotIn("finance-secret", txt)
        self.assertIn("toutes bornées dans le temps", txt)
        self.assertEqual(avant, (EstimationBatch.objects.count(), ClotureCarburantMois.objects.count()))

    def test_mois_a_envoyer_apres_la_cloture_importee(self):
        """Novembre, reçu de l'Excel de clôture, n'est pas « à envoyer » : c'est décembre, après le 05/01."""
        from fuel_tracking.tests_chaine_comptable import demarrage

        demarrage("A")
        txt = self.lancer()
        self.assertIn("clôture de départ : 2026-11, déjà reçue par la Finance", txt)
        self.assertIn("prochain mois à envoyer à la Finance : 2026-12, possible après le 05/01/2027", txt)
        self.assertNotIn("2026-11 — pas encore envoyé", txt)

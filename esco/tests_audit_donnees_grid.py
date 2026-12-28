from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from core.models import Site
from esco.management.commands import audit_donnees_grid as A

ROWS = [["Nbr de sites", 2], ["Site ID", "Typologie facturée", "Configuration", "Puissance Facturée", "O&M", "Fuel", "Grid"],
        ["DKR_0001", "A_Ax_GG", "Outdoor", 2500, 50000, 0, 300000], ["DKR_0002", None, "Indoor", "", 60000, None, 0],
        ["Total", None, None, None, 110000]]


class LireAktTest(SimpleTestCase):
    def test_absent_n_est_pas_zero(self):
        akt = A.lire_akt(ROWS)
        self.assertEqual(set(akt), {"DKR_0001", "DKR_0002"})
        self.assertEqual(akt["DKR_0001"]["redevance_fuel"], 0)
        self.assertIsNone(akt["DKR_0002"]["redevance_fuel"])
        self.assertIsNone(akt["DKR_0002"]["load"])
        self.assertNotIn("cible_grid", akt["DKR_0001"])          # colonne absente


class AuditTest(TestCase):
    def test_couverture_et_apport_du_closing(self):
        for i, typo in (("1", ""), ("2", "A_Ax_GG")):
            Site.objects.create(site_id=f"DKR_000{i}", invoice_payment="Aktivco", grid_fee=True, billing_typology=typo)
        Site.objects.create(site_id="DKR_0009", invoice_payment="Sonatel", grid_fee=True)
        out = StringIO()
        avant = Site.objects.count()
        with patch.object(A.Command, "_fichiers", return_value=[A.Path(__file__)]), \
                patch("fuel_tracking.services.stock_import_files.iter_sheets", return_value=[("Akt Inv. Senegal", ROWS)]):
            call_command("audit_donnees_grid", "--mois", "2026-11", stdout=out)
        t = out.getvalue()
        self.assertIn("2 sites attendus", t)
        self.assertRegex(t, r"Typologie facturée +1/2")
        self.assertRegex(t, r"Typologie facturée +1 sur 1 manquants")
        self.assertIn("1 sites avec une redevance grid : 1 attendus en base, 0 sans fiche, 0 avec une fiche", t)
        self.assertIn("reference monthly grid targets             colonne absente", t)
        self.assertEqual(Site.objects.count(), avant)

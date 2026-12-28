"""A9 : pont EnerTrack − Grid Manager refermé à 0, et commande de rejeu en mode « pont seul »."""
from decimal import Decimal as D
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase

from core.models import Site
from estimation.models import EstimationBatch, EstimationResult, ExternalEstimationUpload
from estimation.services import rejeu as R


class PontTests(TestCase):
    def setUp(self):
        s = {i: Site.objects.create(site_id=f"DKR_000{i}", name=f"S{i}") for i in range(1, 5)}
        b = EstimationBatch.objects.create(year=2026, month=7, status=EstimationBatch.Status.DONE)
        for i, kwh, mt in ((1, "1000", "180000"), (2, "500", "80000"), (3, "200", "40000")):
            EstimationResult.objects.create(batch=b, site=s[i], conso_estimee_kwh=D(kwh), montant_estime=D(mt), perimetre="IN_SCOPE")
        for i, kwh, mt, src in ((1, "900", "150000", "gFMS"), (2, "500", "75000", "gFMS"), (4, "300", "50000", "conso théorique"),
                                (3, "0", "0", "Hors Scope / Off-grid / Sntl")):   # écarté : hors périmètre, à 0 kWh
            ExternalEstimationUpload.objects.create(year=2026, month=7, site=s[i], site_id_raw=f"DKR_000{i}", conso_kwh=D(kwh),
                                                    montant=D(mt), source_raw=src)

    def test_pont_se_referme(self):
        x = R.pont(2026, 7)
        self.assertEqual((x["enertrack"], x["grid_manager"], x["ecart"]), (300000, 275000, 25000))
        self.assertEqual(x["perimetre_et_seul"], 40000)          # DKR_0003 estimé par EnerTrack seul
        self.assertEqual(x["perimetre_gm_seul"], -50000)         # DKR_0004 provisionné par le GM seul
        self.assertAlmostEqual(x["volume"], 100 * 150000 / 900, places=2)                     # DKR_0001 : +100 kWh au prix GM
        self.assertAlmostEqual(x["valorisation"], 1000 * (180 - 150000 / 900) + 500 * (160 - 150), places=2)
        self.assertEqual(x["reste"], 0)
        self.assertEqual(x["sites"], {"communs": 2, "et_seul": 1, "gm_seul": 1})

    def test_mois_entre(self):
        self.assertEqual(R.mois_entre("2026-11", "2027-02"), [(2026, 11), (2026, 12), (2027, 1), (2027, 2)])

    def test_commande_pont_seul_et_rejeu(self):
        out = StringIO()
        call_command("rejouer_batchs_grid", "--de", "2026-07", "--a", "2026-08", "--sans-rejeu", stdout=out)
        self.assertIn("2026-07", out.getvalue())
        self.assertIn("provision du Grid Manager non importée", out.getvalue())   # août : pas de fichier Provisions
        with mock.patch.object(R, "rejouer", return_value={"sites": 3, "kwh": 1700.0, "montant": 300000.0, "cosphi": None}) as rj:
            out = StringIO()
            call_command("rejouer_batchs_grid", "--de", "2026-07", "--a", "2026-07", stdout=out)
            rj.assert_called_once()
        self.assertIn("terminé : 3 sites", out.getvalue())
        self.assertTrue(R.excel([R.pont(2026, 7)], {"2026-07": R.totaux_batch(2026, 7)}).startswith(b"PK"))

    def test_rejouer_attend_la_fin(self):
        b = EstimationBatch.objects.get(year=2026, month=7)
        with mock.patch("estimation.views._reset_and_launch", return_value=(b, False, False)), mock.patch.object(R.time, "sleep"):
            self.assertEqual(R.rejouer(2026, 7)["montant"], 300000)
        EstimationBatch.objects.filter(pk=b.pk).update(status=EstimationBatch.Status.FAILED)
        with mock.patch("estimation.views._reset_and_launch", return_value=(b, False, False)), self.assertRaises(RuntimeError):
            R.rejouer(2026, 7)

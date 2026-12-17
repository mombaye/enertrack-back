"""Diagnostic des paliers de consommation (16/12/2026) — lecture seule."""
from datetime import datetime
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from fuel_tracking.management.commands import diag_paliers_conso as D


class HelpersTests(SimpleTestCase):
    def test_palier_et_sous_palier(self):
        self.assertEqual(D.palier("Site facturé avec GE"), D.AVEC)
        self.assertEqual(D.palier(" site facturé  sans GE"), D.SANS)
        self.assertEqual(D.palier("Site Hors Scope ESCO"), D.HORS)
        self.assertEqual(D.palier(None), D.ND)
        self.assertIsNone(D.sous_palier(D.AVEC, "Hybrid Solar", True, True))
        self.assertEqual(D.sous_palier(D.SANS, "Pure Solar", True, False), D.SP_GE)
        self.assertEqual(D.sous_palier(D.SANS, "Pure Solar", False, True), D.SP_PS)
        self.assertEqual(D.sous_palier(D.SANS, "Good Grid - Solar", False, True), D.SP_GG)
        self.assertEqual(D.sous_palier(D.SANS, "Pure Solar", False, False), D.SP_RIEN)

    def test_quantite_ticket(self):
        self.assertEqual(D.qte(True, None, 200, 300, 400), 200.0)
        self.assertEqual(D.qte(False, None, None, None, 150), 150.0)
        self.assertIsNone(D.qte(True, None, None, None, 150))


class CommandeTests(TestCase):
    def test_sans_base_ge(self):
        with self.assertRaises(CommandError):
            call_command("diag_paliers_conso", "--mois", "2026-11", stdout=StringIO())

    def test_paliers(self):
        from fuel_tracking.models import (FuelEnocMovement as EM, FuelEnocQualifiedMovement as EQ, FuelImportBatch as B,
                                          FuelImportRow as R)

        b = B.objects.create(source_type="BASE_GE", file_name="Base_GE_VF7.xlsx", file_hash="c" * 64, file_size=1, status="ACCEPTED")
        for n, (sid, statut, det, typ) in enumerate((("PS_0001", "Site facturé sans GE", "Pure Solar", None),
                                                     ("PS_0002", "Site facturé sans GE", "Pure Solar", None),
                                                     ("GE_0001", "Site facturé avec GE", "Hybrid Solar", "SDMO - K22"))):
            R.objects.create(batch=b, row_number=n, site_id_raw=sid, site_id_resolved=sid, validation_status="ACCEPTED",
                             raw_payload={"type_ge": typ, "inventaire": {"statut_facture_ge": statut, "details_typologie_facturee_standard": det}})
        t = timezone.make_aware(datetime(2026, 11, 10, 9))
        EQ.objects.create(enoc_movement=EM.objects.create(source_id="X1"), enoc_reference="FUEL-X1", site_id_resolved="PS_0001",
                          type_family="TRUCK", raw_status="closed", requested_at=t, actual_operation_at=t, actual_quantity_l=Decimal(120))
        out = StringIO()
        call_command("diag_paliers_conso", "--mois", "2026-11", stdout=out)
        txt = out.getvalue()
        self.assertIn("Site facturé sans GE › Pure Solar boosté", txt)
        self.assertIn("Site facturé sans GE › Sans carburant", txt)
        self.assertIn("ABSENTS du tableau Suivi Carburant : 1 sites, 120 L", txt)
        self.assertIn("PS_0001", txt)
        import os
        import openpyxl
        call_command("diag_paliers_conso", "--mois", "2026-11", "--xlsx", "/tmp/diag_paliers_test.xlsx", stdout=StringIO())
        wb = openpyxl.load_workbook("/tmp/diag_paliers_test.xlsx")
        self.assertEqual(wb.sheetnames, ["Lisez-moi", "Sites"])
        self.assertEqual(wb["Sites"].max_row, 4)
        os.remove("/tmp/diag_paliers_test.xlsx")

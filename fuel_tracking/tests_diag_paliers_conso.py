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
        # 17/12 : ticket validé en attente (règle G) et ponction GE_0001 → PS_0002
        EQ.objects.create(enoc_movement=EM.objects.create(source_id="X2"), enoc_reference="FUEL-X2", site_id_resolved="PS_0002",
                          type_family="TRUCK", raw_status="validated", requested_at=t, approved_quantity_l=Decimal(40))
        EQ.objects.create(enoc_movement=EM.objects.create(source_id="X3"), enoc_reference="FUEL-X3", site_id_resolved="PS_0002",
                          type_family="PONCTION", raw_status="done", requested_at=t, actual_operation_at=t,
                          actual_quantity_l=Decimal(60), ponction_source_site_resolved="GE_0001")
        EQ.objects.create(enoc_movement=EM.objects.create(source_id="X4"), enoc_reference="FUEL-X4", site_id_resolved="PS_0002",
                          type_family="PONCTION", raw_status="rejected", requested_at=t, approved_quantity_l=Decimal(999),
                          ponction_source_site_resolved="GE_0001")
        out = StringIO()
        call_command("diag_paliers_conso", "--mois", "2026-11", stdout=out)
        txt = out.getvalue()
        self.assertIn("Site facturé sans GE › Pure Solar boosté", txt)
        self.assertNotIn("Sans carburant", txt.split("\n\n")[1])   # PS_0002 reclassé : attente + ponction
        self.assertIn("PS_0001", txt)
        self.assertRegex(txt, r"conso proposée .*: 2 sites, 220 L")   # 120 livré + 40 attente + 60 ponction
        self.assertIn("Ponctions du mois : 1 tickets, 60 L", txt)
        self.assertRegex(txt, r"dont prises sur un site AU TABLEAU : 1 tickets, 60 L")
        self.assertIn("À COMPLÉTER DANS LA BASE GE — 0 site", txt)
        import os
        import tempfile

        import openpyxl
        chemin = os.path.join(tempfile.mkdtemp(), "diag.xlsx")
        call_command("diag_paliers_conso", "--mois", "2026-11", "--xlsx", chemin, stdout=StringIO())
        wb = openpyxl.load_workbook(chemin)
        self.assertEqual(wb.sheetnames, ["Lisez-moi", "Synthèse", "Sites", "Ponctions", "Base GE à compléter",
                                         "Facturation à vérifier", "Hors scope au tableau"])
        self.assertEqual(wb["Sites"].max_row, 4)
        sites = {r[0]: r for r in wb["Sites"].iter_rows(min_row=2, values_only=True)}
        cols = [c.value for c in wb["Sites"][1]]
        self.assertEqual(sites["GE_0001"][cols.index("ponction_donnee_l")], 60)
        self.assertEqual(sites["PS_0002"][cols.index("conso_proposee_l")], 100)
        self.assertEqual(wb["Ponctions"].max_row, 2)
        self.assertEqual(wb["Synthèse"]["A2"].value, "Site facturé avec GE")
        os.remove(chemin)

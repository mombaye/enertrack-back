"""export_tickets_enoc_zero : tickets ENOC à niveau avant 0 L / 0 cm, export Excel en lecture seule."""
import tempfile
from datetime import datetime
from decimal import Decimal as D
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from openpyxl import load_workbook

from fuel_tracking.management.commands.export_tickets_enoc_zero import indice
from fuel_tracking.models import FuelEnocMovement, FuelEnocQualifiedMovement


def _t(ref, statut="validated", approuve=100, avant_l=0, avant_cm=None, livre=None, apres_l=None, apres_cm=None,
       famille="TRUCK", jour=15):
    raw = FuelEnocMovement.objects.create(source_id=ref, request_code=ref, status=statut)
    return FuelEnocQualifiedMovement.objects.create(
        enoc_movement=raw, enoc_reference=ref, raw_status=statut, type_family=famille, site_id_resolved="DKR_0001",
        requested_at=timezone.make_aware(datetime(2026, 11, jour, 9, 0)), approved_quantity_l=approuve,
        tank_level_before_l=avant_l, tank_level_before_cm=avant_cm, actual_quantity_l=livre,
        tank_level_after_l=apres_l, tank_level_after_cm=apres_cm, technician_name="Tech", proof_count=2,
        proof_urls_or_ids=["p1", "p2"], comment="RAS")


class IndiceTests(TestCase):
    def base(self, **kw):
        d = {"actual_quantity_l": D("500"), "tank_level_after_l": None, "tank_level_after_cm": None}
        d.update(kw)
        return indice(d)[0]

    def test_indices(self):
        self.assertEqual(self.base(tank_level_after_l=D("520")), "VIDE_PLAUSIBLE")
        self.assertEqual(self.base(tank_level_after_l=D("900")), "ZERO_PAR_DEFAUT")
        self.assertEqual(self.base(tank_level_after_l=D("300")), "INCOHERENT")
        self.assertEqual(self.base(), "NON_VERIFIABLE")
        self.assertEqual(self.base(tank_level_after_cm=D("80")), "APRES_CM_SEUL")
        self.assertEqual(self.base(tank_level_after_l=D("520"), actual_quantity_l=None), "NON_VERIFIABLE")


class ExportTests(TestCase):
    def setUp(self):
        _t("FUEL-A", statut="done", livre=500, apres_l=510)       # clôturé, 0 plausible
        _t("FUEL-B", livre=500, apres_l=900)                      # 0 par défaut
        _t("FUEL-C", avant_l=None, avant_cm=0)                    # vide / 0 cm : retenu, non vérifiable
        _t("FUEL-D", avant_l=120)                                 # niveau renseigné : exclu
        _t("FUEL-E", statut="rejected")                           # rejeté : exclu
        _t("FUEL-F", statut="pending", approuve=None)             # en attente : seulement avec --tous-statuts
        _t("FUEL-G", famille="PONCTION")                          # pas un ravitaillement : exclu
        _t("FUEL-H", jour=1, livre=10, apres_l=10)
        FuelEnocQualifiedMovement.objects.filter(enoc_reference="FUEL-H").update(
            requested_at=timezone.make_aware(datetime(2026, 10, 31, 9, 0)))   # autre mois : exclu

    def run_cmd(self, *extra):
        out = Path(tempfile.mkdtemp()) / "t.xlsx"
        buf = StringIO()
        call_command("export_tickets_enoc_zero", "--mois", "2026-11", "--sortie", str(out), *extra, stdout=buf)
        return buf.getvalue(), load_workbook(out)

    def test_export_par_defaut(self):
        txt, wb = self.run_cmd()
        self.assertIn("(demandes validées ou clôturées, avec quantité approuvée) : 3", txt)
        self.assertIn("dont clôturés (opération saisie) : 1 · validés jamais clôturés : 2", txt)
        self.assertIn("Rien n'a été modifié.", txt)
        ws = wb["Tickets"]
        refs = {r[0]: r for r in ws.iter_rows(min_row=2, values_only=True)}
        self.assertEqual(set(refs), {"FUEL-A", "FUEL-B", "FUEL-C"})
        self.assertEqual(refs["FUEL-A"][15], "VIDE_PLAUSIBLE")
        self.assertEqual(refs["FUEL-B"][15], "ZERO_PAR_DEFAUT")
        self.assertEqual(refs["FUEL-C"][15], "NON_VERIFIABLE")
        self.assertEqual((refs["FUEL-A"][19], refs["FUEL-A"][23], refs["FUEL-A"][24]), ("Tech", 2, "p1 ; p2"))

    def test_tous_statuts(self):
        txt, wb = self.run_cmd("--tous-statuts")
        self.assertIn("(demandes non rejetées) : 4", txt)
        self.assertIn("FUEL-F", {r[0] for r in wb["Tickets"].iter_rows(min_row=2, values_only=True)})

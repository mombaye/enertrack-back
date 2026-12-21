"""Relevés de terrain ENOC (fuel_declarations, codes REL-…) : copie dans le registre et priorité pour le stock final
(décision de l'utilisateur du 21/12/2026 : ± 3 j, cm → barème avec réserve, 0 L gardé)."""
from datetime import date, datetime, timedelta

from django.test import TestCase, override_settings
from django.utils import timezone

from fuel_tracking.models import FuelStockObservation as Obs
from fuel_tracking.services import releves_terrain_enoc as TE
from fuel_tracking.tests_mvp_stock_conso import MvpAppBase


def _doc(code, site="DKR_0001", jour="2026-11-30", litres=None, cm=None, h=None, status="submitted"):
    return {"code": code, "type": "releve_terrain", "site_id": site, "site_name": "X", "date_releve": jour, "level_liters": litres,
            "level_cm": cm, "hour_meter": h, "status": status, "source": "excel", "import_file": "releves.xlsx"}


class ImportTests(TestCase):
    def test_import_mise_a_jour_annulation_et_zero(self):
        s = TE.importer([_doc("REL-1", litres=605.5, h=2659), _doc("REL-2", site="DKR_0002", litres=0), _doc("REL-3", cm=45),
                         _doc("REL-4", jour=None, litres=10), {"type": "vol", "code": "VOL-1", "site_id": "DKR_0001"}])
        self.assertEqual((s["lus"], s["crees"]), (3, 3))
        o = Obs.objects.get(source_event_id="REL:REL-1")
        self.assertEqual((o.source_type, float(o.level_liters), float(o.hour_meter)), ("ENOC_TERRAIN", 605.5, 2659.0))
        self.assertEqual(float(Obs.objects.get(source_event_id="REL:REL-2").level_liters), 0.0)   # 0 L gardé
        self.assertEqual(TE.importer([_doc("REL-1", litres=605.5, h=2659)])["inchanges"], 1)
        self.assertEqual(TE.importer([_doc("REL-1", litres=600, h=2659)])["mis_a_jour"], 1)
        self.assertEqual(float(Obs.objects.get(source_event_id="REL:REL-1").level_liters), 600.0)
        TE.importer([_doc("REL-1", litres=600, h=2659, status="cancelled")])
        self.assertEqual(Obs.objects.get(source_event_id="REL:REL-1").validation_status, "REJECTED")
        lus = TE.releves(["DKR_0001", "DKR_0002"], date(2026, 11, 1), date(2026, 11, 30))
        self.assertNotIn(("DKR_0001", date(2026, 11, 30)), lus)                       # annulé : ignoré
        self.assertEqual(lus[("DKR_0002", date(2026, 11, 30))]["litres"], 0.0)

    def test_jour_final_le_plus_proche_a_plus_ou_moins_3_jours(self):
        D = date(2026, 11, 30)
        lus = {("A", date(2026, 11, 27)): {"litres": 100}, ("A", date(2026, 12, 3)): {"litres": 90}, ("A", date(2026, 12, 4)): {"litres": 1}}
        self.assertEqual(TE.jour_final("A", D, lus), date(2026, 11, 27))             # égalité 3 j : dans le mois
        self.assertEqual(TE.jour_final("A", D, lus, apres=date(2026, 11, 27)), date(2026, 12, 3))
        self.assertIsNone(TE.jour_final("A", D, {("A", date(2026, 11, 26)): {"litres": 5}}))   # 4 j : hors fenêtre
        self.assertIsNone(TE.jour_final("A", D, {("A", D): {"litres": None, "compteur": 10}}))
        self.assertIsNone(TE.jour_final("A", D, {("A", D): {"litres": 9000}}, admis=lambda v: v < 2000))


class BilanTerrainEnocTests(MvpAppBase):
    def test_terrain_enoc_passe_devant_un_releve_plus_proche(self):
        self.closing_initial(500, self.start + timedelta(hours=1))
        self.enoc_level(320, self.end - timedelta(hours=3))
        self.obs(280, self.end - timedelta(days=2), source="ENOC_TERRAIN")
        r = self.compute()["DKR_0001"]

        self.assertEqual((r["source_stock_final"], float(r["stock_final_l"])), ("ENOC_TERRAIN", 280.0))
        with override_settings(FUEL_TERRAIN_ENOC_PRIORITE=False):
            r = self.compute()["DKR_0001"]
        self.assertEqual((r["source_stock_final"], float(r["stock_final_l"])), ("ENOC", 320.0))


class ComparaisonTests(TestCase):
    def test_sites_changes_et_resume(self):
        from fuel_tracking.management.commands.comparer_releves_terrain_enoc import changements, resume

        av = {"A": {"ini_l": 100.0, "fin_l": None, "fin_date": "2026-11-30", "var_l": None, "theo_l": 50.0, "ecart_l": None,
                    "alerte": None, "fin_src": None},
              "B": {"ini_l": 100.0, "fin_l": 40.0, "fin_date": "2026-11-30", "var_l": 60.0, "theo_l": 50.0, "ecart_l": 10.0,
                    "alerte": None, "fin_src": "X"}}
        ap = {"A": {**av["A"], "fin_l": 60.0, "fin_date": "2026-11-28", "var_l": 40.0, "ecart_l": -10.0, "fin_src": "T"},
              "B": dict(av["B"])}
        self.assertEqual([c[0] for c in changements(av, ap)], ["A"])
        r = resume(ap)
        self.assertEqual((r["fin"], r["var"], r["both"], r["sv"], r["st"]), (2, 2, 2, 100.0, 100.0))

"""Options C et D (propositions du Fuel Manager du 15/12/2026, désactivées par défaut) sur les relevés ENOC."""
from datetime import datetime

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from fuel_tracking.services import stock_initial_sources as S
from fuel_tracking.services import tank_conversion as TC

# cuve 100 × 100 × 100 cm, plaque 1 000 L : 1 cm = 10 L
HC5000 = TC.TankSpec("MBR_1018", "1", family="rect", d1=100, d2=100, d3=100, plate_capacity_l=1000, validated=True, status="VALIDEE")


def ticket(**kw):
    t = timezone.make_aware(datetime(2026, 11, 19, 17, 34))
    base = {"id": 1, "site_id_resolved": "MBR_1018", "enoc_reference": "FUEL-261119-GV", "type_family": "TOTAL_CARD",
            "raw_status": "done", "requested_at": t, "actual_operation_at": t.replace(hour=22, minute=1), "planned_at": None,
            "approved_at": None, "tank_level_before_l": 0, "tank_level_before_cm": None, "tank_level_after_l": 100,
            "tank_level_after_cm": 13.5, "actual_quantity_l": 100, "approved_quantity_l": 100,
            "generator_hourmeter_before_h": 0, "generator_hourmeter_after_h": 15295, "field_sources": {}, "comment": ""}
    base.update(kw)
    return base


def apres(out):
    return [x for lst in out.values() for x in lst if x["type"] == "apres"]


class OptionCTests(SimpleTestCase):
    def test_sans_option_la_quantite_livree_est_prise_pour_le_niveau(self):
        self.assertEqual(apres(S.refuel_readings([ticket()], {"MBR_1018": [HC5000]}))[0]["litres"], 100)

    @override_settings(FUEL_ENOC_CM_CONVERTI=True)
    def test_niveau_apres_egal_quantite_hauteur_convertie(self):
        x = apres(S.refuel_readings([ticket()], {"MBR_1018": [HC5000]}))[0]
        self.assertAlmostEqual(x["litres"], 135.0)
        self.assertTrue(x["cm_converti"])
        self.assertNotEqual(x["litres"], 100)

    @override_settings(FUEL_ENOC_CM_CONVERTI=True)
    def test_sans_cuve_rien_n_est_invente(self):
        out = S.refuel_readings([ticket()], {})
        self.assertEqual(apres(out)[0]["litres"], 100)   # pas de cuve : ancienne règle, pas de conversion inventée

    @override_settings(FUEL_ENOC_CM_CONVERTI=True)
    def test_niveau_apres_mesure_en_litres_garde(self):
        x = apres(S.refuel_readings([ticket(tank_level_after_l=900, tank_level_after_cm=40)], {"MBR_1018": [HC5000]}))[0]
        self.assertEqual(x["litres"], 900)


class OptionDTests(SimpleTestCase):
    def setUp(self):
        self.refuels = [{"type": "apres_estime", "heure": "2026-11-30T15:00", "litres": 600, "cloture": True, "ref": "X"}]
        self.files = [{"type": "gardien_fichier", "heure": "2026-11-30T08:00", "litres": 450}]

    def test_sans_option_ticket_recent_ecarte_masque_le_gardiennage(self):
        g = S.enoc_reading(None, self.refuels, self.files)
        self.assertIsNone(S.enoc_litres_retenables(g, None)[0])

    @override_settings(FUEL_ENOC_PLUS_RECENT_VALABLE=True)
    def test_plus_recent_utilisable_retenu(self):
        g = S.enoc_reading(None, self.refuels, self.files)
        self.assertEqual(S.enoc_litres_retenables(g, None)[0], 450)

    @override_settings(FUEL_ENOC_PLUS_RECENT_VALABLE=True)
    def test_ticket_non_cloture_avant_plus_approuve_reste_le_plus_recent(self):
        refuels = [{"type": "avant", "heure": "2026-11-30T23:04", "litres": 2, "approuve_l": 100, "cloture": False, "ref": "HN"}]
        g = S.enoc_reading(None, refuels, self.files)
        self.assertEqual(S.enoc_litres_retenables(g, None)[0], 102)   # FUEL-261119-HN : 2 L + 100 L approuvés

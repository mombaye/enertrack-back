"""Point 3 (17/12/2026) : conso et stock estimés des sites sans variation de stock mais avec preuve de conso."""
from django.test import SimpleTestCase, override_settings

from fuel_tracking.services import conso_estimee as CE

RAV = {"source": "ENOC", "eydon_l": 500.0, "carte_total_l": 0.0, "ajout_l": 100.0, "retrait_l": 50.0, "vole_retenu_l": 0.0,
       "vidange_retenu_l": 0.0}


def ligne(theo=None, fms=None, var=None, ini=None, fin=None, rav=RAV, **kw):
    return {"analyse_variation": {"variation_l": var, "conso_theorique_retenue_l": theo, "conso_theorique_motif": "PRP n.d.",
                                  "variation_motif": "stock final retenu n.d."},
            "estimation_theorique": {"conso_fuel_sensor_l": fms}, "ravitaillement": rav,
            "stock_initial_sources": {"retenue_l": ini}, "stock_final_sources": {"retenue_l": fin}, **kw}


@override_settings(FUEL_CONSO_ESTIMEE_SANS_VARIATION=True)
class ConsoEstimeeTests(SimpleTestCase):
    def test_variation_calculee_rien_a_estimer(self):
        self.assertFalse(CE.bloc(ligne(theo=300.0, var=280.0))["applicable"])
        self.assertFalse(CE.bloc(ligne(theo=None, boost={"sous_palier": "Pure Solar boosté"}))["applicable"])

    def test_theorique_puis_stock_final(self):
        b = CE.bloc(ligne(theo=300.0, fms=250.0, ini=1000.0), cap=2000.0)
        self.assertEqual((b["conso_l"], b["source"]), (300.0, CE.SRC_THEO))   # théorique prioritaire, jamais additionnée
        self.assertEqual(b["stock_final_l"], 1250.0)   # 1000 + 600 − 50 − 300
        self.assertIn("conso estimée 300 L", b["stock_final_calcul"])
        self.assertIsNone(b["stock_initial_l"])

    def test_fuel_sensor_a_defaut(self):
        b = CE.bloc(ligne(fms=120.0, fin=800.0), cap=None)
        self.assertEqual((b["conso_l"], b["source"]), (120.0, CE.SRC_FMS))
        self.assertEqual(b["stock_initial_l"], 370.0)   # 800 − 600 + 50 + 120
        self.assertIsNone(b["stock_final_l"])

    def test_bornes(self):
        self.assertEqual(CE.bloc(ligne(theo=5000.0, ini=100.0))["stock_final_l"], 0.0)
        b = CE.bloc(ligne(theo=0.0, ini=1800.0), cap=2000.0)
        self.assertEqual(b["stock_final_l"], 2000.0)
        self.assertIn("plafonné", b["stock_final_calcul"])
        self.assertIn("GE à l'arrêt", b["motif"])

    def test_sans_preuve_ni_mouvements(self):
        b = CE.bloc(ligne(ini=1000.0))
        self.assertTrue(b["applicable"])
        self.assertIsNone(b["conso_l"])
        self.assertIsNone(b["stock_final_l"])
        b = CE.bloc(ligne(theo=300.0, ini=1000.0, rav={"source": None}))
        self.assertIsNone(b["stock_final_l"])
        self.assertIn("mouvements ENOC non lus", b["stock_final_motif"])

    @override_settings(FUEL_CONSO_ESTIMEE_SANS_VARIATION=False)
    def test_desactive(self):
        self.assertFalse(CE.bloc(ligne(theo=300.0, ini=1000.0))["applicable"])

    def test_synthese(self):
        rows = [{"conso_estimee": CE.bloc(ligne(theo=300.0, ini=1000.0))}, {"conso_estimee": CE.bloc(ligne(fms=100.0))},
                {"conso_estimee": CE.bloc(ligne())}, {"conso_estimee": CE.bloc(ligne(theo=1.0, var=1.0))}]
        s = CE.synthese(rows)
        self.assertEqual((s["sites_sans_variation"], s["sites_sans_preuve"], s["conso_l"]), (3, 1, 400.0))
        self.assertEqual(s["par_source"][CE.SRC_THEO], {"sites": 1, "conso_l": 300.0})
        self.assertEqual(s["stock_final_estime"], {"sites": 1, "stock_l": 1250.0})

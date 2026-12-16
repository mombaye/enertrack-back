"""audit_variation_mois : fonctions de classement (lecture seule)."""
from datetime import date

from django.test import SimpleTestCase

from fuel_tracking.management.commands import audit_variation_mois as A


class AuditTests(SimpleTestCase):
    def test_tranche(self):
        self.assertTrue(A.tranche(0).startswith("dans la fenêtre"))
        self.assertEqual(A.tranche(-20), "J−30 à J−16")
        self.assertEqual(A.tranche(8), "J+6 à J+10")
        self.assertEqual(A.tranche(-40), "plus loin")

    def test_plus_proche(self):
        fin = date(2026, 11, 30)
        j = [date(2026, 11, 28), date(2026, 12, 2), date(2026, 11, 10)]
        self.assertEqual(A.plus_proche(j, fin, None), date(2026, 11, 28))          # à égalité : avant la fin
        self.assertEqual(A.plus_proche(j, fin, date(2026, 11, 29)), date(2026, 12, 2))   # après la date initiale seulement
        self.assertIsNone(A.plus_proche(j, fin, date(2026, 12, 5)))

    def test_cause_negative(self):
        t = [{"qte": 300, "statut": "FUEL-1 rejected/NON_INTEGRABLE 300 L"}]
        self.assertTrue(A.cause_negative(-400, t, "a → b").startswith("livraison probable non comptée : ticket FUEL-1"))
        self.assertTrue(A.cause_negative(-1000, t, "a → b").startswith("tickets non comptés, mais trop petits"))
        self.assertIn("instruments différents", A.cause_negative(-200, [], "Relevé de terrain → Fuel Sensor FMS"))
        self.assertIn("à vérifier", A.cause_negative(-200, [], "Refueling ENOC → Refueling ENOC"))


class ClasseurTests(SimpleTestCase):
    def test_onglets(self):
        wb = A.classeur_audit("11/2026", [("Situation", "Sites du tableau", 2, None)],
                              [{"site": "DKR_0001", "etat": "n.d.", "var": None, "motif": "stock final retenu n.d."}],
                              [{"site": "DKR_0001", "cas": "aucune mesure", "jours": None}],
                              [{"site": "DKR_0002", "var": -300, "cause": "relevé à vérifier"}], [])
        self.assertEqual(wb.sheetnames, ["Lisez-moi", "Synthèse", "Tous les sites", "Stock de fin n.d.", "Variations négatives",
                                         "Stock de début n.d."])
        ws = wb["Tous les sites"]
        self.assertEqual((ws["A2"].value, ws["C2"].value), ("DKR_0001", None))   # n.d. reste vide, jamais 0
        self.assertEqual(wb["Variations négatives"]["B2"].value, -300)

"""Lot R1 (addendum PO-1, 17/12/2026) : règle UNIQUE de certification — critères A1 (même statut sur les 3 écrans) et
A2 (seuil changé → tous recalculés, version et auteur tracés)."""
from datetime import date

from django.test import TestCase

from fuel_tracking.models import RegleCertification
from fuel_tracking.services import regle_certification as RC


class RegleUniqueTests(TestCase):
    def setUp(self):
        RC.vider_cache()

    def test_version_initiale_creee_par_la_migration(self):
        r = RC.regle(date(2026, 11, 30))
        self.assertEqual((r["version"], r["seuil_fixe_l"], r["seuil_pct"], r["garde_fou_theo_max_l"], r["ratio_min"], r["ratio_max"]),
                         ("R1-2026-12-17", 50.0, 5.0, 100.0, 0.5, 1.5))
        self.assertTrue(r["garde_fou_actif"])
        self.assertIn("Steve", r["auteur"])

    def test_verdicts(self):
        c = RC.certifier
        self.assertEqual(c(1000, 960)["statut"], RC.CERTIFIE)            # écart 40 ≤ max(50 ; 50)
        self.assertEqual(c(2000, 1901)["statut"], RC.CERTIFIE)           # écart 99 ≤ 100 (5 %)
        self.assertEqual(c(2000, 1899)["statut"], RC.NON_CERTIFIE)       # écart 101 > 100
        self.assertEqual(c(80, 60)["statut"], RC.CERTIFIE)               # petit site, ratio 0,75
        x = c(80, 125)                                                   # écart 45 ≤ 50 mais ratio 1,56 > 1,5
        self.assertEqual((x["statut"], x["garde_fou"]), (RC.NON_CERTIFIE, True))
        self.assertIn("garde-fou", x["motif"])
        self.assertEqual(c(0, 0)["statut"], RC.CERTIFIE)
        self.assertEqual(c(0, 20)["statut"], RC.NON_CERTIFIE)            # théorique nulle, conso non nulle
        self.assertEqual(c(1000, -30)["statut"], RC.NON_CERTIFIE)        # variation négative
        self.assertIn("négative", c(1000, -30)["motif"])

    def test_null_n_est_jamais_zero(self):
        for theo, ret in ((None, 100), (100, None), (None, None)):
            x = RC.certifier(theo, ret)
            self.assertEqual(x["statut"], RC.NON_CALCULABLE)
            self.assertIsNone(x["ecart_l"])

    def test_a2_nouvelle_version_recalcule_tout_et_trace_l_auteur(self):
        self.assertEqual(RC.certifier(1000, 930, jour=date(2027, 1, 31))["statut"], RC.NON_CERTIFIE)   # 70 > 50
        RegleCertification.objects.create(version="R1-2027-01", seuil_fixe_l=80, seuil_pct=5, en_vigueur_du=date(2027, 1, 1),
                                          auteur="Fuel Manager", created_by="admin")
        x = RC.certifier(1000, 930, jour=date(2027, 1, 31))      # cache vidé par le signal : nouvelle règle lue
        self.assertEqual((x["statut"], x["regle_version"]), (RC.CERTIFIE, "R1-2027-01"))
        self.assertEqual(RC.regle(date(2027, 1, 31))["auteur"], "Fuel Manager")
        # le mois antérieur garde la règle qui était en vigueur
        self.assertEqual(RC.certifier(1000, 930, jour=date(2026, 11, 30))["regle_version"], "R1-2026-12-17")

    def test_a1_meme_statut_sur_les_trois_ecrans(self):
        """Suivis Consommations, Contrôle CPH et Validation conso appellent la MÊME fonction (aucune copie de la règle) :
        mêmes entrées → même statut, Decimal ou float."""
        import inspect
        from decimal import Decimal

        from fuel_tracking.services import cph_engine as E
        from fuel_tracking.services import stock_initial_sources as S
        from fuel_tracking.services import validation_v12 as V

        self.assertIs(E.certifier, RC.certifier)
        for mod in (S.stock_vs_theoretical, V._finish):
            self.assertIn("from fuel_tracking.services.regle_certification import certifier", inspect.getsource(mod))
        for theo, ret in ((1000.0, 960.0), (1000.0, 900.0), (80.0, 125.0), (500.0, -10.0), (None, 10.0)):
            attendu = RC.certifier(theo, ret)["statut"]
            dec = RC.certifier(None if theo is None else Decimal(str(theo)), Decimal(str(ret)))["statut"]
            self.assertEqual(dec, attendu)

"""diag_variation_excedent : ratios et classement de l'excédent variation − théorique (lecture seule)."""
from django.test import SimpleTestCase

from fuel_tracking.management.commands import diag_variation_excedent as D


class AnalyserTests(SimpleTestCase):
    def test_classement(self):
        s = lambda site, t, v, val=0, dbl=0: {"site": site, "theo": t, "var": v, "validees": val, "doublons": dbl}  # noqa: E731
        x = D.analyser([s("A", 100, 300, val=250, dbl=200),   # excédent 200 ≤ validées 250
                        s("B", 100, 400, val=100),            # excédent 300 > validées 100 : mixte
                        s("C", 100, 250),                     # sans ticket validé
                        s("D", 100, 90)])                     # sous la théorie
        self.assertEqual((x["theo"], x["var"], x["pct"]), (400, 1040, 260.0))
        self.assertEqual((x["pct_sans_doublons"], x["pct_sans_validees"]), (210.0, 172.5))
        self.assertEqual(x["classe"], {"A": D.VALIDEES, "B": D.PARTIEL, "C": D.AUTRE})
        self.assertEqual((x["excedent_l"], x["sites_excedent"], x["excedent_couvert_validees_l"]), (650, 3, 300))
        self.assertEqual(D.analyser([])["pct"], None)
        self.assertEqual(D.analyser([s("Z", 0, 50)])["classe"], {"Z": D.THEO_ZERO})   # théorique 0 : jamais de division

    def test_ventiler(self):
        v = D.ventiler([{"theo": 100, "var": 300, "sources": "terrain → FMS"}, {"theo": 100, "var": 100, "sources": "FMS → FMS"},
                        {"theo": 0, "var": 50, "sources": "terrain → FMS"}, {"theo": 0, "var": 10}], "sources")
        self.assertEqual(v[0], ("terrain → FMS", 2, 100, 350, 350.0, 3.0))
        self.assertEqual(v[-1], ("FMS → FMS", 1, 100, 100, 100.0, 1.0))
        self.assertIn(("n.d.", 1, 0, 10, None, None), v)


class BaisseSansMarcheTests(SimpleTestCase):
    def test_seuils(self):
        s = lambda t, v, h, tm="FMS": {"theo": t, "var": v, "tm_h": h, "tm": tm}  # noqa: E731
        self.assertTrue(D.baisse_sans_marche(s(0, 859, 0), 0, 3))
        self.assertFalse(D.baisse_sans_marche(s(0, 80, 0), 24, 3))        # baisse < 100 L
        self.assertFalse(D.baisse_sans_marche(s(30, 60, 10), 24, 2))      # 60 L : trop faible
        self.assertFalse(D.baisse_sans_marche(s(400, 900, 20), 24, 3))    # < 3 × théorique
        self.assertFalse(D.baisse_sans_marche(s(10, 500, None), 24, 3))   # temps de marche n.d. : jamais
        self.assertFalse(D.baisse_sans_marche(s(100, 500, 30), 24, 3))    # GE a tourné 30 h
        sim = D.simuler_baisses([s(0, 500, 0), s(100, 120, 40, "Alarme day_dg_on FMS"), s(100, 100, 50)])
        self.assertEqual(sim[0][:7], (0, 3, 1, 500, 110.0, 1.1, 120.0))

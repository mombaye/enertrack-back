"""Algorithme d'estimation v1.0 (dossier Améliorations v1.1 : ES-01, ES-02, ES-04, ES-05, ES-06, ES-07)."""
from decimal import Decimal as D

from django.test import SimpleTestCase

from estimation import algo_v1 as a

P = dict(a.DEFAULT_PARAMS_ESTIMATION)
K = D("1.0108")


def site(D_=30, mesure=None, jours=None, acm=None, acm_jours=None, factures=(), cible=None, charge=None, hors=False):
    return a.EntreeSite(nb_jours=D_, hors_perimetre=hors,
                        mesure_delta_kwh=None if mesure is None else D(str(mesure)),
                        mesure_jours=jours if jours is not None else D_,
                        acm_delta_kwh=None if acm is None else D(str(acm)),
                        acm_jours=acm_jours if acm_jours is not None else D_,
                        factures=[(D(str(c)), j) for c, j in factures],
                        cible_kwh=None if cible is None else D(str(cible)),
                        charge_w=None if charge is None else D(str(charge)))


class MesureTests(SimpleTestCase):
    def test_mesure_ramenee_au_mois_cas_1(self):
        m, f = a.mesure_mensuelle(D("2574.70"), 30, 31, P)
        self.assertEqual(m.quantize(D("0.01")), D("2660.52"))
        self.assertIsNone(f)

    def test_couverture_partielle(self):
        self.assertEqual(a.mesure_mensuelle(D("2000"), 19, 31, P), (None, "PARTIAL_COVERAGE"))

    def test_absente(self):
        self.assertEqual(a.mesure_mensuelle(None, 0, 31, P), (None, None))


class HistoriqueTests(SimpleTestCase):
    def test_trois_dernieres_factures_non_nulles_par_jour(self):
        h, n = a.historique([(D("3000"), 30), (D("0"), 31), (D("3100"), 31), (D("2900"), 29), (D("9999"), 30)],
                            31, D("1"), P)
        self.assertEqual(n, 3)
        self.assertAlmostEqual(float(h), (100 + 100 + 100) / 3 * 31, places=6)

    def test_un_seul_mois_accepte_cas_26(self):
        h, n = a.historique([(D("600"), 30)], 30, D("1"), P)
        self.assertEqual((h, n), (D("600"), 1))

    def test_saisonnalite(self):
        h, _ = a.historique([(D("3000"), 30)], 30, D("1.05"), P)
        self.assertEqual(h, D("3150.00"))


class GardeFouTests(SimpleTestCase):
    def test_compteur_a_zero(self):
        self.assertEqual(a.garde_fou(D("10"), D("1000"), P), "ZERO_METER")
        self.assertIsNone(a.garde_fou(D("10"), D("250"), P))      # R ≤ 300 kWh : pas de garde-fou

    def test_pic(self):
        self.assertEqual(a.garde_fou(D("170977"), D("9000"), P), "SPIKE")
        self.assertIsNone(a.garde_fou(D("4000"), D("1000"), P))   # > 3R mais < 5 000 kWh


class CascadeTests(SimpleTestCase):
    def test_hors_perimetre(self):
        s = a.estimer(site(hors=True), K, D("1"), P)
        self.assertEqual((s.etape, s.kwh, s.indicateurs), ("0", D("0"), ["OUT_OF_SCOPE"]))

    def test_etape_1_mesure_dans_20_pct_cas_T3(self):
        # mesure 1 300, historique 1 100 (+18,2 %) → 1 300 × 1,0108 = 1 314,0
        s = a.estimer(site(mesure=1300, factures=[(1100, 30)]), K, D("1"), P)
        self.assertEqual((s.etape, s.confiance), ("1", "A"))
        self.assertAlmostEqual(float(s.kwh), 1314.04, places=2)

    def test_etape_2a_mesure_rejetee_cas_T2(self):
        s = a.estimer(site(mesure=1800, factures=[(1150, 30)]), K, D("1"), P)
        self.assertEqual((s.etape, s.kwh, s.confiance), ("2a", D("1150"), "B"))
        self.assertIn("MEASURE_REJECTED", s.indicateurs)

    def test_etape_3_mesure_corroboree_par_acm(self):
        s = a.estimer(site(mesure=2000, acm=2100), K, D("1"), P)
        self.assertEqual((s.etape, s.confiance), ("3", "B"))
        self.assertAlmostEqual(float(s.kwh), 2000 * 1.0108, places=4)

    def test_mesure_non_confirmee_vers_etape_4(self):
        s = a.estimer(site(mesure=2000, acm=3000, cible=2400), K, D("1"), P)
        self.assertEqual((s.etape, s.kwh, s.confiance), ("4", D("2400"), "C"))
        self.assertEqual(s.indicateurs, ["MEASURE_NOT_CONFIRMED", "THEORETICAL"])

    def test_etape_2b_sans_mesure(self):
        s = a.estimer(site(factures=[(4800, 30)]), K, D("1"), P)
        self.assertEqual((s.etape, s.kwh), ("2b", D("4800")))

    def test_pic_traite_comme_sans_mesure_cas_14(self):
        s = a.estimer(site(mesure=170977, factures=[(1679, 30)]), K, D("1"), P)
        self.assertEqual((s.etape, s.kwh), ("2b", D("1679")))
        self.assertIn("SPIKE", s.indicateurs)

    def test_couverture_partielle_vers_historique_cas_25(self):
        s = a.estimer(site(mesure=1500, jours=12, factures=[(2400, 30)]), K, D("1"), P)
        self.assertEqual(s.etape, "2b")
        self.assertIn("PARTIAL_COVERAGE", s.indicateurs)

    def test_compteur_a_zero_sans_historique_vers_theorique(self):
        s = a.estimer(site(mesure=5, cible=4000), K, D("1"), P)
        self.assertEqual(s.etape, "4")
        self.assertEqual(s.indicateurs, ["ZERO_METER", "THEORETICAL"])

    def test_etape_4_charge_si_pas_de_cible(self):
        s = a.estimer(site(D_=31, charge=1500), K, D("1"), P)
        self.assertEqual((s.etape, s.source_theorique), ("4", "LOAD"))
        self.assertEqual(s.kwh, D("1116"))

    def test_aucune_source(self):
        s = a.estimer(site(), K, D("1"), P)
        self.assertEqual((s.etape, s.kwh, s.confiance), ("NC", None, None))


class CalibrageTests(SimpleTestCase):
    def test_k_mediane_bornee(self):
        paires = [(D("1020"), D("1000"))] * 60 + [(D("1300"), D("1000"))] * 50
        k, n, o = a.calibrer_k(paires, P)
        self.assertEqual((k, n, o), (D("1.020000"), 110, "CALCULE"))
        k, _, _ = a.calibrer_k([(D("1500"), D("1000"))] * 120, P)
        self.assertEqual(k, D("1.100000"))

    def test_k_sous_100_sites_et_petits_sites_ignores(self):
        paires = [(D("1050"), D("1000"))] * 99 + [(D("90"), D("80"))] * 50
        self.assertEqual(a.calibrer_k(paires, P), (D("1.00"), 99, "DEFAUT"))

    def test_k_force(self):
        self.assertEqual(a.calibrer_k([], {**P, "K_FORCE": "1.03"}), (D("1.03"), 0, "FORCE"))

    def test_s_rapport_des_sommes_borne(self):
        sites = [(D("110"), [D("100"), D("100"), D("100")])] * 120
        self.assertEqual(a.calibrer_s(sites, P)[0], D("1.100000"))
        sites = [(D("102"), [D("100"), D("100"), D("100")])] * 120
        self.assertEqual(a.calibrer_s(sites, P), (D("1.020000"), 120, "CALCULE"))
        incomplets = [(D("102"), [D("100"), None, D("100")])] * 120
        self.assertEqual(a.calibrer_s(incomplets, P), (D("1.00"), 0, "DEFAUT"))

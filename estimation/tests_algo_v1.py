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
        # ACM à +50 % : mesure non confirmée ; ACM retenu en théorique de rang 1 (aucun load DC pour le juger)
        s = a.estimer(site(mesure=2000, acm=3000, cible=2400), K, D("1"), P)
        self.assertEqual((s.etape, s.kwh, s.confiance, s.source_theorique), ("4", D("3000"), "C", "ACM"))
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
        self.assertEqual((s.etape, s.source_theorique), ("4", "ANALYSIS_LOAD"))
        self.assertEqual(s.kwh, D("1116.00"))
        self.assertEqual(s.indicateurs, ["THEORETICAL", "F_DEFAULT"])

    def test_aucune_source(self):
        s = a.estimer(site(), K, D("1"), P)
        self.assertEqual((s.etape, s.kwh, s.confiance), ("NC", None, None))
        self.assertEqual(s.indicateurs, ["NO_LOAD_MANUAL"])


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


def site11(k_paires=(), loads=(), typo=None, **kw):
    e = site(**kw)
    e.k_paires = [(D(str(f)), D(str(m))) for f, m in k_paires]
    e.loads = [(src, D(str(w))) for src, w in loads]
    e.typologie = typo
    return e


class V11Tests(SimpleTestCase):
    """Cas du cahier du Grid Manager rejoués en v1.1 (guide § 17)."""

    def test_T1_k_site(self):
        # A4.2 (22/12/2026) : une seule période → K site non stable, K réseau
        s = a.estimer(site11(k_paires=[(1150, 1100)], mesure=1180, factures=[(1150, 30)]), K, D("1"), P)
        self.assertEqual((s.etape, s.k_source, s.k_periodes), ("1", "RESEAU", 1))
        self.assertIn("K_SITE_INSTABLE", s.indicateurs)
        self.assertEqual(s.kwh, D("1180") * K)
        # trois périodes à ±10 % de leur médiane → K site
        s = a.estimer(site11(k_paires=[(1150, 1100), (1100, 1000), (1120, 1050)], mesure=1180,
                             factures=[(1150, 30)]), K, D("1"), P)
        self.assertEqual((s.k_source, s.k_periodes), ("SITE", 3))
        self.assertAlmostEqual(float(s.k_utilise), 1.066667, places=6)

    def test_T3_sur_mesure_k_plancher_reseau(self):
        s = a.estimer(site11(k_paires=[(1100, 1400)], mesure=1300, factures=[(1100, 30)]), K, D("1"), P)
        self.assertEqual(s.k_utilise, K)
        self.assertAlmostEqual(float(s.kwh), 1314.04, places=2)
        self.assertIn("METER_OVER", s.indicateurs)
        self.assertAlmostEqual(float(s.c27_ecart), -0.2727, places=4)

    def test_T4_sous_mesure_persistante_k_plafonne(self):
        s = a.estimer(site11(k_paires=[(1500, 1200)] * 3, mesure=1250, factures=[(1445, 30)]), K, D("1"), P)
        self.assertEqual((s.etape, s.k_utilise, s.k_periodes), ("1", D("1.250000"), 3))
        self.assertEqual(s.kwh, D("1562.500000"))
        self.assertIn("METER_UNDER_PERSISTENT", s.indicateurs)

    def test_T5_sous_mesure_un_mois(self):
        s = a.estimer(site11(k_paires=[(1500, 1200)], mesure=1250, factures=[(1500, 30)]), K, D("1"), P)
        self.assertEqual(s.kwh, D("1250") * K)                           # une période : K réseau (A4.2)
        self.assertIn("METER_UNDER", s.indicateurs)
        self.assertNotIn("METER_UNDER_PERSISTENT", s.indicateurs)

    def test_cas_3_k_brut_au_dessus_du_plafond_passe_a_l_historique(self):
        # A4.1 : K brut 1,32 > 1,25 → la mesure n'est pas utilisée, étape 2 sur l'historique, K_CAP
        s = a.estimer(site11(k_paires=[(1320, 1000)], mesure=D("1979.93"), factures=[(1900, 30)]), K, D("1"), P)
        self.assertEqual((s.etape, s.kwh, s.k_brut), ("2a", D("1900"), D("1.320000")))
        self.assertIn("K_CAP", s.indicateurs)
        self.assertIsNone(s.k_utilise)
        # sans historique : étape 4
        s = a.estimer(site11(k_paires=[(1320, 1000)], mesure=2000, loads=[("PWC", 1000)]), K, D("1"), P)
        self.assertEqual(s.etape, "4")
        self.assertIn("K_CAP", s.indicateurs)

    def test_k_site_disperse_reste_au_k_reseau(self):
        d = a.k_site_detail([(D("1250"), D("1000")), (D("1000"), D("1000")), (D("1100"), D("1000"))], K, P)
        self.assertEqual((d["source"], d["k"], d["brut"], d["instable"]), ("RESEAU", K, D("1.100000"), True))

    def test_k_site_ignore_rapports_aberrants_et_petites_energies(self):
        self.assertEqual(a.k_site([(D("3000"), D("1000")), (D("90"), D("50"))], K, P), (K, "RESEAU", 0))

    def test_c27_dans_la_tolerance(self):
        self.assertEqual(a.c27([(D("1000"), D("900"))], P)[0], None)       # +10 % < 15 %
        self.assertEqual(a.c27([(D("1000"), D("1150"))], P)[0], "METER_OVER")

    def test_theo_gap_signale_sans_rejeter(self):
        # mesure 2 000 conforme à H, théorique PwC 1 000 W × 24 × 30 = 720 kWh : écart > 40 %
        s = a.estimer(site11(mesure=2000, factures=[(2000, 30)], loads=[("PWC", 1000)]), K, D("1"), P)
        self.assertEqual(s.etape, "1")
        self.assertIn("THEO_GAP", s.indicateurs)

    def test_pas_de_theo_gap_sur_load_propose(self):
        s = a.estimer(site11(mesure=2000, factures=[(2000, 30)], charge=1000), K, D("1"), P)
        self.assertNotIn("THEO_GAP", s.indicateurs)                       # rang 4 : pas de signal

    def test_hierarchie_pwc_avant_cible_et_f_typologie(self):
        table = {("PWC", "A_Ax_GG S2"): (D("0.793"), 117), ("PWC", None): (D("0.989"), 1786)}
        s = a.estimer(site11(loads=[("PWM", 900), ("PWC", 1000)], cible=5000, typo="A_Ax_GG S2"),
                      K, D("1"), P, table_f=table)
        self.assertEqual((s.etape, s.source_theorique, s.theo.rang, s.theo.f), ("4", "PWC", 3, D("0.793")))
        self.assertAlmostEqual(float(s.kwh), 720 * 0.793, places=6)
        s = a.estimer(site11(loads=[("PWC", 1000)], typo="inconnue"), K, D("1"), P, table_f=table)
        self.assertEqual(s.theo.f_origine, "SOURCE")

    def test_cible_en_dernier_recours(self):
        s = a.estimer(site11(cible=5000), K, D("1"), P)
        self.assertEqual((s.source_theorique, s.theo.rang, s.kwh), ("TARGET", 6, D("5000")))

    def test_acm_implausible_face_au_load_dc(self):
        # ACM 100 kWh face à PwC 1 000 W (720 kWh) : < 0,5 × → rang suivant (PwC)
        s = a.estimer(site11(acm=100, loads=[("PWC", 1000)]), K, D("1"), P)
        self.assertEqual(s.source_theorique, "PWC")

    def test_calibrer_f(self):
        obs = [("PWC", "T1", D("700"), D("1000"), 30)] * 30 + [("PWC", "T2", D("800"), D("1000"), 30)] * 5
        t = a.calibrer_f(obs, P)
        self.assertEqual(t[("PWC", "T1")], (D("0.9722"), 30))
        self.assertNotIn(("PWC", "T2"), t)                                 # < 30 sites
        self.assertEqual(t[("PWC", None)][1], 35)


class CorrectionsNote2212Tests(SimpleTestCase):
    """Note Energy Desk « Corrections à apporter » du 22/12/2026 : A2, A3, A5."""

    def test_A2_facture_suspecte_exclue_de_l_historique(self):
        factures = [(D("150000"), 30), (D("2700"), 30), (D("2650"), 31), (D("2750"), 30)]
        self.assertEqual(a.factures_suspectes(factures, P), {0})
        s = a.estimer(site11(factures=[(c, j) for c, j in factures]), K, D("1"), P)
        self.assertEqual(s.etape, "2b")
        self.assertIn("FACTURE_SUSPECTE", s.indicateurs)
        self.assertAlmostEqual(float(s.kwh), (90 + 2650 / 31 + 2750 / 30) / 3 * 30, places=3)

    def test_A2_histo_outlier_en_alerte_puis_en_rejet(self):
        # historique régulier de 12 000 kWh : R = médiane = 12 000, pas d'outlier
        s = a.estimer(site11(factures=[(12000, 30)] * 3, loads=[("PWC", 1000)]), K, D("1"), P)
        self.assertNotIn("HISTO_OUTLIER", s.indicateurs)
        self.assertEqual(s.reference_outlier_kwh, D("12000"))           # R = max(médiane ; théorique)
        # facture récente de 4 000 kWh sur 3 jours (pas suspecte en kWh) : H ≈ 14 000 kWh, R = 1 000 kWh
        e = site11(factures=[(4000, 3)] + [(1000, 30)] * 5, loads=[("PWC", 100)])
        s = a.estimer(e, K, D("1"), P)
        self.assertNotIn("FACTURE_SUSPECTE", s.indicateurs)
        self.assertIn("HISTO_OUTLIER", s.indicateurs)
        self.assertEqual(s.etape, "2b")                                  # mode ALERTE par défaut
        s = a.estimer(e, K, D("1"), {**P, "HISTO_OUTLIER_MODE": "REJET"})
        self.assertEqual((s.etape, s.source_theorique), ("4", "PWC"))   # étape suivante de la cascade

    def test_A3_s_mediane_et_brut_hors_bornes(self):
        sites = [(D("102"), [D("100")] * 3)] * 119 + [(D("900"), [D("100")] * 3)]
        d = a.calibrer_s_detail(sites, P)
        self.assertEqual((d["s"], d["brut"], d["n"], d["hors_bornes"]), (D("1.020000"), D("1.020000"), 120, False))
        d = a.calibrer_s_detail([(D("125"), [D("100")] * 3)] * 120, P)
        self.assertEqual((d["s"], d["brut"], d["hors_bornes"]), (D("1.100000"), D("1.250000"), True))

    def test_A5_f_du_site_prioritaire_et_borne(self):
        # 3 factures de 600 kWh sur 30 j face à 1 000 W × 24 × 30 = 720 kWh → F site 0,8333
        e = site11(loads=[("PWC", 1000)], typo="T")
        e.factures = []
        s = a.estimer(e, K, D("1"), P)
        self.assertEqual(s.theo.f_origine, "DEFAUT")
        f = a.facteur_f_site([(D("600"), 30)] * 3, D("1000"), P)
        self.assertEqual((f["f"], f["n"]), (D("0.8333"), 3))
        t = a.theorique(None, [("PWC", D("1000"))], None, "T", {}, 30, P, factures=[(D("600"), 30)] * 3)
        self.assertEqual((t.f, t.f_origine), (D("0.8333"), "SITE"))
        self.assertAlmostEqual(float(t.kwh), 600, places=1)
        # hors bornes (F brut 3,0) ou moins de 3 périodes : F réseau
        self.assertIsNone(a.facteur_f_site([(D("2160"), 30)] * 3, D("1000"), P)["f"])
        self.assertIsNone(a.facteur_f_site([(D("600"), 30)] * 2, D("1000"), P)["f"])

"""
Moteur tarifaire SENELEC unique (dossier Améliorations v1.1 : TR-02, TR-03, HA-01,
HA-05, CE-01, CE-06, CE-07, CE-08, CE-09, CE-19).

Les valeurs attendues viennent soit du guide v1.1 (critères d'acceptation), soit
de factures SENELEC réelles importées (montants imprimés), citées par leur numéro.
"""
from datetime import date
from decimal import Decimal as D

from django.test import SimpleTestCase, TestCase

from billing import senelec_engine as eng
from billing.models import GridParameter, ImportBatch, SonatelInvoice, TariffRate

P = eng.DEFAULT_PARAMS
PGP = eng.TarifValeurs(k1=D("140.74"), k2=D("232.23"), k3=None, prime_fixe=D("2868"))
MTLU = eng.TarifValeurs(k1=D("91.93"), k2=D("151.72"), k3=None, prime_fixe=D("9881"))
PMP = eng.TarifValeurs(k1=D("165.00"), k2=D("191.01"), k3=D("210.81"), prime_fixe=D("0"))
DMP = eng.TarifValeurs(k1=D("111.23"), k2=D("143.54"), k3=D("158.46"), prime_fixe=D("0"))


def special(police="MTLU", nb=30, **kw):
    return eng.Quantites(police=police, nb_jours=nb, **{k: (D(str(v)) if isinstance(v, (int, float, str)) else v)
                                                        for k, v in kw.items()})


class AiguillageTests(SimpleTestCase):
    def test_police_inconnue_non_prise_en_charge(self):
        r = eng.calculer_htva(eng.Quantites(police="XYZ", nb_jours=30), PGP, P)
        self.assertFalse(r.ok)
        self.assertIsNone(r.htva)
        self.assertIn("non pris en charge", r.erreur)

    def test_tarif_introuvable_jamais_calcul_a_zero(self):
        r = eng.calculer_htva(special("PGP", conso_k1=1000), None, P)
        self.assertFalse(r.ok)
        self.assertIn("Tarif introuvable", r.erreur)

    def test_segments(self):
        self.assertEqual(eng.segment("MTG", P), "SPECIAL")
        self.assertEqual(eng.segment("PMP", P), "GENERAL")
        self.assertIsNone(eng.segment(None, P))

    def test_normalize_police(self):
        self.assertEqual(eng.normalize_police("MT (DGP)"), "DGP")
        self.assertEqual(eng.normalize_police(" pgp "), "PGP")


class ClientsGenerauxBTTests(SimpleTestCase):
    def test_tranches_proratisees_et_tronquees_guide_7631234837(self):
        # HA-05 : DMP sur 65 jours → S1 = 54, S2 = 270
        r = eng.calculer_htva(eng.Quantites(police="DMP", nb_jours=65, conso_bt=D("5000")), DMP, P)
        t1, t2, t3, s1, s2 = r.tranches
        self.assertEqual((s1, s2), (D("54"), D("270")))
        self.assertEqual((t1, t2, t3), (D("54"), D("270"), D("4676")))

    def test_facture_pmp_7501763023(self):
        # 12 129 kWh sur 64 jours : énergie 2 543 625, TCO 63 591, redevance 3 044, HT imprimé 2 610 253
        r = eng.calculer_htva(eng.Quantites(police="PMP", nb_jours=64, conso_bt=D("12129")), PMP, P)
        self.assertTrue(r.ok)
        self.assertAlmostEqual(float(r.montant_nrj), 2543625, delta=2)   # arrondis SENELEC par poste
        self.assertAlmostEqual(float(r.montant_tco), 63591, delta=1)
        self.assertAlmostEqual(float(r.montant_redevance), 3044, delta=1)
        self.assertAlmostEqual(float(r.htva), 2610253, delta=10)
        self.assertEqual(r.montant_cosphi, D("0"))

    def test_redevance_pmp_62_jours_guide_ha01(self):
        r = eng.calculer_htva(eng.Quantites(police="PMP", nb_jours=62, conso_bt=D("100")), PMP, P)
        self.assertAlmostEqual(float(r.montant_redevance), 2949, delta=1)

    def test_conso_nulle(self):
        r = eng.calculer_htva(eng.Quantites(police="PMP", nb_jours=60, conso_bt=D("0")), PMP, P)
        self.assertTrue(r.ok)
        self.assertEqual(r.montant_nrj, D("0"))


class ClientsSpeciauxTests(SimpleTestCase):
    def test_prime_fixe_multipliee_par_ps_guide_ce01(self):
        # 7000452605 : 9 880,54 / 30 × 34 × 31 = 347 136
        t = eng.TarifValeurs(k1=D("0"), k2=D("0"), k3=None, prime_fixe=D("9880.54"))
        r = eng.calculer_htva(special("MTLU", nb=31, ps=34), t, P)
        self.assertAlmostEqual(float(r.prime_fixe), 347136, delta=1)

    def test_penalite_depassement(self):
        r = eng.calculer_htva(special("PGP", ps=17, pmax=25), PGP, P)
        self.assertAlmostEqual(float(r.penalite), 1.5 * 2868 * 8, delta=0.01)

    def test_facture_pgp_7511765086(self):
        # K1 9 517, K2 2 386, PS 17, Pmax 25, cos φ 1,00 : HT imprimé 1 965 921 (grille PF 2 868,41)
        r = eng.calculer_htva(special("PGP", conso_k1=9517, conso_k2=2386, ps=17, pmax=25, cosphi="1.000"), PGP, P)
        self.assertAlmostEqual(float(r.montant_k1), 1339423, delta=1)
        self.assertAlmostEqual(float(r.montant_k2), 554101, delta=1)
        self.assertAlmostEqual(float(r.htva), 1965921, delta=1965921 * 0.0005)
        # cos φ 1,00 → −3,75 % du montant énergie (pénalité incluse)
        self.assertAlmostEqual(float(r.montant_cosphi / r.montant_nrj), -0.0375, places=6)

    def test_majoration_h1_releve_7602098102(self):
        # 400 kVA, K1 84 399, K2 21 000, H1 692 h → 1 486 + 370 kWh imprimés
        r = eng.calculer_htva(special(conso_k1=84399, conso_k2=21000, puissance_transfo=400, h1=692), MTLU, P)
        self.assertEqual(r.majoration_kwh, D("1856"))
        self.assertAlmostEqual(float(r.montant_k1), (84399 + 1486) * 91.93, delta=0.01)
        self.assertAlmostEqual(float(r.montant_k2), (21000 + 370) * 151.72, delta=0.01)

    def test_majoration_rappels_inclus_7590778017(self):
        # CE-07 : rappels (négatifs ici) inclus dans Wa → 999 + 295 = 1 294 kWh imprimés
        r = eng.calculer_htva(special(conso_k1=129934, conso_k2=40368, rappel_k1=-78504, rappel_k2=-25197,
                                      puissance_transfo=250, h1=658), MTLU, P)
        self.assertEqual(r.majoration_kwh, D("1294"))

    def test_majoration_palier_630_kva(self):
        # 7570847580 : 630 kVA, Wa 68 574, H1 685 → 1 597 kWh imprimés (βa = 1,30)
        r = eng.calculer_htva(special(conso_k1=61356, conso_k2=7218, puissance_transfo=630, h1=685), MTLU, P)
        self.assertEqual(r.majoration_kwh, D("1597"))

    def test_pas_de_majoration_au_dela_de_la_table(self):
        r = eng.calculer_htva(special(conso_k1=54172, conso_k2=13147, puissance_transfo=800, h1=708), MTLU, P)
        self.assertEqual(r.majoration_kwh, D("0"))

    def test_pas_de_majoration_sur_rappel_seul(self):
        r = eng.calculer_htva(special(rappel_k1=130852, rappel_k2=3650, puissance_transfo=400, h1=720), MTLU, P)
        self.assertEqual(r.majoration_kwh, D("0"))

    def test_h1_absent_24h_par_jour(self):
        r = eng.calculer_htva(special(conso_k1=1000, puissance_transfo=50), MTLU, P)
        self.assertEqual(r.majoration_kwh, (D("0.022") * 1000 + D("0.19") * 720).quantize(D("1")))
        self.assertTrue(r.notes)

    def test_tco_mt_nulle_bt_appliquee(self):
        mt = eng.calculer_htva(special("MTLU", conso_k1=1000), MTLU, P)
        self.assertEqual(mt.montant_tco, D("0"))
        bt = eng.calculer_htva(special("PGP", conso_k1=1000), PGP, P)
        self.assertAlmostEqual(float(bt.montant_tco), float(bt.montant_nrj) * 0.025, places=3)


class BaremeCosphiTests(SimpleTestCase):
    def test_bareme_mesure_sur_factures(self):
        attendu = {"1.00": "-3.75", "0.99": "-3.00", "0.98": "-2.25", "0.97": "-1.50", "0.96": "-0.75",
                   "0.95": "0", "0.80": "0", "0.79": "5", "0.72": "10", "0.65": "15", "0.61": "20",
                   "0.56": "30", "0.52": "40", "0.46": "50", "0.42": "65", "0.39": "80", "0.13": "80"}
        for cp, taux in attendu.items():
            self.assertEqual(eng.taux_cosphi(D(cp), P), (D(taux), None), cp)

    def test_arrondi_a_deux_decimales(self):
        self.assertEqual(eng.taux_cosphi(D("0.955"), P)[0], D("-0.75"))

    def test_absent_ou_nul(self):
        self.assertEqual(eng.taux_cosphi(None, P), (None, None))
        self.assertEqual(eng.taux_cosphi(D("0"), P), (None, None))

    def test_hors_bareme_non_calculable(self):
        taux, err = eng.taux_cosphi(D("1.20"), P)
        self.assertIsNone(taux)
        self.assertIn("hors barème", err)
        r = eng.calculer_htva(special("PGP", conso_k1=100, cosphi="1.2"), PGP, P)
        self.assertFalse(r.ok)


class ParametresDatesTests(TestCase):
    def test_defauts_sans_ligne(self):
        GridParameter.objects.all().delete()
        self.assertEqual(eng.get_params(date(2026, 7, 1))["SEUIL_VARIATION_MONTANT_PCT"], "7")

    def test_ligne_datee_remplace_le_defaut_a_partir_de_sa_date(self):
        GridParameter.objects.create(cle="SEUIL_VARIATION_MONTANT_PCT", valeur="5", date_debut=date(2026, 8, 1))
        self.assertEqual(eng.get_params(date(2026, 7, 31))["SEUIL_VARIATION_MONTANT_PCT"], "7")
        self.assertEqual(eng.get_params(date(2026, 8, 1))["SEUIL_VARIATION_MONTANT_PCT"], "5")

    def test_migration_a_seme_les_parametres(self):
        cles = set(GridParameter.objects.values_list("cle", flat=True))
        self.assertTrue(set(eng.DEFAULT_PARAMS) <= cles)


class BillingCheckTests(TestCase):
    """Certification : recalcul via le moteur unique et seuil paramétrable (CE-08)."""

    def setUp(self):
        TariffRate.objects.create(category="PGP", energie_k1=D("140.74"), energie_k2=D("232.23"),
                                  prime_fixe=D("2868"), date_debut=date(2000, 1, 1), date_fin=date(9999, 12, 31))
        self.batch = ImportBatch.objects.create(source_filename="t.xlsx")

    def invoice(self, **kw):
        base = dict(batch=self.batch, numero_compte_contrat="C1", numero_facture="7511765086",
                    type_de_tarif="PGP", date_debut_periode=date(2026, 7, 1), date_fin_periode=date(2026, 7, 30),
                    nb_jour_facturation=30, ancien_index_k1=D("0"), nouvel_index_k1=D("9517"),
                    ancien_index_k2=D("0"), nouvel_index_k2=D("2386"), puissance_souscrite=D("17"),
                    puissance_max_relevee=D("25"), valeur_cosinus_phi=D("1"), montant_hors_tva=D("1965921"))
        base.update(kw)
        return SonatelInvoice.objects.create(**base)

    def test_facture_reelle_coherente(self):
        from certification.services.billing_check import check_montant_coherence
        montant, var, coherent, err = check_montant_coherence(self.invoice())
        self.assertIsNone(err)
        self.assertTrue(coherent)
        self.assertLess(abs(var), D("0.1"))

    def test_seuil_variation_lu_dans_les_parametres(self):
        from certification.services.billing_check import check_montant_coherence
        inv = self.invoice(montant_hors_tva=D("2080000"))          # ≈ +5,9 %
        self.assertTrue(check_montant_coherence(inv)[2])            # seuil 7 %
        GridParameter.objects.create(cle="SEUIL_VARIATION_MONTANT_PCT", valeur="5", date_debut=date(2026, 1, 1))
        self.assertFalse(check_montant_coherence(inv)[2])           # seuil 5 %, sans livraison

    def test_tarif_introuvable_non_calculable(self):
        from certification.services.billing_check import check_montant_coherence
        montant, var, coherent, err = check_montant_coherence(self.invoice(type_de_tarif="MTG"))
        self.assertIsNone(montant)
        self.assertIsNone(coherent)
        self.assertIn("Tarif introuvable", err)

    def test_police_non_prise_en_charge(self):
        from certification.services.billing_check import compute_montant_htva
        montant, err = compute_montant_htva(self.invoice(type_de_tarif="ZZZ"))
        self.assertIsNone(montant)
        self.assertIn("non pris en charge", err)


class GridParameterApiTests(TestCase):
    def test_liste_en_lecture_seule(self):
        from datetime import date, timedelta
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient
        from billing.models import GridParameter
        GridParameter.objects.create(cle="ZZ_TEST_ANCIEN", valeur=1, date_debut=date(2020, 1, 1), date_fin=date(2020, 12, 31))
        GridParameter.objects.create(cle="ZZ_TEST_ANCIEN", valeur=2, date_debut=date(2021, 1, 1))
        c = APIClient()
        c.force_authenticate(get_user_model().objects.create_user(username="p", password="x"))
        rows = [r for r in c.get("/api/sonatel-billing/grid-parameters/").json() if r["cle"] == "ZZ_TEST_ANCIEN"]
        self.assertEqual([(r["valeur"], r["en_vigueur"]) for r in rows], [(2, True), (1, False)])
        rows = [r for r in c.get("/api/sonatel-billing/grid-parameters/?en_vigueur=1").json() if r["cle"] == "ZZ_TEST_ANCIEN"]
        self.assertEqual(len(rows), 1)
        tarif = next(r for r in c.get("/api/sonatel-billing/grid-parameters/").json() if r["cle"] == "BAREME_COSPHI")
        self.assertEqual(tarif["categorie"], "Tarifs SENELEC")
        self.assertEqual(c.post("/api/sonatel-billing/grid-parameters/", {}).status_code, 405)

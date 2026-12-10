"""Tests dorés T01–T25 de la spécification Fuel Manager v1.2 (§14) — moteur pur fuel_tracking.services.validation_v12.

Modèle fictif TEST-30 (30 kVA, 24 kW, cos φ 0,8) : cph_50 = 4,3 ; cph_75 = 6,0 ; cph_100 = 7,9 L/h ; CPH = 1,6·τ² + 4,8·τ + 1,5.
Paramètres = valeurs de départ du §2. Résultats attendus à ± 0,5 L près.
"""
from datetime import datetime

from django.test import SimpleTestCase

from fuel_tracking.services import validation_v12 as V

TEST30 = {"modele": "TEST-30", "kva": 30, "kw": 24, "cos_phi": 0.8, "cph_50": 4.3, "cph_75": 6.0, "cph_100": 7.9,
          "coef_a": 1.6, "coef_b": 4.8, "coef_c": 1.5}
# cuve à table de jaugeage linéaire : 10 L par cm (relevés en cm → confiance A possible)
CUVE = {"tank_id": "T1", "geometrie": "AUTRE", "capacite_l": 2000, "hauteur_cm": 200, "table_jaugeage": [[0, 0], [200, 2000]]}


def releve(rid, ts, litres, methode="RELEVE_CM", role="TECHNICIEN"):
    return {"reading_id": rid, "ts": ts, "hauteur_cm": litres / 10 if methode == "RELEVE_CM" else None,
            "litres_declares": None if methode == "RELEVE_CM" else litres, "methode": methode, "role": role, "source_system": "ENOC"}


def site(vs_end, start=1000, heures=None, tau=0.6, moves=(), ges=None, refs=None, cuves=None, mois="2026-11-01",
         t0=datetime(2026, 10, 31, 18), t1=datetime(2026, 11, 30, 18), **kw):
    cuve = {**CUVE, "releves": [releve("R0", t0, start), releve("R1", t1, vs_end)]}
    if ges is None:
        ges = [{"genset_id": "GE1", "model": TEST30, "p_moy_kw": tau * 24 if tau is not None else None,
                "heures": heures if heures is not None else {"P1_PANEL": {"heures": 150}, "P3_DG_ON": {"heures": 148}}}]
    return {"site_id": "TST_0001", "mois": mois, "cuves": cuves or [cuve], "mouvements": list(moves), "gensets": ges,
            "references_m1": refs or [], **kw}


def codes(res):
    return {f["code"] for f in res["flags"]}


class GoldenTests(SimpleTestCase):
    def assertL(self, a, b):
        self.assertIsNotNone(a)
        self.assertAlmostEqual(float(a), float(b), delta=0.5)

    def test_T01_conforme_confiance_A(self):
        r = V.evaluate_site(site(280))   # VS = 1 000 − 280 = 720
        self.assertL(r["vs_l"], 720)
        self.assertAlmostEqual(r["cph_central"], 4.956, places=3)
        self.assertL(r["theo_basse_l"], 696.8)
        self.assertL(r["theo_centrale_l"], 738.4)
        self.assertL(r["theo_haute_l"], 780.6)
        self.assertL(r["tolerance_l"], 50)
        self.assertL(r["bande_conforme"][0], 646.8)
        self.assertL(r["bande_conforme"][1], 830.6)
        self.assertEqual((r["statut"], r["confiance"]), (V.CONFORME, "A"))

    def test_T02_a_instruire_sur(self):
        r = V.evaluate_site(site(0))
        self.assertEqual((r["statut"], r["sens_ecart"]), (V.A_INSTRUIRE, "SUR"))
        self.assertL(r["ecart_hors_bande_l"], 169.4)

    def test_T03_a_instruire_sous(self):
        r = V.evaluate_site(site(700))
        self.assertEqual((r["statut"], r["sens_ecart"]), (V.A_INSTRUIRE, "SOUS"))
        self.assertL(r["ecart_hors_bande_l"], 346.8)

    def test_T04_a_surveiller(self):
        r = V.evaluate_site(site(130))
        self.assertEqual((r["statut"], r["sens_ecart"]), (V.A_SURVEILLER, "SUR"))

    def test_T05_stock_calcule_exclu(self):
        inp = site(280)
        inp["cuves"][0]["releves"][1]["methode"] = "CALCULE"
        r = V.evaluate_site(inp)
        self.assertIn("DQ-01", codes(r))
        self.assertIn("SE-01", codes(r))
        self.assertEqual(r["statut"], V.NON_VALIDABLE)

    def test_T06_stock_de_fin_probablement_calcule(self):
        mv = [{"movement_id": "L1", "type": "LIVRAISON", "ts": datetime(2026, 11, 10, 10), "statut": "CLOTURE", "qte_reelle_l": 600}]
        r = V.evaluate_site(site(1400, start=800, moves=mv))
        self.assertIn("DQ-02", codes(r))
        self.assertL(r["vs_l"], 0)
        self.assertEqual((r["statut"], r["sens_ecart"]), (V.A_INSTRUIRE, "SOUS"))
        self.assertTrue(any("probablement calculé" in f["message"] for f in r["flags"]))

    def test_T07_demande_validee_non_cloturee(self):
        mv = [{"movement_id": "D1", "ticket": "ENOC-400", "type": "LIVRAISON", "ts": datetime(2026, 11, 12), "statut": "VALIDEE",
               "qte_approuvee_l": 400}]
        r = V.evaluate_site(site(280, moves=mv))
        self.assertIn("MV-01", codes(r))
        self.assertL(r["livraisons_l"], 0)
        self.assertEqual(r["mouvements_en_attente"], ["ENOC-400"])

    def test_T08_ponction_non_appariee(self):
        mv = [{"movement_id": "P1", "site_id": "TST_0001", "type": "RETRAIT", "ts": datetime(2026, 11, 10, 9), "statut": "CLOTURE",
               "qte_reelle_l": 200}]
        V.pair_ponctions(mv)
        self.assertFalse(mv[0]["apparie"])
        r = V.evaluate_site(site(80, moves=mv))   # VS = 1 000 − 200 − 80 = 720, dans la bande
        self.assertIn("PO-01", codes(r))
        self.assertEqual((r["statut_brut"], r["statut"]), (V.CONFORME, V.A_SURVEILLER))

    def test_T09_p1_aberrante(self):
        h = {"P1_PANEL": {"heures": 146}, "P3_DG_ON": {"heures": 345}, "P4_TERRAIN": {"heures": 350}}
        r = V.evaluate_site(site(250, start=2000, heures=h))   # VS 1 750
        self.assertIn("HR-05", codes(r))
        self.assertEqual((r["heures_min"], r["heures_max"]), (345, 350))
        self.assertL(r["theo_basse_l"], 1624.3)
        self.assertL(r["theo_centrale_l"], 1722.2)
        self.assertL(r["theo_haute_l"], 1821.3)
        self.assertAlmostEqual(r["tolerance_l"], 86.1, delta=0.1)
        self.assertEqual((r["statut_brut"], r["statut"]), (V.CONFORME, V.A_SURVEILLER))

    def test_T10_p1_hors_24h_par_jour(self):
        f = V.Flags()
        h = V.select_hours({"P1_PANEL": {"heures": 800}, "P3_DG_ON": {"heures": 300}}, 30, False, V.params(), f)
        self.assertIn("HR-01", {x["code"] for x in f})
        self.assertAlmostEqual(h["heures_min"], 270)
        self.assertAlmostEqual(h["heures_max"], 330)

    def test_T11_index_non_monotone(self):
        f = V.Flags()
        h = V.select_hours({"P1_PANEL": {"index_debut_h": 5200, "index_fin_h": 4100}}, 30, False, V.params(), f)
        self.assertIn("HR-02", {x["code"] for x in f})
        self.assertIsNone(h["heures_min"])

    def test_T12_redresseur_ignore_site_reseau(self):
        f = V.Flags()
        h = V.select_hours({"P2_REDRESSEUR": {"heures": 700}, "P3_DG_ON": {"heures": 150}}, 30, True, V.params(), f)
        self.assertIn("HR-03", {x["code"] for x in f})
        self.assertEqual(h["retenues"], ["P3_DG_ON"])
        self.assertAlmostEqual(h["heures_min"], 135)
        self.assertAlmostEqual(h["heures_max"], 165)

    def test_T13_cph_affine_sous_50(self):
        ges = [{"genset_id": "GE1", "model": TEST30, "p_moy_kw": 0.30 * 24, "heures_exactes": 150}]
        r = V.evaluate_site(site(600, ges=ges))   # VS 400
        self.assertAlmostEqual(r["cph_central"], 2.94, places=3)
        self.assertEqual(r["cph_methode"], "AFFINE")
        self.assertL(r["theo_basse_l"], 374.8)
        self.assertL(r["theo_centrale_l"], 441.0)
        self.assertL(r["theo_haute_l"], 507.1)
        self.assertEqual((r["statut"], r["confiance"]), (V.CONFORME, "B"))

    def test_T14_cph_plancher(self):
        ges = [{"genset_id": "GE1", "model": TEST30, "p_moy_kw": 0.05 * 24, "heures_exactes": 150}]
        r = V.evaluate_site(site(700, ges=ges))   # VS 300
        self.assertEqual(r["cph_methode"], "PLANCHER")
        self.assertAlmostEqual(r["cph_central"], 1.975, places=3)
        self.assertL(r["theo_basse_l"], 251.8)
        self.assertL(r["theo_centrale_l"], 296.2)
        self.assertL(r["theo_haute_l"], 340.7)
        self.assertEqual((r["statut"], r["confiance"]), (V.CONFORME, "B"))

    def _repli(self, vs, ref_vs, ref_j=31):
        ges = [{"genset_id": "GE1", "model": TEST30, "p_moy_kw": 14.4, "heures": {}}]
        refs = [{"mois": "2026-10-01", "statut": V.CONFORME, "methode_reference": "THEORIQUE", "vs_l": ref_vs, "jours": ref_j}]
        return V.evaluate_site(site(1000 - vs, start=1000, ges=ges, refs=refs))

    def test_T15_repli_conforme(self):
        r = self._repli(660, 620)
        self.assertAlmostEqual(r["ratio"], 1.10, places=2)
        self.assertEqual((r["statut"], r["methode_reference"], r["confiance"]), (V.CONFORME, "REPLI_M1", "C"))

    def test_T16_repli_a_instruire(self):
        ges = [{"genset_id": "GE1", "model": TEST30, "p_moy_kw": 14.4, "heures": {}}]
        refs = [{"mois": "2026-10-01", "statut": V.CONFORME, "methode_reference": "THEORIQUE", "vs_l": 500, "jours": 31}]
        cuve = {**CUVE, "capacite_l": 3000, "hauteur_cm": 300, "table_jaugeage": [[0, 0], [300, 3000]],
                "releves": [releve("R0", datetime(2026, 10, 31, 18), 2500), releve("R1", datetime(2026, 11, 30, 18), 500)]}
        r = V.evaluate_site(site(0, ges=ges, refs=refs, cuves=[cuve]))
        self.assertAlmostEqual(r["ratio"], 4.13, places=2)
        self.assertL(r["ecart_abs_l"], 1516)
        self.assertEqual(r["statut"], V.A_INSTRUIRE)

    def test_T17_repli_petit_site(self):
        r = self._repli(270, 93)
        self.assertAlmostEqual(r["ratio"], 3.0, places=2)
        self.assertL(r["ecart_abs_l"], 180)
        self.assertEqual((r["statut"], r["confiance"]), (V.CONFORME, "C"))

    def test_T18_prorata(self):
        ges = [{"genset_id": "GE1", "model": TEST30, "p_moy_kw": 14.4, "heures": {}}]
        refs = [{"mois": "2026-09-01", "statut": V.CONFORME, "methode_reference": "THEORIQUE", "vs_l": 600, "jours": 30}]
        r = V.evaluate_site(site(320, start=1000, ges=ges, refs=refs, mois="2026-10-01",
                                 t0=datetime(2026, 9, 20, 18), t1=datetime(2026, 10, 24, 18)))   # 34 j, VS 680
        self.assertEqual(r["nb_jours_intervalle"], 34)
        self.assertL(r["conso_jour_l"], 20)
        self.assertL(r["conso_mois_prorata_l"], 620)

    def test_T19_projection_fin_de_mois(self):
        from datetime import date
        liv = [{"type": "LIVRAISON", "qte": 500}]
        self.assertL(V.project_end_of_month(900, date(2026, 11, 28), date(2026, 11, 30), 20, liv), 1360)
        self.assertL(V.project_end_of_month(800, date(2026, 12, 2), date(2026, 11, 30), 20, liv), 340)

    def test_T20_intervalle_trop_long(self):
        r = V.evaluate_site(site(280, t0=datetime(2026, 10, 9, 18)), {"PARAM_START_WINDOW": [-30, 10]})   # 52 j
        self.assertEqual(r["nb_jours_intervalle"], 52)
        self.assertIn("SE-02", codes(r))
        self.assertEqual(r["statut"], V.NON_VALIDABLE)

    def test_T21_multi_cuves_releve_manquant(self):
        c1 = {**CUVE, "releves": [releve("A0", datetime(2026, 10, 31, 18), 1000), releve("A1", datetime(2026, 11, 30, 18), 280)]}
        c2 = {**CUVE, "tank_id": "T2", "releves": [releve("B0", datetime(2026, 10, 31, 18), 1000)]}
        r = V.evaluate_site(site(280, cuves=[c1, c2]))
        self.assertIn("SE-01", codes(r))
        self.assertEqual(r["statut"], V.NON_VALIDABLE)

    def test_T22_multi_ge(self):
        ges = [{"genset_id": "GE1", "model": TEST30, "p_moy_kw": 14.4, "heures_exactes": 100},
               {"genset_id": "GE2", "model": TEST30, "p_moy_kw": 14.4, "heures_exactes": 50}]
        r = V.evaluate_site(site(220, ges=ges))   # VS 780
        self.assertL(r["theo_centrale_l"], 743.4)
        self.assertL(r["bande_conforme"][0], 656.2)
        self.assertL(r["bande_conforme"][1], 830.6)
        self.assertEqual(r["statut"], V.CONFORME)

    def test_T23_cylindre_horizontal(self):
        self.assertAlmostEqual(V.cyl_horiz_litres(120, 180, 27), 342.9, delta=0.1)
        cuve = {"tank_id": "C", "geometrie": "CYL_HORIZ", "diametre_cm": 120, "longueur_cm": 180, "capacite_l": 2036}
        f = V.Flags()
        out = V.admit_readings(cuve, [{"reading_id": "X", "ts": datetime(2026, 11, 30), "hauteur_cm": 27, "litres_declares": 458,
                                       "methode": "RELEVE_CM"}], V.params(), f, False)
        self.assertIn("DQ-04", {x["code"] for x in f})
        self.assertAlmostEqual(out[0]["litres"], 342.9, delta=0.1)

    def test_T24_bouclage(self):
        ges = [{"genset_id": "GE1", "model": TEST30, "p_moy_kw": 14.4, "heures": {}}]
        refs = [{"mois": "2026-10-01", "statut": V.CONFORME, "methode_reference": "THEORIQUE", "vs_l": 620, "jours": 31}]
        mv = [{"movement_id": "L", "type": "LIVRAISON", "ts": datetime(2026, 11, 10), "statut": "CLOTURE", "qte_reelle_l": 1000},
              {"movement_id": "R", "type": "RETRAIT", "ts": datetime(2026, 11, 15), "statut": "CLOTURE", "qte_reelle_l": 100,
               "apparie": True}]
        r = V.evaluate_site(site(900, start=600, ges=ges, refs=refs, moves=mv, sd_publie_l=600,
                                 t0=datetime(2026, 10, 31, 23), t1=datetime(2026, 11, 30, 23)))
        self.assertL(r["vs_l"], 600)
        self.assertL(r["conso_mois_l"], 600)
        self.assertL(r["conso_mois_prorata_l"], 600)
        self.assertL(r["ecart_bouclage_l"], 0)
        self.assertL(r["stock_debut_mois_l"] + 1000 - 100 - r["conso_mois_l"], r["stock_fin_mois_l"])

    def test_T25_reproductible(self):
        a, b = V.evaluate_site(site(280)), V.evaluate_site(site(280))
        self.assertEqual(a, b)

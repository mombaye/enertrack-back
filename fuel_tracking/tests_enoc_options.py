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


def estimes(out):
    return [x for lst in out.values() for x in lst if x["type"] == "apres_estime"]


class OptionP1Tests(SimpleTestCase):
    """P1 (Fuel Manager, 15/12/2026) : ticket clôturé, niveau après inutilisable, niveau avant utilisable → avant + livré."""

    def p1_ticket(self, **kw):
        return ticket(tank_level_before_l=40, tank_level_before_cm=None, tank_level_after_l=100, tank_level_after_cm=None, **kw)

    def retenu(self, t, terrain=None):
        out = S.refuel_readings([t], {})
        g = S.enoc_reading(None, [x for lst in out.values() for x in lst], None)
        return S.enoc_litres_retenables(g, terrain)

    def test_sans_option_rien_n_est_retenu(self):
        self.assertIsNone(self.retenu(self.p1_ticket())[0])

    @override_settings(FUEL_ENOC_AVANT_PLUS_LIVRE=True)
    def test_niveau_apres_egal_quantite_donne_avant_plus_livre(self):
        x = estimes(S.refuel_readings([self.p1_ticket()], {}))[0]
        self.assertEqual(x["litres"], 140)
        self.assertTrue(x["avant_plus_livre"])
        self.assertEqual(self.retenu(self.p1_ticket()), (140, None))

    @override_settings(FUEL_ENOC_AVANT_PLUS_LIVRE=True)
    def test_niveau_apres_absent_donne_avant_plus_livre(self):
        self.assertEqual(self.retenu(self.p1_ticket() | {"tank_level_after_l": None})[0], 140)

    @override_settings(FUEL_ENOC_AVANT_PLUS_LIVRE=True)
    def test_releve_de_terrain_passe_devant(self):
        v, motif = self.retenu(self.p1_ticket(), terrain=500)
        self.assertIsNone(v)
        self.assertIn("terrain", motif)

    @override_settings(FUEL_ENOC_AVANT_PLUS_LIVRE=True)
    def test_niveau_apres_mesure_coherent_garde(self):
        t = self.p1_ticket() | {"tank_level_after_l": 141, "tank_level_after_cm": 14.1}
        self.assertEqual(self.retenu(t)[0], 141)
        self.assertFalse(estimes(S.refuel_readings([t], {})))

    @override_settings(FUEL_ENOC_AVANT_PLUS_LIVRE=True)
    def test_niveau_apres_mesure_incoherent_pas_d_estimation(self):
        t = self.p1_ticket() | {"tank_level_after_l": 900, "tank_level_after_cm": 90}
        self.assertFalse(estimes(S.refuel_readings([t], {})))
        self.assertIsNone(self.retenu(t)[0])

    @override_settings(FUEL_ENOC_AVANT_PLUS_LIVRE=True)
    def test_niveau_avant_inutilisable_rien(self):
        t = self.p1_ticket() | {"tank_level_before_l": 0}
        self.assertFalse([x for x in estimes(S.refuel_readings([t], {})) if x.get("avant_plus_livre")])


# cuve h-circ Ø 150 × 275 fond plat : géométrie ≈ 4 860 L ; plaque 4 500 L → écart ≈ 8 % (« plaque incohérente » à 5 %)
HC = TC.TankSpec("MBR_1018", "1", family="h-circ", d1=150, d3=275, plate_capacity_l=4500, validated=True, status="VALIDEE")
HC_SANS_PLAQUE = TC.TankSpec("MBR_1018", "1", family="h-circ", d1=150, d3=275, plate_capacity_l=None, validated=True,
                             status="VALIDEE")


class OptionP3Tests(SimpleTestCase):
    @override_settings(FUEL_ENOC_CM_CONVERTI=True, FUEL_GUARD_CM_ESTIME=False)
    def test_option_c_seule_refuse_la_plaque_a_9_pourcent(self):
        self.assertNotEqual(TC.convert(30, "CM", [HC]).status, TC.VALID)
        self.assertIsNone(S._cm_litres([HC], 30))

    @override_settings(FUEL_ENOC_CM_GEOMETRIQUE=True, FUEL_GUARD_CM_ESTIME=False)
    def test_p3_accepte_un_ecart_jusqu_a_15_pourcent(self):
        r = TC.convert(30, "CM", [HC])
        v = S._cm_litres([HC], 30)
        self.assertEqual(r.status, TC.GEOMETRIC_ONLY)
        self.assertAlmostEqual(v, round(r.calibrated_l, 3))

    @override_settings(FUEL_ENOC_CM_GEOMETRIQUE=True, FUEL_GUARD_CM_ESTIME=False)
    def test_p3_plaque_inconnue_volume_geometrique(self):
        r = TC.convert(30, "CM", [HC_SANS_PLAQUE])
        self.assertEqual(r.status, TC.GEOMETRIC_ONLY)
        self.assertAlmostEqual(S._cm_litres([HC_SANS_PLAQUE], 30), round(r.geometric_l, 3))

    @override_settings(FUEL_ENOC_CM_GEOMETRIQUE=True, FUEL_ENOC_CM_ECART_PLAQUE_MAX=0.05, FUEL_GUARD_CM_ESTIME=False)
    def test_p3_au_dela_du_seuil_refuse(self):
        self.assertNotEqual(TC.convert(30, "CM", [HC]).status, TC.VALID)
        self.assertIsNone(S._cm_litres([HC], 30))

    @override_settings(FUEL_ENOC_CM_GEOMETRIQUE=True, FUEL_GUARD_CM_ESTIME=False)
    def test_p3_hauteur_0_cm_rien(self):
        self.assertIsNone(S._cm_litres([HC], 0))


class OptionFTests(SimpleTestCase):
    """Option F (15/12/2026) : stock Fuel Sensor écarté quand il rend la variation négative au-delà de la tolérance."""

    def row(self, fin, src_ini=None):
        return {"site_id": "KLK_2203", "periode": {"debut": "2026-11-01", "fin": "2026-11-30"},
                "estimation_theorique": {"conso_retenue_l": 13.0},
                "ravitaillement": {"source": "ENOC", "eydon_l": 0.0, "carte_total_l": 0.0, "ajout_l": 0.0, "retrait_l": 0.0,
                                   **{k: 0.0 for k in S.RAV_PERTES_CALCUL}},
                "stock_initial_sources": {"source": src_ini or S.SRC_TERRAIN,
                                          "retenue_l": 101.0, "date": "2026-10-31"},
                "stock_final_sources": {"source": S.SRC_FMS, "retenue_l": fin, "date": "2026-11-30"}}

    def test_stock_qui_monte_sans_livraison_ecarte(self):
        r = self.row(791.0)
        r["analyse_variation"] = S.stock_vs_theoretical(r)
        self.assertAlmostEqual(r["analyse_variation"]["variation_l"], -690.0)
        S.ecarter_fms_incoherent(r)
        f = r["stock_final_sources"]
        self.assertEqual((f["retenue_l"], f["source"], f["fms_incoherent_ecarte_l"]), (None, None, 791.0))
        self.assertIn("option F", f["retenue_motif"])
        self.assertIsNone(r["analyse_variation"]["variation_l"])

    def test_dans_la_tolerance_garde(self):
        r = self.row(130.0)   # −29 L
        r["analyse_variation"] = S.stock_vs_theoretical(r)
        S.ecarter_fms_incoherent(r)
        self.assertEqual(r["stock_final_sources"]["retenue_l"], 130.0)

    def test_variation_positive_garde(self):
        r = self.row(50.0)
        r["analyse_variation"] = S.stock_vs_theoretical(r)
        S.ecarter_fms_incoherent(r)
        self.assertEqual(r["stock_final_sources"]["retenue_l"], 50.0)

    def test_variation_negative_due_a_une_sortie_garde(self):
        """STL_1607 (prod, 11/2026) : le Fuel Sensor BAISSE (1 117 → 459 L) ; la variation est négative à cause d'un retrait,
        pas du capteur : le stock du Fuel Sensor est gardé."""
        r = self.row(459.0)
        r["stock_initial_sources"]["retenue_l"] = 1117.0
        r["ravitaillement"]["retrait_l"] = 1160.0
        r["analyse_variation"] = S.stock_vs_theoretical(r)
        self.assertAlmostEqual(r["analyse_variation"]["variation_l"], -502.0)
        S.ecarter_fms_incoherent(r)
        self.assertEqual(r["stock_final_sources"]["retenue_l"], 459.0)

    def test_montee_couverte_par_les_livraisons_garde(self):
        """Le stock monte de 690 L mais 650 L ont été livrés : montée expliquée à la tolérance près, rien n'est écarté."""
        r = self.row(791.0)
        r["ravitaillement"]["eydon_l"] = 650.0
        r["ravitaillement"]["retrait_l"] = 100.0
        r["analyse_variation"] = S.stock_vs_theoretical(r)
        self.assertLess(r["analyse_variation"]["variation_l"], -50)
        S.ecarter_fms_incoherent(r)
        self.assertEqual(r["stock_final_sources"]["retenue_l"], 791.0)

    def test_desactivee_par_defaut(self):
        self.assertFalse(S.fms_incoherent_ecarte())

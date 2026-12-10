"""Run mensuel v1.2 : persistance, forçage (R-51), verrouillage (R-53), rejouabilité (R-01), export Finance, paramètres, API."""
from datetime import date, datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from fuel_tracking.models import FuelSiteDailyFacts, FuelValidationAudit, FuelValidationFlag, FuelValidationRun
from fuel_tracking.services import validation_v12 as V
from fuel_tracking.services import validation_v12_inputs as I
from fuel_tracking.services import validation_v12_run as R
from fuel_tracking.tests_validation_v12 import TEST30, site


def _inputs(month, sites=None, p=None, fetch=True):
    a = site(280)                       # CONFORME
    b = site(130)                       # A_SURVEILLER (SUR)
    c = site(0)                         # A_INSTRUIRE, hors bande 169 L
    d = site(280, cuves=[{"tank_id": "X", "capacite_l": 2000, "releves": []}])   # NON_VALIDABLE
    out = {}
    for sid, inp in (("S_A", a), ("S_B", b), ("S_C", c), ("S_D", d)):
        inp["site_id"] = sid
        out[sid] = I._ser(inp)
    return out, {"erreurs": [], "points_ouverts": []}


@mock.patch.object(I, "build_inputs", _inputs)
class RunTests(TestCase):
    def setUp(self):
        U = get_user_model()
        self.desk = U.objects.create_user(username="desk", email="desk@test.local", password="x")
        self.desk.role = "manager"
        self.desk.save()
        self.analyst = U.objects.create_user(username="ana", email="ana@test.local", password="x")

    def test_run_persiste_resultats_drapeaux_audit(self):
        run = R.run_month(date(2026, 11, 1), self.desk)
        st = dict(run.resultats.values_list("site_id", "statut"))
        self.assertEqual(st, {"S_A": V.CONFORME, "S_B": V.A_SURVEILLER, "S_C": V.A_INSTRUIRE, "S_D": V.NON_VALIDABLE})
        self.assertTrue(FuelValidationFlag.objects.filter(run=run, site_id="S_D", code="SE-01").exists())
        self.assertEqual(run.resume["couverture"]["sites_debut_et_fin"], 3)
        self.assertEqual(len(run.data_snapshot_id), 64)
        a = run.resultats.get(site_id="S_A")
        self.assertEqual((a.finance_statut, a.confiance), ("VALIDE", "A"))
        self.assertEqual(run.resultats.get(site_id="S_C").finance_statut, "ESTIME")
        self.assertTrue(FuelValidationAudit.objects.filter(action="RUN").exists())

    def test_rejouer_identique(self):
        run = R.run_month(date(2026, 11, 1), self.desk)
        self.assertEqual(R.replay(run)["differents"], [])

    def test_forcage_regles_r51(self):
        run = R.run_month(date(2026, 11, 1), self.desk)
        with self.assertRaises(PermissionError):
            R.force_site(run, "S_B", self.analyst, "x" * 30)
        with self.assertRaises(ValueError):
            R.force_site(run, "S_B", self.desk, "trop court")
        with self.assertRaises(ValueError):   # écart hors bande 169 L < 200 L : pas de pièce exigée, mais NON_VALIDABLE non forçable
            R.force_site(run, "S_D", self.desk, "x" * 30)
        out = R.force_site(run, "S_C", self.desk, "Livraison confirmée par bon fournisseur n° 123")
        self.assertEqual(out["statut"], V.CONFORME)
        c = run.resultats.get(site_id="S_C")
        self.assertTrue(c.force)
        self.assertEqual((c.finance_statut, c.confiance), ("VALIDE", "C"))
        self.assertTrue(FuelValidationAudit.objects.filter(action="FORCAGE").exists())
        self.assertEqual(R.replay(run)["differents"], [])

    def test_verrouillage_bloque_le_forcage(self):
        run = R.run_month(date(2026, 11, 1), self.desk)
        R.lock_run(run, self.desk)
        with self.assertRaises(ValueError):
            R.force_site(run, "S_B", self.desk, "x" * 30)

    def test_export_finance_csv_xlsx(self):
        run = R.run_month(date(2026, 11, 1), self.desk)
        body, name, _ = R.export_finance(run, "csv")
        txt = body.decode("utf-8-sig")
        self.assertIn("stock_debut_mois_l", txt.splitlines()[0])
        self.assertEqual(len(txt.strip().splitlines()), 5)
        body, name, _ = R.export_finance(run, "xlsx")
        self.assertTrue(name.endswith(".xlsx") and body[:2] == b"PK")

    def test_parametres_historises(self):
        R.set_param("PARAM_TOL_ABS_L", 60, self.desk, "calibration")
        self.assertEqual(R.current_params()["PARAM_TOL_ABS_L"], 60)
        with self.assertRaises(ValueError):
            R.set_param("PARAM_INCONNU", 1, self.desk)
        self.assertTrue(FuelValidationAudit.objects.filter(action="PARAMETRE", objet="PARAM_TOL_ABS_L").exists())

    def test_audit_immuable(self):
        a = FuelValidationAudit.objects.create(action="TEST")
        with self.assertRaises(ValueError):
            a.save()
        with self.assertRaises(ValueError):
            a.delete()

    def test_api(self):
        api = APIClient()
        api.force_authenticate(self.analyst)
        self.assertEqual(api.post("/api/fuel-tracking/validation/runs/", {"mois": "2026-11"}, format="json").status_code, 403)
        run = R.run_month(date(2026, 11, 1), self.desk)
        r = api.get(f"/api/fuel-tracking/validation/runs/{run.pk}/?statut=A_INSTRUIRE").json()
        self.assertEqual([s["site_id"] for s in r["sites"]], ["S_C"])
        d = api.get(f"/api/fuel-tracking/validation/runs/{run.pk}/sites/S_D/").json()
        self.assertTrue(any(f["code"] == "SE-01" for f in d["drapeaux"]))
        self.assertEqual(api.get(f"/api/fuel-tracking/validation/runs/{run.pk}/export/?fichier=csv").status_code, 200)
        self.assertEqual(api.get("/api/fuel-tracking/validation/parametres/").status_code, 200)


class AdapterTests(TestCase):
    def test_faits_journaliers_et_heures_sur_intervalle(self):
        for i, d in enumerate((date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2))):
            FuelSiteDailyFacts.objects.create(country="SN", data_id=1, site_id="S1", date=d, dg_total_running_h=1000 + 5 * i,
                                              dg_on_runtime_h=5, dg_production_kwh=60)
        J = {d.isoformat(): {**v, "index_fige": False} for d, v in I.daily_facts({"S1"}, date(2026, 10, 30), date(2026, 11, 3))["S1"].items()}
        h = V.hours_from_daily({"journalier": J}, date(2026, 10, 31), date(2026, 11, 2), 200, 210)
        self.assertEqual(h["heures"]["P1_PANEL"]["index_fin_h"] - h["heures"]["P1_PANEL"]["index_debut_h"], 10)
        self.assertEqual(h["heures"]["P3_DG_ON"]["heures"], 10)
        self.assertEqual(h["heures"]["P4_TERRAIN"], {"index_debut_h": 200, "index_fin_h": 210, "couverture": 1.0})
        self.assertAlmostEqual(h["p_moy_kw"], 12.0)

    def test_modele_ge_depuis_genset_db(self):
        m, why = I._model({"type_ge": "TEST-30", "prp_kva": [30], "courbes_cph": [(1.6, 4.8, 1.5)]})
        self.assertIsNone(why)
        self.assertEqual((m["cph_50"], m["cph_75"], m["cph_100"]), (4.3, 6.0, 7.9))
        m, why = I._model({"type_ge": "A / B", "prp_kva": [30, 20], "courbes_cph": [(1, 1, 1), (1, 1, 1)]})
        self.assertIsNone(m)
        self.assertIn("plusieurs GE", why)

    def test_theo_impossible_multi_ge_bascule_repli(self):
        inp = site(280, ges=[{"genset_id": "G", "model": None, "theo_impossible": "plusieurs GE"}])
        r = V.evaluate_site(inp)
        self.assertEqual(r["methode_reference"], "AUCUNE")
        self.assertIn("RP-01", {f["code"] for f in r["flags"]})
        self.assertEqual(r["statut"], V.NON_VALIDABLE)


class GuardFileMappingTests(TestCase):
    def _obs(self, **kw):
        from django.utils import timezone

        from fuel_tracking.models import FuelStockObservation as Obs

        base = dict(source_type="LOLIFORCE", source_event_id=f"E{Obs.objects.count()}", site_id="S1",
                    observation_datetime=timezone.make_aware(datetime(2026, 11, 29, 10)), validation_status="PENDING")
        base.update(kw)
        return Obs.objects.create(**base)

    def test_cm_converti_sur_cuve_proposee_est_une_mesure(self):
        self._obs(level_cm=40, estimated_liters=412, estimation_mode="CM_CONVERTI_CUVE_PROPOSEE_RESERVE")
        r = I.guard_file_level_readings({"S1"}, date(2026, 11, 15), date(2026, 12, 1))["S1"][0]
        self.assertEqual((r["methode"], r["litres_declares"], r["conversion_reserve"]), ("RELEVE_CM", 412.0, True))

    def test_estimation_energy_desk_reste_calculee(self):
        self._obs(estimated_liters=300, estimation_mode="ESTIMATION_ENERGY_DESK_RESERVE")
        r = I.guard_file_level_readings({"S1"}, date(2026, 11, 15), date(2026, 12, 1))["S1"][0]
        self.assertEqual(r["methode"], "CALCULE")

    def test_cm_sans_conversion_exclu_dq06(self):
        self._obs(level_cm=40)
        r = I.guard_file_level_readings({"S1"}, date(2026, 11, 15), date(2026, 12, 1))["S1"][0]
        f = V.Flags()
        self.assertEqual(V.admit_readings({"tank_id": "T"}, [r], V.params(), f, False), [])
        self.assertIn("DQ-06", {x["code"] for x in f})


class DerogationNovembreTests(TestCase):
    """Dérogations du 10/12/2026, limitées aux mois de PARAM_DEROGATIONS_MOIS (novembre 2026 par défaut)."""

    def _ge(self, mois_days, kwh=6000.0, ge5=None):
        J = {}
        for i, d in enumerate(mois_days):
            J[d] = {"index_h": 1000 + 5 * i, "index_fige": False, "dg_on_h": None, "kwh": kwh / (len(mois_days) - 1) if i else None,
                    "ge5_median_kw": ge5}
        return {"genset_id": "GE1", "model": TEST30, "journalier": J}

    def _days(self, y, m0, d0, n):
        from datetime import timedelta
        return [(date(y, m0, d0) + timedelta(days=i)).isoformat() for i in range(n)]

    def test_charge_kwh_heures_retenues_en_novembre(self):
        ge = self._ge(self._days(2026, 10, 31, 31))   # index +150 h sur 30 j, 6 000 kWh → 40 kW ... borné
        ge["journalier"] = {k: {**v, "kwh": (2160.0 / 30 if v["kwh"] is not None else None)} for k, v in ge["journalier"].items()}
        r = V.evaluate_site(site(280, ges=[ge]))
        g = r["gensets"][0]
        self.assertEqual(g["charge_methode"], "KWH_HEURES_RETENUES")
        self.assertAlmostEqual(g["tau"], 14.4 / 24, places=3)   # 2 160 kWh ÷ 150 h = 14,4 kW
        self.assertIn("LD-03", {f["code"] for f in r["flags"]})

    def test_pas_de_derogation_en_octobre(self):
        ge = self._ge(self._days(2026, 9, 30, 32))
        r = V.evaluate_site(site(280, ges=[ge], mois="2026-10-01", t0=datetime(2026, 9, 30, 18), t1=datetime(2026, 10, 31, 18)))
        self.assertIn("LD-02", {f["code"] for f in r["flags"]})
        self.assertIsNone(r["gensets"][0]["tau"])

    def test_mediane_5min_en_dernier_recours_confiance_b_max(self):
        ge = self._ge(self._days(2026, 10, 31, 31), ge5=14.4)
        ge["journalier"] = {k: {**v, "kwh": None} for k, v in ge["journalier"].items()}
        r = V.evaluate_site(site(280, ges=[ge]))
        self.assertEqual(r["gensets"][0]["charge_methode"], "GE5_MEDIANE")
        self.assertIn("LD-04", {f["code"] for f in r["flags"]})
        self.assertNotEqual(r["confiance"], "A")

    def test_sonde_sans_releve_manuel_admise_en_novembre_seulement(self):
        facts = {"S1": {date(2026, 11, 30): {"fms_level_l": 500.0}}}
        fiab = {("S1", date(2026, 11, 30)): {"fiabilite_pct": 95.0}}
        with mock.patch("fuel_tracking.services.stock_initial_sources._fms_reliabilities", return_value=(fiab, None)):
            nov, _ = I.sensor_readings({"S1"}, date(2026, 11, 15), date(2026, 12, 1), facts, {}, {}, V.params(), True, date(2026, 11, 1))
            oct_, _ = I.sensor_readings({"S1"}, date(2026, 11, 15), date(2026, 12, 1), facts, {}, {}, V.params(), True, date(2026, 10, 1))
        self.assertTrue(nov["S1"][0]["sonde_fiable"] and nov["S1"][0]["sonde_sans_concordance"])
        self.assertFalse(oct_["S1"][0]["sonde_fiable"])

    def test_parametre_mois_de_derogation(self):
        U = get_user_model()
        u = U.objects.create_user(username="d2", email="d2@test.local", password="x")
        R.set_param("PARAM_DEROGATIONS_MOIS", ["2026-11", "2026-12"], u)
        with self.assertRaises(ValueError):
            R.set_param("PARAM_DEROGATIONS_MOIS", ["novembre"], u)


class ZeroNonMesureTests(TestCase):
    """Absent ≠ 0 : 0 kW ou 0 h DG ON alors que le GE a tourné ne sont pas des mesures (décision du 10/12/2026, tous les mois)."""

    def test_charge_nulle_avec_heures_non_bornee_a_tau_min(self):
        ge = {"genset_id": "GE1", "model": TEST30, "p_moy_kw": 0.0, "heures": {"P1_PANEL": {"heures": 150}, "P4_TERRAIN": {"heures": 148}}}
        r = V.evaluate_site(site(280, ges=[ge], mois="2026-10-01", t0=datetime(2026, 9, 30, 18), t1=datetime(2026, 10, 30, 18)))
        codes = {f["code"] for f in r["flags"]}
        self.assertIn("LD-02", codes)
        self.assertNotIn("LD-01", codes)
        self.assertIsNone(r["gensets"][0]["tau"])
        self.assertTrue(any("non mesurée" in f["message"] for f in r["flags"] if f["code"] == "LD-02"))

    def test_kwh_nuls_en_derogation_pas_de_charge(self):
        days = [(date(2026, 10, 31) + __import__("datetime").timedelta(days=i)).isoformat() for i in range(31)]
        J = {d: {"index_h": 1000 + 5 * i, "index_fige": False, "dg_on_h": None, "kwh": 0.0, "ge5_median_kw": None} for i, d in enumerate(days)}
        r = V.evaluate_site(site(280, ges=[{"genset_id": "GE1", "model": TEST30, "journalier": J}]))
        self.assertIn("LD-02", {f["code"] for f in r["flags"]})
        self.assertIsNone(r["gensets"][0]["tau"])

    def test_source_a_zero_face_a_plus_de_24h_ecartee(self):
        f = V.Flags()
        h = V.select_hours({"P3_DG_ON": {"heures": 0}, "P4_TERRAIN": {"heures": 147}}, 30, False, V.params(), f)
        self.assertEqual(h["retenues"], ["P4_TERRAIN"])
        self.assertIn("HR-04", {x["code"] for x in f})
        self.assertNotIn("HR-06", {x["code"] for x in f})

    def test_source_a_zero_gardee_si_les_autres_sont_faibles(self):
        f = V.Flags()
        h = V.select_hours({"P3_DG_ON": {"heures": 0}, "P4_TERRAIN": {"heures": 6}}, 30, False, V.params(), f)
        self.assertEqual(set(h["retenues"]), {"P3_DG_ON", "P4_TERRAIN"})   # 6 h ≤ 24 h : 0 h reste plausible, discordance HR-06 (règle 4)


class Ge5ImpossibleTests(TestCase):
    def test_mediane_5min_au_dela_du_ge_ecartee(self):
        days = [(date(2026, 10, 31) + __import__("datetime").timedelta(days=i)).isoformat() for i in range(31)]
        J = {d: {"index_h": 1000 + 5 * i, "index_fige": False, "dg_on_h": None, "kwh": None, "ge5_median_kw": 340.8}
             for i, d in enumerate(days)}
        r = V.evaluate_site(site(280, ges=[{"genset_id": "GE1", "model": TEST30, "journalier": J}]))   # 30 kVA → plafond 25,2 kW
        self.assertIn("LD-02", {f["code"] for f in r["flags"]})
        self.assertNotIn("LD-01", {f["code"] for f in r["flags"]})
        self.assertIsNone(r["gensets"][0]["tau"])
        self.assertTrue(any("impossible" in f["message"] for f in r["flags"] if f["code"] == "LD-02"))


class PlafondInconnuTests(TestCase):
    def test_releve_au_dela_de_20000_l_capacite_inconnue_exclu(self):
        inp = site(280)
        cv = inp["cuves"][0]
        cv["capacite_l"] = None
        cv["releves"][-1].update(litres_declares=111311.0, methode="RELEVE_LITRES", hauteur_cm=None)
        r = V.evaluate_site(inp)
        self.assertTrue(any(f["code"] == "DQ-05" and "plafond" in f["message"] for f in r["flags"]))

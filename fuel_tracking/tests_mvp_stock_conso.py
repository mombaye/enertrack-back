"""
Règles MVP du bilan stock / consommation (cahier des charges « Suivi Carburant — Consommation & Stock », 16/11/2026) :
  1. stock initial : fichier de clôture (Closing) avant FUEL_APP_STOCK_START, puis stock final du bilan précédent (repli : Closing, avec réserve) ;
     stock final : relevé ENOC le plus récent (terrain, gardiennage, ravitaillement), validation non requise ;
  2. mouvements : ENOC uniquement (fichiers listés, jamais comptés) ;
  3. plus de rapprochement Closing / ENOC ; la conso Closing reste une mesure de contrôle ;
  4-5. formule, contrôles et score inchangés.
"""
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from fuel_tracking.models import FuelImportBatch, FuelMovement, FuelStockBalance, FuelStockObservation as Obs
from fuel_tracking.services import enoc_canonical as C
from fuel_tracking.services import stock_period_balance as SB
from fuel_tracking.services.stock_file_analysis import closing_stock_rows
from fuel_tracking.tests_enoc_qualification import MVP_RULES
from fuel_tracking.tests_stock_period_balance import BalanceBase
from fuel_tracking.tests_stock_registry import TmpRootMixin, xlsx


# Fiabilité Fuel Sensor : jamais de lecture Snowflake réelle pendant les tests (valeur n.d.)
_FIAB_PATCH = None


def setUpModule():
    global _FIAB_PATCH, _TGT_PATCH
    from unittest import mock as _mock

    from fuel_tracking.services import stock_initial_sources as _S

    _FIAB_PATCH = _mock.patch.object(_S, "_fetch_fms_reliability", return_value=({}, None))
    _FIAB_PATCH.start()
    _TGT_PATCH = _mock.patch.object(_S, "_fetch_targets_sf", return_value=({}, None))   # aucun Snowflake réel pendant les tests
    _TGT_PATCH.start()


def tearDownModule():
    _FIAB_PATCH.stop()
    _TGT_PATCH.stop()


class MvpBase(BalanceBase):
    RULES = MVP_RULES

    def closing_initial(self, liters, at, **ctx):
        return self.obs(liters, at, source="CLOSING", tank_id="SITE", source_context=ctx or {})

    def enoc_level(self, liters, at, **extra):
        """Relevé ENOC (niveau avant / après ravitaillement) NON validé : le MVP doit l'accepter."""
        values = dict(validation_status="PENDING", eligible_for_stock=False, business_status="EN_ATTENTE")
        values.update(extra)
        return self.obs(liters, at, source="ENOC", **values)


class MvpAppBase(MvpBase):
    """Période à partir de FUEL_APP_STOCK_START (novembre 2026 et après) : stock final = relevé ENOC le plus récent."""

    def setUp(self):
        super().setUp()
        ov = override_settings(FUEL_APP_STOCK_START=self.start.date().isoformat())
        ov.enable()
        self.addCleanup(ov.disable)


class MvpEnocStatusTests(MvpAppBase):
    def test_pending_and_done_without_trace_are_eligible_rejected_never(self):
        base = {"_has_request": True}
        self.assertTrue(C.map_status({**base, "raw_status": "pending"})["eligible_for_stock"])
        self.assertTrue(C.map_status({**base, "raw_status": "done"})["eligible_for_stock"])  # aucune date ni valideur
        self.assertTrue(C.map_status({"_has_request": False, "raw_status": None})["eligible_for_stock"])  # opération sans demande
        self.assertFalse(C.map_status({**base, "raw_status": "rejected"})["eligible_for_stock"])
        self.assertFalse(C.map_status({**base, "raw_status": "validated", "_legacy_rest": True})["eligible_for_stock"])
        self.assertIn("MVP", C.map_status({**base, "raw_status": "pending"})["status_mapping_rule"])

    @override_settings(FUEL_MVP_IGNORE_VALIDATION=False)
    def test_legacy_rule_still_requires_validation(self):
        self.assertFalse(C.map_status({"_has_request": True, "raw_status": "pending"})["eligible_for_stock"])

    def test_pending_truck_delivery_counted_in_balance(self):
        self.closing_initial(500, self.start + timedelta(hours=1))
        self.enoc_level(300, self.end - timedelta(hours=1))
        self.tc("TR-P1", 200, self.base + timedelta(days=10), typ="TRUCK", status="pending",
                req_extra={"action": {}}, op_extra={"level_after": 300, "level_after_unit": "L"})
        r = self.compute()["DKR_0001"]
        self.assertEqual(float(r["truck_l"]), 200.0)
        self.assertEqual(float(r["consommation_reelle_l"]), 400.0)  # 500 + 200 − 300


class MvpStockOriginTests(MvpBase):
    def setUp(self):
        """La période de test glisse avec la date du jour : le début des stocks de l'application la suit, elle reste « historique »."""
        super().setUp()
        ov = override_settings(FUEL_APP_STOCK_START=(self.end + timedelta(days=1)).date().isoformat())
        ov.enable()
        self.addCleanup(ov.disable)

    # Étape 1 — période historique (septembre, octobre 2026 : avant FUEL_APP_STOCK_START) : stocks initial ET final = Closing
    def test_historical_period_initial_and_final_from_closing(self):
        self.obs(900, self.start + timedelta(hours=2))                       # gardiennage fichier (Loliforce) : ignoré
        self.closing_initial(500, self.start + timedelta(hours=1))
        self.obs(250, self.end - timedelta(hours=1))                         # gardiennage fichier en fin de période : ignoré
        self.closing_initial(330, self.end - timedelta(hours=3))             # stock final du Closing → retenu
        self.enoc_level(320, self.end - timedelta(hours=1))                  # relevé ENOC plus récent : pas utilisé avant novembre
        r = self.compute()["DKR_0001"]
        self.assertEqual((r["source_stock_initial"], float(r["stock_initial_l"])), ("CLOSING", 500.0))
        self.assertEqual((r["source_stock_final"], float(r["stock_final_l"])), ("CLOSING", 330.0))
        self.assertEqual(float(r["consommation_reelle_l"]), 170.0)
        self.assertFalse(any("source moins fiable" in x for x in r["reserves"]))

    def test_historical_period_without_closing_final_not_computable(self):
        self.closing_initial(500, self.start + timedelta(hours=1))
        self.enoc_level(320, self.end - timedelta(hours=1))                  # ENOC seul en fin de période historique : insuffisant
        r = self.compute()["DKR_0001"]
        self.assertIsNone(r["consommation_reelle_l"])
        self.assertTrue(any("Stock final absent" in m for m in r["motifs"]))

    def test_no_closing_initial_means_not_computable(self):
        self.obs(500, self.start + timedelta(hours=1))  # seul un relevé de gardiennage fichier : pas une source du stock initial historique
        self.closing_initial(300, self.end - timedelta(hours=1))
        r = self.compute()["DKR_0001"]
        self.assertIsNone(r["consommation_reelle_l"])
        self.assertEqual((r["statut_bilan"], r["cause_principale"]), ("NON_CALCULABLE", "DONNEES_STOCK_INCOMPLETES"))

    # Étape 1 — à partir de FUEL_APP_STOCK_START : stock initial = stock final du bilan précédent
    def _target(self):
        """Jour de la Date de Relevé Finale : date finale du bilan précédent + même nombre de jours (décision du 08/12/2026)."""
        from fuel_tracking.models import FuelStockBalance as FB

        b = FB.objects.filter(site_id="DKR_0001", stock_final_l__isnull=False).order_by("-observation_end").first()
        d0, d1 = timezone.localtime(b.date_stock_initial).date(), timezone.localtime(b.date_stock_final).date()
        return timezone.make_aware(datetime.combine(d1 + (d1 - d0), time(12)))


    def test_app_period_initial_is_previous_balance_final(self):
        prev_start, prev_end = self.start - timedelta(days=19), self.start - timedelta(seconds=1)
        self.closing_initial(800, prev_start + timedelta(hours=1))
        self.closing_initial(500, prev_end - timedelta(hours=2))
        self.compute(start=prev_start, end=prev_end)                          # bilan précédent (historique) : stock final Closing 500 L
        self.closing_initial(999, self.start + timedelta(hours=1))           # Closing de la période : ignoré, l'application prend le relais
        self.enoc_level(300, self._target())                               # relevé du jour de la Date de Relevé Finale
        with override_settings(FUEL_APP_STOCK_START=self.start.date().isoformat()):
            r = self.compute()["DKR_0001"]
        self.assertEqual((r["source_stock_initial"], float(r["stock_initial_l"])), ("APP", 500.0))
        self.assertEqual((r["source_stock_final"], float(r["stock_final_l"])), ("ENOC", 300.0))
        self.assertEqual(float(r["consommation_reelle_l"]), 200.0)
        self.assertTrue(any("bilan précédent" in m for m in r["motifs"]))

    def test_app_period_initial_previous_final_dated_after_start(self):
        """Stock final d'octobre relevé le 03/11 (retenu par Ops) : repris comme stock initial de novembre à cette date (08/12/2026)."""
        from fuel_tracking.models import FuelStockBalance as FB

        prev_start, prev_end = self.start - timedelta(days=19), self.start - timedelta(seconds=1)
        self.closing_initial(800, prev_start + timedelta(hours=1))
        self.closing_initial(500, prev_end - timedelta(hours=2))
        self.compute(start=prev_start, end=prev_end)
        late = self.start + timedelta(days=2, hours=10)
        FB.objects.filter(site_id="DKR_0001", stock_final_l__isnull=False).update(date_stock_final=late)
        self.enoc_level(300, self._target())
        with override_settings(FUEL_APP_STOCK_START=self.start.date().isoformat()):
            r = self.compute()["DKR_0001"]
        self.assertEqual((r["source_stock_initial"], float(r["stock_initial_l"])), ("APP", 500.0))
        self.assertEqual(r["date_stock_initial"], late)                       # période effective : repart du relevé du 03/11
        self.assertEqual(r["stock_initial_detail"]["tier"], "BILAN_PRECEDENT_APRES")
        self.assertEqual(float(r["consommation_reelle_l"]), 200.0)

    def test_app_period_initial_previous_final_ancien(self):
        """Stock final d'octobre relevé le 15/10 (17 j avant le début) : reste la Date de Relevé Initiale de novembre (08/12/2026)."""
        from fuel_tracking.models import FuelStockBalance as FB

        prev_start, prev_end = self.start - timedelta(days=19), self.start - timedelta(seconds=1)
        self.closing_initial(800, prev_start + timedelta(hours=1))
        self.closing_initial(500, prev_end - timedelta(hours=2))
        self.compute(start=prev_start, end=prev_end)
        old = self.start - timedelta(days=17)
        FB.objects.filter(site_id="DKR_0001", stock_final_l__isnull=False).update(date_stock_final=old)
        # date calculée (old + 2 j) avant le début de la période → Date de Relevé Finale = fin de période (10/12/2026)
        self.enoc_level(300, self.end - timedelta(hours=1))
        with override_settings(FUEL_APP_STOCK_START=self.start.date().isoformat()):
            r = self.compute()["DKR_0001"]
        self.assertEqual((r["source_stock_initial"], float(r["stock_initial_l"]), r["date_stock_initial"]), ("APP", 500.0, old))
        self.assertEqual(r["stock_initial_detail"]["tier"], "BILAN_PRECEDENT")
        self.assertEqual(float(r["consommation_reelle_l"]), 200.0)

    def test_app_period_initial_jamais_le_final_d_avant_le_mois_precedent(self):
        """10/12/2026 : mois précédent sans stock final → jamais le stock final du mois d'avant (ex. novembre repris du 30/09)."""
        from fuel_tracking.models import FuelStockBalance as FB

        prev_start, prev_end = self.start - timedelta(days=19), self.start - timedelta(seconds=1)
        old_start, old_end = prev_start - timedelta(days=19), prev_start - timedelta(seconds=1)
        self.closing_initial(800, old_start + timedelta(hours=1))
        self.closing_initial(500, old_end - timedelta(hours=2))
        self.compute(start=old_start, end=old_end)                            # mois d'avant : stock final 500 L
        self.compute(start=prev_start, end=prev_end)                          # mois précédent : aucun stock final
        self.assertIsNone(FB.objects.get(site_id="DKR_0001", observation_start=prev_start).stock_final_l)
        with override_settings(FUEL_APP_STOCK_START=self.start.date().isoformat()):
            r = self.compute()["DKR_0001"]
        self.assertNotEqual(r["source_stock_initial"], "APP")
        self.assertIsNone(r["stock_initial_l"])
        self.assertGreaterEqual(r["periode_effective_fin"], self.start)

    def test_date_finale_calculee_jamais_avant_le_debut(self):
        """10/12/2026 : mois précédent court (relevés du 02/10 au 16/10) → 16/10 + 14 j = 30/10, avant le début de novembre :
        Date de Relevé Finale = fin de période."""
        from datetime import date

        from fuel_tracking.services.stock_period_balance import target_final_day

        start, end = timezone.make_aware(datetime(2026, 11, 1)), timezone.make_aware(datetime(2026, 11, 30, 23, 59, 59))
        prev = {"observation_datetime": timezone.make_aware(datetime(2026, 10, 16)),
                "source_context": {"releve_initial_precedent": "2026-10-02T00:00:00+00:00"}}
        self.assertEqual(target_final_day(start, end, prev), date(2026, 11, 30))
        prev["observation_datetime"] = timezone.make_aware(datetime(2026, 10, 31))
        prev["source_context"]["releve_initial_precedent"] = "2026-09-30T00:00:00+00:00"
        self.assertEqual(target_final_day(start, end, prev), date(2026, 12, 1))

    def test_app_period_without_previous_balance_falls_back_on_closing_with_reserve(self):
        self.closing_initial(600, self.start - timedelta(hours=6))
        self.enoc_level(300, self.end - timedelta(hours=1))
        with override_settings(FUEL_APP_STOCK_START=self.start.date().isoformat()):
            r = self.compute()["DKR_0001"]
        self.assertEqual((r["source_stock_initial"], float(r["stock_initial_l"])), ("CLOSING", 600.0))
        self.assertEqual(r["statut_bilan"], "ESTIMATION_AVEC_RESERVE")
        self.assertTrue(any("repli sur le dernier stock du fichier de clôture" in x for x in r["reserves"]))


class MvpFinalStockEnocTests(MvpAppBase):
    # À partir de novembre : stock final = relevé ENOC le plus récent (validation non requise)
    def test_final_is_latest_enoc_reading(self):
        self.closing_initial(500, self.start + timedelta(hours=1))
        self.obs(250, self.end - timedelta(hours=6))                         # gardiennage fichier, plus tôt le même jour : écarté
        self.enoc_level(350, self.end - timedelta(days=2))
        self.enoc_level(320, self.end - timedelta(hours=3))
        r = self.compute()["DKR_0001"]
        self.assertEqual((r["source_stock_final"], float(r["stock_final_l"])), ("ENOC", 320.0))
        self.assertEqual(float(r["consommation_reelle_l"]), 180.0)
        self.assertFalse(any("source moins fiable" in x for x in r["reserves"]))  # ENOC est la source officielle du stock final

    def test_final_societe_de_gardiennage_seule_ce_jour(self):
        """09/12/2026 : novembre et après, le relevé du fichier Loliforce / SCSS importé (Configuration) compte pour le stock
        final ; source affichée « Sociétés de gardiennage »."""
        self.closing_initial(500, self.start + timedelta(hours=1))
        self.enoc_level(350, self.end - timedelta(days=2))
        self.obs(260, self.end - timedelta(hours=1), source="SCSS")
        r = self.compute()["DKR_0001"]
        self.assertEqual((r["source_stock_final"], float(r["stock_final_l"])), ("SCSS", 260.0))
        self.assertEqual(float(r["consommation_reelle_l"]), 240.0)
        self.assertFalse(any("source moins fiable" in x for x in r["reserves"]))
        self.assertEqual(SB.SOURCE_LABEL["SCSS"], "Sociétés de gardiennage (SCSS)")

    def test_mois_a_recalculer_apres_import_gardiennage(self):
        """Relevés d'octobre, novembre et décembre (mois en cours) : novembre seul (octobre = fichier de clôture, décembre en cours) ;
        un relevé de décembre peut être la Date de Relevé Finale du bilan de novembre."""
        from unittest import mock

        from fuel_tracking.models import FuelImportBatch
        from fuel_tracking.services.stock_import_pipeline import guard_months_to_recompute

        b = FuelImportBatch.objects.create(source_type="LOLIFORCE", file_name="Loliforce.xlsx", file_hash="g" * 64, file_size=1)
        for i, d in enumerate((datetime(2026, 10, 20), datetime(2026, 12, 3))):
            self.obs(300, timezone.make_aware(d), batch=b, source_event_id=f"g-{i}")
        with override_settings(FUEL_APP_STOCK_START="2026-11-01"), \
                mock.patch("django.utils.timezone.localdate", return_value=date(2026, 12, 9)):
            self.assertEqual(guard_months_to_recompute(b), ["2026-11"])
            b.source_type = "CLOSING"
            self.assertEqual(guard_months_to_recompute(b), [])

    def test_final_enoc_plus_tardif_le_meme_jour_prime_sur_gardiennage(self):
        self.closing_initial(500, self.start + timedelta(hours=1))
        self.obs(260, self.end - timedelta(hours=8))
        self.enoc_level(320, self.end - timedelta(hours=2))
        r = self.compute()["DKR_0001"]
        self.assertEqual((r["source_stock_final"], float(r["stock_final_l"])), ("ENOC", 320.0))

    def test_final_most_recent_even_if_another_source_same_day_is_older(self):
        self.closing_initial(500, self.start + timedelta(hours=1))
        self.enoc_level(320, self.end - timedelta(hours=5), source_type="ENOC_GARDIENNAGE")
        self.enoc_level(310, self.end - timedelta(hours=2))
        r = self.compute()["DKR_0001"]
        self.assertEqual((r["source_stock_final"], float(r["stock_final_l"])), ("ENOC", 310.0))

    def _fms(self, levels, fiable=True):
        """Fuel Sensor : statut déclaré (fichier Fiabilité capteurs) + niveaux des faits journaliers {jour: litres}."""
        from unittest import mock

        p1 = mock.patch("fuel_tracking.services.fiabilite_capteurs.statuts",
                        return_value={"DKR_0001": {"fuel_sensor": fiable, "fichier": "Fiabilite.xlsx"}})
        p2 = mock.patch("fuel_tracking.services.stock_initial_sources._fetch_snowflake",
                        side_effect=lambda pairs: ({k: {"niveau_l": levels[k[1]]} for k in pairs if k[1] in levels}, None))
        for x in (p1, p2):
            x.start()
            self.addCleanup(x.stop)

    def test_A_final_fuel_sensor_fiable_au_jour_de_fin(self):
        self.closing_initial(500, self.start + timedelta(hours=1))
        self.enoc_level(320, self.end - timedelta(days=2))
        self._fms({self.end.date(): 280.0})
        r = self.compute()["DKR_0001"]
        self.assertEqual((r["source_stock_final"], float(r["stock_final_l"])), ("FMS", 280.0))
        self.assertEqual(float(r["consommation_reelle_l"]), 220.0)

    def test_A_fuel_sensor_non_fiable_ignore(self):
        self.closing_initial(500, self.start + timedelta(hours=1))
        self.enoc_level(320, self.end - timedelta(hours=2))
        self._fms({self.end.date(): 280.0}, fiable=False)
        r = self.compute()["DKR_0001"]
        self.assertEqual((r["source_stock_final"], float(r["stock_final_l"])), ("ENOC", 320.0))

    def test_date_finale_sans_releve_ce_jour_stock_final_nd(self):
        """08/12/2026 : stock final = relevé du JOUR de la Date de Relevé Finale seulement ; sinon n.d., mais la période est lue
        jusqu'à cette date (mouvements comptés)."""
        self.closing_initial(500, self.start + timedelta(hours=1))
        self.enoc_level(330, self.end - timedelta(days=2))                   # pas le bon jour : jamais utilisé
        self.enoc_level(300, self.end + timedelta(days=2))
        r = self.compute()["DKR_0001"]
        self.assertIsNone(r["stock_final_l"])
        self.assertIsNone(r["consommation_reelle_l"])
        self.assertEqual(r["periode_effective_fin"], self.end)               # sans dates au mois précédent : fin de période
        self.assertTrue(any("aucun relevé ce jour-là" in m for m in r["motifs"]))
        # tableau : la Date de Relevé Finale s'affiche même sans relevé (stock n.d.)
        from fuel_tracking.services.conso_comparison import _date_releve

        b = FuelStockBalance.objects.get(site_id="DKR_0001", observation_start=self.start)
        self.assertEqual(_date_releve(b, "final"), timezone.localtime(self.end).date().isoformat())
        self.assertEqual(_date_releve(b, "initial"), timezone.localtime(self.start + timedelta(hours=1)).date().isoformat())
        # colonne « Date de Relevé Finale » du tableau : date calculée (aucun relevé ce jour-là)
        from fuel_tracking.services.stock_initial_sources import _date_finale

        row = {"site_id": "DKR_0001", "periode": {"debut": self.start.date().isoformat()},
               "stock": {"bilan_id": b.pk, "date_final": _date_releve(b, "final"), "date_final_sans_releve": True}}
        self.assertEqual(_date_finale(row, {}), {"date_finale_fichier": _date_releve(b, "final"), "date_finale_source": "CALCULEE"})

    def test_C_initial_sans_bilan_precedent_releve_enoc_avant_le_debut(self):
        self.enoc_level(450, self.start - timedelta(days=5))
        self.enoc_level(300, self.end - timedelta(hours=2))
        r = self.compute()["DKR_0001"]
        self.assertEqual((r["source_stock_initial"], float(r["stock_initial_l"])), ("ENOC", 450.0))
        self.assertEqual(float(r["consommation_reelle_l"]), 150.0)
        self.assertEqual(r["statut_bilan"], "ESTIMATION_AVEC_RESERVE")
        self.assertTrue(any("aucun stock final au bilan précédent" in x for x in r["reserves"]))

    def test_C_initial_fuel_sensor_veille_du_debut(self):
        self.enoc_level(300, self.end - timedelta(hours=2))
        self._fms({(self.start - timedelta(days=1)).date(): 410.0})
        r = self.compute()["DKR_0001"]
        self.assertEqual((r["source_stock_initial"], float(r["stock_initial_l"])), ("FMS", 410.0))

    def test_same_time_priority_terrain_then_gardiennage_then_refueling(self):
        self.closing_initial(500, self.start + timedelta(hours=1))
        at = self.end - timedelta(hours=2)
        self.enoc_level(310, at)
        self.enoc_level(305, at, source_type="ENOC_TERRAIN")
        r = self.compute()["DKR_0001"]
        self.assertEqual((r["source_stock_final"], float(r["stock_final_l"])), ("ENOC_TERRAIN", 305.0))

    def test_rejected_enoc_reading_never_used(self):
        self.closing_initial(500, self.start + timedelta(hours=1))
        self.enoc_level(300, self.end - timedelta(hours=5))
        self.enoc_level(100, self.end - timedelta(hours=1), validation_status="REJECTED")
        r = self.compute()["DKR_0001"]
        self.assertEqual(float(r["stock_final_l"]), 300.0)


class MvpMovementsAndClosingTests(MvpAppBase):
    # Étape 2 — mouvements de fichiers : listés, jamais comptés
    def test_file_movements_listed_not_counted(self):
        self.closing_initial(500, self.start + timedelta(hours=1))
        self.enoc_level(300, self.end - timedelta(hours=1))
        FuelMovement.objects.create(source_type="CLOSING", source_event_id="FILE-1", site_id="DKR_0001", movement_type="DELIVERY_TOTAL_CARD",
                                    movement_datetime=self.base + timedelta(days=8), quantity_l=Decimal("400"), status="VALIDATED",
                                    retained_in_stock=True)
        r = self.compute()["DKR_0001"]
        self.assertEqual(float(r["carte_total_l"]), 0.0)
        self.assertEqual(float(r["consommation_reelle_l"]), 200.0)
        self.assertTrue(any("mouvements ENOC uniquement" in m["motif"] for m in r["mouvements_exclus"]))

    # Étape 3 — plus de rapprochement Closing / ENOC ; conso Closing affichée en contrôle
    def test_no_closing_enoc_conflict_and_closing_conso_kept_as_control(self):
        d_ini, d_fin = self.start + timedelta(hours=1), self.end - timedelta(hours=1)
        ctx = {"type": "closing_periode", "periode": [d_ini.date().isoformat(), d_fin.date().isoformat()],
               "livre_l": 2000, "rajout_retrait_l": 0, "vole_l": 0, "vidange_l": 0, "conso_closing_l": 1700}
        self.closing_initial(500, d_ini, **ctx)
        self.obs(800, d_fin, source="CLOSING", tank_id="SITE", source_context=ctx)  # stock final du Closing : ignoré (source non officielle)
        self.enoc_level(300, d_fin - timedelta(hours=1))
        self.tc("TC-X", 200, self.base + timedelta(days=10))                        # ENOC 200 L vs 2 000 L au Closing : plus de conflit
        r = self.compute()["DKR_0001"]
        self.assertEqual(float(r["consommation_reelle_l"]), 400.0)                 # 500 + 200 − 300, sans complément Closing
        self.assertFalse(any("CONFLIT_ENOC_CLOSING" in a or "LIVRAISON_CLOSING_ABSENTE_ENOC" in a for a in r["alertes"]))
        self.assertNotEqual(r["cause_principale"], "CONFLIT_ENOC_CLOSING")
        self.assertEqual((float(r["conso_closing_l"]), r["source_conso_closing"]), (1700.0, "CLOSING"))


class ClosingFormat2026Tests(BalanceBase):
    def test_total_livraison_header_read_as_deliveries(self):
        head = ["Id du site", "Date de relevé initiale", "Qtité laissée à la date du relevé", "Total Livraison",
                "Qté rajoutée ou retirée de la cuve par les techniciens d' un site à l' autre", "Qté volée",
                "Qté vidangée (fuel de mauvaise qualité)", "Date de relevé finale", "Qtité laissée à la date du relevé",
                "Qtité cons considéréé (l)", "Test date"]
        rows = [["Synthèse"], head, ["DKR_0001", datetime(2026, 8, 31), 500, 1200, 0, 0, 0, datetime(2026, 9, 30), 300, 1400, None]]
        data, diag = closing_stock_rows(rows)
        self.assertEqual(diag["colonnes_utilisees"]["livre"], "total livraison")
        self.assertEqual(data[0]["livre_l"], 1200.0)

    def test_type_de_ge_1_et_2(self):
        """Closing de septembre : « Marque GE installé #1/#2 » et « Type de GE #1/#2 » → type de GE de la ligne (24/11/2026)."""
        head = ["Id du site", "Marque GE installé #1", "New GE/Reused #1", "Type de GE #1", "Puissance PRP (KVA) #1",
                "Marque GE installé #2", "New GE/Reused #2", "Type de GE #2", "Date de relevé initiale",
                "Qtité laissée à la date du relevé", "Date de relevé finale", "Qtité laissée à la date du relevé", "Test date"]
        d0, d1 = datetime(2026, 8, 31), datetime(2026, 9, 30)
        rows = [["Synthèse"], head, ["DKR_0001", "SDMO", "New", "K22", 22, "FG Wilson", "New", "P33-3", d0, 500, d1, 300, None],
                ["DKR_0002", "SDMO", "New", "J66K", 60, 0, None, 0, d0, 500, d1, 300, None],
                ["DKR_0003", None, None, None, None, None, None, None, d0, 500, d1, 300, None]]
        data, _diag = closing_stock_rows(rows)
        self.assertEqual([(r["fabricant_ge"], r["type_ge"]) for r in data],
                         [("SDMO / FG Wilson", "K22 / P33-3"), ("SDMO", "J66K"), (None, None)])


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
class ConfigurationClosingUploadTests(TmpRootMixin, MvpBase):
    """Rubrique Configuration : envoi du Closing depuis l'interface → import (pipeline existant) → recalcul des bilans des mois couverts."""

    def closing_bytes(self, d1, d2):
        head = ["Id du site", "Nombre de GE installé [ex: 1,2,3 …]", "Date de relevé initiale", "Qtité laissée à la date du relevé",
                "Total Livraison", "Qté rajoutée ou retirée de la cuve par les techniciens d' un site à l' autre", "Qté volée",
                "Qté vidangée (fuel de mauvaise qualité)", "Date de relevé finale", "Qtité laissée à la date du relevé",
                "Qtité cons considéréé (l)", "Test date"]
        return xlsx({"Synthese conso fuel": [["Synthèse"], head, ["DKR_0001", 1, d1, 500, 200, 0, 0, 0, d2, 300, 400, None]]})

    def setUp(self):
        super().setUp()
        User = get_user_model()
        self.client = APIClient()
        self.manager = User.objects.create_user("mgr", "mgr@x.sn", "p", role="manager")
        self.analyst = User.objects.create_user("ana", "ana@x.sn", "p", role="analyst")

    def upload(self, user, data, name="Esco Senegal - Synthese Conso Fuel Septembre 2026.xlsx", mois="2026-09"):
        self.client.force_authenticate(user)
        payload = {"file": SimpleUploadedFile(name, data)}
        if mois is not None:
            payload["mois"] = mois
        return self.client.post("/api/fuel-tracking/configuration/closing/", payload, format="multipart")

    def test_upload_imports_closing_and_recomputes_covered_months(self):
        first = (timezone.localdate().replace(day=1) - timedelta(days=1)).replace(day=1)   # 1er jour du dernier mois complet
        d1 = datetime.combine(first - timedelta(days=1), datetime.min.time())               # relevé initial : veille du mois
        d2 = datetime.combine(first + timedelta(days=20), datetime.min.time())
        res = self.upload(self.manager, self.closing_bytes(d1, d2), mois=first.strftime("%Y-%m"))
        self.assertEqual(res.status_code, 202, res.content)
        b = FuelImportBatch.objects.get(source_type="CLOSING")
        self.assertEqual(b.summary["stocks_closing"]["stocks_importes"], 2, (b.status_message, b.summary))
        self.assertEqual(Obs.objects.filter(batch=b, site_id="DKR_0001").count(), 2)
        bal = FuelStockBalance.objects.filter(site_id="DKR_0001", observation_start__date=first)
        self.assertTrue(bal.exists())  # bilan du mois couvert recalculé sans attendre 3 h 11
        self.assertEqual((bal.get().source_stock_initial, float(bal.get().stock_initial_l)), ("CLOSING", 500.0))
        status = self.client.get("/api/fuel-tracking/configuration/closing/").json()
        self.assertEqual((status["lots"][0]["stocks_importes"], status["en_attente"], status["peut_envoyer"]), (2, [], True))
        lot = status["lots"][0]
        self.assertEqual((lot["etape"], lot["format"], lot["recalcul_bilans"]["statut"]), ("TERMINE", "Closing", "TERMINE"))
        self.assertEqual(lot["recalcul_bilans"]["mois_faits"], lot["recalcul_bilans"]["mois_total"])
        self.assertGreaterEqual(lot["recalcul_bilans"]["mois_total"], 1)

    def test_same_file_twice_is_not_reimported(self):
        d1, d2 = datetime(2026, 8, 31), datetime(2026, 9, 30)
        data = self.closing_bytes(d1, d2)
        self.upload(self.manager, data)
        self.upload(self.manager, data)
        self.assertEqual(Obs.objects.filter(source_type="CLOSING").count(), 2)
        self.assertEqual(FuelImportBatch.objects.filter(source_type="CLOSING", duplicate_of__isnull=False).count(), 1)

    def test_upload_reserved_to_admin_and_manager_and_checks_format(self):
        self.assertEqual(self.upload(self.analyst, b"x").status_code, 403)
        self.assertEqual(self.upload(self.manager, b"x", name="closing.csv").status_code, 400)

    def test_months_covered_capped_at_last_complete_month(self):
        from fuel_tracking.services.closing_upload import months_covered

        class Batch:
            declared_period_start, declared_period_end = date(2026, 8, 31), date(2026, 10, 2)
        m = months_covered(Batch(), today=date(2026, 11, 16))
        self.assertEqual([x[0].isoformat() for x in m], ["2026-08-01", "2026-09-01", "2026-10-01"])


class GensetDbAbaqueTests(MvpBase):
    """Point 3 : abaque CPH lu dans l'onglet GENSET DB du Closing (courbes + correspondance avec l'inventaire des sites)."""
    HEAD = [None, "Manufacturer ", "Type", "Genset List", "Type de GE", None, "Voltage [V]", "No. of phases", "PRP [kVA]", "PRP [kW]",
            "cosφ", "Conso 100%", "Conso 75%", "Conso 50%", "a", "b", "c", "Conso Moyenne"]

    def rows(self):
        return [[None, None, None, None, 1, 2, 3], self.HEAD, [None] * 11 + [1, 0.75, 0.5],
                [None, None, None, None, "Site avec cuve et sans GE"],
                [None, "FG Wilson", "P50-3 (DSE4520)", "FG Wilson P50-3 (DSE4520)", "P50-3 ", 50, 400, 3, 45, 36, 0.8, 10.6, 8.1, 5.9, 0.8, 7.9, 1.9, 10],
                [None, "FG Wilson", "P50-3 (DSE7320)", "FG Wilson P50-3 (DSE7320)", "P50-3 ", 50, 400, 3, 45, 36, 0.8, 10.6, 8.1, 5.9, 0.8, 7.9, 1.9, 10],
                [None, "SDMO", None, None, "K22", 22, 400, 3, 20, 16, 0.8, 5.1, 3.9, 2.8, 0.8, 3.0, 1.3, 5]]

    def test_parse_dedup_and_fit(self):
        from fuel_tracking.services import genset_db_import as G

        curves, warnings = G.parse_rows(self.rows())
        self.assertEqual(len(curves), 2)  # deux variantes de contrôleur, mêmes points : une seule courbe P50-3
        p50 = next(c for c in curves if c["model"] == "P50-3")
        self.assertEqual((p50["manufacturer"], float(p50["prp_kva"]), float(p50["conso_75_l_h"]), p50["curve_id"][:4]), ("FG Wilson", 45.0, 8.1, "GDB-"))
        self.assertEqual(G.candidates_for("FG Wilson P50-3", curves), [p50["curve_id"]])
        self.assertEqual(G.candidates_for("SDMO - K22", curves), [next(c["curve_id"] for c in curves if c["model"] == "K22")])
        self.assertEqual(G.candidates_for("FG Wilson P50-3U", curves), [])  # variante non rapprochée automatiquement

    def test_apply_creates_curves_and_auto_matches_inventory(self):
        from fuel_tracking.models import CphCurve, CphInventoryMapping
        from fuel_tracking.services import genset_db_import as G

        curves, _ = G.parse_rows(self.rows())
        res = G.apply(curves, "closing_sept.xlsb", labels=[("FG Wilson P50-3", Decimal("50")), ("SDMO - K22", Decimal("22")),
                                                            ("FG Wilson P33-3U", Decimal("33"))])
        self.assertEqual((res["courbes_creees"], res["types_ge_avec_courbe"], res["types_ge_sans_courbe"]), (2, 2, 1))
        m = CphInventoryMapping.objects.get(inventory_label="FG Wilson P50-3")
        self.assertEqual(m.match_status, "AUTO_VALIDE_COMPATIBLE", m.match_reasons)
        self.assertEqual(m.validated_curve.model, "P50-3")
        self.assertEqual(CphCurve.objects.get(pk=m.validated_curve_id).source, G.SOURCE_LABEL)
        again = G.apply(curves, "closing_sept.xlsb", labels=[("FG Wilson P50-3", Decimal("50"))])  # réimport idempotent
        self.assertEqual((again["courbes_creees"], CphInventoryMapping.objects.count()), (0, 2))

    def test_manual_decision_never_overwritten(self):
        from fuel_tracking.models import CphInventoryMapping
        from fuel_tracking.services import genset_db_import as G

        CphInventoryMapping.objects.create(inventory_label="FG Wilson P50-3", inventory_label_normalized="fg wilson p50-3",
                                           inventory_kva=Decimal("50"), candidate_curve_ids=[], abaque_status="COURBE_CPH_MANQUANTE",
                                           match_status="REJETE", match_method="RETRAIT_MANUEL")
        curves, _ = G.parse_rows(self.rows())
        G.apply(curves, "closing_sept.xlsb", labels=[("FG Wilson P50-3", Decimal("50"))])
        m = CphInventoryMapping.objects.get(inventory_label="FG Wilson P50-3")
        self.assertEqual((m.match_status, m.candidate_curve_ids), ("REJETE", []))


class EnocLevelFieldsTests(BalanceBase):
    """ENOC a remplacé level_before / level_after (+ unité) par level_*_l et level_*_cm (constaté en prod le 17/11/2026)."""

    def test_level_of_reads_new_and_old_fields(self):
        from fuel_tracking.services.enoc_mongo_service import level_of

        self.assertEqual(level_of({"level_after_l": 130.0, "level_after_cm": None, "level_after_unit": "L"}, "after"), (130.0, "L"))
        self.assertEqual(level_of({"level_before_l": None, "level_before_cm": 42.0}, "before"), (42.0, "cm"))
        self.assertEqual(level_of({"level_before": 55, "level_before_unit": "cm", "level_before_l": 300}, "before"), (55, "cm"))  # ancien champ prioritaire
        self.assertEqual(level_of({"level_after_l": 0.0}, "after"), (0.0, "L"))  # 0 L mesuré reste 0, jamais « absent »
        self.assertEqual(level_of(None, "after"), (None, None))

    def test_fetch_movements_maps_new_level_fields_to_registry(self):
        from unittest import mock

        from fuel_tracking.management.commands.sync_enoc_fuel_movements import clean_payload
        from fuel_tracking.models import FuelEnocMovement, FuelStockObservation as Obs
        from fuel_tracking.services import enoc_mongo_service as EM
        from fuel_tracking.services import stock_enoc as E

        at = self.base + timedelta(days=10)
        req = {"_id": "oid-1", "request_code": "RC-1", "status": "done", "site_id": "DKR_0001", "operation_type": "TOTAL_CARD",
               "created_at": (at - timedelta(days=1)).isoformat(), "level_before_l": 120.0, "level_before_cm": None,
               "approved_quantity_liters": 200, "action": {"validated_at": (at - timedelta(hours=12)).isoformat()}}
        op = {"request_code": "RC-1", "operation_type": "TOTAL_CARD", "operation_date": at.isoformat(), "created_at": at.isoformat(),
              "quantity_added_liters": 200.0, "level_after_l": None, "level_after_cm": 41.0, "level_after_unit": "cm"}

        class Coll:
            def __init__(self, docs):
                self.docs = docs

            def find(self, *a, **k):
                return list(self.docs)

        class Client:
            def __getitem__(self, name):
                return type("DB", (), {"fuel_requests": Coll([req]), "fuel_operations": Coll([op])})()

            def close(self):
                pass

        with mock.patch.object(EM, "_connect", return_value=Client()):
            items = EM.fetch_fuel_movements()
        self.assertEqual((items[0]["level_before"], items[0]["level_before_unit"], items[0]["level_after"], items[0]["level_after_unit"]),
                         (120.0, "L", 41.0, "cm"))
        FuelEnocMovement.objects.create(**clean_payload(items[0]))
        E.sync_enoc_to_registry()
        obs = {o.source_event_id: o for o in Obs.objects.filter(source_type="ENOC")}
        self.assertEqual((obs["RC-1:before"].level_unit, float(obs["RC-1:before"].level_value)), ("L", 120.0))
        self.assertEqual((obs["RC-1:after"].level_unit, float(obs["RC-1:after"].level_value)), ("CM", 41.0))


class OutputAppFuelImportTests(TmpRootMixin, MvpBase):
    """Fichier « Output App Fuel » (feuille Output) importé comme fichier de clôture : stocks initial (O) et final (AM / AQ / AR)."""

    def output_bytes(self):
        head = ["", "ID du site", "Nom du site", "Région O&M", "Date de Relevé Initiale", "Qtité laissée à la date initiale (relevé de terrain)",
                "Qtité laissée retenue", "Source de donnée de stock", "Total Livraison Fuel EYDON", "Total Livraison Fuel CARTE TOTAL",
                "Total Ajout", "Total Retrait", "Total Ponction", "Total QTE volée déclarée", "Total QTE vidangée / Fuite / Ecart de Stock",
                "Date de Relevé Finale", "Qtité laissée à la date finale (relevé de terrain)", "Qtité laissée retenue", "Source de donnée de stock",
                "Variation de stock Fuel considéréé  (L)", "Estimation Conso Fuel Théorique retenue  (L)", "Source de donnée Estimation Conso Fuel théorique"]
        d = lambda m, j: datetime(2026, m, j)  # noqa: E731
        rows = [["", "INVENTAIRE"], head,
                ["", "DKR_0001", "ALPHA", "DAKAR", d(9, 30), 1000, 1000, "relevé de terrain", 0, 600, 0, 0, 0, 0, 0,
                 d(10, 31), 400, 400, "Relevés de Terrain Technicien", 1200, 1100, "calcul cph et temps de marche GE"],
                ["", "DKR_0002", "SOURCE", "DAKAR", d(10, 2), 800, 800, "relevé de terrain", 0, 0, 0, 0, 0, 0, 0,
                 d(11, 5), 300, 300, "Estimation Energy Desk", 500, None, None],
                ["", "DKR_0003", "SANS GE", "DAKAR", d(9, 30), 0, 0, "relevé de terrain", 0, 0, 0, 0, 0, 0, 0,
                 d(10, 31), 0, 0, "Site sans GE et sans cuve", 0, None, None],
                ["", "XXX_9999", "INCONNU", "DAKAR", d(9, 30), 10, 10, "relevé de terrain", 0, 0, 0, 0, 0, 0, 0,
                 d(10, 31), 5, 5, "Relevés de Terrain Technicien", 5, None, None]]
        return xlsx({"Output": rows})

    def test_import_and_october_balance(self):
        from fuel_tracking.services import stock_import_pipeline as P

        b = P.process_bytes(self.output_bytes(), "Output App Fuel.xlsx", "CLOSING", origin="UPLOAD")
        st = b.summary["stocks_closing"]
        self.assertEqual((st["format"], st["stocks_importes"], st["sites_sans_ge_ignores"], st["sites_inconnus"], st["stock_final_estime_energy_desk"]),
                         ("Output App Fuel", 4, 1, 1, 1))
        self.assertEqual(b.status, "ACCEPTED")
        self.assertIn("4 stock(s) importé(s) (Output App Fuel)", b.status_message)
        oct1 = timezone.make_aware(datetime(2026, 10, 1))
        oct31 = timezone.make_aware(datetime(2026, 10, 31, 23, 59, 59))
        rows = {r["site_id"]: r for r in SB.compute_balances(oct1, oct31, site_ids=["DKR_0001", "DKR_0002"], persist=False)}
        a = rows["DKR_0001"]
        self.assertEqual((a["source_stock_initial"], float(a["stock_initial_l"]), a["source_stock_final"], float(a["stock_final_l"])),
                         ("CLOSING", 1000.0, "CLOSING", 400.0))
        # Octobre = période où le fichier de clôture fait foi (ENOC incomplet) : 1 000 + 600 livrés au fichier − 400 = 1 200 L,
        # identique à la variation Ops ; ENOC reste affiché, le bilan est « avec réserve ».
        self.assertEqual(float(a["consommation_reelle_l"]), 1200.0)
        self.assertEqual(float(a["conso_closing_l"]), 1200.0)
        self.assertEqual(float(a["livraisons_externes_l"]), 600.0)
        self.assertTrue(any("Closing de la période validée" in x for x in a["reserves"]))
        b2 = rows["DKR_0002"]                                               # relevés du 02/10 et du 05/11 + stock final estimé Energy Desk
        self.assertEqual((float(b2["stock_initial_l"]), float(b2["stock_final_l"]), b2["statut_bilan"]), (800.0, 300.0, "ESTIMATION_AVEC_RESERVE"))
        self.assertEqual(b2["stock_final_detail"]["date"][:10], "2026-11-05")            # date exacte du fichier, même après la borne
        self.assertTrue(b2["estimation"])                                   # stock final estimé : jamais présenté comme mesuré

    def test_sites_without_genset_excluded_from_health(self):
        from fuel_tracking.services import stock_import_pipeline as P
        from fuel_tracking.services.data_health import final_stock_coverage
        from fuel_tracking.services.output_app_fuel import sites_without_genset

        b = P.process_bytes(self.output_bytes(), "Output App Fuel.xlsx", "CLOSING", origin="UPLOAD")
        self.assertEqual(b.summary["stocks_closing"]["sites_sans_ge"], ["DKR_0003"])
        self.assertEqual(sites_without_genset("2026-10"), {"DKR_0003"})
        # novembre sans fichier Output (programme autonome) : l'affichage garde la dernière liste connue (octobre)
        self.assertEqual(sites_without_genset("2026-11"), set())
        self.assertEqual(sites_without_genset("2026-11", latest=True), {"DKR_0003"})
        self.assertEqual(sites_without_genset("2026-09", latest=True), set())          # jamais la liste d'un mois suivant
        from fuel_tracking.services.conso_comparison import fuel_stock_sites

        self.assertNotIn("DKR_0003", fuel_stock_sites("2026-11"))
        cov = final_stock_coverage({"DKR_0001", "DKR_0003"}, mois="2026-10")
        self.assertEqual((cov["mois"], cov["sites_base"], cov["sites_sans_ge_exclus"]), ("2026-10", 1, 1))
        self.assertNotIn("DKR_0003", cov["sans_releve"])
        sept = final_stock_coverage({"DKR_0001", "DKR_0003"}, mois="2026-09")   # liste d'octobre jamais appliquée à septembre
        self.assertEqual(sept["sites_sans_ge_exclus"], 0)

    @override_settings(FUEL_CLOSING_AUTHORITATIVE_PERIODS=[], FUEL_BALANCE_CLOSING_CROSSCHECK=False, FUEL_CLOSING_REFERENCE_PERIODS=[])
    def test_files_give_stocks_only_movements_from_enoc(self):
        """Décision du 18/11/2026 : du fichier, seuls les stocks ; les 600 L livrés au fichier ne sont PAS comptés (aucun mouvement ENOC ici)."""
        from fuel_tracking.services import stock_import_pipeline as P

        P.process_bytes(self.output_bytes(), "Output App Fuel.xlsx", "CLOSING", origin="UPLOAD")
        oct1 = timezone.make_aware(datetime(2026, 10, 1))
        oct31 = timezone.make_aware(datetime(2026, 10, 31, 23, 59, 59))
        a = SB.compute_balances(oct1, oct31, site_ids=["DKR_0001"], persist=False)[0]
        self.assertEqual((float(a["stock_initial_l"]), float(a["stock_final_l"]), float(a["livraisons_externes_l"])), (1000.0, 400.0, 0.0))
        self.assertEqual(float(a["consommation_reelle_l"]), 600.0)
        self.assertEqual(float(a["conso_closing_l"]), 1200.0)      # conso d'Ops : contrôle seulement

    @override_settings(FUEL_BALANCE_CLOSING_POST_BOUNDARY_DAYS=0)
    def test_strict_rule_rejects_readings_after_boundary(self):
        """Décision du 18/11/2026 : les dates de la ligne du fichier du mois priment sur toute tolérance (ici relevé final du 05/11)."""
        from fuel_tracking.services import stock_import_pipeline as P

        P.process_bytes(self.output_bytes(), "Output App Fuel.xlsx", "CLOSING", origin="UPLOAD")
        oct1 = timezone.make_aware(datetime(2026, 10, 1))
        oct31 = timezone.make_aware(datetime(2026, 10, 31, 23, 59, 59))
        r = SB.compute_balances(oct1, oct31, site_ids=["DKR_0002"], persist=False)[0]
        self.assertEqual((r["stock_initial_detail"]["date"][:10], r["stock_final_detail"]["date"][:10]), ("2026-10-02", "2026-11-05"))


class OutputPonctionAndRoundingTests(OutputAppFuelImportTests):
    """Correctif du 17/11/2026 : « Total Ponction » n'est pas recompté ; un résidu d'arrondi négatif n'est pas une anomalie."""

    def output_bytes(self):
        head = ["", "ID du site", "Nom du site", "Région O&M", "Date de Relevé Initiale", "Qtité laissée à la date initiale (relevé de terrain)",
                "Qtité laissée retenue", "Source de donnée de stock", "Total Livraison Fuel EYDON", "Total Livraison Fuel CARTE TOTAL",
                "Total Ajout", "Total Retrait", "Total Ponction", "Total QTE volée déclarée", "Total QTE vidangée / Fuite / Ecart de Stock",
                "Date de Relevé Finale", "Qtité laissée à la date finale (relevé de terrain)", "Qtité laissée retenue", "Source de donnée de stock",
                "Variation de stock Fuel considéréé  (L)", "Estimation Conso Fuel Théorique retenue  (L)", "Source de donnée Estimation Conso Fuel théorique"]
        d = lambda m, j: datetime(2026, m, j)  # noqa: E731
        rows = [["", "INVENTAIRE"], head,
                # ponction de 4 360 L sortie du site : déjà dans « Total Retrait » (AF), « Total Ponction » (AG) n'en est que le solde
                ["", "DKR_0001", "ALPHA", "DAKAR", d(9, 30), 5000, 5000, "relevé de terrain", 0, 0, 0, 4360, -4360, 0, 0,
                 d(10, 31), 300, 300, "Relevés de Terrain Technicien", 340, None, None],
                # stocks fichier à 12 décimales : variation −0,4 L ≤ tolérance (1 L) = arrondi
                ["", "DKR_0002", "BETA", "DAKAR", d(9, 30), 800, 800, "relevé de terrain", 0, 0, 0, 0, 0, 0, 0,
                 d(10, 31), 800.4, 800.4, "Relevés de Terrain Technicien", 0, None, None]]
        return xlsx({"Output": rows})

    def balances(self):
        oct1 = timezone.make_aware(datetime(2026, 10, 1))
        oct31 = timezone.make_aware(datetime(2026, 10, 31, 23, 59, 59))
        return {r["site_id"]: r for r in SB.compute_balances(oct1, oct31, site_ids=["DKR_0001", "DKR_0002"], persist=False)}

    def test_import_and_october_balance(self):
        from fuel_tracking.services import stock_import_pipeline as P

        P.process_bytes(self.output_bytes(), "Output App Fuel.xlsx", "CLOSING", origin="UPLOAD")
        rows = self.balances()
        # formule Ops : O + AK − AJ − AQ = 5 000 + 0 − 4 360 − 300 = 340 L (et non 5 000 − 8 720 − 300 = −4 020 L)
        self.assertEqual(float(rows["DKR_0001"]["consommation_reelle_l"]), 340.0)
        self.assertEqual(float(rows["DKR_0002"]["consommation_reelle_l"]), 0.0)
        self.assertNotEqual(rows["DKR_0002"]["cause_principale"], "CONSO_NEGATIVE")
        self.assertTrue(any("écart d'arrondi" in m for m in rows["DKR_0002"]["motifs"]))

    @override_settings(FUEL_BALANCE_NEGATIVE_TOLERANCE_L=0)
    def test_without_tolerance_rounding_is_negative(self):
        from fuel_tracking.services import stock_import_pipeline as P

        P.process_bytes(self.output_bytes(), "Output App Fuel.xlsx", "CLOSING", origin="UPLOAD")
        self.assertEqual(self.balances()["DKR_0002"]["cause_principale"], "CONSO_NEGATIVE")

    def test_post_deploy_corrects_previous_import(self):
        from io import StringIO

        from django.core.management import call_command

        from fuel_tracking.models import FuelStockObservation as Obs
        from fuel_tracking.services import stock_import_pipeline as P

        P.process_bytes(self.output_bytes(), "Output App Fuel.xlsx", "CLOSING", origin="UPLOAD")
        for o in Obs.objects.filter(source_type="CLOSING", site_id="DKR_0001"):   # contexte d'un import antérieur au correctif
            ctx = dict(o.source_context)
            ctx["rajout_retrait_l"] = -8720.0
            ctx.pop("ponction_corrigee")
            Obs.objects.filter(pk=o.pk).update(source_context=ctx)
        self.assertLess(float(self.balances()["DKR_0001"]["variation_stock_l"]), 0)
        out = StringIO()
        call_command("fuel_post_deploy", stdout=out)
        self.assertIn("2 relevé(s) au contexte de ponction à corriger", out.getvalue())
        self.assertEqual(float(self.balances()["DKR_0001"]["consommation_reelle_l"]), 340.0)
        out = StringIO()
        call_command("fuel_post_deploy", stdout=out)                            # idempotent
        self.assertIn("0 relevé(s) au contexte de ponction", out.getvalue())

    def test_files_give_stocks_only_movements_from_enoc(self):
        pass  # sans objet pour ce fichier

    def test_strict_rule_rejects_readings_after_boundary(self):
        pass  # sans objet pour ce fichier

    def test_sites_without_genset_excluded_from_health(self):
        pass  # sans objet pour ce fichier


class ClosingAuthoritativeOctoberTests(MvpBase):
    """Décision 17/11/2026 : septembre / octobre 2026, totaux du fichier de clôture prioritaires sur ENOC ; novembre : ENOC seul."""

    def test_sept_closing_initial_with_october_file_final_uses_file_totals(self):
        oct1 = timezone.make_aware(datetime(2026, 10, 1))
        oct31 = timezone.make_aware(datetime(2026, 10, 31, 23, 59, 59))
        sept_ctx = {"type": "closing_periode", "periode": ["2026-08-31", "2026-09-30"], "livre_l": 0, "conso_closing_l": 300}
        oct_ctx = {"type": "closing_periode", "fichier": "Output App Fuel", "periode": ["2026-09-30", "2026-10-31"], "livre_l": 700,
                   "rajout_retrait_l": 0, "vole_l": 0, "vidange_l": 0, "conso_closing_l": 900}
        self.obs(500, timezone.make_aware(datetime(2026, 9, 30, 12)), source="CLOSING", tank_id="SITE", source_context=sept_ctx)
        self.obs(300, timezone.make_aware(datetime(2026, 10, 31, 12)), source="CLOSING", tank_id="SITE", source_context=oct_ctx)
        self.tc("TC-OCT", 200, timezone.make_aware(datetime(2026, 10, 10)))   # ENOC : 200 L seulement
        r = SB.compute_balances(oct1, oct31, site_ids=["DKR_0001"], persist=False)[0]
        self.assertEqual(float(r["consommation_reelle_l"]), 900.0)            # 500 + 700 (fichier) − 300, et non 500 + 200 − 300
        self.assertTrue(any(m["source"] == "ENOC" for m in r["mouvements_exclus"]))  # ENOC conservé pour audit

    @override_settings(FUEL_CLOSING_AUTHORITATIVE_PERIODS=[])
    def test_without_authoritative_period_enoc_kept(self):
        oct1 = timezone.make_aware(datetime(2026, 10, 1))
        oct31 = timezone.make_aware(datetime(2026, 10, 31, 23, 59, 59))
        ctx = {"type": "closing_periode", "periode": ["2026-09-30", "2026-10-31"], "livre_l": 200, "rajout_retrait_l": 0, "vole_l": 0, "vidange_l": 0}
        self.obs(500, timezone.make_aware(datetime(2026, 9, 30, 12)), source="CLOSING", tank_id="SITE", source_context=ctx)
        self.obs(300, timezone.make_aware(datetime(2026, 10, 31, 12)), source="CLOSING", tank_id="SITE", source_context=ctx)
        self.tc("TC-OCT2", 200, timezone.make_aware(datetime(2026, 10, 10)))
        r = SB.compute_balances(oct1, oct31, site_ids=["DKR_0001"], persist=False)[0]
        self.assertEqual(float(r["consommation_reelle_l"]), 400.0)            # ENOC = Closing : pas de remplacement


class UploadStepTests(MvpBase):
    def test_steps(self):
        from types import SimpleNamespace as N

        from fuel_tracking.views_stock import _upload_step

        b = lambda status, dup=None, summary=None: N(status=status, duplicate_of_id=dup, summary=summary or {})  # noqa: E731
        self.assertEqual(_upload_step(b("PROCESSING"), None), "IMPORT")
        self.assertEqual(_upload_step(b("ACCEPTED"), {"statut": "EN_COURS"}), "RECALCUL")
        self.assertEqual(_upload_step(b("ACCEPTED"), {"statut": "TERMINE"}), "TERMINE")
        self.assertEqual(_upload_step(b("REJECTED", dup=3), None), "DOUBLON")
        self.assertEqual(_upload_step(b("FAILED"), None), "ECHEC")
        self.assertEqual(_upload_step(b("ACCEPTED"), {"statut": "ECHEC"}), "ECHEC")
        self.assertEqual(_upload_step(b("ACCEPTED"), None), "IMPORTE")
        self.assertEqual(_upload_step(b("REJECTED", summary={"annulation": {}}), {"statut": "EN_COURS"}), "RETRAIT_RECALCUL")
        self.assertEqual(_upload_step(b("REJECTED", summary={"annulation": {}}), {"statut": "TERMINE"}), "RETIRE")



@override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
@override_settings(FUEL_CLOSING_REFERENCE_PERIODS=["2026-09"])
class ClosingReferenceMonthTests(ConfigurationClosingUploadTests):
    """Septembre 2026 = mois de RÉFÉRENCE : le bilan reprend la ligne du fichier Closing TELLE QUELLE (pas de recalcul)."""

    def ref_bytes(self):
        head = ["Id du site", "Nombre de GE installé [ex: 1,2,3 …]", "Date de relevé initiale", "Qtité laissée à la date du relevé",
                "Total Livraison", "Qté rajoutée ou retirée de la cuve par les techniciens d' un site à l' autre", "Qté volée",
                "Qté vidangée (fuel de mauvaise qualité)", "Date de relevé finale", "Qtité laissée à la date du relevé",
                "Qtité cons considéréé (l)", "Test date"]
        rows = [["Synthèse"], head,
                # conso du Closing (450) ≠ formule (500 + 200 − 50 − 300 = 350) : la valeur du fichier est affichée telle quelle
                ["DKR_0001", 1, datetime(2026, 8, 31), 500, 200, -50, 0, 0, datetime(2026, 9, 30), 300, 450, None],
                # relevé final daté du 28/10 dans le Closing de septembre : repris quand même (ligne du fichier)
                ["DKR_0002", 1, datetime(2026, 8, 30), 900, 0, 0, 0, 0, datetime(2026, 10, 28), 900, 0, None]]
        return xlsx({"Synthese conso fuel": rows})

    def test_september_is_the_file_as_is(self):
        from fuel_tracking.services import conso_comparison as CC

        res = self.upload(self.manager, self.ref_bytes(), mois="2026-09")
        self.assertEqual(res.status_code, 202, res.content)
        s = timezone.make_aware(datetime(2026, 9, 1))
        e = timezone.make_aware(datetime(2026, 9, 30, 23, 59, 59))
        rows = {r["site_id"]: r for r in SB.compute_balances(s, e, site_ids=["DKR_0001", "DKR_0002"], persist=False)}
        a = rows["DKR_0001"]
        self.assertEqual((float(a["stock_initial_l"]), float(a["livraisons_externes_l"]), float(a["retraits_l"]), float(a["stock_final_l"])),
                         (500.0, 200.0, 50.0, 300.0))
        self.assertEqual((float(a["variation_stock_l"]), float(a["conso_closing_l"]), a["cause_principale"]), (450.0, 450.0, "REFERENCE_CLOSING"))
        self.assertTrue(any("incohérente" in m for m in a["motifs"]))
        b = rows["DKR_0002"]
        self.assertEqual((float(b["stock_initial_l"]), float(b["stock_final_l"]), float(b["variation_stock_l"])), (900.0, 900.0, 0.0))
        SB.compute_balances(s, e, site_ids=["DKR_0001"])
        bal = FuelStockBalance.objects.get(site_id="DKR_0001", observation_start=s)
        self.assertEqual(CC.bilan_status(bal), CC.REFERENCE)

    @override_settings(FUEL_CLOSING_REFERENCE_PERIODS=[], FUEL_BALANCE_CLOSING_CROSSCHECK=False, FUEL_CLOSING_AUTHORITATIVE_PERIODS=[])
    def test_late_final_of_month_file_line_is_retained(self):
        """Stock final relevé le 28/10 sur la ligne du Closing de septembre : retenu par Ops → bilan de septembre calculé, avec réserve."""
        self.upload(self.manager, self.ref_bytes(), mois="2026-09")
        s = timezone.make_aware(datetime(2026, 9, 1))
        e = timezone.make_aware(datetime(2026, 9, 30, 23, 59, 59))
        r = SB.compute_balances(s, e, site_ids=["DKR_0002"], persist=False)[0]
        self.assertEqual((r["stock_final_detail"]["tier"], float(r["stock_final_l"]), float(r["variation_stock_l"])), ("FICHIER_DU_MOIS", 900.0, 0.0))
        self.assertEqual(r["stock_final_detail"]["date"][:10], "2026-10-28")          # date exacte du fichier

    @override_settings(FUEL_CLOSING_REFERENCE_PERIODS=[])
    def test_without_reference_month_september_is_computed(self):
        self.upload(self.manager, self.ref_bytes(), mois="2026-09")
        s = timezone.make_aware(datetime(2026, 9, 1))
        e = timezone.make_aware(datetime(2026, 9, 30, 23, 59, 59))
        r = SB.compute_balances(s, e, site_ids=["DKR_0001"], persist=False)[0]
        self.assertNotEqual(r["cause_principale"], "REFERENCE_CLOSING")


class ConfigurationMonthAndWithdrawalTests(ConfigurationClosingUploadTests):
    """Mois déclaré à l'import et retrait d'un fichier importé (rubrique Configuration)."""

    def test_months_covered_capped_at_last_complete_month(self):  # déjà couvert par la classe parente
        pass

    def sept_file(self):
        return self.closing_bytes(datetime(2026, 8, 31), datetime(2026, 9, 30))

    def test_month_is_required_and_not_in_future(self):
        self.assertEqual(self.upload(self.manager, self.sept_file(), mois=None).status_code, 400)
        self.assertEqual(self.upload(self.manager, self.sept_file(), mois="septembre").status_code, 400)
        self.assertEqual(self.upload(self.manager, self.sept_file(), mois="2099-01").status_code, 400)

    def test_declared_month_stored_and_checked(self):
        self.upload(self.manager, self.sept_file(), mois="2026-09")
        lot = self.client.get("/api/fuel-tracking/configuration/closing/").json()["lots"][0]
        self.assertEqual((lot["mois"], lot["declared_period_start"], lot["declared_period_end"]), ("2026-09", "2026-09-01", "2026-09-30"))
        self.assertNotIn("avertissement", lot["controle_mois"])
        self.assertEqual([m["debut"] for m in lot["recalcul_bilans"]["mois"]], ["2026-09-01", "2026-10-01"])  # mois + mois suivant

    def test_wrong_month_is_flagged(self):
        self.upload(self.manager, self.sept_file(), mois="2026-07")
        lot = self.client.get("/api/fuel-tracking/configuration/closing/").json()["lots"][0]
        self.assertIn("2026-09", lot["controle_mois"]["avertissement"])

    def test_withdraw_then_reimport(self):
        self.upload(self.manager, self.sept_file(), mois="2026-09")
        b = FuelImportBatch.objects.get(source_type="CLOSING")
        self.assertEqual(Obs.objects.filter(batch=b).count(), 2)
        self.client.force_authenticate(self.analyst)
        self.assertEqual(self.client.delete(f"/api/fuel-tracking/configuration/closing/{b.pk}/").status_code, 403)
        self.client.force_authenticate(self.manager)
        res = self.client.delete(f"/api/fuel-tracking/configuration/closing/{b.pk}/", {"motif": "mauvais mois"}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual((body["stocks_supprimes"], body["mois"]), (2, ["2026-09", "2026-10"]))
        self.assertEqual(Obs.objects.filter(source_type="CLOSING").count(), 0)
        lot = self.client.get("/api/fuel-tracking/configuration/closing/").json()["lots"][0]
        self.assertEqual((lot["etape"], lot["annulation"]["par"], lot["annulation"]["motif"]), ("RETIRE", "mgr", "mauvais mois"))
        self.assertEqual(lot["recalcul_bilans"]["statut"], "TERMINE")  # bilans recalculés après retrait
        sept = FuelStockBalance.objects.get(site_id="DKR_0001", observation_start__date=date(2026, 9, 1))
        self.assertIsNone(sept.stock_initial_l)                            # plus de stock du fichier retiré
        self.assertEqual(self.client.delete(f"/api/fuel-tracking/configuration/closing/{b.pk}/").status_code, 400)  # déjà retiré
        self.upload(self.manager, self.sept_file(), mois="2026-09")         # réimport du même fichier : accepté (pas un doublon)
        self.assertEqual(Obs.objects.filter(source_type="CLOSING").count(), 2)
        self.assertEqual(FuelImportBatch.objects.filter(source_type="CLOSING", duplicate_of__isnull=False).count(), 0)


class FinalStockHealthTests(MvpBase):
    """Santé des données : couverture du stock final dans la source convenue (plus les relevés de gardiennage)."""

    def test_coverage_uses_agreed_source(self):
        from fuel_tracking.services.data_health import final_stock_coverage

        end_day = timezone.localdate().replace(day=1) - timedelta(days=1)
        first = end_day.replace(day=1)
        tz = timezone.get_current_timezone()
        at = lambda d: timezone.make_aware(datetime.combine(d, datetime.min.time()), tz) + timedelta(hours=12)  # noqa: E731
        app_start = (first + timedelta(days=40)).replace(day=1).isoformat()  # mois complet = période « fichier de clôture »
        with override_settings(FUEL_APP_STOCK_START=app_start):
            self.obs(300, at(end_day), source="CLOSING", tank_id="SITE")              # DKR_0001 : relevé de clôture fin de mois
            self.obs(250, at(end_day), site="DKR_0002")                                # DKR_0002 : gardiennage fichier seulement
            f = final_stock_coverage({"DKR_0001", "DKR_0002"})
        self.assertTrue(f["source"].startswith("Fichier de clôture"))
        self.assertEqual((f["sites_exploitables"], f["sites_sans_releve"], f["sans_releve"]), (1, 1, ["DKR_0002"]))
        with override_settings(FUEL_APP_STOCK_START=first.isoformat()):                # mois complet = période ENOC
            self.obs(280, at(end_day - timedelta(days=6)), site="DKR_0002", source="ENOC")
            f = final_stock_coverage({"DKR_0001", "DKR_0002"})
        self.assertEqual((f["source"], f["sites_avec_reserve"], f["sans_releve"]), ("ENOC", 1, ["DKR_0001"]))


class ClosingKpiParseTests(MvpBase):
    """Bloc de KPI de l'en-tête du Closing : valeurs lues telles quelles, libellés conservés."""

    def test_parse_header_block(self):
        from fuel_tracking.services.closing_kpis import parse_kpis

        g = [[None] * 160 for _ in range(12)]
        put = lambda r, c, v: g[r].__setitem__(c, v)  # noqa: E731
        put(5, 2, 533); put(5, 3, "Nbre de site avec GE"); put(5, 4, 1.05); put(5, 5, "Conso moyenne / jour SEPTEMBRE 2026")
        put(6, 2, 400818); put(6, 3, "Quantité laissée dans les cuves aux dates de relevés de AOUT 2026")
        put(6, 4, 394244); put(6, 5, "Quantité laissée dans les cuves  aux dates de relevés de SEPTEMBRE 2026")
        put(8, 2, 123700); put(8, 3, "Qtité Commandée  SEPTEMBRE 2026  pour Conso OCTOBR 2026 chez Fournisseur Aktivco")
        put(9, 2, 79200); put(9, 3, "Qtité Commandée  SEPTEMBRE 2026  pour Conso OCTOBR 2026 mais non-livrée chez Fournisseur Aktivco")
        put(8, 4, 103355); put(8, 5, "Quantité consommée entre les dates de relevés")
        put(11, 2, -1580); put(11, 3, "Autre Quantité livrée non-Aktivco entre les dates de relevés"); put(11, 4, 3378); put(11, 5, "Nbre de site")
        put(6, 154, "Estimation Conso Fuel SEPTEMBRE 2026 Sites ESCO (Litres)"); put(6, 155, 105670)
        put(7, 154, "Estimation Conso Fuel AOUT 2026 Sites ESCO (Litres)"); put(7, 155, 84490)
        k = parse_kpis(g)
        self.assertEqual({x: k[x]["valeur"] for x in ("nb_sites_ge", "stock_initial_l", "stock_final_l", "commande_mois_suivant_l",
                                                     "commande_non_livree_l", "conso_releves_l", "autre_l", "nb_sites",
                                                     "estimation_conso_mois_l", "estimation_conso_prec_l")},
                         {"nb_sites_ge": 533, "stock_initial_l": 400818, "stock_final_l": 394244, "commande_mois_suivant_l": 123700,
                          "commande_non_livree_l": 79200, "conso_releves_l": 103355, "autre_l": -1580, "nb_sites": 3378,
                          "estimation_conso_mois_l": 105670, "estimation_conso_prec_l": 84490})
        self.assertIn("AOUT 2026", k["estimation_conso_prec_l"]["libelle"])

    def test_partial_period_has_no_kpis(self):
        from datetime import date

        from fuel_tracking.services.closing_kpis import kpis_for_period

        part = kpis_for_period(date(2026, 10, 1), date(2026, 10, 15))   # KPI dynamiques : toute période affichée
        self.assertEqual((part["source"], part["kpis"]["nb_jours"]["valeur"]), ("CALCUL_ENERTRACK", 15))
        self.assertIn("du 01/10/2026 au 15/10/2026", part["kpis"]["estimation_conso_mois_l"]["libelle"])
        k = kpis_for_period(date(2026, 10, 1), date(2026, 10, 31))
        self.assertEqual((k["source"], k["kpis"]["nb_jours"]["valeur"]), ("CALCUL_ENERTRACK", 31))
        self.assertIsNone(k["kpis"]["commande_mois_suivant_l"]["valeur"])   # non disponible, jamais 0


class ClosingRetainedFinalStockTests(OutputAppFuelImportTests):
    """Mois où le fichier de clôture fait foi : stock final retenu par Ops accepté quel que soit son âge (avec réserve)."""

    def output_bytes(self):
        head = ["", "ID du site", "Nom du site", "Région O&M", "Date de Relevé Initiale", "Qtité laissée à la date initiale (relevé de terrain)",
                "Qtité laissée retenue", "Source de donnée de stock", "Total Livraison Fuel EYDON", "Total Livraison Fuel CARTE TOTAL",
                "Total Ajout", "Total Retrait", "Total Ponction", "Total QTE volée déclarée", "Total QTE vidangée / Fuite / Ecart de Stock",
                "Date de Relevé Finale", "Qtité laissée à la date finale (relevé de terrain)", "Qtité laissée retenue", "Source de donnée de stock",
                "Variation de stock Fuel considéréé  (L)", "Estimation Conso Fuel Théorique retenue  (L)", "Source de donnée Estimation Conso Fuel théorique"]
        d = lambda m, j: datetime(2026, m, j)  # noqa: E731
        rows = [["", "INVENTAIRE"], head,
                ["", "DKR_0001", "ALPHA", "DAKAR", d(9, 30), 1000, 1000, "relevé de terrain", 0, 0, 0, 0, 0, 0, 0,
                 d(10, 15), 830, 830, "Relevés de Terrain Technicien", 170, None, None]]   # relevé 16 j avant la fin du mois
        return xlsx({"Output": rows})

    def _oct(self):
        from fuel_tracking.services import stock_import_pipeline as P

        P.process_bytes(self.output_bytes(), "Output App Fuel.xlsx", "CLOSING", origin="UPLOAD")
        return SB.compute_balances(timezone.make_aware(datetime(2026, 10, 1)), timezone.make_aware(datetime(2026, 10, 31, 23, 59, 59)),
                                   site_ids=["DKR_0001"], persist=False)[0]

    def test_import_and_october_balance(self):
        r = self._oct()
        self.assertEqual((float(r["consommation_reelle_l"]), r["stock_final_detail"]["tier"], r["stock_final_detail"]["date"][:10]),
                         (170.0, "FICHIER_DU_MOIS", "2026-10-15"))                       # dates exactes de la ligne du fichier

    @override_settings(FUEL_APP_STOCK_START=None)
    def test_strict_rule_rejects_readings_after_boundary(self):
        r = self._oct()                                     # hors mois de stocks issus du fichier : règle des 14 j, jamais accepté
        self.assertIsNone(r["consommation_reelle_l"])
        self.assertNotEqual((r["stock_final_detail"] or {}).get("tier"), "CLOSING_RETENU")

    @override_settings(FUEL_CLOSING_AUTHORITATIVE_PERIODS=[], FUEL_BALANCE_CLOSING_CROSSCHECK=False)
    def test_still_accepted_when_movements_come_from_enoc(self):
        self.assertEqual(self._oct()["stock_final_detail"]["tier"], "FICHIER_DU_MOIS")

    def test_files_give_stocks_only_movements_from_enoc(self):
        pass  # sans objet pour ce fichier

    def test_sites_without_genset_excluded_from_health(self):
        pass  # sans objet pour ce fichier


class SnowflakePerimeterTests(MvpBase):
    """Périmètre de suivi = sites avec GE selon l'inventaire Snowflake ; nombres de sites lus dans Snowflake."""

    def test_perimeter_and_site_counts_from_snowflake(self):
        from datetime import date

        from fuel_tracking.models import FuelSiteInventory as INV
        from fuel_tracking.services.closing_kpis import kpis_for_period
        from fuel_tracking.services.conso_comparison import perimeter_sites

        INV.objects.create(country="SN", data_id=1, site_id="DKR_0001", dg_count=1)
        INV.objects.create(country="SN", data_id=2, site_id="DKR_0002", dg_count=0)
        INV.objects.create(country="SN", data_id=3, site_id="DKR_0003", dg_count=2)
        self.assertEqual(perimeter_sites("2026-10"), {"DKR_0001", "DKR_0003"})   # aucun stock dans les fichiers ici
        k = kpis_for_period(date(2026, 10, 1), date(2026, 10, 31))["kpis"]
        # nombres de sites = sites du tableau (périmètre), pas tout l'inventaire : DKR_0002 (sans GE) n'est pas affiché
        self.assertEqual((k["nb_sites"]["valeur"], k["nb_sites_ge"]["valeur"]), (2, 2))
        self.assertIn("Snowflake", k["nb_sites_ge"]["detail"]["source"])
        k = kpis_for_period(date(2026, 10, 1), date(2026, 10, 31), {"DKR_0001"})["kpis"]   # filtre de l'écran
        self.assertEqual((k["nb_sites"]["valeur"], k["nb_sites_ge"]["valeur"]), (1, 1))


class PerimeterUnionTests(OutputAppFuelImportTests):
    """Un site avec du carburant dans les fichiers reste dans le périmètre même si Snowflake ne lui connaît pas de GE."""

    def test_site_with_stock_kept_even_without_snowflake_ge(self):
        from fuel_tracking.models import FuelSiteInventory as INV
        from fuel_tracking.services import stock_import_pipeline as P
        from fuel_tracking.services.conso_comparison import perimeter_sites

        P.process_bytes(self.output_bytes(), "Output App Fuel.xlsx", "CLOSING", origin="UPLOAD")
        INV.objects.create(country="SN", data_id=1, site_id="DKR_0001", dg_count=0)     # Snowflake : pas de GE
        INV.objects.create(country="SN", data_id=9, site_id="DKR_0009", dg_count=1)
        per = perimeter_sites("2026-10")
        self.assertIn("DKR_0001", per)        # stock dans l'Output → gardé
        self.assertIn("DKR_0009", per)        # GE selon Snowflake → gardé
        self.assertNotIn("DKR_0003", per)     # « sans GE et sans cuve » dans l'Output, inconnu de Snowflake

    def test_import_and_october_balance(self):
        pass

    def test_strict_rule_rejects_readings_after_boundary(self):
        pass

    def test_sites_without_genset_excluded_from_health(self):
        pass

    def test_files_give_stocks_only_movements_from_enoc(self):
        pass



class SnowflakeSitesRecognisedTests(MvpBase):
    """Un site absent de Gestion des sites mais connu de l'inventaire Snowflake est reconnu (import et bilan) : aucun site à créer."""

    def test_resolver_and_balance_use_snowflake_inventory(self):
        from fuel_tracking.models import FuelSiteInventory as INV
        from fuel_tracking.services.stock_registry import SiteResolver

        INV.objects.create(country="SN", data_id=1, site_id="SNW_0001", site_name="SITE SNOWFLAKE", dg_count=1)
        self.assertEqual(SiteResolver().resolve("snw_0001"), "SNW_0001")
        r = SB.compute_balances(timezone.make_aware(datetime(2026, 10, 1)), timezone.make_aware(datetime(2026, 10, 31, 23, 59, 59)),
                                site_ids=["SNW_0001"], persist=False)[0]
        self.assertNotEqual(r["cause_principale"], "SITE_NON_RECONNU")
        self.assertEqual(r["site_name"], "SITE SNOWFLAKE")


class StockInitialSourcesTests(OutputAppFuelImportTests):
    """Bloc « DONNÉES DE STOCK INITIAL » : valeurs prises à la DATE EXACTE du relevé initial du fichier ; FMS prioritaire."""

    def _rows(self):
        from datetime import date

        from fuel_tracking.services import conso_comparison as CC
        from fuel_tracking.services import stock_import_pipeline as P

        P.process_bytes(self.output_bytes(), "Output App Fuel.xlsx", "CLOSING", origin="UPLOAD")
        SB.compute_balances(timezone.make_aware(datetime(2026, 10, 1)), timezone.make_aware(datetime(2026, 10, 31, 23, 59, 59)), site_ids=["DKR_0001"])
        d = CC.build(date(2026, 10, 1), date(2026, 10, 31), {"site": "DKR_0001"}, with_cph_quality=False)
        return d["rows"]

    @staticmethod
    def _enoc(docs):
        """Faux client ENOC : la collection fuel_level_readings renvoie `docs` (lecture seule)."""
        from unittest import mock

        coll = mock.MagicMock()
        coll.find.side_effect = lambda crit: [d for d in docs if d["site_id"] in crit["site_id"]["$in"]]
        db = mock.MagicMock(fuel_level_readings=coll)
        client = mock.MagicMock()
        client.__getitem__.return_value = db
        return client

    def _enrich(self, rows, docs=None, down=False, sf=None):
        from unittest import mock

        from django.core.cache import cache

        from fuel_tracking.services import enoc_mongo_service as M
        from fuel_tracking.services import stock_initial_sources as S

        cache.clear()
        conn = mock.patch.object(M, "_connect", side_effect=M.EnocMongoConnectionError("down")) if down else mock.patch.object(M, "_connect", return_value=self._enoc(docs or []))
        with conn, mock.patch.object(S, "_snowflake_points", return_value=(sf or {}, None)):
            return S.enrich(rows)

    def test_guard_value_is_enoc_reading_of_same_site_same_day_only(self):
        from fuel_tracking.models import FuelStockObservation as Obs
        from fuel_tracking.services import stock_initial_sources as S

        rows = self._rows()
        # un fichier Loliforce le même jour n'est PAS un relevé de gardien ENOC : ignoré
        Obs.objects.create(site_id="DKR_0001", tank_id="1", source_type="LOLIFORCE", observation_datetime=timezone.make_aware(datetime(2026, 9, 30, 9)),
                           level_raw="777 L", level_value=777, level_unit="L", level_liters=777, hour_meter=99, source_event_id="G777", validation_status="VALIDATED")
        docs = [
            {"site_id": "DKR_0001", "date_releve": "2026-09-29T08:00:00", "tanks": [{"level_liters": 111, "level_cm": 20}]},   # veille : ignorée
            {"site_id": "DKR_0001", "date_releve": "2026-09-30T08:00:00", "tanks": [{"level_liters": 900, "level_cm": 80}]},
            {"site_id": "DKR_0001", "date_releve": "2026-09-30T17:00:00", "tanks": [{"level_liters": 950, "level_cm": 82}], "hour_meter": 1234},
            {"site_id": "DKR_0002", "date_releve": "2026-09-30T08:00:00", "tanks": [{"level_liters": 500, "level_cm": 50}]},   # autre site
        ]
        self.assertIsNone(self._enrich(rows, docs))
        x = rows[0]["stock_initial_sources"]
        # règle du 02/12/2026 : relevé ENOC avant le relevé de terrain
        self.assertEqual((x["date"], x["terrain_l"], x["gardiennage_l"], x["retenue_l"], x["source"]), ("2026-09-30", 1000.0, 950.0, 950.0, S.SRC_GUARD))
        self.assertEqual((x["compteur_gardiennage_h"], x["compteur_retenu_h"], x["source_compteur"]), (1234.0, 1234.0, S.SRC_GUARD))

    def test_no_enoc_reading_that_day_gives_empty_not_invented(self):
        rows = self._rows()
        docs = [{"site_id": "DKR_0001", "date_releve": "2026-10-02T08:00:00", "tanks": [{"level_liters": 640, "level_cm": 60}]},
                {"site_id": "DKR_0001", "date_releve": "2026-09-30T08:00:00", "tanks": [{"level_liters": 0, "level_cm": None}]}]   # 0 L par défaut : pas une mesure
        self._enrich(rows, docs)
        x = rows[0]["stock_initial_sources"]
        self.assertEqual((x["gardiennage_l"], x["compteur_gardiennage_h"]), (None, None))

    def test_custom_period_uses_fms_or_guard_at_eve_and_end_without_file_values(self):
        from datetime import date

        from fuel_tracking.services import stock_initial_sources as S

        rows = self._rows()
        rows[0]["stock"]["bilan_id"] = None                     # 01/10 → 13/10 : aucun bilan enregistré pour cette période
        S.mark_custom_period(rows, date(2026, 10, 1), date(2026, 10, 13))
        self.assertEqual((rows[0]["stock"]["date_initial"], rows[0]["stock"]["date_final"]), ("2026-09-30", "2026-10-13"))
        docs = [{"site_id": "DKR_0001", "date_releve": "2026-09-30T17:00:00", "tanks": [{"level_liters": 950, "level_cm": 82}]},
                {"site_id": "DKR_0001", "date_releve": "2026-10-13T09:00:00", "tanks": [{"level_liters": 610, "level_cm": 55}]}]
        self._enrich(rows, docs)
        i, f, rv = rows[0]["stock_initial_sources"], rows[0]["stock_final_sources"], rows[0]["ravitaillement"]
        # veille du début et date de fin ; pas de FMS ici : relevé de gardien ENOC ; aucune valeur de terrain du fichier
        self.assertEqual((i["date"], i["terrain_l"], i["retenue_l"], i["source"]), ("2026-09-30", None, 950.0, S.SRC_GUARD))
        self.assertEqual((f["date"], f["terrain_l"], f["retenue_l"], f["source"]), ("2026-10-13", None, 610.0, S.SRC_GUARD))
        self.assertEqual((rv["debut"], rv["fin"], rv["source"], rv["pertes_source"]), ("2026-09-30", "2026-10-13", "ENOC", S.PERTES_SRC_ENOC))
        self.assertEqual((rv["vole_retenu_l"], rv["vidange_retenu_l"], rv["vole_closing_l"]), (rv["vole_l"], rv["fuite_l"], None))
        self.assertIsNone(rows[0]["estimation_theorique"]["tm_terrain_h"])   # aucun compteur de terrain hors dates de clôture

    def test_mois_sans_fichier_de_cloture_bloc_final_et_pertes_enoc(self):
        """Novembre et après (09/12/2026) : aucune ligne de fichier de clôture → bloc stock final à la Date de Relevé Finale du
        bilan (valeurs ENOC / FMS de ce jour) et volé / vidangé lus dans ENOC ; jamais de faits demandés pour un jour futur."""
        from datetime import date

        from fuel_tracking.models import FuelStockObservation as Obs
        from fuel_tracking.services import stock_initial_sources as S

        rows = self._rows()
        Obs.objects.filter(source_type="CLOSING").delete()                  # pas de fichier de clôture ce mois-là
        # relevé de fin choisi par R-08 (spec v1.2, 10/12/2026) : le plus proche du 31/10, entre le 16/10 et le 01/11
        rows[0]["stock"]["date_initial"], rows[0]["stock"]["date_final"] = "2026-09-30", "2026-10-13"
        docs = [{"site_id": "DKR_0001", "date_releve": "2026-10-30T09:00:00", "tanks": [{"level_liters": 610, "level_cm": 55}]}]
        with override_settings(FUEL_APP_STOCK_START="2026-10-01"):
            self._enrich(rows, docs, sf={("DKR_0001", date(2026, 10, 30)): {"niveau_l": 600.0, "index_h": 1520.0}})
        f, rv = rows[0]["stock_final_sources"], rows[0]["ravitaillement"]
        self.assertEqual((f["date"], f["gardiennage_l"], f["fms_l"]), ("2026-10-30", 610.0, 600.0))
        self.assertEqual(rv["pertes_source"], S.PERTES_SRC_ENOC_APP)
        self.assertEqual((rv["vole_retenu_l"], rv["vidange_retenu_l"]), (rv["vole_l"], rv["fuite_l"]))
        self.assertEqual(S.missing_fact_days({timezone.localdate(), timezone.localdate() + timedelta(days=2)}), [])

    def test_mois_sans_fichier_stock_initial_meme_principe_qu_octobre(self):
        """09/12/2026 : novembre, « Qtité laissée retenue » du stock initial = même process qu'octobre (Fuel Sensor fiable → ENOC →
        relevé de terrain du fichier de clôture à la Date de Relevé Initiale) ; jamais le stock du bilan précédent. Le relevé de
        terrain est celui de la ligne d'octobre qui se termine ce jour-là (400 L le 31/10)."""
        from fuel_tracking.services import stock_initial_sources as S

        rows = self._rows()
        rows[0]["periode"]["debut"] = "2026-11-01"
        rows[0]["stock"].update(date_initial="2026-10-31", date_final="2026-11-30", source_initial="APP", initial_l=812.5)
        with override_settings(FUEL_APP_STOCK_START="2026-11-01"):
            self._enrich(rows, [], sf={})
        x = rows[0]["stock_initial_sources"]
        self.assertEqual((x["date"], x["terrain_l"], x["retenue_l"], x["source"]), ("2026-10-31", 400.0, 400.0, S.SRC_TERRAIN))
        # relevé ENOC le jour de la date initiale : prioritaire sur le terrain, comme en octobre
        rows = self._rows()
        rows[0]["periode"]["debut"] = "2026-11-01"
        rows[0]["stock"].update(date_initial="2026-10-31", date_final="2026-11-30", source_initial=None, initial_l=None)
        docs = [{"site_id": "DKR_0001", "date_releve": "2026-10-31T17:00:00", "tanks": [{"level_liters": 380, "level_cm": 40}]}]
        with override_settings(FUEL_APP_STOCK_START="2026-11-01"):
            self._enrich(rows, docs, sf={})
        x = rows[0]["stock_initial_sources"]
        self.assertEqual((x["terrain_l"], x["retenue_l"], x["source"]), (400.0, 380.0, S.SRC_GUARD))

    def _nov_final(self, guard_days=(), fms=None, pct=None, date_initial="2026-10-31"):
        """Ligne de novembre sans fichier de clôture (date finale du bilan : 30/11), relevés de gardien ENOC aux jours donnés,
        niveau Fuel Sensor `fms` le 30/11 avec fiabilité calculée `pct` (aucun statut « Fiabilité capteurs » importé)."""
        from datetime import date
        from unittest import mock

        from fuel_tracking.services import stock_initial_sources as S

        rows = self._rows()
        rows[0]["periode"]["debut"] = "2026-11-01"
        rows[0]["periode"]["fin"] = "2026-11-30"
        rows[0]["stock"].update(date_initial=date_initial, date_final="2026-11-30", date_final_sans_releve=True, source_initial=None,
                                initial_l=None, bilan_id=None)   # pas de ligne de fichier de clôture pour novembre
        d = date(2026, 11, 30)
        docs = [{"site_id": "DKR_0001", "date_releve": f"{x.isoformat()}T17:00:00", "tanks": [{"level_liters": l, "level_cm": 40}]}
                for x, l in guard_days]
        fiab = ({("DKR_0001", d): {"fiabilite_pct": pct}} if pct is not None else {}, None)
        with override_settings(FUEL_APP_STOCK_START="2026-11-01"), mock.patch.object(S, "_fms_reliabilities", return_value=fiab):
            self._enrich(rows, docs, sf={("DKR_0001", d): {"niveau_l": fms, "index_h": None}} if fms is not None else {})
        return rows[0]

    def _terrain(self, jour, litres, n=1):
        """Relevé de terrain ENOC (fuel_declarations) copié dans le registre."""
        from fuel_tracking.services import releves_terrain_enoc as TE

        TE.importer([{"code": f"REL-T{n}", "type": "releve_terrain", "site_id": "DKR_0001", "date_releve": jour.isoformat(),
                      "level_liters": litres, "status": "submitted"}])

    @override_settings(FUEL_PARAM_END_WINDOW=(-15, 5))
    def test_stock_final_releve_de_terrain_enoc_prioritaire(self):
        """21/12/2026 : relevé de terrain ENOC à ± 3 j du 30/11 = première source du stock final (devant gardien et Fuel Sensor
        fiable) ; il fixe la Date de Relevé Finale. Règle désactivée : comportement précédent."""
        from datetime import date

        from fuel_tracking.services import stock_initial_sources as S

        self._terrain(date(2026, 11, 28), 400)
        r = self._nov_final(guard_days=[(date(2026, 11, 30), 510)], fms=620.0, pct=99.0)
        f = r["stock_final_sources"]
        self.assertEqual((f["date"], f["retenue_l"], f["source"]), ("2026-11-28", 400.0, S.SRC_TERRAIN_ENOC))
        self.assertTrue(r["stock"]["date_final_terrain_enoc"])
        with override_settings(FUEL_TERRAIN_ENOC_PRIORITE=False):
            f = self._nov_final(guard_days=[(date(2026, 11, 30), 510)])["stock_final_sources"]
        self.assertEqual((f["date"], f["retenue_l"], f["source"]), ("2026-11-30", 510.0, S.SRC_GUARD))

    @override_settings(FUEL_PARAM_END_WINDOW=(-15, 5))
    def test_stock_final_terrain_enoc_hors_fenetre_et_zero_litre(self):
        """Relevé de terrain ENOC à J−5 : hors fenêtre (± 3 j), ignoré ; à 0 L : gardé comme stock (cuve vide)."""
        from datetime import date

        from fuel_tracking.services import stock_initial_sources as S

        self._terrain(date(2026, 11, 25), 400)                                       # J−5 : hors ± 3 j
        f = self._nov_final(guard_days=[(date(2026, 11, 30), 510)])["stock_final_sources"]
        self.assertEqual((f["date"], f["retenue_l"]), ("2026-11-30", 510.0))
        self._terrain(date(2026, 12, 1), 0, n=2)                                     # 0 L : cuve vide, retenu
        f = self._nov_final(guard_days=[(date(2026, 11, 30), 510)])["stock_final_sources"]
        self.assertEqual((f["date"], f["retenue_l"], f["source"]), ("2026-12-01", 0.0, S.SRC_TERRAIN_ENOC))

    @override_settings(FUEL_FMS_FINAL_REGLE="FICHIER")
    def test_stock_final_novembre_fichier_fiabilite_capteurs_d_octobre(self):
        """14/12/2026 (réglage « FICHIER ») : comme octobre, Fuel Sensor retenu pour le stock final de novembre s'il est
        déclaré « Oui » dans le dernier fichier « Fiabilité capteurs » importé, quel que soit le taux calculé ; « Non » : écarté."""
        from unittest import mock

        from fuel_tracking.services import stock_initial_sources as S

        with mock.patch("fuel_tracking.services.fiabilite_capteurs.statuts", return_value={"DKR_0001": {"fuel_sensor": True}}):
            f = self._nov_final(fms=620.0, pct=60.0)["stock_final_sources"]
        self.assertEqual((f["date"], f["retenue_l"], f["source"]), ("2026-11-30", 620.0, S.SRC_FMS))
        with mock.patch("fuel_tracking.services.fiabilite_capteurs.statuts", return_value={"DKR_0001": {"fuel_sensor": False}}):
            f = self._nov_final(fms=620.0, pct=99.0)["stock_final_sources"]
        self.assertEqual((f["retenue_l"], f["source"]), (None, None))
        self.assertIn("« Non »", f["fms_ecarte_motif"])
        self.assertIn("Fiabilité capteurs", f["retenue_motif"])

    def test_stock_final_automatique_fuel_sensor_fiabilite_calculee(self):
        """10/12/2026, confirmée le 14/12/2026 (règle par défaut « CALCUL ») : novembre, Fuel Sensor retenu si sa fiabilité calculée ≥ 90 %, sans statut « Fiabilité
        capteurs »."""
        from fuel_tracking.services import stock_initial_sources as S

        r = self._nov_final(fms=620.0, pct=95.0)
        f = r["stock_final_sources"]
        self.assertEqual((f["date"], f["retenue_l"], f["source"], f["retenue_motif"]), ("2026-11-30", 620.0, S.SRC_FMS, None))
        self.assertEqual(r["ravitaillement"]["date_finale_source"], "RELEVE")
        f = self._nov_final(fms=620.0, pct=85.0)["stock_final_sources"]   # < 90 %, aucun relevé ENOC : n.d. motivé
        self.assertEqual((f["retenue_l"], f["source"]), (None, None))
        self.assertIn("85 % < 90 %", f["fms_ecarte_motif"])

    @override_settings(FUEL_PARAM_END_WINDOW=(-15, 1))
    def test_r08_releve_de_fin_le_plus_proche_du_dernier_jour(self):
        """Spec v1.2 R-08 (fenêtre de la spec, J−15 à J+1) : relevé admis le plus proche du 30/11 entre le 15/11 et le 01/12 ; à
        distance égale, celui du mois ; sa date devient la Date de Relevé Finale. Rien dans la fenêtre : 30/11, n.d. avec la raison."""
        from datetime import date

        from fuel_tracking.services import stock_initial_sources as S

        r = self._nov_final(guard_days=[(date(2026, 11, 28), 510), (date(2026, 12, 2), 480)], fms=620.0, pct=85.0)
        f = r["stock_final_sources"]
        self.assertEqual((f["date"], f["retenue_l"], f["source"]), ("2026-11-28", 510.0, S.SRC_GUARD))
        self.assertEqual((r["ravitaillement"]["date_finale_fichier"], r["ravitaillement"]["date_finale_source"]), ("2026-11-28", "DECALEE"))
        self.assertEqual(f["date_decalee"], {"date_cible": "2026-11-30", "jours": -2})
        r = self._nov_final(guard_days=[(date(2026, 11, 28), 510), (date(2026, 12, 1), 470)])
        self.assertEqual((r["stock_final_sources"]["date"], r["stock_final_sources"]["retenue_l"]), ("2026-12-01", 470.0))
        r = self._nov_final(guard_days=[(date(2026, 11, 29), 500), (date(2026, 12, 1), 470)])   # égalité : dans le mois
        self.assertEqual(r["stock_final_sources"]["date"], "2026-11-29")
        r = self._nov_final(guard_days=[(date(2026, 11, 16), 530)])                            # J−14 : dans la fenêtre
        self.assertEqual((r["stock_final_sources"]["date"], r["stock_final_sources"]["retenue_l"]), ("2026-11-16", 530.0))
        r = self._nov_final(guard_days=[(date(2026, 11, 14), 530), (date(2026, 12, 2), 480)])  # hors fenêtre des deux côtés
        f = r["stock_final_sources"]
        self.assertEqual((f["date"], f["retenue_l"], f["source"]), ("2026-11-30", None, None))
        self.assertIn("du 15/11/2026 au 01/12/2026", f["retenue_motif"])
        self.assertEqual(r["ravitaillement"]["date_finale_source"], "CALCULEE")

    def _ticket(self, n, when, fam="TOTAL_CARD", statut="validated", avant=None, appr=None, apres=None, done=False, qte=None):
        from fuel_tracking.models import FuelEnocMovement as EM, FuelEnocQualifiedMovement as EQ

        t = timezone.make_aware(when)
        return EQ.objects.create(enoc_movement=EM.objects.create(source_id=f"FM{n}"), enoc_reference=f"FUEL-FM{n}", site_id_resolved="DKR_0001",
                                 type_family=fam, raw_status=statut, requested_at=t, approved_at=t,
                                 approved_quantity_l=None if appr is None else Decimal(appr),
                                 tank_level_before_l=None if avant is None else Decimal(avant),
                                 tank_level_after_l=None if apres is None else Decimal(apres),
                                 actual_operation_at=t if done else None, accounting_at=t if done else None,
                                 actual_quantity_l=None if qte is None else Decimal(qte), integrated_quantity_l=None if qte is None else Decimal(qte),
                                 integration_status="INTEGRE" if done else "NON_INTEGRABLE",
                                 non_integration_cause=None if done else "DEMANDE_NON_EXECUTEE")

    @override_settings(FUEL_PARAM_END_WINDOW=(-15, 5))
    def test_methode_fuel_manager_stock_de_fin(self):
        """16/12/2026 — algorithme du Fuel Manager (Export ENOC v16122026 v2, onglet TCD) : dernier jour de ticket ENOC créé dans la
        fenêtre (tous statuts et types, tickets du jour additionnés) ; niveau après, sinon niveau avant + quantité approuvée (niveau
        avant vide jamais lu comme 0 : addendum v1.2.1 E7) ; il passe devant un relevé plus proche du 30/11. Les tickets du jour sont ajoutés aux entrées."""
        from datetime import date

        from fuel_tracking.services import stock_initial_sources as S

        self._ticket(1, datetime(2026, 11, 25, 10), avant=50, appr=200)
        self._ticket(2, datetime(2026, 12, 3, 9), fam="PONCTION", statut="done", avant=300, appr=100, apres=0)
        self._ticket(3, datetime(2026, 12, 3, 15), statut="rejected", avant=10, appr=50)
        self._ticket(4, datetime(2026, 12, 7, 9), avant=1, appr=1)                       # J+7 : hors fenêtre
        r = self._nov_final(guard_days=[(date(2026, 11, 30), 510)])
        f = r["stock_final_sources"]
        self.assertEqual((f["date"], f["retenue_l"], f["source"]), ("2026-12-03", 460.0, S.SRC_REFUEL))   # 310 + 150, pas le 510 du 30/11
        x = f["releve_enoc"]["releve"]
        self.assertEqual((x["type"], x["calcul"], x["avant_l"], x["approuve_l"]), ("fm", "niveau avant + quantité approuvée", 310.0, 150.0))
        rv = r["ravitaillement"]
        self.assertEqual(sorted(c["delta_l"] for c in rv["corrections_refueling"]), [50.0, 100.0])   # tickets du 03/12 ajoutés
        self.assertTrue(r["stock"]["date_final_fm"])
        # addendum v1.2.1 § 3.2 (E7) : niveau avant 0 L sans hauteur = non saisi, jamais lu comme 0 ; aucun niveau saisi →
        # ticket refusé comme borne, on passe à la donnée suivante (avant le 23/12 : 0 + 200 = 200 L retenus)
        from fuel_tracking.models import FuelEnocQualifiedMovement as EQ

        EQ.objects.filter(enoc_reference__in=["FUEL-FM2", "FUEL-FM3"]).delete()
        self._ticket(5, datetime(2026, 11, 28, 8), avant=0, appr=200)
        r = self._nov_final(guard_days=[(date(2026, 11, 30), 510)])
        f = r["stock_final_sources"]
        self.assertEqual((f["date"], f["retenue_l"]), ("2026-11-30", 510.0))
        self.assertIn("ni niveau avant ni niveau après", r["stock"]["ticket_fm_refuse"])
        # niveau après égal à la quantité livrée, niveau avant vide : refusé (cas des 200 sites du constat du 22/12)
        EQ.objects.filter(enoc_reference="FUEL-FM5").delete()
        self._ticket(7, datetime(2026, 11, 28, 8), appr=200, apres=200)
        r = self._nov_final(guard_days=[(date(2026, 11, 30), 510)])
        self.assertEqual(r["stock_final_sources"]["retenue_l"], 510.0)
        self.assertIn("égal à la quantité livrée", r["stock"]["ticket_fm_refuse"])
        EQ.objects.filter(enoc_reference="FUEL-FM7").delete()
        # niveau après mesuré : retenu ; livraison du jour (Carte Total, non comptée) ajoutée pour sa quantité réelle
        self._ticket(6, datetime(2026, 11, 29, 8), avant=100, appr=300, apres=390, done=True, qte=290)
        r = self._nov_final()
        self.assertEqual((r["stock_final_sources"]["date"], r["stock_final_sources"]["retenue_l"]), ("2026-11-29", 390.0))
        self.assertEqual([c["delta_l"] for c in r["ravitaillement"]["corrections_refueling"]], [290.0])
        # méthode désactivée : ancienne règle (relevé le plus proche du 30/11)
        with override_settings(FUEL_ENOC_METHODE_FM=False):
            r = self._nov_final(guard_days=[(date(2026, 11, 30), 510)])
        self.assertEqual((r["stock_final_sources"]["date"], r["stock_final_sources"]["retenue_l"]), ("2026-11-30", 510.0))
        self.assertNotIn("date_final_fm", r["stock"])

    def test_r08_fenetre_par_defaut_jusqu_a_j_plus_5(self):
        """14/12/2026 : fenêtre par défaut portée à J+5 (relevés faits début décembre). Le plus proche du 30/11 reste prioritaire ;
        au-delà du 05/12 : hors fenêtre."""
        from datetime import date

        r = self._nov_final(guard_days=[(date(2026, 11, 14), 530), (date(2026, 12, 2), 480)])
        self.assertEqual((r["stock_final_sources"]["date"], r["stock_final_sources"]["retenue_l"]), ("2026-12-02", 480.0))
        r = self._nov_final(guard_days=[(date(2026, 11, 28), 510), (date(2026, 12, 3), 480)])   # le plus proche du 30/11 gagne
        self.assertEqual(r["stock_final_sources"]["date"], "2026-11-28")
        r = self._nov_final(guard_days=[(date(2026, 11, 14), 530), (date(2026, 12, 6), 480)])   # J+6 : hors fenêtre
        f = r["stock_final_sources"]
        self.assertEqual((f["retenue_l"], f["source"]), (None, None))
        self.assertIn("du 15/11/2026 au 05/12/2026", f["retenue_motif"])

    def test_r10_intervalle_hors_10_45_jours(self):
        """Spec v1.2 R-10 : relevés de début et de fin à moins de 10 jours → variation non validable (SE-02)."""
        from datetime import date

        r = self._nov_final(guard_days=[(date(2026, 11, 25), 400), (date(2026, 11, 30), 300)], date_initial="2026-11-25")
        self.assertEqual((r["stock_initial_sources"]["retenue_l"], r["stock_final_sources"]["retenue_l"]), (400.0, 300.0))
        v = r["analyse_variation"]
        self.assertIsNone(v["variation_l"])
        self.assertIn("SE-02", v["variation_motif"])

    def test_mois_sans_fichier_de_cloture_releve_societe_de_gardiennage(self):
        """09/12/2026 : sans relevé ENOC ce jour-là, la colonne « Société de gardiennage » lit le fichier Loliforce / SCSS
        importé ; source affichée « Sociétés de gardiennage ». Avant novembre (fichier de clôture) : jamais lu."""
        from datetime import date

        from fuel_tracking.models import FuelStockObservation as Obs
        from fuel_tracking.services import stock_initial_sources as S

        rows = self._rows()
        Obs.objects.filter(source_type="CLOSING").delete()
        rows[0]["stock"]["date_initial"], rows[0]["stock"]["date_final"] = "2026-09-30", "2026-10-13"
        Obs.objects.create(source_type="LOLIFORCE", source_event_id="F:test", site_id="DKR_0001", tank_id="1",
                           observation_datetime=timezone.make_aware(datetime(2026, 10, 30)),   # dans la fenêtre R-08 level_raw="12 cm", level_value=12,
                           level_unit="CM", level_liters=590, hour_meter=1515.5, conversion_method="TANK_CURVE",
                           conversion_status="VALID", validation_status="PENDING", source_reference="Loliforce.xlsx · KOLDA · ligne 9")
        with override_settings(FUEL_APP_STOCK_START="2026-10-01"):
            self._enrich(rows, [], sf={})
        f = rows[0]["stock_final_sources"]
        self.assertEqual((f["gardiennage_l"], f["compteur_gardiennage_h"]), (590.0, 1515.5))
        self.assertEqual((f["retenue_l"], f["source"], f["source_compteur"]), (590.0, S.SRC_GUARD_FILE, S.SRC_GUARD_FILE))
        rows = self._rows()
        rows[0]["stock"]["date_final"] = "2026-10-13"
        with override_settings(FUEL_APP_STOCK_START="2026-11-01"):   # mois avec fichier de clôture : fichier gardiennage non lu
            self._enrich(rows, [], sf={})
        self.assertNotEqual(rows[0]["stock_final_sources"].get("source"), S.SRC_GUARD_FILE)

    def test_month_rows_with_bilan_are_not_marked(self):
        from datetime import date

        from fuel_tracking.services import stock_initial_sources as S

        rows = self._rows()
        before = (rows[0]["stock"]["date_initial"], rows[0]["stock"]["date_final"])
        S.mark_custom_period(rows, date(2026, 10, 1), date(2026, 10, 13))
        self.assertNotIn("periode_personnalisee", rows[0])
        self.assertEqual((rows[0]["stock"]["date_initial"], rows[0]["stock"]["date_final"]), before)

    def test_enoc_down_leaves_guard_empty_with_message(self):
        rows = self._rows()
        msg = self._enrich(rows, down=True)
        self.assertIn("ENOC injoignable", msg)
        self.assertIsNone(rows[0]["stock_initial_sources"]["gardiennage_l"])

    def _rav_rows(self):
        """Ligne du fichier DKR_0001 + mouvements ENOC dedans / hors de sa plage de dates, et des mouvements à ne jamais compter."""
        from datetime import date

        from fuel_tracking.models import FuelEnocMovement as EM, FuelEnocQualifiedMovement as EQ

        rows = self._rows()
        d0, d1 = date.fromisoformat(rows[0]["stock"]["date_initial"]), date.fromisoformat(rows[0]["stock"]["date_final"])
        tz = timezone.get_current_timezone()
        inside, before = timezone.make_aware(datetime.combine(d0, datetime.min.time()) + timedelta(days=1, hours=10), tz), \
            timezone.make_aware(datetime.combine(d0, datetime.min.time()) - timedelta(days=2), tz)
        for n, (fam, qty, when, integ) in enumerate([("TRUCK", 500, inside, "INTEGRE"), ("TRUCK", 250, inside, "INTEGRE"), ("TOTAL_CARD", 300, inside, "INTEGRE"),
                                                      ("TRUCK", 900, before, "INTEGRE"), ("TRUCK", 70, inside, "NON_INTEGRABLE")]):
            EQ.objects.create(enoc_movement=EM.objects.create(source_id=f"E{n}"), type_family=fam, business_classification="LIVRAISON", execution_state="EXECUTEE",
                              integration_status=integ, site_id_resolved="DKR_0001", accounting_at=when, integrated_quantity_l=Decimal(qty))
        for n, (src, mtype, qty, impact, when, status) in enumerate([
                ("ENOC", "TRANSFERT_INTERSITE_ENTRANT", 120, 120, inside, "VALIDATED"), ("ENOC", "TRANSFERT_INTERSITE_SORTANT", 80, -80, inside, "VALIDATED"),
                ("ENOC", "THEFT", 40, None, inside, "VALIDATED"), ("ENOC", "DRAIN", 15, None, inside, "VALIDATED"),
                ("ENOC", "THEFT", 999, None, inside, "REJECTED"), ("CLOSING", "THEFT", 555, None, inside, "VALIDATED"), ("ENOC", "DRAIN", 33, None, before, "VALIDATED")]):
            FuelMovement.objects.create(source_type=src, source_event_id=f"M{n}", site_id="DKR_0001", movement_type=mtype, movement_datetime=when,
                                        quantity_l=Decimal(qty), impact_stock_l=None if impact is None else Decimal(impact), status=status,
                                        retained_in_stock=True, transfer_id=f"T{n}" if mtype.startswith("TRANSFERT") else None)
        return rows, d0, d1

    def test_ravitaillement_all_six_from_enoc_on_file_dates(self):
        from unittest import mock

        from fuel_tracking.services import stock_initial_sources as S

        rows, d0, d1 = self._rav_rows()
        with mock.patch("fuel_tracking.services.stock_enoc.check_transfer_balance", return_value=[]):
            S.ravitaillement(rows)
        x = rows[0]["ravitaillement"]
        self.assertEqual((x["debut"], x["fin"], x["source"]), (d0.isoformat(), d1.isoformat(), "ENOC"))
        self.assertEqual({k: x[k] for k in S.RAV_KEYS},
                         {"eydon_l": 750.0, "carte_total_l": 300.0, "ajout_l": 120.0, "retrait_l": 80.0, "vole_l": 40.0, "fuite_l": 15.0})
        self.assertEqual(x["nb_mouvements_enoc"], 7)

    def test_ravitaillement_unbalanced_ponction_not_counted(self):
        from unittest import mock

        from fuel_tracking.services import stock_initial_sources as S

        rows, _, _ = self._rav_rows()
        with mock.patch("fuel_tracking.services.stock_enoc.check_transfer_balance", return_value=[{"transfer_id": "T0"}]):
            S.ravitaillement(rows)
        self.assertEqual((rows[0]["ravitaillement"]["ajout_l"], rows[0]["ravitaillement"]["retrait_l"]), (0.0, 80.0))

    def test_option_g_validee_non_cloturee_comptee(self):
        """16/12/2026 : à partir de FUEL_APP_STOCK_START, ticket Carte Total / Camion validé mais jamais clôturé = livraison de la
        quantité approuvée à la date de validation ; rejeté, en attente, ponction, hors période ou validé avant FUEL_APP_STOCK_START
        (mois de clôture) : jamais compté. FUEL_ENOC_VALIDEES_COMPTEES=0 : ancienne règle."""
        from unittest import mock

        from fuel_tracking.models import FuelEnocMovement as EM, FuelEnocQualifiedMovement as EQ

        from fuel_tracking.services import stock_initial_sources as S

        rows, d0, _ = self._rav_rows()
        tz = timezone.get_current_timezone()
        inside = timezone.make_aware(datetime.combine(d0, datetime.min.time()) + timedelta(days=3), tz)
        before = inside - timedelta(days=40)
        for n, (fam, statut, appr, when) in enumerate([("TOTAL_CARD", "validated", 100, inside), ("TRUCK", "validated", 2000, inside),
                                                         ("TOTAL_CARD", "rejected", 100, inside), ("TOTAL_CARD", "pending", 100, inside),
                                                         ("PONCTION", "validated", 100, inside), ("TOTAL_CARD", "validated", 100, before)]):
            EQ.objects.create(enoc_movement=EM.objects.create(source_id=f"G{n}"), type_family=fam, raw_status=statut,
                              integration_status="NON_INTEGRABLE", non_integration_cause="DEMANDE_NON_EXECUTEE",
                              site_id_resolved="DKR_0001", approved_at=when, approved_quantity_l=Decimal(appr))
        debut = (inside - timedelta(days=1)).date().isoformat()
        with mock.patch("fuel_tracking.services.stock_enoc.check_transfer_balance", return_value=[]):
            with override_settings(FUEL_ENOC_VALIDEES_COMPTEES=False, FUEL_APP_STOCK_START=debut):
                S.ravitaillement(rows)
            x = rows[0]["ravitaillement"]
            self.assertEqual((x["eydon_l"], x["carte_total_l"]), (750.0, 300.0))   # désactivé : rien de plus
            self.assertNotIn("dont_validees_non_cloturees_l", x)
            with override_settings(FUEL_APP_STOCK_START=(inside + timedelta(days=1)).date().isoformat()):
                S.ravitaillement(rows)                                               # validés avant le début : mois de clôture
            self.assertEqual((rows[0]["ravitaillement"]["eydon_l"], rows[0]["ravitaillement"]["carte_total_l"]), (750.0, 300.0))
            with override_settings(FUEL_APP_STOCK_START=debut):
                S.ravitaillement(rows)
        x = rows[0]["ravitaillement"]
        self.assertEqual((x["eydon_l"], x["carte_total_l"]), (2750.0, 400.0))
        self.assertEqual((x["dont_validees_non_cloturees_l"], x["nb_validees_non_cloturees"]), (2100.0, 2))

    def test_option_doublon_validee_ecartee(self):
        """Option du 16/12/2026 (désactivée par défaut) : ticket validé non clôturé non compté s'il y a une livraison clôturée sur
        le même site à ±N jours de sa validation (livraisons intégrées à J+1 10 h, tickets validés à J+3 : 1,6 jour d'écart)."""
        from unittest import mock

        from fuel_tracking.models import FuelEnocMovement as EM, FuelEnocQualifiedMovement as EQ

        from fuel_tracking.services import stock_initial_sources as S

        rows, d0, _ = self._rav_rows()
        inside = timezone.make_aware(datetime.combine(d0, datetime.min.time()) + timedelta(days=3), timezone.get_current_timezone())
        for n, (fam, appr) in enumerate([("TOTAL_CARD", 100), ("TRUCK", 2000)]):
            EQ.objects.create(enoc_movement=EM.objects.create(source_id=f"D{n}"), enoc_reference=f"FUEL-D{n}", type_family=fam,
                              raw_status="validated", integration_status="NON_INTEGRABLE", non_integration_cause="DEMANDE_NON_EXECUTEE",
                              site_id_resolved="DKR_0001", approved_at=inside, approved_quantity_l=Decimal(appr))
        debut = (inside - timedelta(days=1)).date().isoformat()
        with mock.patch("fuel_tracking.services.stock_enoc.check_transfer_balance", return_value=[]):
            with override_settings(FUEL_APP_STOCK_START=debut, FUEL_ENOC_VALIDEES_DOUBLON_JOURS=1):
                S.ravitaillement(rows)                                               # 1,6 j > 1 j : comptés
            self.assertEqual(rows[0]["ravitaillement"]["dont_validees_non_cloturees_l"], 2100.0)
            self.assertNotIn("validees_doublons_refs", rows[0]["ravitaillement"])
            with override_settings(FUEL_APP_STOCK_START=debut, FUEL_ENOC_VALIDEES_DOUBLON_JOURS=2):
                S.ravitaillement(rows)                                               # à ±2 j d'une livraison : doublons
        x = rows[0]["ravitaillement"]
        self.assertEqual((x["eydon_l"], x["carte_total_l"]), (750.0, 300.0))
        self.assertNotIn("dont_validees_non_cloturees_l", x)
        self.assertEqual((x["validees_doublons_ecartees_l"], sorted(x["validees_doublons_refs"])), (2100.0, ["FUEL-D0", "FUEL-D1"]))

    def test_option_a_ponction_comptee_une_fois_faite(self):
        """14/12/2026, option A (désactivée par défaut, décision du 15/12/2026) : une ponction seulement validée n'est ni un retrait ni un ajout ;
        faite (« done ») : comptée. Sans l'option : comptée dès la validation (règle retenue)."""
        from unittest import mock

        from fuel_tracking.services import stock_initial_sources as S

        rows, _, _ = self._rav_rows()
        FuelMovement.objects.filter(movement_type="TRANSFERT_INTERSITE_ENTRANT").update(source_status="done")
        FuelMovement.objects.filter(movement_type="TRANSFERT_INTERSITE_SORTANT").update(source_status="validated")
        with mock.patch("fuel_tracking.services.stock_enoc.check_transfer_balance", return_value=[]):
            S.ravitaillement(rows)   # règle retenue le 15/12/2026 : ponction comptée dès sa validation
            self.assertEqual((rows[0]["ravitaillement"]["ajout_l"], rows[0]["ravitaillement"]["retrait_l"]), (120.0, 80.0))
            with override_settings(FUEL_PONCTION_FAITES_SEULEMENT=True):
                S.ravitaillement(rows)
        self.assertEqual((rows[0]["ravitaillement"]["ajout_l"], rows[0]["ravitaillement"]["retrait_l"]), (120.0, 0.0))

    def test_option_b_releve_estime_incoherent_ecarte(self):
        """14/12/2026, option B : relevé final ESTIMÉ (cm converti) qui fait monter le stock sans entrée (variation −1 679 L,
        KLK_1826) → écarté, n.d. avec la raison, variation n.d. ; relevé mesuré : jamais écarté ; petite négative (≤ 50 L) gardée."""
        from fuel_tracking.services import stock_initial_sources as S

        def row(src_fin, fin):
            return {"site_id": "KLK_1826", "periode": {"debut": "2026-10-01", "fin": "2026-10-31"},
                    "estimation_theorique": {"conso_retenue_l": 300.0},
                    "ravitaillement": {"source": "ENOC", "eydon_l": 0.0, "carte_total_l": 0.0, "ajout_l": 0.0, "retrait_l": 1040.0,
                                       **{k: 0.0 for k in S.RAV_PERTES_CALCUL}},
                    "stock_initial_sources": {"source": S.SRC_GUARD_FILE_EST, "retenue_l": 2270.0},
                    "stock_final_sources": {"source": src_fin, "retenue_l": fin}}

        r = row(S.SRC_GUARD_FILE_EST, 2909.0)
        r["analyse_variation"] = S.stock_vs_theoretical(r)
        self.assertAlmostEqual(r["analyse_variation"]["variation_l"], -1679.0)
        S.ecarter_estime_incoherent(r)
        f = r["stock_final_sources"]
        self.assertEqual((f["retenue_l"], f["source"], f["estime_ecarte_l"]), (None, None, 2909.0))
        self.assertIn("option B", f["retenue_motif"])
        self.assertIsNone(r["analyse_variation"]["variation_l"])
        r = row(S.SRC_FMS, 2909.0)                      # initial estimé, final mesuré : seul l'estimé est écarté
        r["analyse_variation"] = S.stock_vs_theoretical(r)
        S.ecarter_estime_incoherent(r)
        self.assertEqual((r["stock_initial_sources"]["retenue_l"], r["stock_final_sources"]["retenue_l"]), (None, 2909.0))
        r = row(S.SRC_GUARD_FILE_EST, 1260.0)          # −30 L : dans la tolérance, rien n'est écarté
        r["analyse_variation"] = S.stock_vs_theoretical(r)
        S.ecarter_estime_incoherent(r)
        self.assertEqual(r["stock_final_sources"]["retenue_l"], 1260.0)

    def test_ravitaillement_empty_without_balance(self):
        from fuel_tracking.services import stock_initial_sources as S

        rows = [{"site_id": "X_1", "periode": {"debut": "2026-10-01"}, "stock": {"bilan_id": None, "date_initial": None, "date_final": None}}]
        S.ravitaillement(rows)
        self.assertTrue(all(rows[0]["ravitaillement"][k] is None for k in S.RAV_KEYS))   # pas de dates de fichier : vide, jamais 0

    def test_ravitaillement_closing_loss_columns_from_file_line(self):
        from fuel_tracking.services import stock_initial_sources as S

        rows = [{"site_id": s, "ravitaillement": {"vole_l": 40.0, "fuite_l": 15.0}} for s in ("A_1", "B_1", "C_1")]
        lines = {"A_1": {"ini": {}, "fin": {"vole_l": 849, "vidange_l": 0}},
                 "B_1": {"ini": {}, "fin": {"vole_l": None, "vidange_l": 1467.5}}}   # C_1 : aucune ligne de fichier
        S.ravitaillement_closing(rows, lines)
        got = [(r["ravitaillement"]["vole_closing_l"], r["ravitaillement"]["vidange_closing_l"]) for r in rows]
        self.assertEqual(got, [(849.0, 0.0), (None, 1467.5), (None, None)])   # 0 du fichier = 0 ; case vide / pas de ligne = vide
        self.assertEqual((rows[0]["ravitaillement"]["vole_l"], rows[0]["ravitaillement"]["fuite_l"]), (40.0, 15.0))   # ENOC intact
        self.assertEqual([(r["ravitaillement"]["vole_retenu_l"], r["ravitaillement"]["vidange_retenu_l"], r["ravitaillement"]["pertes_source"])
                          for r in rows[:2]], [(849.0, 0.0, S.PERTES_SRC_CLOSING), (None, 1467.5, S.PERTES_SRC_CLOSING)])
        perso = [{"site_id": "A_1", "periode_personnalisee": {"releve_initial": "2026-09-30"}, "ravitaillement": {"vole_l": 40.0, "fuite_l": 15.0}}]
        S.ravitaillement_closing(perso, lines)   # période personnalisée : vols / vidanges ENOC, jamais les totaux mensuels du fichier
        self.assertEqual((perso[0]["ravitaillement"]["vole_retenu_l"], perso[0]["ravitaillement"]["vidange_retenu_l"],
                          perso[0]["ravitaillement"]["pertes_source"]), (40.0, 15.0, S.PERTES_SRC_ENOC))

    def test_variation_uses_closing_file_losses_not_enoc(self):
        from fuel_tracking.services import stock_initial_sources as S

        rv = {"source": "ENOC", "eydon_l": 500, "carte_total_l": 0, "ajout_l": 0, "retrait_l": 0, "vole_l": 999, "fuite_l": 999}
        row = lambda **k: {"stock_initial_sources": {"retenue_l": 1000}, "stock_final_sources": {"retenue_l": 600},  # noqa: E731
                           "estimation_theorique": {"conso_retenue_l": 300}, "ravitaillement": {**rv, **k}}
        a = S.stock_vs_theoretical(row(vole_retenu_l=100.0, vidange_retenu_l=50.0))
        self.assertEqual(a["variation_l"], 1000 + 500 - 100 - 50 - 600)   # 750 : vols / vidanges ENOC (999) mis de côté
        self.assertEqual(S.stock_vs_theoretical(row(vole_retenu_l=0.0, vidange_retenu_l=0.0))["variation_l"], 900.0)   # 0 du fichier = 0
        b = S.stock_vs_theoretical(row(vole_retenu_l=None, vidange_retenu_l=0.0, pertes_source=S.PERTES_SRC_CLOSING))   # case vide du fichier : pas de calcul, jamais 0
        self.assertIsNone(b["variation_l"])
        self.assertEqual(b["variation_motif"], "qté volée non renseignée (fichier de closing)")
        self.assertIsNone(S.stock_vs_theoretical(row())["variation_l"])   # aucune ligne de fichier

    def _set_terrain_counter(self, rows, value, periode_start=None):
        """Compteur de terrain du fichier sur les relevés de clôture du bilan (comme après import / reprise)."""
        from fuel_tracking.models import FuelStockBalance as B

        b = B.objects.get(pk=rows[0]["stock"]["bilan_id"])
        for d in (b.stock_initial_detail, b.stock_final_detail):
            o = Obs.objects.get(pk=d["observation_id"])
            ctx = dict(o.source_context or {})
            if periode_start:
                ctx["periode"] = [periode_start, (ctx.get("periode") or [None, None])[1]]
            o.source_context = {**ctx, "compteur_terrain_initial_h": value}
            o.save(update_fields=["source_context"])

    def test_retained_counter_order_fms_then_guard_then_terrain(self):
        from datetime import date
        from unittest import mock

        from fuel_tracking.services import stock_initial_sources as S

        d = date(2026, 9, 30)
        cases = [({"index_h": 5000.0}, {"compteur": 1234.0}, (5000.0, S.SRC_INDEX_FMS)),
                 ({}, {"compteur": 1234.0}, (1234.0, S.SRC_GUARD)),
                 ({}, {}, (777.5, S.SRC_TERRAIN))]
        fiable = ({("DKR_0001", d): {"fiabilite_pct": 90.0}}, None)
        for fms, guard, expected in cases:
            rows = self._rows()
            self._set_terrain_counter(rows, 777.5)
            with mock.patch.object(S, "_snowflake_points", return_value=({("DKR_0001", d): fms}, None)),                     mock.patch.object(S, "_guard_readings", return_value=({("DKR_0001", d): guard}, None)),                     mock.patch.object(S, "_fms_reliabilities", return_value=fiable), \
                    mock.patch("fuel_tracking.services.fiabilite_capteurs.statuts", return_value={"DKR_0001": {"fuel_sensor": True}}):
                S.enrich(rows)
            x = rows[0]["stock_initial_sources"]
            self.assertEqual(x["compteur_terrain_h"], 777.5)
            self.assertEqual((x["compteur_retenu_h"], x["source_compteur"]), expected)

    def test_file_line_dates_rule_for_stock_initial(self):
        """Ligne du fichier de la période (même Date de Relevé Finale) : SA Date de Relevé Initiale fait foi (cas KLD_0530 :
        ligne 15/07 → 29/10 alors que le bilan démarre au 01/10) ; compteur et date affichés sont ceux de cette ligne."""
        from unittest import mock

        from fuel_tracking.services import stock_initial_sources as S

        rows = self._rows()
        self._set_terrain_counter(rows, 2137.41, periode_start="2026-07-15")
        with mock.patch.object(S, "_snowflake_points", return_value=({}, None)), mock.patch.object(S, "_guard_readings", return_value=({}, None)):
            S.enrich(rows)
        x = rows[0]["stock_initial_sources"]
        self.assertEqual((x["date"], x["compteur_terrain_h"], x["source_compteur"]), ("2026-07-15", 2137.41, S.SRC_TERRAIN))

    def test_terrain_counter_of_another_period_never_used(self):
        """Ligne d'une AUTRE période (autres dates initiale et finale) : jamais reprise."""
        from unittest import mock

        from fuel_tracking.models import FuelStockBalance as B
        from fuel_tracking.services import stock_initial_sources as S

        rows = self._rows()
        b = B.objects.get(pk=rows[0]["stock"]["bilan_id"])
        for d in (b.stock_initial_detail, b.stock_final_detail):
            o = Obs.objects.get(pk=d["observation_id"])
            o.source_context = {**o.source_context, "periode": ["2026-06-01", "2026-06-30"], "compteur_terrain_initial_h": 999.0}
            o.save(update_fields=["source_context"])
        with mock.patch.object(S, "_snowflake_points", return_value=({}, None)), mock.patch.object(S, "_guard_readings", return_value=({}, None)):
            S.enrich(rows)
        x = rows[0]["stock_initial_sources"]
        self.assertEqual((x["compteur_terrain_h"], x["compteur_retenu_h"]), (None, None))

    def test_final_block_order_fms_then_guard_then_terrain(self):
        from unittest import mock

        from fuel_tracking.models import FuelStockBalance as B
        from fuel_tracking.services import stock_initial_sources as S

        def rows_with_terrain_values():
            """Lignes du tableau, puis valeurs de terrain posées sur les relevés de la ligne (une réimportation les réécrit)."""
            rows = self._rows()
            b = B.objects.get(pk=rows[0]["stock"]["bilan_id"])
            for d in (b.stock_initial_detail, b.stock_final_detail):   # même ligne de fichier : mêmes valeurs sur ses deux relevés
                o = Obs.objects.get(pk=d["observation_id"])
                o.source_context = {**o.source_context, "stock_terrain_final_l": 410.0, "compteur_terrain_final_h": 1300.0}
                o.save(update_fields=["source_context"])
            return rows, date.fromisoformat(o.source_context["periode"][1])

        _, df = rows_with_terrain_values()
        cases = [({"niveau_l": 395.0, "index_h": 1310.0}, {"litres": 400.0, "compteur": 1305.0}, (395.0, S.SRC_FMS, 1310.0, S.SRC_INDEX_FMS)),
                 ({}, {"litres": 400.0, "compteur": 1305.0}, (400.0, S.SRC_GUARD, 1305.0, S.SRC_GUARD)),
                 ({}, {}, (410.0, S.SRC_TERRAIN, 1300.0, S.SRC_TERRAIN))]
        fiable = ({("DKR_0001", df): {"fiabilite_pct": 90.0}}, None)
        for fms, guard, expected in cases:
            rows, _ = rows_with_terrain_values()
            with mock.patch.object(S, "_snowflake_points", return_value=({("DKR_0001", df): fms}, None)),                     mock.patch.object(S, "_guard_readings", return_value=({("DKR_0001", df): guard}, None)),                     mock.patch.object(S, "_fms_reliabilities", return_value=fiable), \
                    mock.patch("fuel_tracking.services.fiabilite_capteurs.statuts", return_value={"DKR_0001": {"fuel_sensor": True}}):
                S.enrich(rows)
            x = rows[0]["stock_final_sources"]
            self.assertEqual((x["date"], x["terrain_l"], x["compteur_terrain_h"]), (df.isoformat(), 410.0, 1300.0))
            self.assertEqual((x["retenue_l"], x["source"], x["compteur_retenu_h"], x["source_compteur"]), expected)

    def test_fms_has_priority(self):
        from datetime import date
        from unittest import mock

        from fuel_tracking.services import stock_initial_sources as S

        rows = self._rows()
        d = date(2026, 9, 30)
        with mock.patch.object(S, "_guard_readings", return_value=({}, None)),                 mock.patch.object(S, "_snowflake_points", return_value=({("DKR_0001", d): {"niveau_l": 980.0, "index_h": 5000.0}}, None)),                 mock.patch.object(S, "_fms_reliabilities", return_value=({("DKR_0001", d): {"fiabilite_pct": 80.0}}, None)), \
                mock.patch("fuel_tracking.services.fiabilite_capteurs.statuts", return_value={"DKR_0001": {"fuel_sensor": True}}):
            S.enrich(rows)
        x = rows[0]["stock_initial_sources"]
        self.assertEqual((x["retenue_l"], x["source"], x["compteur_retenu_h"], x["source_compteur"]), (980.0, S.SRC_FMS, 5000.0, S.SRC_INDEX_FMS))
        self.assertIsNone(x["fms_ecarte_motif"])

    def test_fms_set_aside_when_declared_status_not_oui(self):
        """Règle du Fuel Manager du 02/12/2026 : niveau Fuel Sensor retenu UNIQUEMENT si son statut de fiabilité
        déclaré est « Oui » (fichier « Fiabilité capteurs ») ; sinon relevé ENOC, sinon relevé de terrain. Le taux calculé ne décide pas."""
        from datetime import date
        from unittest import mock

        from fuel_tracking.services import stock_initial_sources as S

        d = date(2026, 9, 30)
        enoc = {"site_id": "DKR_0001", "date_releve": "2026-09-30T17:00:00", "tanks": [{"level_liters": 950, "level_cm": 82}], "hour_meter": 1234}
        fms = (980.0, S.SRC_FMS, 5000.0, S.SRC_INDEX_FMS)
        # Index Compteur FMS (panel GE) : retenu quel que soit le statut du Fuel Sensor (décision du 05/12/2026)
        idx = (5000.0, S.SRC_INDEX_FMS)
        cases = [({"DKR_0001": {"fuel_sensor": True}}, {"fiabilite_pct": 40.0}, [enoc], fms, None),            # Oui : retenu même à 40 %
                 ({"DKR_0001": {"fuel_sensor": False}}, {"fiabilite_pct": 99.0}, [enoc], (950.0, S.SRC_GUARD, *idx), "« Non »"),
                 ({"AUTRE_0001": {"fuel_sensor": True}}, {"fiabilite_pct": 99.0}, [enoc], (950.0, S.SRC_GUARD, *idx), "non renseigné pour ce site"),
                 ({}, {"fiabilite_pct": 99.0}, [], (1000.0, S.SRC_TERRAIN, *idx), "aucun fichier"),
                 ({"DKR_0001": {"fuel_sensor": None}}, None, [], (1000.0, S.SRC_TERRAIN, *idx), "non renseigné")]
        for statuts, fiab, docs, expected, motif in cases:
            rows = self._rows()
            with mock.patch.object(S, "_fms_reliabilities", return_value=({("DKR_0001", d): fiab} if fiab else {}, None)), \
                    mock.patch("fuel_tracking.services.fiabilite_capteurs.statuts", return_value=statuts):
                self._enrich(rows, docs, sf={("DKR_0001", d): {"niveau_l": 980.0, "index_h": 5000.0}})
            x = rows[0]["stock_initial_sources"]
            self.assertEqual(x["fms_l"], 980.0)   # valeur FMS toujours affichée
            self.assertEqual((x["retenue_l"], x["source"], x["compteur_retenu_h"], x["source_compteur"]), expected, statuts)
            # statut déclaré affiché dans le tableau (bloc INVENTAIRE) : OUI / NON / n.d. + raison
            inv = rows[0]["inventaire"]
            self.assertEqual(inv["fuel_sensor_fiable"], {True: "OUI", False: "NON"}.get((statuts.get("DKR_0001") or {}).get("fuel_sensor")))
            if inv["fuel_sensor_fiable"] is None:
                self.assertTrue(inv["fuel_sensor_fiable_detail"]["motif"])
            if motif is None:
                self.assertIsNone(x["fms_ecarte_motif"])
            else:
                self.assertIn(motif, x["fms_ecarte_motif"])

    def test_declared_status_plus_rate_when_required(self):
        from datetime import date

        from django.test import override_settings

        from fuel_tracking.services import stock_initial_sources as S

        d = date(2026, 9, 30)
        st = {"S": {"fuel_sensor": True}}
        self.assertEqual(S.fms_retenable({("S", d): {"fiabilite_pct": 50.0}}, "S", d, True, st), (True, None))
        with override_settings(FUEL_FMS_EXIGER_TAUX=True):
            ok, motif = S.fms_retenable({("S", d): {"fiabilite_pct": 50.0}}, "S", d, True, st)
            self.assertFalse(ok)
            self.assertIn("50 % < 80 %", motif)
            self.assertEqual(S.fms_retenable({("S", d): {"fiabilite_pct": 85.0}}, "S", d, True, st), (True, None))

    def test_reliability_threshold_from_settings(self):
        from django.test import override_settings

        from fuel_tracking.services import stock_initial_sources as S

        from datetime import date
        d = date(2026, 9, 30)
        fiab = {("S", d): {"fiabilite_pct": 70.0}}
        self.assertEqual(S.fms_retenable(fiab, "S", d, True)[0], False)
        with override_settings(FUEL_FMS_FIABILITE_SEUIL_PCT=60):
            self.assertEqual(S.fms_retenable(fiab, "S", d, True), (True, None))
        self.assertEqual(S.fms_retenable({}, "S", d, False), (False, None))   # pas de FMS : rien d'écarté

    def test_import_and_october_balance(self):
        pass

    def test_strict_rule_rejects_readings_after_boundary(self):
        pass

    def test_sites_without_genset_excluded_from_health(self):
        pass

    def test_files_give_stocks_only_movements_from_enoc(self):
        pass


class FmsFromDailyFactsTests(MvpBase):
    """Niveau FMS et compteur lus dans les faits journaliers en base (copiés de Snowflake chaque heure) : aucun appel Snowflake."""

    def _fact(self, data_id, site, d, lvl=None, hours=None):
        from fuel_tracking.models import FuelSiteDailyFacts as F

        return F.objects.create(country="Senegal", data_id=data_id, site_id=site, date=d,
                                fms_level_l=None if lvl is None else Decimal(str(lvl)), dg_total_running_h=None if hours is None else Decimal(str(hours)))

    def test_values_read_from_daily_facts_without_snowflake(self):
        from datetime import date
        from unittest import mock

        from fuel_tracking.services import stock_initial_sources as S

        d = date(2026, 9, 30)
        self._fact(1, "S_1", d, 634.6, 502.4833)
        self._fact(2, "S_2", d)                      # synchronisé, capteur sans mesure : n.d., jamais 0
        self._fact(3, "S_3", d, 100, 10)             # S_3 a deux DATA_ID contradictoires : aucune valeur
        self._fact(4, "S_3", d, 120, 10)
        with mock.patch("fuel_tracking.services.fuel_daily_facts_snowflake._connect", side_effect=AssertionError("Snowflake appelé")):
            vals, err = S._snowflake_points({("S_1", d), ("S_2", d), ("S_3", d)})
        self.assertIsNone(err)
        self.assertEqual({k: {c: x for c, x in v.items() if c in ("niveau_l", "index_h")} for k, v in vals.items()},   # champs du contrôle panel (index figé) à part
                         {("S_1", d): {"niveau_l": 634.6, "index_h": 502.48}, ("S_3", d): {"index_h": 10.0}})
        self.assertIsNone(vals[("S_1", d)]["index_fige"])   # aucune mesure panel : contrôle impossible, index gardé

    def test_day_not_synced_yet_is_reported_and_sync_requested(self):
        from datetime import date
        from unittest import mock

        from fuel_tracking.services import stock_initial_sources as S

        with mock.patch.object(S, "request_fact_days") as req:
            vals, err = S._snowflake_points({("S_1", date(2026, 9, 30))})
        self.assertEqual(vals, {})
        self.assertIn("30/09/2026 en cours de synchronisation", err)
        req.assert_called_once_with([date(2026, 9, 30)])

    def test_day_synced_for_other_sites_is_not_reported(self):
        """Site sans faits ce jour-là (ex. sans GE dans l'inventaire Snowflake) alors que le jour est synchronisé : pas de message."""
        from datetime import date
        from unittest import mock

        from fuel_tracking.services import stock_initial_sources as S

        d = date(2026, 9, 30)
        self._fact(1, "AUTRE_SITE", d, 500, 10)
        with mock.patch.object(S, "request_fact_days") as req:
            vals, err = S._snowflake_points({("KLK_0715", d)})
        self.assertEqual((vals, err), ({}, None))
        req.assert_not_called()

    def test_snapshot_level_used_when_fact_has_no_level(self):
        from datetime import date

        from fuel_tracking.models import FuelStockSnapshot as SNAP
        from fuel_tracking.services import stock_initial_sources as S

        d = date(2026, 9, 30)
        self._fact(1, "S_1", d, None, 7)
        SNAP.objects.create(site_id="S_1", snapshot_year=2026, snapshot_month=9, stock_snowflake_l=Decimal("640.5"), stock_snowflake_date=d)
        vals, _ = S._snowflake_points({("S_1", d)})
        self.assertEqual({c: x for c, x in vals[("S_1", d)].items() if c in ("niveau_l", "index_h")}, {"niveau_l": 640.5, "index_h": 7.0})

    def test_sync_query_reads_level_and_counter(self):
        from fuel_tracking.services.fuel_daily_facts_snowflake import build_daily_facts_sql

        sql = build_daily_facts_sql([1], with_tracker=False)
        self.assertIn("MAX(LAST_VALID_LEVEL)", sql)
        self.assertIn("MAX(TOTAL_DG_RUNNING_HOUR)", sql)
        self.assertIn("g.total_h, f.fms_level", sql)
        # Load DC telco (AVERAGE_LOAD, joint sur ID = DATA_ID) et Ah batterie (BATTERY_REPORT)
        self.assertIn("DB_GFMS_PROD.GOLD.AVERAGE_LOAD", sql)
        self.assertIn("DB_GFMS_ANALYTICS_PROD.GOLD.BATTERY_REPORT", sql)
        self.assertIn("ld.load_w, b.charge_ah, b.discharge_ah, bd.batt_points, bd.batt_pos", sql)
        # Recharge batterie (équipe data) : médiane du jour lue dans GOLD.BATTERY_REPORT, plus de télémétrie 5 min
        self.assertIn("MAX(BATTERY_CHARGE_POWER_MEDIAN_KW)", sql)
        self.assertNotIn("GFMS_METRICS", sql)
        # Puissance redresseur (règle équipe data) : correction du rendement AVANT la médiane, filtres de qualité
        self.assertIn("P_DC / (RECTIFIER_EFFICIENCY / 100.0) / 1000.0", sql)
        self.assertIn("RECTIFIER_EFFICIENCY BETWEEN 70 AND 100", sql)
        self.assertIn("MEDIAN(rect_kw)", sql)
        self.assertNotIn("MEDIAN(P_DC)", sql)
        # Le pilote Snowflake interpole les paramètres avec « % » : aucun « % » littéral hors %(nom)s, même en commentaire
        import re

        for tr in (True, False):
            q = build_daily_facts_sql([1], with_tracker=tr)
            self.assertEqual(re.findall(r"%(?!\(\w+\)s|%)", q), [], f"« % » littéral (tracker={tr})")
        self.assertIn("rect_power_daily AS (", sql)   # la puissance redresseur reste calculée
        # min / max journaliers et mesures de 5 min par niveau (décision du 03/12/2026)
        self.assertIn("MIN(rect_kw) AS rect_power_min_kw, MAX(rect_kw) AS rect_power_max_kw", sql)
        self.assertIn("MEDIAN(rect_kw) OVER (PARTITION BY data_id, day) AS d_med", sql)
        self.assertIn("rp.rect_power_min_kw, rp.rect_power_max_kw, rp.rect_power_n_min, rp.rect_power_n_max", sql)
        self.assertIn("MEDIAN(ACT_ACTIVE_POWER_AVG) OVER (PARTITION BY DATA_ID, DATE) AS d_med", sql)
        self.assertIn("apd.ac_min, apd.ac_max, apd.ac_pts, apd.ac_n_min, apd.ac_n_max", sql)


class StockInitialPairCacheTests(MvpBase):
    """Relevés de gardien ENOC gardés par (site, jour) : changer de page ou de taille de page ne relit que ce qui manque."""

    def test_only_missing_pairs_are_fetched(self):
        from datetime import date
        from unittest import mock

        from django.core.cache import cache

        from fuel_tracking.services import stock_initial_sources as S

        cache.clear()
        calls = []

        def fake(pairs):
            calls.append(set(pairs))
            return {p: {"litres": 100.0, "compteur": None} for p in pairs if p[0] != "S_3"}, None

        d = date(2026, 9, 30)
        with mock.patch.object(S, "_fetch_guard", side_effect=fake):
            S._guard_readings({("S_1", d), ("S_2", d)})
            b, err = S._guard_readings({("S_1", d), ("S_2", d), ("S_3", d)})   # 200 par page : seul S_3 est lu
        self.assertIsNone(err)
        self.assertEqual(calls, [{("S_1", d), ("S_2", d)}, {("S_3", d)}])
        self.assertEqual((b[("S_1", d)]["litres"], b[("S_3", d)]), (100.0, {}))
        # paire « manquante » tant que le relevé gardien OU la fiabilité Fuel Sensor n'est pas en cache
        self.assertEqual(S.missing_pairs({("S_3", d), ("S_9", d)}), {("S_3", d), ("S_9", d)})
        S._fms_reliabilities({("S_3", d)})
        self.assertEqual(S.missing_pairs({("S_3", d), ("S_9", d)}), {("S_9", d)})

    def test_failure_is_kept_with_message_but_retried_later(self):
        from datetime import date
        from unittest import mock

        from django.core.cache import cache

        from fuel_tracking.services import stock_initial_sources as S

        cache.clear()
        d = date(2026, 9, 30)
        with mock.patch.object(S, "_fetch_guard", return_value=({}, "ENOC injoignable : relevés de gardien non lus.")) as f:
            v1, e1 = S._guard_readings({("S_1", d)})
            v2, e2 = S._guard_readings({("S_1", d)})
        self.assertEqual(f.call_count, 1)
        self.assertEqual((v1, e1, e2), ({("S_1", d): {}}, "ENOC injoignable : relevés de gardien non lus.", "ENOC injoignable : relevés de gardien non lus."))

    def test_fetch_false_never_reads_sources(self):
        from datetime import date
        from unittest import mock

        from django.core.cache import cache

        from fuel_tracking.services import stock_initial_sources as S

        cache.clear()
        with mock.patch.object(S, "_fetch_guard") as f:
            vals, err = S._guard_readings({("S_9", date(2026, 9, 30))}, fetch=False)
        f.assert_not_called()
        self.assertEqual((vals, err), ({}, None))


class FmsSnapshotLevelTests(MvpBase):
    """Niveau FMS archivé par la synchro de stock : utilisé seulement à la date EXACTE, sans appel Snowflake."""

    def test_snapshot_level_exact_day_only(self):
        from datetime import date

        from fuel_tracking.models import FuelStockSnapshot as SNAP
        from fuel_tracking.services import stock_initial_sources as S

        d = date(2026, 9, 30)
        SNAP.objects.create(site_id="S_1", snapshot_year=2026, snapshot_month=9, stock_snowflake_l=Decimal("640.5"), stock_snowflake_date=d)
        SNAP.objects.create(site_id="S_2", snapshot_year=2026, snapshot_month=9, stock_snowflake_l=Decimal("300"), stock_snowflake_date=date(2026, 9, 28))
        SNAP.objects.create(site_id="S_3", snapshot_year=2026, snapshot_month=9, stock_snowflake_l=Decimal("100"), stock_snowflake_date=d)
        SNAP.objects.create(site_id="S_3", stock_snowflake_l=Decimal("120"), stock_snowflake_date=d)   # contradictoire : aucune valeur
        self.assertEqual(S._snapshot_levels({("S_1", d), ("S_2", d), ("S_3", d)}), {("S_1", d): 640.5})


class BackfillFmsLevelsTests(MvpBase):
    """Reprise du niveau FMS : complète les faits existants, ne crée jamais de jour à moitié, Snowflake en lecture seule."""

    def test_updates_existing_rows_only(self):
        from datetime import date
        from io import StringIO
        from unittest import mock

        from django.core.management import call_command

        from fuel_tracking.models import FuelSiteDailyFacts as F, FuelSiteInventory as INV

        INV.objects.create(country="Senegal", data_id=7, site_id="DKR_0001", dg_count=1)
        F.objects.create(country="Senegal", data_id=7, site_id="DKR_0001", date=date(2026, 9, 30), dse_runtime_h=Decimal("5"))
        sqls = []

        class Cur:
            def execute(self, sql, params):
                sqls.append(sql)
                self.sql = sql

            def fetchall(self):
                if "VW_FUEL_REPORT" in self.sql:
                    return [(7, date(2026, 9, 30), 634.6), (7, date(2026, 9, 29), 650.0)]   # 29/09 : pas de ligne de faits
                return [(7, date(2026, 9, 30), 502.4833)]

        conn = mock.Mock()
        conn.cursor.return_value = Cur()
        out = StringIO()
        with mock.patch("fuel_tracking.services.fuel_daily_facts_snowflake._connect", return_value=conn):
            call_command("backfill_fms_levels", start=date(2026, 9, 29), end=date(2026, 9, 30), stdout=out)
        row = F.objects.get(data_id=7, date=date(2026, 9, 30))
        self.assertEqual((float(row.fms_level_l), float(row.dg_total_running_h), float(row.dse_runtime_h)), (634.6, 502.4833, 5.0))
        self.assertFalse(F.objects.filter(date=date(2026, 9, 29)).exists())
        self.assertIn("sync_fuel_daily_facts --start 2026-09-29", out.getvalue())
        self.assertTrue(all(sql.lstrip().upper().startswith("SELECT") for sql in sqls))   # lecture seule


class TerrainFinalParsingTests(MvpBase):
    """Bloc final des fichiers : quantité et compteur relevés sur le terrain à la Date de Relevé Finale."""

    def test_closing_and_output_final_terrain_values(self):
        from fuel_tracking.services.output_app_fuel import parse_rows
        from fuel_tracking.services.stock_file_analysis import closing_stock_rows

        head = ["ID du site", "Date de Relevé Initiale", "Qtité laissée à la date du relevé", "Relevé Visuel Compteur genset  à la date de relevé",
                "Date de Relevé Finale", "Qtité laissée à la date du relevé", "Relevé Visuel Compteur genset  à la date de relevé"]
        r = closing_stock_rows([head, ["DKR_0001", "30/09/2026", 500, 1200.5, "28/10/2026", 300, 1300]])[0][0]
        self.assertEqual((r["stock_terrain_final_l"], r["compteur_terrain_final_h"]), (300, 1300))
        head = ["ID du site", "Nom du site", "Date de Relevé Initiale", "Qtité laissée à la date initiale (relevé de terrain)",
                "Relevé Visuel Compteur genset (relevé de terrain)", "Date de Relevé Finale", "Qtité laissée à la date finale (relevé de terrain)",
                "Qtité laissée à la date finale (Société de gardiennage)", "Qtité laissée retenue", "Source de donnée de stock",
                "Relevé Visuel Compteur genset (relevé de terrain)"]
        r = parse_rows([head, ["DKR_0001", "X", "30/09/2026", 500, 324.42, "28/10/2026", 280, 290, 295, "Fuel Sensor", 400]])[0]
        self.assertEqual((r["stock_terrain_final_l"], r["compteur_terrain_final_h"], r["stock_final_l"]), (280, 400, 295))

    def test_closing_capacite_batterie_et_loads(self):
        """Formule du Closing : capacité batterie (Ah) et Load AC / DC mesurés lus dans le fichier Closing."""
        from fuel_tracking.services.stock_file_analysis import closing_stock_rows

        head = ["ID du site", "LOAD Moyen DC Mesuré [W]", "LOAD Moyen AC Mesuré [W]", "Capacité totale batterie installée [Ah]",
                "Date de Relevé Initiale", "Qtité laissée à la date du relevé", "Relevé Visuel Compteur genset  à la date de relevé",
                "Date de Relevé Finale", "Qtité laissée à la date du relevé", "Relevé Visuel Compteur genset  à la date de relevé"]
        fin = ["30/09/2026", 500, 1200.5, "28/10/2026", 300, 1300]
        r = closing_stock_rows([head, ["KDG_2714", 7000, 0, 3460] + fin])[0][0]
        self.assertEqual((r["load_dc_closing_w"], r["load_ac_closing_w"], r["batterie_ah"]), (7000, 0, 3460))
        r = closing_stock_rows([head, ["KDG_2714", 7000, "", ""] + fin])[0][0]
        self.assertIsNone(r["batterie_ah"])                                                         # absent ≠ 0


class TerrainCounterParsingTests(MvpBase):
    """Compteur genset relevé sur le terrain à la date initiale : lu dans le Closing et dans l'Output App Fuel."""

    def test_closing_reads_counter_of_initial_block_only(self):
        from fuel_tracking.services.stock_file_analysis import closing_stock_rows

        head = ["ID du site", "Date de Relevé Initiale", "Qtité laissée à la date du relevé", "Relevé Visuel Compteur genset  à la date de relevé",
                "Date de Relevé Finale", "Qtité laissée à la date du relevé", "Relevé Visuel Compteur genset  à la date de relevé"]
        rows, _ = closing_stock_rows([head, ["DKR_0001", "30/09/2026", 500, 1200.5, "28/10/2026", 300, 1300]])
        self.assertEqual(rows[0]["compteur_terrain_initial_h"], 1200.5)

    def test_output_app_fuel_reads_terrain_counter(self):
        from fuel_tracking.services.output_app_fuel import parse_rows

        head = ["ID du site", "Nom du site", "Date de Relevé Initiale", "Qtité laissée à la date initiale (relevé de terrain)",
                "Relevé Visuel Compteur genset \n(relevé de terrain)", "Relevé Visuel Compteur genset \n(Société de gardiennage)",
                "Date de Relevé Finale", "Qtité laissée retenue", "Source de donnée de stock", "Relevé Visuel Compteur genset \n(relevé de terrain)"]
        r = parse_rows([head, ["DKR_0001", "X", "30/09/2026", 500, 324.42, 999, "28/10/2026", 300, "Relevé terrain", 400]])[0]
        self.assertEqual(r["compteur_terrain_initial_h"], 324.42)


class GeInfoTests(MvpBase):
    """Fabricant / type de GE, champ par champ : Snowflake SITE_DG, puis historique SITE_DG_DAILY, puis ENOC ; jamais déduit."""

    def test_order_per_field_and_source(self):
        from fuel_tracking.services import ge_info as G

        sf = {"S_1": [(2, ("FG Wilson", G.SRC_SF), ("P22-1", G.SRC_SF)), (1, ("CATERPILLAR", G.SRC_SF), ("P33-3U", G.SRC_SF))],
              "S_2": [(1, (None, None), ("K22", G.SRC_SF))],                        # fabricant absent de Snowflake
              "S_3": [(1, ("Olympian", G.SRC_SF_HIST), ("GEP22-2", G.SRC_SF_HIST))]}  # retrouvé dans l'historique
        en = {"S_1": [("SDMO", "K22")], "S_2": [("SDMO", "K22")], "S_4": [("AKSA", "AP33")], "S_5": [("None", None)]}
        out = G.build(sf, en)
        # type : ENOC d'abord (décision métier) ; fabricant : Snowflake d'abord
        self.assertEqual(out["S_1"], {"fabricant_ge": "CATERPILLAR / FG Wilson", "type_ge": "K22",
                                      "source_ge": f"Fabricant : {G.SRC_SF} · Type : {G.SRC_ENOC}"})
        self.assertEqual(out["S_2"], {"fabricant_ge": "SDMO", "type_ge": "K22", "source_ge": G.SRC_ENOC})
        self.assertEqual(out["S_3"]["source_ge"], G.SRC_SF_HIST)                       # pas d'ENOC : type Snowflake (historique)
        self.assertEqual(out["S_4"], {"fabricant_ge": "AKSA", "type_ge": "AP33", "source_ge": G.SRC_ENOC})
        self.assertNotIn("S_5", out)

    def test_snowflake_current_then_history_with_guard(self):
        from unittest import mock

        from fuel_tracking.services import ge_info as G

        cur = mock.Mock()
        conn = mock.Mock()
        conn.cursor.return_value = cur
        with mock.patch("fuel_tracking.services.fuel_daily_facts_snowflake._connect", return_value=conn):
            # (S_ID, NOM, VENDOR, GENSET_TYPE, VENDOR historique, TYPE historique, SITE_ID, nb de SITE_ID)
            cur.fetchall.return_value = [(10, 1, "SDMO", None, "Kohler", "J88K", "DKR_0001", 1),
                                         (11, 1, None, None, "Olympian", "GEP22-2", "DKR_0002", 1),
                                         (12, 1, "X", "Y", None, None, None, 2)]   # S_ID ambigu : jamais utilisé
            out, meta = G.fetch_snowflake()
            self.assertEqual(out["DKR_0001"], [(1, ("SDMO", G.SRC_SF), ("J88K", G.SRC_SF_HIST))])
            self.assertEqual(out["DKR_0002"], [(1, ("Olympian", G.SRC_SF_HIST), ("GEP22-2", G.SRC_SF_HIST))])
            self.assertEqual(len(out), 2)
            cur.fetchall.return_value = [(10, 1, "A", "B", None, None, None, 0), (11, 1, "A", "B", None, None, None, 0),
                                         (12, 1, "A", "B", None, None, "DKR_0003", 1)]
            out, meta = G.fetch_snowflake()   # 1 S_ID sur 3 rattaché : garde-fou
            self.assertEqual(out, {})
            self.assertIn("Snowflake non utilisé", meta["ignore"])
        sql = cur.execute.call_args[0][0]
        self.assertIn("e.ID = g.s_id", sql)
        self.assertIn("SITE_DG_DAILY", sql)
        self.assertTrue(sql.lstrip().upper().startswith("WITH"))
        self.assertNotRegex(sql.upper(), r"(INSERT|UPDATE|DELETE|MERGE|CREATE|DROP)")   # lecture seule

    def test_enrich_reads_cache_only(self):
        from unittest import mock

        from django.core.cache import cache

        from fuel_tracking.services import ge_info as G
        from fuel_tracking.services import stock_initial_sources as S

        cache.set(G.CACHE_KEY, {"raw": {"sf": {"DKR_0001": [(1, ("SDMO", G.SRC_SF), ("K22", G.SRC_SF))]}, "enoc": {}, "gdb": {"K22": {20.0}},
                                        "gdb_meta": {"fichier": "Closing sept.xlsb"}}, "lu_le": "2026-11-19T10:00:00+00:00"})
        rows = [{"site_id": "DKR_0001", "stock": {"bilan_id": None}}, {"site_id": "DKR_0002", "stock": {"bilan_id": None}}]
        with mock.patch.object(S, "_guard_readings", return_value=({}, None)), mock.patch.object(G, "fetch_snowflake", side_effect=AssertionError("Snowflake lu")):
            S.enrich(rows)
        self.assertEqual(rows[0]["estimation_theorique"]["type_ge"], "K22")
        # site inconnu : aucune valeur chiffrée (tout n.d., jamais 0) ; seuls les motifs et indicateurs de réserve sont renseignés
        e1 = rows[1]["estimation_theorique"]
        self.assertEqual([k for k, v in e1.items() if v is not None and not isinstance(v, (str, bool))], [])
        self.assertFalse(any(v for v in e1.values() if isinstance(v, bool)))
        self.assertIn("aucune puissance", e1["p_retenue_motif"])
        self.assertEqual((rows[0]["estimation_theorique"]["prp_kva"], rows[0]["estimation_theorique"]["prp_kw"]), ([20.0], [16.0]))


class PrpGensetDbTests(MvpBase):
    """Puissance PRP (kVA) : GENSET DB du fichier de clôture, type de GE exact ; PRP (kW) = kVA × 0,8 ; ambigu → n.d."""

    def test_parse_and_lookup(self):
        from fuel_tracking.services import ge_info as G

        rows = [["", "Manufacturer ", "Type", "Genset List", "Type de GE", "", "Voltage [V]", "No. of phases", "PRP [kVA]", "PRP [kW]"],
                ["", "", "", "", "Site avec cuve et sans GE"],
                ["", "SDMO", "", "", "D275", 275, 400, 3, 250, 200],
                ["", "FG Wilson", "P110-3 (DSE4520)", "x", "P110-3 ", 110, 400, 3, 100, 80],
                ["", "FG Wilson", "P110-3 (DSE7320)", "x", "P110-3 ", 110, 400, 3, 100, 80],   # même PRP : non ambigu
                ["", "SDMO", "", "", "J220K", 220, 400, 3, 200, 160],
                ["", "SDMO", "", "", "J220K", 220, 400, 3, 220, 176]]                          # 2 PRP : ambigu
        gdb = G.parse_genset_db(rows)
        self.assertEqual({k: gdb[k] for k in ("D275", "P1103", "J220K")}, {"D275": {250.0}, "P1103": {100.0}, "J220K": {200.0, 220.0}})
        self.assertEqual((gdb["SDMOD275"], gdb["FGWILSONP1103"]), ({250.0}, {100.0}))   # clé « fabricant + type » aussi
        sites = {"A": {"type_ge": "p110-3"}, "B": {"type_ge": "D275 / J220K"}, "C": {"type_ge": "P33-3U"}, "D": {"type_ge": None}}
        G.add_prp(sites, gdb, "Closing.xlsb")
        self.assertEqual((sites["A"]["prp_kva"], sites["A"]["prp_kw"], sites["A"]["prp_source"]), ([100.0], [80.0], "GENSET DB (Closing.xlsb)"))
        self.assertEqual((sites["B"]["prp_kva"], sites["B"]["prp_kw"]), ([250.0], [200.0]))
        self.assertIn("ambigu", sites["B"]["prp_motif"])
        self.assertEqual((sites["C"]["prp_kva"], sites["C"]["prp_motif"]), ([30.0], None))   # fiche constructeur FC-07 (25/11)
        self.assertEqual((sites["D"]["prp_kva"], sites["D"]["prp_motif"]), (None, None))

    def test_courbes_cph_genset_db(self):
        """Coefficients a, b, c de GENSET DB par type de GE ; colonnes absentes → ajustement exact des points 50/75/100 %."""
        from fuel_tracking.services import ge_info as G

        head = ["", "Manufacturer ", "Type", "Genset List", "Type de GE", "", "Voltage [V]", "No. of phases", "PRP [kVA]", "PRP [kW]",
                "cosφ", "Conso 100%", "Conso 75%", "Conso 50%", "a", "b", "c"]
        rows = [head,
                ["", "SDMO", "", "", "K22", 22, 400, 3, 20, 16, 0.8, 5.0, 4.0, 3.0, 0.5, 3.2, 1.3],
                ["", "SDMO", "", "", "J66", 66, 400, 3, 60, 48, 0.8, 12.0, 9.5, 7.0, None, None, None]]
        crv = {}
        gdb = G.parse_genset_db(rows, None, crv)
        self.assertEqual(gdb["K22"], {20.0})
        self.assertEqual(crv["K22"], {(0.5, 3.2, 1.3)})
        a, b, c = next(iter(crv["J66"]))
        for x, y in ((0.5, 7.0), (0.75, 9.5), (1.0, 12.0)):
            self.assertAlmostEqual(a * x * x + b * x + c, y, places=6)
        sites = {"A": {"type_ge": "SDMO - K22"}, "B": {"type_ge": "X99"}}
        G.add_prp(sites, gdb, "Closing.xlsb", crv)
        self.assertEqual((sites["A"]["prp_kw"], sites["A"]["courbes_cph"]), ([16.0], [(0.5, 3.2, 1.3)]))
        self.assertEqual(sites["B"]["courbes_cph"], [None])

    def test_archive_introuvable_signalee_et_derniere_lecture_conservee(self):
        """Worker sans le registre monté (celery-interactive) : archive Closing introuvable → erreur explicite, et la
        dernière GENSET DB lue reste en cache au lieu d'afficher « n.d. » partout."""
        from unittest import mock

        from django.core.cache import cache

        from fuel_tracking.services import ge_info as G

        FuelImportBatch.objects.create(source_type="CLOSING", file_name="Closing_sept.xlsb", file_hash="h" * 64,
                                       archive_path="/inexistant/registre/archive/Closing_sept.xlsb")
        gdb, meta = G.fetch_genset_db()
        self.assertEqual((gdb, meta["fichier"], meta["archives_introuvables"]), ({}, None, 1))

        cache.set(G.CACHE_KEY, {"raw": {"gdb": {"K22": {22.0}}, "gdb_meta": {"fichier": "Closing_sept.xlsb"}},
                                "lu_le": timezone.now().isoformat()})
        try:
            with mock.patch.object(G, "fetch_snowflake", return_value=({}, {})), mock.patch.object(G, "fetch_enoc", return_value={}), \
                    mock.patch("fuel_tracking.services.base_ge.latest_types", return_value=({"A": ("K22", None)}, "base.xlsx")):
                out = G.refresh()
            self.assertTrue(any("introuvable" in e for e in out["erreurs"]))
            data = G.cached()
            self.assertEqual((data["sites"]["A"]["prp_kva"], data["sites"]["A"]["prp_source"]), ([22.0], "GENSET DB (Closing_sept.xlsb)"))
            self.assertTrue(data["meta"]["genset_db"]["conservee"])
        finally:
            cache.delete(G.CACHE_KEY)


class AuditSuiviConsoTests(OutputAppFuelImportTests):
    """Audit global (lecture seule) : chaque valeur affichée comparée à la source ; sources externes simulées."""

    def test_status_rules(self):
        from fuel_tracking.management.commands.audit_suivi_conso import _status

        self.assertEqual([_status(None, None), _status(None, 5), _status(5, None), _status(5, 5.2), _status(5, 9), _status("K22", "k22")],
                         ["ABSENT", "MANQUANT", "SANS_SOURCE", "OK", "ECART", "OK"])

    def test_command_runs_and_compares_with_sources(self):
        import tempfile
        from io import StringIO
        from pathlib import Path
        from unittest import mock

        from django.core.management import call_command

        from fuel_tracking.management.commands import audit_suivi_conso as A
        from fuel_tracking.services import stock_import_pipeline as P
        from fuel_tracking.services import stock_initial_sources as S

        P.process_bytes(self.output_bytes(), "Output App Fuel.xlsx", "CLOSING", origin="UPLOAD")
        SB.compute_balances(timezone.make_aware(datetime(2026, 10, 1)), timezone.make_aware(datetime(2026, 10, 31, 23, 59, 59)), site_ids=["DKR_0001"])
        fichier = {"_nom": "OAF.xlsx", "DKR_0001": {"date_initiale": date(2026, 9, 30), "date_finale": date(2026, 10, 31),
                                                   "stock_initial_l": 1000, "stock_terrain_final_l": 800}}
        out = StringIO()
        with tempfile.TemporaryDirectory() as tmp,                 mock.patch.object(A.Command, "_file_lines", return_value=fichier),                 mock.patch.object(A.Command, "_snowflake", return_value=({("DKR_0001", date(2026, 9, 30)): {"niveau": 950.0}}, {}, "")),                 mock.patch.object(A.Command, "_enoc_ge", return_value={}),                 mock.patch.object(A.Command, "_mongo_completeness", return_value=None),                 mock.patch.object(S, "_fetch_guard", return_value=({}, None)),                 mock.patch.object(S, "_guard_readings", return_value=({}, None)):
            path = str(Path(tmp) / "audit.csv")
            call_command("audit_suivi_conso", mois="2026-10", csv=path, stdout=out)
            txt = Path(path).read_text(encoding="utf-8")
        self.assertIn("SYNTHÈSE PAR CHAMP", out.getvalue())
        self.assertIn("DKR_0001;STOCK INITIAL;Qtité FMS;;950.0;MANQUANT", txt)   # Snowflake a une valeur, le tableau non


class BaseGeImportTests(MvpBase):
    """Fichier « Base GE » (Configuration, BASE_GE) : type de GE par site, prioritaire ; PRP via GENSET DB (type ou fabricant + type)."""

    def _xlsx(self, rows):
        import io

        import openpyxl

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Feuil32"
        for r in rows:
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    def test_import_and_priority(self):
        from fuel_tracking.services import base_ge as BG
        from fuel_tracking.services import ge_info as G
        from fuel_tracking.services import stock_import_pipeline as P

        data = self._xlsx([[], [None, None, ";"], [None, None, 1],
                           [None, "Site ID", "NOM", "Typologie facturée", "Type de GE", "Puissance GE (KVA)"],
                           [None, "DKR_0001", "SITE 1", "A_Ax_S6", "SDMO - K22", 22],
                           [None, "DKR_0001", "SITE 1 bis", "A_Ax_S6", "SDMO - K33", 33],        # doublon : première ligne retenue
                           [None, "XYZ_9999", "INCONNU", "A_Ax_S6", "FG Wilson P33-3", 33],     # site inconnu : avertissement
                           [None, "DKR_0002", "SITE 2", "A_Ax_S6", None, None]])                # type vide : aucun type
        b = P.process_bytes(data, "Base GE.xlsx", "BASE_GE", origin="UPLOAD")
        self.assertNotIn(b.status, ("REJECTED", "FAILED"))
        base, f = BG.latest_types()
        self.assertEqual(base["DKR_0001"], ("SDMO - K22", 22))
        self.assertNotIn("DKR_0002", base)
        out = G.build({"DKR_0001": [(1, ("Kohler", G.SRC_SF), ("J88K", G.SRC_SF))]}, {"DKR_0001": [("SDMO", "22")]}, base, f)
        self.assertEqual(out["DKR_0001"]["type_ge"], "SDMO - K22")                       # fichier Base GE prioritaire
        self.assertIn("Fichier Base GE (Base GE.xlsx)", out["DKR_0001"]["source_ge"])

    def test_capacite_batterie_base_ge(self):
        """Décision du Fuel Manager du 07/12/2026 : capacité batterie (Ah) lue dans le fichier Base GE (colonne « Capacité totale
        batterie installee Ah »), prioritaire sur le fichier de clôture ; case vide ou 0 → rien (jamais 0 inventé)."""
        from fuel_tracking.services import base_ge as BG
        from fuel_tracking.services import stock_import_pipeline as P
        from fuel_tracking.services.stock_initial_sources import theoretical_conso

        data = self._xlsx([[None, "Site ID", "NOM", "Fabricant GE", "Type de GE", "Puissance GE (KVA)", "Capacité totale batterie installee \nAh "],
                           [None, "KDG_2714", "S1", "SDMO", "K33", 30, 3460],
                           [None, "DKR_2842", "S2", "SDMO", "K22", 20, None],
                           [None, "ZIG_0008", "S3", None, None, None, 0]])
        from core.models import Site

        for sid in ("KDG_2714", "DKR_2842", "ZIG_0008"):   # lot R2 : un site inconnu de Gestion des sites reste en attente
            Site.objects.get_or_create(site_id=sid, defaults={"name": sid})
        P.process_bytes(data, "Base_GE_VF6.xlsx", "BASE_GE", origin="UPLOAD")
        caps, f = BG.latest_batteries()
        self.assertEqual((caps, f), ({"KDG_2714": 3460.0}, "Base_GE_VF6.xlsx"))
        e = {"p_ge_kw": None, "p_rect_kw": None, "p_load_dc_kw": 7.0, "p_batt_kw": None, "prp_kva": [30.0], "prp_kw": [24.0],
             "tm_retenu_h": 10.0, "batterie_ah": 3460.0, "batterie_ah_source": "Fichier Base GE (Base_GE_VF6.xlsx)",
             "load_ac_closing_w": None, "type_ge": "K33", "courbes_cph": [(0.5, 3.2, 1.3)]}
        r = theoretical_conso(e)
        self.assertEqual(r["p_retenue_kw"], 24.0)
        self.assertIn("capacité batterie : Fichier Base GE (Base_GE_VF6.xlsx)", r["p_retenue_motif"])
        self.assertIn("absente du fichier Base GE", theoretical_conso({**e, "batterie_ah": None})["p_retenue_motif"])

    def test_perimetre_sites_declarant_un_ge(self):
        """Fichier Base GE listant TOUS les sites (08/12/2026) : seuls les sites où le fichier déclare un GE (type, fabricant ou
        kVA, 16/12/2026 : plus la typologie facturée, la typo simple ni le batch, remplis pour tous les sites dans VF7) entrent dans
        le périmètre ; capacité batterie lue pour tous."""
        from fuel_tracking.services import base_ge as BG
        from fuel_tracking.services import conso_comparison as CC
        from fuel_tracking.services import stock_import_pipeline as P

        data = self._xlsx([[None, "Site ID", "NOM", "Batch opérationel", "Typo simple", "Typologie facturée", "Fabricant GE", "Type de GE",
                            "Puissance GE (KVA)", "Capacité totale batterie installee Ah"],
                           [None, "BGE_0001", "AVEC TYPE", "2672 sites", "SOLAIRE+GE", "A_Ax_S6", "SDMO", "K22", 22, 3460],
                           [None, "BGE_0002", "TYPO SEULE", None, None, "A_Ax_S1", None, None, None, 570],
                           [None, "BGE_0003", "SANS GE", None, None, None, None, None, None, 760],
                           [None, "BGE_0004", "ZERO", 0, "0", None, None, None, 0, None]])
        from core.models import Site

        for sid in ("BGE_0001", "BGE_0002", "BGE_0003", "BGE_0004"):   # lot R2 : site inconnu = ligne en attente
            Site.objects.get_or_create(site_id=sid, defaults={"name": sid})
        b = P.process_bytes(data, "Base_GE_VF6 2.xlsx", "BASE_GE", origin="UPLOAD")
        self.assertTrue(b.summary["perimetre_ge"])
        self.assertEqual(b.summary["sites_perimetre"], 1)
        self.assertEqual(CC.base_ge_sites(), {"BGE_0001"})   # BGE_0002 : typologie facturée seule, pas de GE déclaré
        self.assertEqual(BG.latest_batteries()[0], {"BGE_0001": 3460.0, "BGE_0002": 570.0, "BGE_0003": 760.0})
        # « Nbre de site » de la synthèse (sans filtre) = tous les sites du fichier Base GE, avec ou sans GE
        self.assertEqual(BG.latest_site_count(), (4, "Base_GE_VF6 2.xlsx"))
        from datetime import date

        from fuel_tracking.services.closing_kpis import computed_kpis, table_kpis

        k = table_kpis([{"estimation_theorique": {"type_ge": "K22"}}], date(2026, 10, 1), date(2026, 10, 31), BG.latest_site_count())
        self.assertEqual((k["nb_sites"]["valeur"], k["nb_sites_ge"]["valeur"]), (4, 1))
        self.assertIn("Base GE", k["nb_sites"]["detail"]["source"])
        self.assertEqual(computed_kpis(date(2026, 10, 1), date(2026, 10, 31))["nb_sites"]["valeur"], 4)
        self.assertEqual(computed_kpis(date(2026, 10, 1), date(2026, 10, 31), {"BGE_0001"})["nb_sites"]["valeur"], 4)   # filtre : idem

    def test_tous_les_sites_du_fichier_affiches(self):
        """Suivi Carburant : chaque site du fichier Base GE est une ligne du tableau, même sans bilan de stock, sans calcul CPH
        ou « sans GE » selon l'inventaire Snowflake ; valeurs absentes = n.d., jamais 0. Lot R2 (17/12/2026) : un site absent
        de Gestion des sites ET de l'inventaire Snowflake est mis en attente (BGE_0009), jamais chargé."""
        from datetime import date

        from fuel_tracking.models import FuelSiteInventory as INV
        from fuel_tracking.services import conso_comparison as CC
        from fuel_tracking.services import stock_import_pipeline as P
        from fuel_tracking.services import stock_initial_sources as S

        INV.objects.create(country="SN", data_id=7, site_id="SGE_0007", dg_count=0)          # Snowflake : pas de GE
        INV.objects.create(country="SN", data_id=8, site_id="AUT_0008", dg_count=0)          # hors fichier : reste exclu
        data = self._xlsx([[None, "Site ID", "NOM", "Type de GE", "Puissance GE (KVA)"],
                           [None, "BGE_0001", "SITE FICHIER", "SDMO - K22", 22],
                           [None, "SGE_0007", "SITE SANS GE SF", "SDMO - K33", 33],
                           [None, "BGE_0003", None, None, None],                                # type vide : site gardé
                           [None, "BGE_0009", "INCONNU", "SDMO - K22", 22]])                    # site inconnu : en attente
        from core.models import Site

        Site.objects.create(site_id="BGE_0001", name="SITE FICHIER")
        Site.objects.create(site_id="BGE_0003", name="")
        P.process_bytes(data, "Base_GE_VF6.xlsx", "BASE_GE", origin="UPLOAD")
        self.assertEqual(CC.base_ge_sites(), {"BGE_0001", "SGE_0007", "BGE_0003"})
        self.assertTrue({"BGE_0001", "SGE_0007", "BGE_0003"} <= CC.perimeter_sites("2026-10"))
        d = CC.build(date(2026, 10, 1), date(2026, 10, 31), {}, with_cph_quality=False)
        by = {r["site_id"]: r for r in d["rows"]}
        self.assertTrue({"BGE_0001", "SGE_0007", "BGE_0003"} <= set(by))
        self.assertNotIn("AUT_0008", by)
        r = by["BGE_0001"]
        self.assertEqual((r["site_name"], r["correspondance"]["utilise"], r["stock"]["variation_l"], r["stock"]["cause"]),
                         ("SITE FICHIER", True, None, "AUCUN_BILAN"))
        self.assertIsNone(by["BGE_0003"]["site_name"])
        rows = [by["BGE_0001"], by["SGE_0007"]]
        S.enrich(rows, fetch=False)                                                           # le bloc ESTIMATION ne plante pas
        self.assertIsNone(rows[0]["estimation_theorique"].get("conso_theorique_l"))

    def test_vf5_fabricant_column(self):
        """Base GE VF5 : onglet « Liste », « Fabricant GE » en colonne à part et « Type de GE » sans marque (« K22 »)."""
        from fuel_tracking.services import base_ge as BG
        from fuel_tracking.services import ge_info as G
        from fuel_tracking.services import stock_import_pipeline as P

        data = self._xlsx([[], [None, None, ";"], [None, None, 1],
                           [None, "Site ID", "NOM", "On-Grid / Off-Grid ", "Fabricant GE", "Type de GE", "Puissance\nGE\n(KVA)"],
                           [None, "DKR_0001", "SITE 1", "Off grid", "SDMO", "K22", 22],
                           [None, "DKR_0002", "SITE 2", "Off grid", None, "P33-3U", 33]])    # fabricant vide : jamais inventé
        b = P.process_bytes(data, "Base_GE_VF5.xlsx", "BASE_GE", origin="UPLOAD")
        self.assertNotIn(b.status, ("REJECTED", "FAILED"))
        base, f = BG.latest_types()
        self.assertEqual((base["DKR_0001"], base["DKR_0002"]), (("K22", 22), ("P33-3U", 33)))
        fab = BG.latest_fabricants()
        self.assertEqual(fab, {"DKR_0001": "SDMO"})
        sf = {"DKR_0001": [(1, ("Kohler", G.SRC_SF), ("J88K", G.SRC_SF))], "DKR_0002": [(1, ("CATERPILLAR", G.SRC_SF), (None, None))]}
        out = G.build(sf, {}, base, f, [], base_fab=fab)
        self.assertEqual((out["DKR_0001"]["fabricant_ge"], out["DKR_0001"]["type_ge"], out["DKR_0001"]["source_ge"]),
                         ("SDMO", "K22", "Fichier Base GE (Base_GE_VF5.xlsx)"))
        self.assertEqual((out["DKR_0002"]["fabricant_ge"], out["DKR_0002"]["type_ge"]), ("CATERPILLAR", "P33-3U"))   # source suivante

    def test_vf5_genset_db_tab_first(self):
        """Base GE VF5 : PRP et courbe du type lues dans l'onglet GENSET DB du fichier Base GE, avant la GENSET DB du Closing."""
        import io

        import openpyxl

        from fuel_tracking.services import base_ge as BG
        from fuel_tracking.services import ge_info as G
        from fuel_tracking.services import stock_import_pipeline as P

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Liste"
        for r in ([None, "Site ID", "NOM", "Fabricant GE", "Type de GE", "Puissance GE (KVA)"],
                  [None, "DKR_0001", "S1", "CATERPILLAR", "DE33E0", 33], [None, "DKR_0002", "S2", "SDMO", "K22", 22]):
            ws.append(r)
        g = wb.create_sheet("GENSET DB")
        for r in ([None, None, None, None, 1, 2, 3],
                  [None, "Manufacturer ", "Type", "Genset List", "Type de GE", None, "Voltage [V]", "No. of phases", "PRP [kVA]",
                   "PRP [kW]", "cosφ", "Conso 100%", "Conso 75%", "Conso 50%", "a", "b", "c"],
                  [None, None, None, None, None, None, None, None, None, None, None, 1, 0.75, 0.5],
                  [None, "Caterpillar", None, None, "DE33E0", 33, 400, 3, 30, 24, 0.8, 7.0, 5.2, 3.8, 0.8, 4.0, 2.2]):
            g.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        b = P.process_bytes(buf.getvalue(), "Base_GE_VF5.xlsx", "BASE_GE", origin="UPLOAD")
        self.assertNotIn(b.status, ("REJECTED", "FAILED"))
        bg, bc, bf, f = BG.latest_genset_db()
        self.assertEqual((bg["DE33E0"], bc["DE33E0"], f), ({30.0}, {(0.8, 4.0, 2.2)}, "Base_GE_VF5.xlsx"))
        closing_gdb = {"DE33E0": {33.0}, "K22": {20.0}}                       # GENSET DB du Closing de référence
        closing_crv = {"DE33E0": {(1.0, 4.0, 2.7)}, "K22": {(1.0, 2.0, 1.0)}}
        gdb, crv, src = G.with_base_genset_db(closing_gdb, closing_crv)
        sites = {"DKR_0001": {"type_ge": "DE33E0"}, "DKR_0002": {"type_ge": "K22"}}
        G.add_prp(sites, gdb, "Closing.xlsb", crv, src)
        s1, s2 = sites["DKR_0001"], sites["DKR_0002"]
        self.assertEqual((s1["prp_kva"], s1["courbes_cph"], s1["prp_source"]),
                         ([30.0], [(0.8, 4.0, 2.2)], "GENSET DB (Base_GE_VF5.xlsx)"))   # onglet du fichier Base GE prioritaire
        self.assertEqual((s2["prp_kva"], s2["courbes_cph"], s2["prp_source"]),
                         ([20.0], [(1.0, 2.0, 1.0)], "GENSET DB (Closing.xlsb)"))       # type absent de l'onglet : Closing

    def test_genset_db_lookup_by_type_or_brand_and_type(self):
        from fuel_tracking.services import ge_info as G

        gdb = G.parse_genset_db([["", "Manufacturer ", "Type", "Genset List", "Type de GE", "", "Voltage [V]", "No. of phases", "PRP [kVA]"],
                                 ["", "SDMO", "", "", "K22", 22, 400, 3, 20],
                                 ["", "FG Wilson", "", "", "P33-3", 33, 400, 3, 30]])
        sites = {"A": {"type_ge": "SDMO - K22"}, "B": {"type_ge": "SDMO--K22"}, "C": {"type_ge": "FG Wilson P33-3"},
                 "D": {"type_ge": "FG Wilson P33-3U"}, "E": {"type_ge": "K22"}}
        G.add_prp(sites, gdb, "Closing.xlsb")
        self.assertEqual([sites[k]["prp_kva"] for k in "ABCDE"], [[20.0], [20.0], [30.0], [30.0], [20.0]])   # P33-3U ≠ P33-3 : jamais approché ; PRP de la fiche constructeur FC-07 (25/11)


class BaseGeInventaireTests(BaseGeImportTests):
    """Bloc INVENTAIRE (demande du 16/12/2026, Base GE VF7) : les 20 colonnes du fichier sont lues à l'import ; elles passent
    devant Gestion des sites / Snowflake ; case vide → valeur d'avant ou None (jamais inventée)."""

    ENTETE = [None, "Site ID", "NOM", "Statut Facturation", "Batch opérationel", "Ville ", "Zone (Urbain / Rural)",
              "Type de site (Greenfield / Rooftop)", "Région O&M ", "Typologie réelle", "Typo simple", "Typologie facturée",
              "Typologie facturée standard", "Détails Typologie facturée standard", "Statut Site facturé avec ou sans GE",
              " Typology Cible Contractuel ", "Puissance contractuelle", "Indoor / Outdoor", "On-Grid / Off-Grid ", "Priorité",
              "Categorie", "Site class", "Type de GE"]

    def test_lecture_et_priorite(self):
        from fuel_tracking.services import base_ge as BG
        from fuel_tracking.services import stock_import_pipeline as P

        data = self._xlsx([[], [None, None, 1], self.ENTETE,
                           [None, "DKR_0001", "SITE 1", "Oui", "OG26", "DAKAR ", "Urban", "Greenfield", "DAKAR", "A_Ax_GG S3", "SECTEUR+GE",
                            "A_Ax_GG S3", "GG-WG", "Good Grid - With Genset", "Site facturé avec GE", "A_Ax_GG S3", 4000, "Outdoor",
                            "On grid", "P4", "A", "A", "SDMO - K22"],
                           [None, "DKR_0002", "SITE 2", None, None, None, None, None, None, None, None, None, None, None, None,
                            None, "#N/A", None, None, None, None, None, None]])
        P.process_bytes(data, "Base_GE_VF7.xlsx", "BASE_GE", origin="UPLOAD")
        inv, f = BG.latest_inventaire()
        self.assertEqual(f, "Base_GE_VF7.xlsx")
        self.assertEqual(set(inv["DKR_0001"]), set(BG.INVENTAIRE_FIELDS))
        self.assertEqual((inv["DKR_0001"]["ville"], inv["DKR_0001"]["puissance_contractuelle"], inv["DKR_0001"]["typologie_cible"],
                          inv["DKR_0001"]["on_grid"], inv["DKR_0001"]["batch_operationnel"]), ("DAKAR", 4000, "A_Ax_GG S3", "On grid", "OG26"))
        self.assertIsNone(inv["DKR_0002"]["puissance_contractuelle"])   # erreur Excel → vide, jamais 0

    def test_fusion(self):
        from fuel_tracking.services.base_ge import INVENTAIRE_FIELDS
        from fuel_tracking.services.stock_initial_sources import fusion_inventaire

        inv = {"region": "THIES", "indoor_outdoor": "Indoor", "on_grid": "ON GRID", "typologie_cible": "X", "typologie_facturee": "Y"}
        out = fusion_inventaire(dict(inv), {"region": "DAKAR", "indoor_outdoor": None, "ville": "DAKAR"}, "VF7.xlsx", INVENTAIRE_FIELDS)
        self.assertEqual((out["region"], out["indoor_outdoor"], out["ville"], out["priorite"]), ("DAKAR", "Indoor", "DAKAR", None))
        self.assertEqual((out["sources"], out["base_ge_fichier"]), ({"region": "Fichier Base GE"}, "VF7.xlsx"))
        out = fusion_inventaire(dict(inv), {}, "VF7.xlsx", INVENTAIRE_FIELDS)   # site absent du fichier : rien ne change
        self.assertEqual((out["region"], out["ville"], out["sources"], out["base_ge_fichier"]), ("THIES", None, None, None))

    def test_ancien_fichier_sans_colonnes(self):
        from fuel_tracking.services import base_ge as BG
        from fuel_tracking.services import stock_import_pipeline as P

        P.process_bytes(self._xlsx([[None, "Site ID", "NOM", "Type de GE"], [None, "DKR_0001", "S1", "SDMO - K22"]]), "Base GE.xlsx",
                        "BASE_GE", origin="UPLOAD")
        self.assertEqual(BG.latest_inventaire(), ({}, "Base GE.xlsx"))


class BaseGeUploadApiTests(BaseGeImportTests):
    """API : la Base GE s'importe par /stock/imports/ (type BASE_GE) ; envoyée par erreur comme Closing → refus clair."""

    def setUp(self):
        super().setUp()
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient

        u = get_user_model().objects.create_superuser("admin_bge", "a@example.com", "x", role="admin")             if "role" in [f.name for f in get_user_model()._meta.fields] else get_user_model().objects.create_superuser("admin_bge", "a@example.com", "x")
        self.api = APIClient()
        self.api.force_authenticate(u)
        self.data = self._xlsx([[None, "Site ID", "NOM", "Type de GE", "Puissance GE (KVA)"], [None, "DKR_0001", "S1", "SDMO - K22", 22]])

    def test_upload_as_base_ge(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        r = self.api.post("/api/fuel-tracking/stock/imports/", {"file": SimpleUploadedFile("Base GE.xlsx", self.data), "source_type": "BASE_GE"}, format="multipart")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.json()["source_type"], r.json()["rows_total"]), ("BASE_GE", 1))

    def test_base_ge_sent_as_closing_is_refused(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        r = self.api.post("/api/fuel-tracking/configuration/closing/", {"file": SimpleUploadedFile("Base GE.xlsx", self.data), "mois": "2026-10"}, format="multipart")
        self.assertEqual(r.status_code, 400)
        self.assertIn("Base GE", r.json()["detail"])

    def test_import_and_priority(self):
        pass

    def test_genset_db_lookup_by_type_or_brand_and_type(self):
        pass


class BaseGeBrandTests(MvpBase):
    """Fabricant GE lu dans le libellé « Type de GE » du fichier Base GE (pas de colonne fabricant) ; jamais déduit."""

    def test_split_label(self):
        from fuel_tracking.services.base_ge import known_brands, split_label

        labels = ["SDMO - K22", "CATERPILLAR - DE33E0", "FG Wilson P33-3U", "PRAMAC | GDW50", "SDMO--J66", "PA50", "OLYMPIAN--GEP33-3"]
        brands = known_brands(labels, ["FG Wilson", "Perkins"])
        self.assertEqual([split_label(x, brands) for x in labels],
                         [("SDMO", "K22"), ("CATERPILLAR", "DE33E0"), ("FG Wilson", "P33-3U"), ("PRAMAC", "GDW50"), ("SDMO", "J66"),
                          (None, "PA50"), ("OLYMPIAN", "GEP33-3")])
        self.assertEqual(split_label("SDMOX22", brands), (None, "SDMOX22"))   # « SDMO » collé au modèle : pas une marque séparée

    def test_brand_from_base_ge_first(self):
        from fuel_tracking.services import ge_info as G

        base = {"S_1": ("FG Wilson P33-3U", 33), "S_2": ("PA50", 50)}
        sf = {"S_1": [(1, ("CATERPILLAR", G.SRC_SF), ("P33-3", G.SRC_SF))], "S_2": [(1, ("Kohler", G.SRC_SF), (None, None))]}
        out = G.build(sf, {}, base, "Base GE.xlsx", ["FG Wilson"])
        self.assertEqual((out["S_1"]["fabricant_ge"], out["S_1"]["type_ge"], out["S_1"]["source_ge"]),
                         ("FG Wilson", "FG Wilson P33-3U", "Fichier Base GE (Base GE.xlsx)"))
        self.assertEqual((out["S_2"]["fabricant_ge"], out["S_2"]["source_ge"]),                       # pas de marque dans « PA50 »
                         ("Kohler", f"Fabricant : {G.SRC_SF} · Type : Fichier Base GE (Base GE.xlsx)"))


class DuplicateAcrossTypesTests(BaseGeImportTests):
    """Même fichier : un lot en échec, rejeté ou d'un autre type ne bloque jamais un nouvel import ; un lot réussi du même type, si."""

    def test_failed_closing_does_not_block_base_ge(self):
        from fuel_tracking.models import FuelImportBatch as B
        from fuel_tracking.services import stock_import_pipeline as P

        data = self._xlsx([[None, "Site ID", "NOM", "Type de GE"], [None, "DKR_0001", "S1", "SDMO - K22"]])
        first = P.process_bytes(data, "Base GE.xlsx", "CLOSING", origin="UPLOAD")      # envoyé par erreur comme Closing
        B.objects.filter(pk=first.pk).update(status=B.Status.FAILED)                   # « Échec technique » (cas prod lot #268)
        b = P.process_bytes(data, "Base GE.xlsx", "BASE_GE", origin="UPLOAD")
        self.assertIsNone(b.duplicate_of_id)
        self.assertEqual(b.rows_total, 1)
        again = P.process_bytes(data, "Base GE.xlsx", "BASE_GE", origin="UPLOAD")      # même fichier, même type, déjà importé
        self.assertEqual((again.status, again.duplicate_of_id), ("REJECTED", b.pk))

    def test_import_and_priority(self):
        pass

    def test_genset_db_lookup_by_type_or_brand_and_type(self):
        pass


class BaseGeLiveTests(BaseGeImportTests):
    """Dès l'import du fichier Base GE, fabricant et type apparaissent dans le Suivi Conso (sans attendre une relecture)."""

    def test_new_import_visible_immediately(self):
        from django.core.cache import cache

        from fuel_tracking.services import ge_info as G
        from fuel_tracking.services import stock_import_pipeline as P

        cache.set(G.CACHE_KEY, {"raw": {"sf": {}, "enoc": {}, "gdb": {"K22": {20.0}, "K33": {30.0}}, "gdb_meta": {"fichier": "Closing.xlsb"}},
                                "lu_le": "2026-11-19T10:00:00+00:00"})
        P.process_bytes(self._xlsx([[None, "Site ID", "NOM", "Type de GE"], [None, "DKR_0001", "S1", "SDMO - K22"]]), "Base GE v1.xlsx", "BASE_GE", origin="UPLOAD")
        self.assertEqual(G.sites_info(["DKR_0001"])["DKR_0001"]["type_ge"], "SDMO - K22")
        P.process_bytes(self._xlsx([[None, "Site ID", "NOM", "Type de GE"], [None, "DKR_0001", "S1", "SDMO - K33"]]), "Base GE v2.xlsx", "BASE_GE", origin="UPLOAD")
        x = G.sites_info(["DKR_0001"])["DKR_0001"]
        self.assertEqual((x["fabricant_ge"], x["type_ge"], x["prp_kva"], x["prp_kw"]), ("SDMO", "SDMO - K33", [30.0], [24.0]))   # dernier fichier

    def test_import_and_priority(self):
        pass

    def test_genset_db_lookup_by_type_or_brand_and_type(self):
        pass


class RuntimeFmsTests(MvpBase):
    """Temps de marche GE sur la plage du fichier (lendemain de la date initiale → date finale) depuis les faits Snowflake."""

    def test_dg_on_and_rectifier_sums(self):
        from datetime import date, timedelta

        from fuel_tracking.models import FuelSiteDailyFacts as F, FuelSiteInventory as INV
        from fuel_tracking.services import stock_initial_sources as S

        INV.objects.create(country="Senegal", data_id=1, site_id="OFF_1", grid_supply="OFF GRID", dg_count=1)
        INV.objects.create(country="Senegal", data_id=2, site_id="ON_1", grid_supply="ON GRID", dg_count=1)
        d0 = date(2026, 9, 30)
        for sid, did in (("OFF_1", 1), ("ON_1", 2)):
            for k, (dg, act) in enumerate([(5, 60), (30, 12), (2.5, 24), (None, None)]):   # 30 h : hors bornes, écarté
                F.objects.create(country="Senegal", data_id=did, site_id=sid, date=d0 + timedelta(days=k), dg_on_runtime_h=dg,
                                 rectifier_slots=288 if act is not None else None, rectifier_active_slots=act)
        rows = [{"site_id": sid, "stock": {"date_initial": "2026-09-30", "date_final": "2026-10-03"}} for sid in ("OFF_1", "ON_1")]
        lines = {sid: {"ini": {"periode": ["2026-09-30", "2026-10-03"]}, "fin": {"periode": ["2026-09-30", "2026-10-03"]}} for sid in ("OFF_1", "ON_1")}
        out = S._fms_runtimes(rows, lines)
        # jour initial (30/09, 5 h) exclu ; 01/10 : 30 h écarté ; 02/10 : 2,5 h ; 03/10 : absent
        self.assertEqual((out["OFF_1"]["dg_on"], out["OFF_1"]["dg_on_jours"], out["OFF_1"]["jours"]), (2.5, 1, 3))
        self.assertEqual((out["OFF_1"]["rect"], out["OFF_1"]["rect_jours"]), (3.0, 2))              # (12 + 24) × 5 min
        # règle équipe data : tous les sites (réseau compris) ; disponibilité = créneaux reçus ÷ (288 × 3 jours)
        self.assertEqual((out["ON_1"]["rect"], out["ON_1"]["rect_off_grid"]), (3.0, False))
        self.assertEqual((out["OFF_1"]["rect_off_grid"], out["OFF_1"]["rect_dispo_pct"]), (True, round(100 * 576 / 864, 1)))
        self.assertIsNone(out["OFF_1"]["rect_motif"])
        # temps retenu : heures redresseur seulement hors réseau
        for sid, attendu in (("OFF_1", (3.0, "Alarme day_rectifier_on FMS")), ("ON_1", (None, None))):
            e = {"tm_rectifier_h": out[sid]["rect"], "tm_rectifier_off_grid": out[sid]["rect_off_grid"]}
            self.assertEqual(S._first_of((e["tm_rectifier_h"] if e["tm_rectifier_off_grid"] is True else None,
                                          "Alarme day_rectifier_on FMS")), attendu)



class RuntimeTableTests(OutputAppFuelImportTests):
    """Temps de marche (relevé de terrain du fichier, Index Compteur FMS) dans le tableau."""

    _rows = StockInitialSourcesTests._rows

    def test_import_and_october_balance(self):
        pass

    def test_strict_rule_rejects_readings_after_boundary(self):
        pass

    def test_sites_without_genset_excluded_from_health(self):
        pass

    def test_files_give_stocks_only_movements_from_enoc(self):
        pass

    def test_terrain_and_index_runtimes_in_table(self):
        from unittest import mock

        from fuel_tracking.models import FuelStockBalance as B
        from fuel_tracking.services import stock_initial_sources as S

        rows = self._rows()
        b = B.objects.get(pk=rows[0]["stock"]["bilan_id"])
        for dd in (b.stock_initial_detail, b.stock_final_detail):
            o = Obs.objects.get(pk=dd["observation_id"])
            o.source_context = {**o.source_context, "temps_marche_terrain_h": 999.0,   # colonne de résultat du fichier : ignorée
                                "compteur_terrain_initial_h": 1000.0, "compteur_terrain_final_h": 1120.5}
            o.save(update_fields=["source_context"])
        di, df = date(2026, 9, 30), date.fromisoformat(o.source_context["periode"][1])
        with mock.patch.object(S, "_guard_readings", return_value=({}, None)),                 mock.patch.object(S, "_snowflake_points", return_value=({("DKR_0001", di): {"index_h": 1000.0}, ("DKR_0001", df): {"index_h": 1130.25}}, None)):
            S.enrich(rows)
        e = rows[0]["estimation_theorique"]
        self.assertEqual((e["tm_terrain_h"], e["tm_index_fms_h"]), (120.5, 130.25))
        # compteur contrôleur (décision du Fuel Manager du 08/12/2026) : index panel GE final − initial, jamais une somme partielle
        self.assertEqual((e["tm_controleur_h"], e["tm_controleur_visibilite_pct"]), (130.25, 100.0))
        self.assertEqual((e["tm_controleur_index_initial_h"], e["tm_controleur_index_final_h"]), (1000.0, 1130.25))
        rows = self._rows()
        with mock.patch.object(S, "_guard_readings", return_value=({}, None)), \
                mock.patch.object(S, "_snowflake_points", return_value=({("DKR_0001", df): {"index_h": 1130.25}}, None)):
            S.enrich(rows)
        e = rows[0]["estimation_theorique"]
        self.assertIsNone(e["tm_controleur_h"])                                                 # index initial absent : n.d.
        self.assertIn("index compteur panel GE initial absent", e["tm_controleur_motif"])


class TotalsRowTests(MvpBase):
    """Ligne de totaux : somme sur tous les sites du filtre ; « n.d. » non compté (jamais 0) ; puissances de plusieurs GE additionnées."""

    def test_totals(self):
        from unittest import mock

        from fuel_tracking.services import stock_initial_sources as S

        def fake_enrich(rows, fetch=True, seuil=None, **_seuils):
            vals = [(100.0, [20.0, 30.0], 5.5), (None, None, None), (250.5, [30.0], 2.0)]
            for r, (t, kva, h) in zip(rows, vals):
                r["stock_initial_sources"] = {"terrain_l": t}
                r["estimation_theorique"] = {"prp_kva": kva, "tm_terrain_h": h, "type_ge": "K22" if t else None,
                                             "p_ge_kw": Decimal("2.5") if t else None, "tm_source": "FMS" if h else None}
            return None

        rows = [{"site_id": f"S_{i}", "stock": {}} for i in range(3)]
        with mock.patch.object(S, "enrich", side_effect=fake_enrich) as en:
            t = S.totals(rows)
        en.assert_called_once()
        self.assertFalse(en.call_args.kwargs.get("fetch", True))           # jamais d'appel Snowflake / ENOC pour les totaux
        self.assertEqual(t["stock_initial_sources"]["terrain_l"], {"total": 350.5, "sites": 2})
        self.assertEqual(t["estimation_theorique"]["prp_kva"], {"total": 80.0, "sites": 2, "moyenne": 40.0})      # une puissance se lit en moyenne
        self.assertEqual(t["estimation_theorique"]["tm_terrain_h"], {"total": 7.5, "sites": 2})
        self.assertEqual(t["ravitaillement"]["eydon_l"], {"total": None, "sites": 0})
        self.assertEqual(t["estimation_theorique"]["type_ge"], {"total": 2, "sites": 2, "comptage": True})   # sites avec un type
        self.assertEqual(t["estimation_theorique"]["p_ge_kw"], {"total": 5.0, "sites": 2, "moyenne": 2.5})          # médianes Decimal comptées
        self.assertEqual(t["estimation_theorique"]["tm_source"], {"total": 2, "sites": 2, "comptage": True})
        self.assertEqual(t["estimation_theorique"]["fabricant_ge"], {"total": 0, "sites": 0, "comptage": True})
        self.assertNotIn("stock_initial_sources", rows[0])                      # lignes affichées non modifiées


class RuntimeSourceTests(MvpBase):
    """Source de donnée Temps de marche GE : Index Compteur FMS → relevé de terrain → day_dg_on → day_rectifier_on (ordre Ops)."""

    def test_order(self):
        from fuel_tracking.services.stock_initial_sources import _first_of

        def src(index=None, terrain=None, dg_on=None, rect=None):
            return _first_of((index, "FMS"), (terrain, "relevé de terrain"), (dg_on, "Alarme day_dg_on FMS"), (rect, "Alarme day_rectifier_on FMS"))

        self.assertEqual(src(index=326.1, terrain=300, dg_on=4.3, rect=8.5), (326.1, "FMS"))
        self.assertEqual(src(terrain=0.0, dg_on=4.3, rect=8.5), (0.0, "relevé de terrain"))          # 0 h est une vraie valeur
        self.assertEqual(src(dg_on=4.3, rect=8.5), (4.3, "Alarme day_dg_on FMS"))
        self.assertEqual(src(rect=8.5), (8.5, "Alarme day_rectifier_on FMS"))
        self.assertEqual(src(), (None, None))


class RuntimeCounterDiffTests(MvpBase):
    """Temps de marche = relevé final − relevé initial ; impossible (négatif, > 24 h / jour, relevé manquant) → n.d. + raison."""

    def _run(self, ci, cf, jours=30):
        from datetime import date, timedelta
        from unittest import mock

        from fuel_tracking.services import stock_initial_sources as S

        d0 = date(2026, 9, 30)
        r = {"site_id": "S_1", "stock": {"bilan_id": None, "date_initial": d0.isoformat(), "date_final": (d0 + timedelta(days=jours)).isoformat()}}
        line = {"periode": [d0.isoformat(), (d0 + timedelta(days=jours)).isoformat()], "compteur_terrain_initial_h": ci, "compteur_terrain_final_h": cf}
        with mock.patch.object(S, "_file_line_values", return_value={"S_1": {"ini": line, "fin": line}}),                 mock.patch.object(S, "_guard_readings", return_value=({}, None)), mock.patch.object(S, "_snowflake_points", return_value=({}, None)),                 mock.patch.object(S, "ravitaillement"):
            S.enrich([r])
        e = r["estimation_theorique"]
        return e["tm_terrain_h"], e["tm_terrain_motif"]

    def test_rules(self):
        self.assertEqual(self._run(744.44, 1448.52, 35), (704.08, None))              # KLD_0203 : 704,08 h (fichier : 740,08)
        self.assertIsNone(self._run(500, 400)[0])
        self.assertIn("inférieur", self._run(500, 400)[1])
        self.assertIn("incohérent", self._run(0, 14494, 35)[1])
        self.assertIn("absent", self._run(None, 400)[1])
        self.assertEqual(self._run(None, None), (None, None))


class PowerMediansTests(MvpBase):
    """Puissances médianes mesurées (redresseur, générateur, Grid) sur la plage du fichier, depuis les faits journaliers."""

    def test_medians(self):
        from datetime import date, timedelta

        from fuel_tracking.models import FuelSiteDailyFacts as F
        from fuel_tracking.services import stock_initial_sources as S

        d0 = date(2026, 9, 30)
        # (P_DC kW, AC kW, Day DG On h, production GE kWh)
        days = [(4.0, 24.0, 10, 47.5), (5.0, 26.0, 8, 30), (6.0, None, 0, 0), (None, 0, 2, 50)]
        for k, (pdc, ac, h, kwh) in enumerate(days):
            F.objects.create(country="Senegal", data_id=1, site_id="OUT_1", date=d0 + timedelta(days=k + 1), p_dc_day_kw=pdc,
                             ac_active_power_avg_w=ac, dg_on_runtime_h=h, dg_production_kwh=kwh)
        F.objects.create(country="Senegal", data_id=1, site_id="OUT_1", date=d0, p_dc_day_kw=99, ac_active_power_avg_w=99,
                         dg_on_runtime_h=1, dg_production_kwh=99)   # jour initial exclu
        rows = [{"site_id": "OUT_1", "stock": {"date_initial": "2026-09-30", "date_final": "2026-10-04"}}]
        lines = {"OUT_1": {"ini": {"periode": ["2026-09-30", "2026-10-04"]}, "fin": {"periode": ["2026-09-30", "2026-10-04"]}}}
        out = S._power_medians(rows, lines, {}, {"OUT_1": 22.0})["OUT_1"]
        # Redresseur : plus de faits rect_power_* → indisponible (l'ancienne médiane des P_DC journalières n'est plus utilisée)
        self.assertEqual((out["p_rect_kw"], out["p_rect_source"]), (None, "PUISSANCE_REDRESSEUR_INDISPONIBLE"))
        self.assertEqual((out["p_grid_kw"], out["p_grid_jours"]), (25.0, 2))   # AC_METER déjà en kW ; 0 non compté
        # GE : kWh ÷ h des jours de marche ; 25 kW > 105 % × 22 kVA × 0,8 écarté ; jour à 0 h ignoré
        self.assertEqual((out["p_ge_kw"], out["p_ge_jours"]), (4.25, 2))
        # min / max : mêmes valeurs que la médiane (jour écarté au-delà du plafond non compté)
        self.assertEqual((out["p_ge_min_kw"], out["p_ge_max_kw"]), (3.75, 4.75))
        # Grid (03/12/2026) : moyenne des min / max journaliers des relevés AC ; jours synchronisés avant → n.d. + raison
        self.assertEqual((out["p_grid_min_kw"], out["p_grid_max_kw"]), (None, None))
        self.assertIn("compteur AC", out["p_grid_min_max_motif"])
        self.assertEqual((out["p_rect_min_kw"], out["p_rect_max_kw"]), (None, None))
        sans_kva = S._power_medians(rows, lines, {}, {})["OUT_1"]
        self.assertEqual((sans_kva["p_ge_kw"], sans_kva["p_ge_jours"]), (4.75, 3))
        self.assertEqual((sans_kva["p_ge_min_kw"], sans_kva["p_ge_max_kw"]), (3.75, 25.0))
        F.objects.create(country="Senegal", data_id=2, site_id="ARR_1", date=date(2026, 10, 2), dg_on_runtime_h=0, dg_production_kwh=0)
        arr = S._power_medians([{**rows[0], "site_id": "ARR_1"}], {"ARR_1": lines["OUT_1"]}, {}, {})["ARR_1"]
        self.assertIsNone(arr["p_ge_kw"])
        self.assertEqual((arr["p_ge_min_kw"], arr["p_ge_max_kw"], arr["p_grid_min_kw"]), (None, None, None))   # jamais 0
        self.assertIn("arrêt", arr["p_ge_motif"])
        vide = S._power_medians([{**rows[0], "site_id": "VID_1"}], {"VID_1": lines["OUT_1"]}, {}, {})["VID_1"]
        self.assertIn("aucune donnée GENSET_REPORT", vide["p_ge_motif"])
        self.assertEqual((vide["p_load_dc_kw"], vide["p_batt_kw"]), (None, None))
        self.assertIn("AVERAGE_LOAD", vide["p_load_dc_motif"])
        self.assertEqual(vide["p_batt_source"], "BATTERY_CHARGE_TELEMETRY_UNAVAILABLE")

    def test_puissance_redresseur_regle_data(self):
        """Règle équipe data : médiane des jours qualifiés (≥ 50 % de 288) → sinon médiane période → sinon indisponible."""
        from fuel_tracking.services import stock_initial_sources as S

        self.assertAlmostEqual(4435.8 / (94.26 / 100) / 1000, 4.706, places=3)   # exemple du calcul validé
        jour = lambda pts, med, vals=None: {"rect_power_points": pts, "rect_power_median_kw": med, "rect_power_values_kw": vals}
        # 2 jours qualifiés (204 et 160 pts ≥ 144) + 1 non qualifié (ignoré quand des jours qualifiés existent)
        r = S._rect_power([jour(204, 4.985), jour(160, 5.2), jour(20, 9.0, [9.0] * 20)], 3)
        self.assertEqual((r["p_rect_kw"], r["p_rect_jours"], r["p_rect_source"], r["p_rect_motif"]), (5.09, 2, "RECTIFIER_MEDIAN_DAY", None))
        self.assertEqual((r["p_rect_median_day_kw"], r["p_rect_median_period_kw"], r["p_rect_dispo_pct"]), (5.093, None, 44.4))
        # jours synchronisés avant le 03/12/2026 (sans min / max journaliers) : n.d. + raison, jamais l'ancien min / max en silence
        self.assertEqual((r["p_rect_min_kw"], r["p_rect_max_kw"], r["p_rect_pct_min"]), (None, None, None))
        self.assertIn("relancer la synchronisation", r["p_rect_min_max_motif"])
        # Aucun jour qualifié : médiane de toutes les mesures valides de la période ; min / max = moyenne des min / max de chaque jour
        r = S._rect_power([jour(100, 3.0, [2.0, 3.0, 4.0]), jour(50, 6.0, [5.0, 6.0])], 2)
        self.assertEqual((r["p_rect_kw"], r["p_rect_source"], r["p_rect_median_period_kw"]), (4.0, "RECTIFIER_MEDIAN_PERIOD", 4.0))
        self.assertIn("aucun jour ≥ 50 %", r["p_rect_motif"])
        self.assertEqual((r["p_rect_min_kw"], r["p_rect_max_kw"]), (3.5, 5.0))   # (2 + 5) / 2 et (4 + 6) / 2
        # Aucune mesure valide : null, jamais 0
        r = S._rect_power([jour(None, None), {}], 2)
        self.assertEqual((r["p_rect_kw"], r["p_rect_source"]), (None, "PUISSANCE_REDRESSEUR_INDISPONIBLE"))
        self.assertEqual((r["p_rect_min_kw"], r["p_rect_max_kw"]), (None, None))
        self.assertIn("aucune mesure redresseur valide", r["p_rect_motif"])

    def test_redresseur_moyenne_des_min_max_journaliers(self):
        """Décision du 03/12/2026 : min / max du redresseur = moyenne des min / max de chaque jour de la période du site ;
        % du temps = part des mesures de 5 min rattachées au min, à la médiane ou au max de leur jour."""
        from fuel_tracking.services import stock_initial_sources as S

        j = lambda med, mn, mx, n_min, n_max, pts=200: {"rect_power_points": pts, "rect_power_median_kw": med, "rect_power_values_kw": None,  # noqa: E731
                                                         "rect_power_min_kw": mn, "rect_power_max_kw": mx, "rect_power_n_min": n_min, "rect_power_n_max": n_max}
        r = S._rect_power([j(3.6, 3.0, 4.0, 20, 30), j(3.7, 3.2, 4.4, 10, 40)], 2)
        self.assertEqual((r["p_rect_min_kw"], r["p_rect_max_kw"]), (3.1, 4.2))                  # (3,0 + 3,2) / 2 ; (4,0 + 4,4) / 2
        self.assertEqual((r["p_rect_pct_min"], r["p_rect_pct_crete"], r["p_rect_pct_mediane"]), (7.5, 17.5, 75.0))   # 30 / 400 ; 70 / 400
        self.assertEqual((r["p_rect_min_moy_kw"], r["p_rect_crete_moy_kw"]), (3.1, 4.2))        # niveaux de la conso pondérée
        self.assertIsNone(r["p_rect_min_max_motif"])
        # resynchronisation partielle : moyenne sur les jours disponibles, signalée
        r = S._rect_power([j(3.6, 3.0, 4.0, 20, 30), j(3.7, None, None, None, None)], 2)
        self.assertEqual((r["p_rect_min_kw"], r["p_rect_max_kw"]), (3.0, 4.0))
        self.assertIn("1 jour(s) sur 2", r["p_rect_min_max_motif"])

    def test_grid_moyenne_des_min_max_journaliers(self):
        from fuel_tracking.services import stock_initial_sources as S

        j = lambda mn, mx, n_min, n_max, pts: {"ac_power_min_kw": mn, "ac_power_max_kw": mx, "ac_power_n_min": n_min, "ac_power_n_max": n_max,  # noqa: E731
                                               "ac_power_points": pts}
        r = S._minmax_jours("p_grid", [j(1.8, 2.8, 4, 6, 24), j(2.2, 3.0, 2, 2, 16)], "du compteur AC (Grid)", "ac_power_min_kw",
                            "ac_power_max_kw", "ac_power_n_min", "ac_power_n_max", "ac_power_points")
        self.assertEqual((r["p_grid_min_kw"], r["p_grid_max_kw"]), (2.0, 2.9))                   # (1,8 + 2,2) / 2 ; (2,8 + 3,0) / 2
        self.assertEqual((r["p_grid_pct_min"], r["p_grid_pct_crete"], r["p_grid_pct_mediane"]), (15.0, 20.0, 65.0))   # 6 / 40 ; 8 / 40
        self.assertGreater(r["p_grid_pct_min"], 0)                                                 # min mesuré → pourcentage

    def test_load_dc(self):
        """Load DC = médiane LOAD_W journaliers (W → kW), 0 non compté."""
        from datetime import date

        from fuel_tracking.models import FuelSiteDailyFacts as F
        from fuel_tracking.services import stock_initial_sources as S

        for d, lw in [(1, 2000), (2, 3000), (3, 0), (4, 2500), (5, None)]:
            F.objects.create(country="Senegal", data_id=3, site_id="BAT_1", date=date(2026, 10, d), load_dc_w=lw)
        F.objects.create(country="Senegal", data_id=3, site_id="BAT_1", date=date(2026, 9, 30), load_dc_w=99999)   # jour initial exclu
        rows = [{"site_id": "BAT_1", "stock": {"date_initial": "2026-09-30", "date_final": "2026-10-05"}}]
        lines = {"BAT_1": {"ini": {"periode": ["2026-09-30", "2026-10-05"]}, "fin": {"periode": ["2026-09-30", "2026-10-05"]}}}
        out = S._power_medians(rows, lines, {}, {})["BAT_1"]
        self.assertEqual((out["p_load_dc_kw"], out["p_load_dc_jours"], out["p_load_dc_motif"]), (2.5, 3, None))

    def test_recharge_batterie_regle_data(self):
        """Règle équipe data : I × V ÷ 1000 par pas 5 min ; jour qualifié ≥ 50 % de 288 pas reçus ; médiane jour → période ;
        aucune télémétrie / aucune charge → null avec la source, jamais 0 ; réserve si peu de pas en charge."""
        from fuel_tracking.services import stock_initial_sources as S

        self.assertAlmostEqual(13.00 * 54.01 / 1000, 0.702, places=3)   # exemple BKL_0188 de l'équipe data
        jour = lambda pts, pos, kw=None, i=None, v=None, vals=None: {
            "battery_telemetry_points": pts, "battery_charge_slots": pos, "battery_charge_median_kw": kw,
            "battery_charge_median_current_a": i, "battery_charge_median_voltage_v": v, "battery_charge_values_kw": vals}
        # 2 jours qualifiés avec charge (+ 1 qualifié sans charge, ignoré pour la médiane)
        r = S._batt_power([jour(281, 280, 0.702, 13.0, 54.01), jour(280, 200, 0.9, 16.0, 54.2), jour(288, 0)], 3)
        self.assertEqual((r["p_batt_kw"], r["p_batt_source"], r["p_batt_jours"], r["p_batt_pos"]), (0.801, "BATTERY_CHARGE_MEDIAN_DAY", 2, 480))
        self.assertEqual((r["p_batt_current_a"], r["p_batt_voltage_v"], r["p_batt_dispo_pct"], r["p_batt_reserve"]), (14.5, 54.105, 98.3, None))
        # Peu de pas positifs (BKL_0004 : 3 pas) : valeur affichée avec réserve
        r = S._batt_power([jour(284, 3, 0.483, 9.03, 53.14)], 1)
        self.assertEqual(r["p_batt_kw"], 0.483)
        self.assertIn("seulement 3 pas", r["p_batt_reserve"])
        # Télémétrie présente sans charge (BKL_0088) : null, jamais 0
        r = S._batt_power([jour(288, 0)], 1)
        self.assertEqual((r["p_batt_kw"], r["p_batt_source"]), (None, "NO_BATTERY_CHARGING_MEASURED"))
        # Aucune télémétrie (site sans mesure dans BATTERY_REPORT)
        r = S._batt_power([jour(None, None), {}], 2)
        self.assertEqual((r["p_batt_kw"], r["p_batt_source"]), (None, "BATTERY_CHARGE_TELEMETRY_UNAVAILABLE"))
        # Aucun jour qualifié avec charge : n.d. (règle prudente du 24/11/2026), jamais une médiane de jours peu couverts
        r = S._batt_power([jour(100, 3, 0.5), jour(60, 2, 2.0)], 2)
        self.assertEqual((r["p_batt_kw"], r["p_batt_source"], r["p_batt_median_period_kw"]), (None, "BATTERY_CHARGE_POWER_UNAVAILABLE", None))
        self.assertIn("2 jour(s) en charge sous ce seuil", r["p_batt_motif"])
        # Jour qualifié en charge mais puissance NULL dans BATTERY_REPORT (597 cas en octobre) : n.d., jamais 0
        r = S._batt_power([jour(288, 40, None)], 1)
        self.assertEqual((r["p_batt_kw"], r["p_batt_source"]), (None, "BATTERY_CHARGE_POWER_UNAVAILABLE"))


class TheoreticalConsoTests(SimpleTestCase):
    """Bloc ESTIMATION : puissance retenue, taux de charge, CPH = a·x² + b·x + c, conso théorique, conso fuel sensor."""

    def base(self, **kw):
        e = {"p_ge_kw": None, "p_rect_kw": None, "p_load_dc_kw": None, "p_batt_kw": None, "prp_kw": [16.0],
             "courbes_cph": [(0.5, 3.2, 1.3)], "tm_retenu_h": 100.0, "type_ge": "K22"}
        e.update(kw)
        return e

    def test_max_ge_redresseur(self):
        from fuel_tracking.services.stock_initial_sources import theoretical_conso

        r = theoretical_conso(self.base(p_ge_kw=6.0, p_rect_kw=8.0))
        self.assertEqual((r["p_retenue_kw"], r["p_retenue_source"]), (8.0, "PUISSANCE_MEDIANE_REDRESSEUR"))
        self.assertEqual(r["taux_charge"], 0.5)
        self.assertAlmostEqual(r["cph_l_h"], 0.5 * 0.25 + 3.2 * 0.5 + 1.3, places=3)   # 3,025 L/h
        self.assertAlmostEqual(r["conso_theorique_l"], 302.5, places=2)
        self.assertFalse(r["cph_extrapolation"])
        r = theoretical_conso(self.base(p_ge_kw=9.0, p_rect_kw=None))
        self.assertEqual(r["p_retenue_source"], "PUISSANCE_MEDIANE_GE")

    def test_repli_load_dc_batterie(self):
        from fuel_tracking.services.stock_initial_sources import theoretical_conso

        r = theoretical_conso(self.base(p_load_dc_kw=3.0, p_batt_kw=1.0))
        self.assertEqual((r["p_retenue_kw"], r["p_retenue_source"], r["p_retenue_reserve"]), (4.0, "LOAD_DC_PLUS_RECHARGE_BATTERIE", False))
        self.assertTrue(r["cph_extrapolation"])   # 25 % de charge
        r = theoretical_conso(self.base(p_load_dc_kw=3.0))
        self.assertEqual((r["p_retenue_kw"], r["p_retenue_source"], r["p_retenue_reserve"]), (3.0, "LOAD_DC_SEUL", True))
        r = theoretical_conso(self.base())
        self.assertEqual((r["p_retenue_kw"], r["conso_theorique_l"]), (None, None))
        self.assertIn("aucune puissance", r["p_retenue_motif"])

    def test_repli_grid_en_dernier(self):
        from fuel_tracking.services.stock_initial_sources import theoretical_conso

        r = theoretical_conso(self.base(p_grid_kw=5.48))                    # GE, redresseur, load DC n.d.
        self.assertEqual((r["p_retenue_kw"], r["p_retenue_source"]), (5.48, "PUISSANCE_GRID_MEDIANE"))
        self.assertIn("Grid", r["p_retenue_motif"])
        self.assertIsNotNone(r["taux_charge"])
        r = theoretical_conso(self.base(p_load_dc_kw=3.0, p_grid_kw=5.48))  # load DC présent : Grid ignoré
        self.assertEqual(r["p_retenue_source"], "LOAD_DC_SEUL")
        r = theoretical_conso(self.base(p_ge_kw=9.0, p_grid_kw=20.0))       # GE présent : Grid ignoré même plus grand
        self.assertEqual(r["p_retenue_source"], "PUISSANCE_MEDIANE_GE")
        r = theoretical_conso(self.base(p_grid_kw=0.0))                      # 0 kW n'est pas une puissance mesurée
        self.assertIsNone(r["p_retenue_kw"])

    def test_cph_min_median_max_selon_source_retenue(self):
        """Décision du 05/12/2026 : CPH aux puissances min / médiane / max de la source de la puissance retenue."""
        from fuel_tracking.services.stock_initial_sources import theoretical_conso

        cph = lambda x: round(0.5 * x * x + 3.2 * x + 1.3, 3)  # noqa: E731
        # redresseur retenu (8 > 6) : CPH aux puissances REDRESSEUR, jamais GE
        r = theoretical_conso(self.base(p_ge_kw=6.0, p_ge_min_kw=1.0, p_ge_max_kw=15.0,
                                        p_rect_kw=8.0, p_rect_min_kw=4.0, p_rect_max_kw=12.0))
        self.assertEqual((r["cph_min_p_kw"], r["cph_median_p_kw"], r["cph_max_p_kw"]), (4.0, 8.0, 12.0))
        self.assertEqual((r["cph_min_l_h"], r["cph_median_l_h"], r["cph_max_l_h"]), (cph(0.25), cph(0.5), cph(0.75)))
        self.assertEqual(r["cph_median_l_h"], r["cph_l_h"])                                 # médiane = CPH théorique
        self.assertTrue(r["cph_min_extrapolation"])                                         # 25 % de charge
        # Load DC + recharge batterie : la recharge s'ajoute aux niveaux min / max
        r = theoretical_conso(self.base(p_load_dc_kw=3.0, p_batt_kw=1.0, p_load_dc_min_kw=2.0, p_load_dc_max_kw=5.0))
        self.assertEqual((r["cph_min_p_kw"], r["cph_median_p_kw"], r["cph_max_p_kw"]), (3.0, 4.0, 6.0))
        # max au-delà de 105 % de la PRP : n.d. avec la raison ; min absent : n.d.
        r = theoretical_conso(self.base(p_ge_kw=9.0, p_ge_max_kw=20.0))
        self.assertIsNone(r["cph_max_l_h"])
        self.assertIn("105 %", r["cph_max_motif"])
        self.assertIsNone(r["cph_min_l_h"])
        self.assertIn("puissance minimale n.d.", r["cph_min_motif"])
        # pas de puissance retenue : les trois n.d., jamais 0
        r = theoretical_conso(self.base())
        self.assertEqual((r["cph_min_l_h"], r["cph_median_l_h"], r["cph_max_l_h"]), (None, None, None))
        self.assertTrue(r["cph_max_motif"])

    def test_formule_closing_recharge_batterie(self):
        """Décision du 05/12/2026 : sans puissance GE / redresseur ni recharge batterie Snowflake, GE en marche → formule du
        Closing (DM10). Valeurs du Closing de septembre : KDG_2714 (PRP 30 kVA, Load DC 7 000 W, Load AC 0, 3 460 Ah) →
        recharge 16 069,74 W, puissance GE 24 kW ; DKR_0262 (60 kVA, 4 150 W, 800 Ah) → recharge min(…, 800 × 0,19 × 56,4)."""
        from fuel_tracking.services.stock_initial_sources import SEL_SRC_FORMULE_CLOSING, puissance_ge_formule_closing, theoretical_conso

        kw, batt, motif = puissance_ge_formule_closing(7.0, 0.0, 30.0, 3460.0)
        self.assertEqual((kw, batt, motif), (24.0, 16.07, None))
        kw, batt, _ = puissance_ge_formule_closing(4.15, 0.0, 60.0, 800.0)
        self.assertEqual(batt, round(800 * 0.19 * 56.4 / 1000, 2))                                   # plafond batterie
        self.assertEqual(kw, round((4150 * 1.05 * 1.025 / 0.95 + 800 * 0.19 * 56.4) / 1000, 2))
        self.assertIn("capacité batterie", puissance_ge_formule_closing(7.0, None, 30.0, None)[2])
        # dans la chaîne : GE 30 kVA → PRP 24 kW ; puissance retenue 24 kW, taux de charge 100 %
        base = self.base(p_load_dc_kw=7.0, prp_kva=[30.0], prp_kw=[24.0], batterie_ah=3460.0, load_ac_closing_w=0.0)
        r = theoretical_conso(base)
        self.assertEqual((r["p_retenue_kw"], r["p_retenue_source"], r["taux_charge"]), (24.0, SEL_SRC_FORMULE_CLOSING, 1.0))
        self.assertIn("formule du Closing", r["p_retenue_motif"])
        # recharge batterie Snowflake présente : règle inchangée (Load DC + recharge)
        self.assertEqual(theoretical_conso({**base, "p_batt_kw": 1.0})["p_retenue_source"], "LOAD_DC_PLUS_RECHARGE_BATTERIE")
        # GE sans temps de marche ou capacité batterie absente : Load DC seul, avec la raison
        r = theoretical_conso({**base, "tm_retenu_h": 0})
        self.assertEqual(r["p_retenue_source"], "LOAD_DC_SEUL")
        r = theoretical_conso({**base, "batterie_ah": None})
        self.assertEqual(r["p_retenue_source"], "LOAD_DC_SEUL")
        self.assertIn("formule du Closing impossible", r["p_retenue_motif"])
        # puissance GE ou redresseur mesurée : jamais la formule
        self.assertEqual(theoretical_conso({**base, "p_rect_kw": 5.0})["p_retenue_source"], "PUISSANCE_MEDIANE_REDRESSEUR")

    def test_cas_non_calculables(self):
        from fuel_tracking.services.stock_initial_sources import theoretical_conso

        r = theoretical_conso(self.base(p_ge_kw=20.0))                      # 125 % de la PRP
        self.assertEqual((r["taux_charge"], r["conso_theorique_l"]), (None, None))
        r = theoretical_conso(self.base(p_ge_kw=8.0, prp_kw=None, courbes_cph=None))
        self.assertEqual(r["taux_charge"], None)
        r = theoretical_conso(self.base(p_ge_kw=8.0, prp_kw=[16.0, 20.0], courbes_cph=[None, None]))
        self.assertIn("plusieurs GE", r["taux_charge_motif"])
        r = theoretical_conso(self.base(p_ge_kw=8.0, courbes_cph=[None]))
        self.assertEqual((r["taux_charge"], r["cph_l_h"], r["conso_theorique_l"]), (0.5, None, None))
        r = theoretical_conso(self.base(p_ge_kw=8.0, tm_retenu_h=None))
        self.assertEqual((r["cph_l_h"] is not None, r["conso_theorique_l"]), (True, None))

    def test_estimation_retenue_cph_seule(self):
        """Règle Ops : conso retenue = conso théorique CPH, jamais la conso fuel sensor à sa place ; 0 reste 0."""
        from fuel_tracking.services.stock_initial_sources import RETENUE_SRC_CPH, retained_estimation, theoretical_conso

        e = self.base(p_ge_kw=8.0, p_rect_kw=None, conso_fuel_sensor_l=250.0)
        e.update(theoretical_conso(e))
        r = retained_estimation(e)
        self.assertEqual((r["conso_retenue_l"], r["conso_retenue_source"], r["conso_retenue_motif"]),
                         (e["conso_theorique_l"], RETENUE_SRC_CPH, None))
        e = self.base(p_ge_kw=8.0, tm_retenu_h=None, conso_fuel_sensor_l=250.0)   # CPH n.d., capteur présent
        e.update(theoretical_conso(e))
        r = retained_estimation(e)
        self.assertEqual((r["conso_retenue_l"], r["conso_retenue_source"]), (None, None))
        self.assertEqual(r["conso_retenue_motif"], "Temps de marche GE retenu n.d.")
        e = self.base(p_ge_kw=8.0, tm_retenu_h=0.0)                               # GE à l'arrêt : 0 L, pas n.d.
        e.update(theoretical_conso(e))
        self.assertEqual(retained_estimation(e)["conso_retenue_l"], 0.0)

    def test_diagnostic_maillon_bloquant(self):
        """diagnose_conso_theorique : premier maillon bloquant, dans l'ordre du calcul."""
        from fuel_tracking.management.commands.diagnose_conso_theorique import STEPS, blocking_step
        from fuel_tracking.services.stock_initial_sources import theoretical_conso

        def step(**kw):
            e = self.base(**kw)
            e.update(theoretical_conso(e))
            return blocking_step(e)

        self.assertIsNone(step(p_ge_kw=8.0))
        self.assertEqual(step(), STEPS[0])
        self.assertEqual(step(p_ge_kw=8.0, prp_kw=None, courbes_cph=None), STEPS[1])
        self.assertEqual(step(p_ge_kw=8.0, prp_kw=[16.0, 20.0], courbes_cph=[None, None]), STEPS[2])
        self.assertEqual(step(p_ge_kw=20.0), STEPS[3])
        self.assertEqual(step(p_ge_kw=8.0, courbes_cph=[None]), STEPS[4])
        self.assertEqual(step(p_ge_kw=8.0, tm_retenu_h=None), STEPS[6])

    def test_conso_fuel_sensor(self):
        """Par le niveau de cuve : niveau initial − niveau final + remplissages (hausse ≥ 50 L) ; cas réels d'octobre 2026."""
        from datetime import date, timedelta
        from decimal import Decimal

        from fuel_tracking.services.stock_initial_sources import _fuel_sensor_conso

        def serie(d0, vals):
            return {d0 + timedelta(days=i): (Decimal(str(v)) if v is not None else None) for i, v in enumerate(vals)}

        # BKL_0675 (01/10 → 29/10) : baisse régulière, remontée de 3 L = bruit, aucun drapeau Snowflake
        d0 = date(2026, 10, 1)
        bkl = [579.8348, 579.8348, 579.8348, 547.2746, 547.2746, 515.3513, 515.3513, 504.8556, 504.8556, 487.5278, 450.4887,
               450.4887, 427.7459, 430.9693, 427.7459, 427.7459, 402.2722, 402.2722, 380.4495, 380.4495, 350.0567, 350.0567,
               350.0567, 326.4293, 326.4293, 300.1512, 300.1512, 291.5471, 291.5471]
        r = _fuel_sensor_conso(serie(d0, bkl), d0, date(2026, 10, 29))
        self.assertEqual((r["conso_fuel_sensor_l"], r["conso_fuel_sensor_remplissages"], r["conso_fuel_sensor_reserve"]),
                         (288.29, 0, False))
        # DBL_1166 (24/10 → 28/10) : +4 L = bruit
        d0 = date(2026, 10, 24)
        r = _fuel_sensor_conso(serie(d0, [1144.6696, 1046.361, 1046.361, 1050.5852, 1054.8143]), d0, date(2026, 10, 28))
        self.assertEqual(r["conso_fuel_sensor_l"], 89.86)
        # DBL_2463 : remplissage de +980 L vu par le capteur — compté
        d0 = date(2026, 10, 12)
        r = _fuel_sensor_conso(serie(d0, [131.5, 126.4377, 126.4377, 1106.5809, 1123.6732, 1119.3936]), d0, date(2026, 10, 17))
        self.assertEqual((r["conso_fuel_sensor_remplissages"], r["conso_fuel_sensor_remplissages_l"]), (1, 980.14))
        self.assertEqual(r["conso_fuel_sensor_l"], round(131.5 - 1119.3936 + 980.1432, 2))
        # jour sans niveau entre les deux : valeur gardée, réserve
        d0 = date(2026, 10, 1)
        r = _fuel_sensor_conso(serie(d0, [500, None, 480, 470]), d0, date(2026, 10, 4))
        self.assertEqual((r["conso_fuel_sensor_l"], r["conso_fuel_sensor_reserve"]), (30.0, True))
        self.assertIn("1 jour(s) sur 3 sans niveau FMS", r["conso_fuel_sensor_motif"])
        # niveau absent au relevé final : n.d., jamais 0
        r = _fuel_sensor_conso(serie(d0, [500, 490, 480, None]), d0, date(2026, 10, 4))
        self.assertIsNone(r["conso_fuel_sensor_l"])
        self.assertIn("au relevé final", r["conso_fuel_sensor_motif"])
        self.assertIsNone(_fuel_sensor_conso({}, d0, date(2026, 10, 4))["conso_fuel_sensor_l"])


class DonneesFixesMoisSansFichierTests(TestCase):
    """09/12/2026 : novembre et après (aucun fichier de clôture), les données FIXES lues dans le fichier de clôture (type de GE,
    capacité batterie, load AC, target) sont celles du dernier fichier importé (octobre) ; jamais les valeurs de période."""

    def _obs(self, jour, periode, **ctx):
        Obs.objects.create(site_id="DKR_0001", tank_id="SITE", source_type="CLOSING", source_event_id=f"CL:{jour}",
                           observation_datetime=timezone.make_aware(datetime.combine(jour, time())), level_raw="300 L", level_value=300,
                           level_unit="L", level_liters=300, validation_status="VALIDATED",
                           source_context={"type": "closing_periode", "periode": periode, "stock_initial_l": 500, "stock_final_l": 300,
                                           "vole_l": 12, **ctx})

    def _row(self, debut):
        return {"site_id": "DKR_0001", "periode": {"debut": debut}, "stock": {"date_initial": "2026-10-31", "date_final": "2026-11-30"}}

    def test_novembre_reprend_les_donnees_fixes_d_octobre(self):
        from fuel_tracking.services import stock_initial_sources as S

        self._obs(date(2026, 9, 30), ["2026-08-31", "2026-09-30"], type_ge="J200", batterie_ah=100, target_mensuel_l=111)
        self._obs(date(2026, 10, 31), ["2026-09-30", "2026-10-31"], fabricant_ge="SDMO", type_ge="J220K", batterie_ah=200,
                  load_ac_closing_w=1500, target_mensuel_l=222)
        with override_settings(FUEL_APP_STOCK_START="2026-11-01"):
            lines = S._file_line_values([self._row("2026-11-01")])
        x = lines["DKR_0001"]
        self.assertEqual((x["ini"], x["fin"]), ({}, {}))                      # aucune valeur de période (stock, dates, pertes)
        fx = x["fixe"]
        self.assertEqual((fx["type_ge"], fx["batterie_ah"], fx["load_ac_closing_w"], fx["target_mensuel_l"], fx["periode_ge"]),
                         ("J220K", 200, 1500, 222, ["2026-09-30", "2026-10-31"]))
        self.assertNotIn("vole_l", fx)
        self.assertNotIn("stock_final_l", fx)
        fab, typ, src = S.closing_genset_types(lines)["DKR_0001"]
        self.assertEqual((fab, typ), ("SDMO", "J220K"))
        self.assertIn("donnée fixe reprise", src)
        self.assertEqual(S.fixed_line(lines, "DKR_0001")["target_mensuel_l"], 222)
        # mois avec fichier de clôture (avant FUEL_APP_STOCK_START) : jamais de reprise d'un autre mois
        with override_settings(FUEL_APP_STOCK_START="2026-12-01"):
            self.assertNotIn("fixe", S._file_line_values([self._row("2026-11-01")])["DKR_0001"])


class SyncDailyFactsPerimeterTests(TestCase):
    """Synchro des faits journaliers : même périmètre que le tableau Suivi Conso (décision du 24/11/2026) — sites avec GE
    dans l'inventaire + sites avec stock dans les fichiers de clôture (DG_COUNT à 0 dans SITE_ESCO_CURRENT)."""

    def test_sites_avec_stock_fichier_synchronises_meme_sans_dg_count(self):
        from io import StringIO
        from unittest import mock

        from django.core.management import call_command

        inv = [{"data_id": 1, "site_id": "GE_1", "site_name": None, "grid_supply": None, "dg_count": 1},
               {"data_id": 2, "site_id": "Stock_2", "site_name": None, "grid_supply": None, "dg_count": 0},
               {"data_id": 3, "site_id": "RIEN_3", "site_name": None, "grid_supply": None, "dg_count": 0}]
        seen = []
        with mock.patch("fuel_tracking.services.fuel_daily_facts_snowflake.fetch_inventory", return_value=inv), \
                mock.patch("fuel_tracking.services.fuel_daily_facts_snowflake.fetch_daily_facts",
                           side_effect=lambda ids, *a, **k: seen.append(sorted(ids)) or []), \
                mock.patch("fuel_tracking.services.conso_comparison.fuel_stock_sites", return_value={"STOCK_2"}) as fs:
            out = StringIO()
            call_command("sync_fuel_daily_facts", start=date(2026, 9, 28), end=date(2026, 10, 2), country="Senegal", stdout=out)
        self.assertEqual(seen[0], [1, 2])   # GE_1 (DG_COUNT > 0) + Stock_2 (stock dans les fichiers) ; RIEN_3 exclu
        self.assertEqual(sorted(c.args[0] for c in fs.call_args_list), ["2026-09", "2026-10"])
        self.assertIn("1 avec GE dans l'inventaire + 1 avec stock", out.getvalue())

    def test_ecriture_idempotente_doublons_et_synchro_concurrente(self):
        """Ligne en double dans Snowflake, ou même jour écrit par une autre synchro pendant la lecture (2026-12-01,
        UniqueViolation uniq_fuel_daily_facts_key) : la synchro aboutit, une ligne par (pays, DATA_ID, jour)."""
        from io import StringIO
        from unittest import mock

        from django.core.management import call_command

        from fuel_tracking.models import FuelSiteDailyFacts as F

        inv = [{"data_id": 1, "site_id": "GE_1", "site_name": None, "grid_supply": None, "dg_count": 1}]
        d = date(2026, 10, 29)

        def facts(ids, *a, **k):
            # une autre synchro écrit le même jour pendant la lecture Snowflake (après le DELETE de cette fenêtre)
            F.objects.create(country="Senegal", data_id=1, site_id="GE_1", date=d, synced_at=timezone.now(), dg_on_runtime_h=1)
            return [{"data_id": 1, "date": d, "dg_on_runtime_h": 2}, {"data_id": 1, "date": d, "dg_on_runtime_h": 3}]

        with mock.patch("fuel_tracking.services.fuel_daily_facts_snowflake.fetch_inventory", return_value=inv), \
                mock.patch("fuel_tracking.services.fuel_daily_facts_snowflake.fetch_daily_facts", side_effect=facts), \
                mock.patch("fuel_tracking.services.conso_comparison.fuel_stock_sites", return_value=set()), \
                mock.patch("fuel_tracking.services.conso_comparison.base_ge_sites", return_value=set()), \
                mock.patch.object(type(F.objects.filter(pk=0)), "delete", lambda self: (0, {})):   # DELETE sans effet : ligne concurrente gardée
            out = StringIO()
            call_command("sync_fuel_daily_facts", start=d, end=d, country="Senegal", stdout=out)
        self.assertEqual(list(F.objects.values_list("data_id", "date", "dg_on_runtime_h")), [(1, d, 3)])
        self.assertIn("1 ligne(s) site/jour en double dans Snowflake", out.getvalue())

    def test_sites_du_fichier_base_ge_synchronises(self):
        from io import StringIO
        from unittest import mock

        from django.core.management import call_command

        inv = [{"data_id": 1, "site_id": "GE_1", "site_name": None, "grid_supply": None, "dg_count": 1},
               {"data_id": 4, "site_id": "BGE_4", "site_name": None, "grid_supply": None, "dg_count": 0},
               {"data_id": 3, "site_id": "RIEN_3", "site_name": None, "grid_supply": None, "dg_count": 0}]
        seen = []
        with mock.patch("fuel_tracking.services.fuel_daily_facts_snowflake.fetch_inventory", return_value=inv), \
                mock.patch("fuel_tracking.services.fuel_daily_facts_snowflake.fetch_daily_facts",
                           side_effect=lambda ids, *a, **k: seen.append(sorted(ids)) or []), \
                mock.patch("fuel_tracking.services.conso_comparison.fuel_stock_sites", return_value=set()), \
                mock.patch("fuel_tracking.services.conso_comparison.base_ge_sites", return_value={"BGE_4"}):
            out = StringIO()
            call_command("sync_fuel_daily_facts", start=date(2026, 10, 1), end=date(2026, 10, 2), country="Senegal", stdout=out)
        self.assertEqual(seen[0], [1, 4])   # GE_1 + BGE_4 (fichier Base GE, DG_COUNT 0) ; RIEN_3 exclu
        self.assertIn("1 avec GE dans l'inventaire + 0 avec stock dans les fichiers de clôture + 1 du fichier Base GE", out.getvalue())


class DailyRateTests(SimpleTestCase):
    """Conso journalière des bilans : jamais une division par presque 0 qui fait échouer le recalcul de TOUS les bilans
    (« numeric field overflow » au déploiement du 24/11/2026)."""

    def test_releves_trop_proches_ou_valeur_hors_colonne(self):
        from fuel_tracking.services.stock_period_balance import daily_rate

        from datetime import timezone as dt_tz

        t0 = datetime(2026, 10, 1, 8, 0, tzinfo=dt_tz.utc)
        self.assertEqual(daily_rate(Decimal("300"), t0, t0 + timedelta(days=30)), Decimal("10.000"))
        self.assertIsNone(daily_rate(Decimal("300"), t0, t0 + timedelta(microseconds=5)))   # ancien calcul : ≈ 5,2 × 10^12 L/jour
        self.assertIsNone(daily_rate(Decimal("300"), t0, t0 + timedelta(minutes=59)))
        self.assertIsNone(daily_rate(Decimal("300"), t0, t0))
        self.assertIsNone(daily_rate(Decimal("300"), t0 + timedelta(days=1), t0))           # relevé final avant l'initial
        self.assertIsNone(daily_rate(None, t0, t0 + timedelta(days=30)))
        self.assertEqual(daily_rate(Decimal("0"), t0, t0 + timedelta(days=2)), Decimal("0.000"))   # 0 reste 0
        self.assertIsNone(daily_rate(Decimal("1E13"), t0, t0 + timedelta(hours=2)))          # hors colonne : n.d.


class BackfillBatteryChargeTests(MvpBase):
    """Reprise de la recharge batterie (GOLD.BATTERY_REPORT, instructions équipe data) : lignes existantes seulement,
    NULL jamais transformé en 0, doublon contradictoire → NULL, Snowflake en lecture seule."""

    def test_complete_les_faits_existants(self):
        from io import StringIO
        from unittest import mock

        from django.core.management import call_command

        from fuel_tracking.models import FuelSiteDailyFacts as F, FuelSiteInventory as INV

        INV.objects.create(country="Senegal", data_id=7, site_id="DKR_0001", dg_count=1)
        for d in (1, 2, 3):
            F.objects.create(country="Senegal", data_id=7, site_id="DKR_0001", date=date(2026, 10, d), dse_runtime_h=Decimal("5"))
        sqls = []

        class Cur:
            def execute(self, sql, params):
                sqls.append(sql)

            def fetchall(self):
                return [(7, date(2026, 10, 1), 288, 288, 120, 120, 0.702, 0.702),      # en charge
                        (7, date(2026, 10, 2), 288, 288, 0, 0, None, None),            # télémétrie sans charge : NULL
                        (7, date(2026, 10, 3), 288, 288, 50, 50, 0.4, 0.9),            # doublon contradictoire : NULL
                        (7, date(2026, 10, 4), 280, 280, 90, 90, 0.5, 0.5)]            # pas de ligne de faits : signalé

        conn = mock.Mock()
        conn.cursor.return_value = Cur()
        out = StringIO()
        with mock.patch("fuel_tracking.services.fuel_daily_facts_snowflake._connect", return_value=conn):
            call_command("backfill_battery_charge", start=date(2026, 10, 1), end=date(2026, 10, 4), stdout=out)
        rows = {f.date.day: f for f in F.objects.filter(data_id=7)}
        self.assertEqual((rows[1].battery_telemetry_points, rows[1].battery_charge_slots, float(rows[1].battery_charge_median_kw)), (288, 120, 0.702))
        self.assertEqual((rows[2].battery_telemetry_points, rows[2].battery_charge_slots, rows[2].battery_charge_median_kw), (288, 0, None))
        self.assertIsNone(rows[3].battery_charge_median_kw)
        self.assertEqual(float(rows[1].dse_runtime_h), 5.0)   # aucune autre colonne touchée
        self.assertFalse(F.objects.filter(date=date(2026, 10, 4)).exists())
        self.assertIn("sync_fuel_daily_facts --start 2026-10-04", out.getvalue())
        self.assertTrue(all(s.lstrip().upper().startswith("SELECT") and "BATTERY_REPORT" in s for s in sqls))
        self.assertFalse(any("GFMS_METRICS" in s for s in sqls))
        # La période retient la médiane des jours qualifiés en charge
        from fuel_tracking.services import stock_initial_sources as S

        r = S._batt_power(list(F.objects.filter(data_id=7).values(*["battery_telemetry_points", "battery_charge_slots",
                          "battery_charge_median_kw", "battery_charge_median_current_a", "battery_charge_median_voltage_v"])), 3)
        self.assertEqual((r["p_batt_kw"], r["p_batt_source"]), (0.702, "BATTERY_CHARGE_MEDIAN_DAY"))


class GensetAliasTests(SimpleTestCase):
    """Correspondance explicite des types absents de GENSET DB (liste A validée le 24/11/2026) : PRP et courbe du type cible,
    correspondance affichée dans la source ; jamais de rapprochement hors table (P33-3U reste n.d.)."""

    def test_liste_a_et_tracabilite(self):
        from fuel_tracking.services import ge_info as G

        gdb = {"J66K": {60.0}, "SDMOJ66K": {60.0}, "J88": {88.0}, "P333": {30.0}, "FGWILSONP333": {30.0}}
        crv = {"J66K": {(0.1, 2.0, 1.0)}}
        sites = {"A": {"type_ge": "SDMO - J66"}, "B": {"type_ge": "SDMO--J88K"}, "C": {"type_ge": "FG Wilson P33-3U"},
                 "D": {"type_ge": "J66K"}}
        G.add_prp(sites, gdb, "Closing.xlsb", crv)
        self.assertEqual((sites["A"]["prp_kva"], sites["A"]["prp_kw"], sites["A"]["courbes_cph"]), ([60.0], [48.0], [(0.1, 2.0, 1.0)]))
        self.assertIn("correspondance de type validée : J66 → J66K", sites["A"]["prp_source"])
        self.assertEqual(sites["B"]["prp_kva"], [88.0])
        self.assertEqual(sites["C"]["prp_kva"], [30.0])                       # P33-3U : fiche constructeur FC-07 (25/11)
        self.assertNotIn("GENSET DB", sites["C"]["prp_source"])
        self.assertEqual(sites["D"]["prp_source"], "GENSET DB (Closing.xlsb)")  # trouvé tel quel : aucune correspondance


class DiagnosticOpsComparisonTests(SimpleTestCase):
    """diagnose_conso_theorique : écart avec Ops décomposé en litres par cause (lecture seule)."""

    def test_xlsx_tabs(self):
        """--xlsx : deux onglets, « Plus bas qu'Ops » trié par écart et « Sans puissance » (puissance retenue n.d.) ; n.d. reste vide."""
        import os
        import tempfile
        from decimal import Decimal

        import openpyxl

        from fuel_tracking.management.commands.diagnose_conso_theorique import STEPS, ops_cause, write_xlsx

        base = {"mois": "2026-10", "site_name": "S", "type_ge": "K22", "prp_kw": [16.0], "p_ge_kw": None}
        rows = [{**base, "site_id": "A", "conso_theorique_l": Decimal("100"), "ops_conso_theorique_l": 300.0},
                {**base, "site_id": "B", "conso_theorique_l": 50.0, "ops_conso_theorique_l": 500.0},
                {**base, "site_id": "C", "conso_theorique_l": None, "ops_conso_theorique_l": 80.0, "p_retenue_kw": None},
                {**base, "site_id": "D", "conso_theorique_l": 90.0, "ops_conso_theorique_l": None}]
        for d in rows:
            e = {"conso_theorique_l": d["conso_theorique_l"], "p_retenue_kw": d.get("p_retenue_kw")}
            o = d["ops_conso_theorique_l"]
            d.update(ecart_ops_l=(o - float(d["conso_theorique_l"] or 0)) if o is not None else None, cause_ecart_ops=ops_cause(e, o))
        self.assertEqual(rows[2]["cause_ecart_ops"], f"n.d. chez nous — {STEPS[0]}")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "diag.xlsx")
            self.assertEqual(write_xlsx(path, rows), (2, 1))
            wb = openpyxl.load_workbook(path)
            self.assertEqual(wb.sheetnames, ["Plus bas qu'Ops", "Sans puissance"])
            bas = list(wb["Plus bas qu'Ops"].iter_rows(values_only=True))
            h = bas[0]
            self.assertEqual([r[h.index("Site ID")] for r in bas[1:3]], ["B", "A"])          # écart 450 puis 200
            self.assertEqual(bas[3][h.index("Écart Ops − EnerTrack (L)")], 650)               # ligne Total
            self.assertEqual(bas[1][h.index("PRP (kW)")], "16")
            pw = list(wb["Sans puissance"].iter_rows(values_only=True))
            self.assertEqual(pw[1][pw[0].index("Site ID")], "C")
            self.assertIsNone(pw[1][pw[0].index("Puissance médiane GE (kW)")])                # n.d. : cellule vide, jamais 0

    def test_decomposition_ecart(self):
        from fuel_tracking.management.commands.diagnose_conso_theorique import STEPS, Command

        es = [({"site_id": "A"}, {"conso_theorique_l": 100.0, "cph_extrapolation": True}),     # plus bas : 300 − 100
              ({"site_id": "B"}, {"conso_theorique_l": None, "p_retenue_kw": 5.0, "taux_charge": None, "taux_charge_motif": "Puissance PRP (kW) n.d."}),
              ({"site_id": "C"}, {"conso_theorique_l": 0.0}),                                    # 0 L chez nous
              ({"site_id": "D"}, {"conso_theorique_l": 50.0})]                                   # pas de valeur Ops
        ops = {"A": {"l": 300.0}, "B": {"l": 200.0}, "C": {"l": 80.0}}
        out = []
        Command()._compare_ops(out.append, es, ops)
        txt = "\n".join(out)
        self.assertIn("Total EnerTrack :        150 L", txt)
        self.assertIn("Total Ops       :        580 L", txt)
        self.assertIn(f"200 L     1 site(s)  n.d. chez nous — {STEPS[1]}", txt)
        self.assertIn("200 L     1 site(s)  valeur plus basse que Ops", txt)
        self.assertIn("80 L     1 site(s)  0 L chez nous", txt)
        self.assertIn("-50 L        sites calculés chez nous sans valeur Ops", txt)
        self.assertIn("ratio médian EnerTrack ÷ Ops = 0.33", txt)



class ClosingGensetTypeTests(OutputAppFuelImportTests):
    """Décision du 24/11/2026 : type de GE = 1. Base GE ; 2. fichier de clôture du mois (ligne du site) ; 3. ENOC / Snowflake."""

    def output_bytes(self):
        from openpyxl import load_workbook
        import io

        wb = load_workbook(io.BytesIO(super().output_bytes()))
        ws = wb["Output"]
        ws.cell(row=2, column=ws.max_column + 1, value="Fabriquant GE")
        ws.cell(row=2, column=ws.max_column + 1, value="Type de GE")
        n = ws.max_column
        for r, (fab, typ) in zip(range(3, 7), (("SDMO", " K22 "), ("FG Wilson", "0"), ("SDMO", "J66K"), ("SDMO", "K33"))):
            ws.cell(row=r, column=n - 1, value=fab)
            ws.cell(row=r, column=n, value=typ)
        out = io.BytesIO()
        wb.save(out)
        return out.getvalue()

    def test_type_lu_sur_la_ligne_du_mois(self):
        from fuel_tracking.models import FuelStockObservation as Obs
        from fuel_tracking.services import stock_import_pipeline as P
        from fuel_tracking.services import stock_initial_sources as S

        P.process_bytes(self.output_bytes(), "Output App Fuel.xlsx", "CLOSING", origin="UPLOAD")
        ctx = {o.site_id: o.source_context for o in Obs.objects.filter(source_type="CLOSING")}
        self.assertEqual((ctx["DKR_0001"]["fabricant_ge"], ctx["DKR_0001"]["type_ge"]), ("SDMO", "K22"))
        self.assertIsNone(ctx["DKR_0002"]["type_ge"])                        # « 0 » n'est pas un type
        self.assertIsNone(ctx["DKR_0002"]["fabricant_ge"])                   # fabricant sans type : ignoré
        rows = [{"site_id": "DKR_0001", "stock": {"date_initial": "2026-09-30", "date_final": "2026-10-31"}},
                {"site_id": "DKR_0002", "stock": {"date_initial": "2026-10-02", "date_final": "2026-11-05"}}]
        got = S.closing_genset_types(S._file_line_values(rows))
        self.assertEqual(got, {"DKR_0001": ("SDMO", "K22", "Fichier de clôture (Output App Fuel, 2026-09-30 → 2026-10-31)")})
        other = [{"site_id": "DKR_0001", "stock": {"date_initial": "2026-08-31", "date_final": "2026-09-30"}}]
        self.assertEqual(S.closing_genset_types(S._file_line_values(other)), {})   # jamais la ligne d'un autre mois

    def test_ordre_des_sources(self):
        from fuel_tracking.services import ge_info as G
        from fuel_tracking.services.stock_file_analysis import _ge_labels

        self.assertEqual(_ge_labels([("SDMO", "J66K"), ("SDMO", "K22")]), {"fabricant_ge": "SDMO", "type_ge": "J66K / K22"})
        self.assertEqual(_ge_labels([("SDMO", "N/A"), (None, None)]), {"fabricant_ge": None, "type_ge": None})
        cl = {k: ("SDMO", "K22", "Fichier de clôture (Closing, 2026-08-31 → 2026-09-30)") for k in "ABCD"}
        out = G.build({"C": [(1, ("FG Wilson", G.SRC_SF), ("P33-3", G.SRC_SF))], "E": [(1, ("FG Wilson", G.SRC_SF), ("P33-3", G.SRC_SF))]},
                      {"B": [("PRAMAC", "GBW15")]}, {"A": ("SDMO - J66K", 60)}, "Base GE.xlsx", ["SDMO"], cl)
        self.assertEqual(out["A"]["type_ge"], "SDMO - J66K")                 # 1. Base GE
        self.assertEqual((out["B"]["type_ge"], out["C"]["type_ge"], out["D"]["type_ge"]), ("K22", "K22", "K22"))   # 2. clôture
        self.assertEqual(out["C"], {"fabricant_ge": "SDMO", "type_ge": "K22",
                                    "source_ge": "Fichier de clôture (Closing, 2026-08-31 → 2026-09-30)"})
        self.assertEqual(out["E"]["type_ge"], "P33-3")                       # 3. Snowflake si aucun fichier
        G.add_prp(out, {"K22": {22.0}}, "Closing.xlsb")
        self.assertEqual(out["D"]["prp_kw"], [17.6])
        got = G.sites_info(["dkr_0009"], {"DKR_0009": ("SDMO", "K22", "Fichier de clôture (Closing, 2026-08-31 → 2026-09-30)")})
        self.assertEqual(got["DKR_0009"]["type_ge"], "K22")                  # transmis jusqu'à l'affichage


class ClosingFallbackUnknownBaseTypeTests(SimpleTestCase):
    """Décision du 24/11/2026 : type Base GE inconnu de GENSET DB → type du fichier de clôture du mois s'il donne une PRP."""

    def test_repli_et_tracabilite(self):
        from fuel_tracking.services import ge_info as G
        from fuel_tracking.services.stock_file_analysis import ge_label

        self.assertIsNone(ge_label("Site avec cuve et sans GE"))             # mention, pas un type de GE
        gdb = {"P333": {30.0}, "K22": {22.0}, "J66K": {60.0}}
        base = {"A": ("FG Wilson P33-3X", 30), "B": ("J66K", 60), "C": ("SDMO - K33", 33), "D": ("SDMO - K33", 33)}
        src = "Fichier de clôture (Output App Fuel, 2026-09-30 → 2026-10-31)"
        closing = {"A": ("FG Wilson", "P33-3", src), "B": ("SDMO", "K22", src), "C": ("SDMO", "K44", src)}
        sites = G.build({}, {}, base, "Base GE.xlsx", ["SDMO", "FG Wilson"], closing)
        G.add_prp(sites, gdb, "Closing.xlsb")
        self.assertEqual(G.closing_if_base_unknown(sites, base, closing, gdb, "Closing.xlsb", None), 1)
        a = sites["A"]
        self.assertEqual((a["type_ge"], a["fabricant_ge"], a["prp_kw"], a["type_ge_base"]), ("P33-3", "FG Wilson", [24.0], "FG Wilson P33-3X"))
        self.assertEqual(a["source_ge"], src + " — type Base GE « FG Wilson P33-3X » : type « FG Wilson P33-3X » absent de GENSET DB")
        self.assertEqual((sites["B"]["type_ge"], sites["B"]["prp_kva"]), ("J66K", [60.0]))   # Base GE reconnu : conservé
        self.assertEqual((sites["C"]["type_ge"], sites["C"]["prp_kva"]), ("SDMO - K33", None))  # clôture pas mieux : Base GE
        self.assertEqual(sites["D"]["type_ge"], "SDMO - K33")                # pas de ligne de clôture : Base GE


class FichesConstructeurTests(SimpleTestCase):
    """Décision du 25/11/2026 : fiches constructeur validées = PRP et courbe des types absents de GENSET DB (jamais le T66K)."""

    def test_fiche_apres_genset_db(self):
        from fuel_tracking.services import ge_info as G

        gdb, crv = {"P333": {30.0}, "K22": {22.0}}, {"K22": {(1.0, 2.0, 3.0)}}
        sites = {"A": {"type_ge": "FG Wilson P33-3U"}, "B": {"type_ge": "OLYMPIAN - GEP18-4"}, "C": {"type_ge": "SDMO - T66K"},
                 "D": {"type_ge": "K22 / P33-3U"}, "E": {"type_ge": "SDMO - K33"}}
        G.add_prp(sites, gdb, "Closing.xlsb", crv)
        a = sites["A"]
        self.assertEqual((a["prp_kva"], a["prp_kw"], a["courbes_cph"]), ([30.0], [24.0], [(2.4, 2.6, 1.9)]))
        self.assertEqual(a["prp_source"], "fiche constructeur FC-07 (FG Wilson P33-3U, fiche FG Wilson du P33-3U)")
        self.assertEqual((sites["B"]["prp_kva"], sites["B"]["courbes_cph"]), ([16.5], [(1.6, 1.2, 1.6)]))
        self.assertIsNone(sites["C"]["prp_kva"])                             # T66K : équivalence provisoire, non reprise
        d = sites["D"]                                                       # deux GE : GENSET DB + fiche, les deux sources
        self.assertEqual(d["prp_kva"], [22.0, 30.0])
        self.assertEqual(d["prp_source"], "GENSET DB (Closing.xlsb) ; fiche constructeur FC-07 (FG Wilson P33-3U, fiche FG Wilson du P33-3U)")
        self.assertIsNone(sites["E"]["prp_kva"])
        self.assertIn("absent de GENSET DB", sites["E"]["prp_motif"])
        g = {"P333U": {33.0}}                                               # type présent dans GENSET DB : GENSET DB prime
        s2 = {"X": {"type_ge": "P33-3U"}}
        G.add_prp(s2, g, "Closing.xlsb")
        self.assertEqual((s2["X"]["prp_kva"], s2["X"]["prp_source"]), ([33.0], "GENSET DB (Closing.xlsb)"))


class TableKpisTests(SimpleTestCase):
    """Décision du 25/11/2026 : synthèse du mois = totaux du tableau Suivi Conso (aucune valeur lue dans un fichier)."""

    def test_synthese_depuis_le_tableau(self):
        from fuel_tracking.services.closing_kpis import table_kpis

        rav = lambda **k: {"source": "ENOC", **dict.fromkeys(("eydon_l", "carte_total_l", "ajout_l", "retrait_l", "vole_l", "fuite_l", "vole_retenu_l", "vidange_retenu_l"), 0.0), **k}  # noqa: E731
        rows = [
            {"stock_initial_sources": {"retenue_l": 1000.0, "date": "2026-09-30"}, "stock_final_sources": {"retenue_l": 400.0, "date": "2026-10-30"},
             "ravitaillement": rav(eydon_l=600.0, vole_retenu_l=50.0), "estimation_theorique": {"type_ge": "K22"}},          # conso 1 150 L / 30 j
            {"stock_initial_sources": {"retenue_l": 500.0, "date": "2026-10-01"}, "stock_final_sources": {"retenue_l": None},
             "ravitaillement": rav(ajout_l=100.0), "estimation_theorique": {"type_ge": None}},                         # incomplet
            {"stock_initial_sources": {"retenue_l": 200.0, "date": "2026-10-01"}, "stock_final_sources": {"retenue_l": 150.0, "date": "2026-10-11"},
             "ravitaillement": {"source": None}, "estimation_theorique": {"type_ge": "J66K"}},                      # ENOC non lu : incomplet
        ]
        k = table_kpis(rows, date(2026, 10, 1), date(2026, 10, 31))
        val = {x: k[x]["valeur"] for x in k}
        self.assertEqual((val["nb_sites"], val["nb_sites_ge"]), (3, 2))
        self.assertEqual((val["stock_initial_l"], val["stock_final_l"]), (1700.0, 550.0))   # = totaux des colonnes « retenue »
        self.assertEqual((val["livree_l"], val["autre_l"], val["perdue_l"]), (600.0, 100.0, 50.0))
        self.assertEqual(val["conso_releves_l"], 1150.0)                                    # seul le site complet
        self.assertAlmostEqual(val["conso_moyenne_jour_l"], 1150 / 30, places=3)
        self.assertEqual(val["check_l"], 650.0)                                             # 1700+600+100−550−1150−50 : sites incomplets
        self.assertIsNone(val["commande_mois_suivant_l"])                                   # aucune source : n.d., jamais 0
        self.assertIn("Tableau Suivi Conso", k["stock_initial_l"]["detail"]["source"])

    def test_tableau_finance_depuis_le_tableau(self):
        from fuel_tracking.services.closing_kpis import table_kpis

        rows = [{"ravitaillement": {"source": "ENOC", "eydon_l": 600.0, "carte_total_l": 100.0, "ajout_l": 50.0, "retrait_l": 20.0, "vole_retenu_l": 30.0,
                                    "vidange_retenu_l": 70.0},
                 "analyse_variation": {"delta_l": 120.0}, "analyse_mensuelle": {"estimation_mois_l": 1000.0, "equivalent_n1_l": 900.0},
                 "estimation_stock": {"stock_debut_mois_l": 800.0, "stock_fin_mois_l": 500.0}},
                {"ravitaillement": {"source": "ENOC"}, "analyse_variation": {"delta_l": -20.0}, "analyse_mensuelle": {"estimation_mois_l": 200.0, "equivalent_n1_l": None},
                 "estimation_stock": {"stock_debut_mois_l": None, "stock_fin_mois_l": 100.0}}]
        k = table_kpis(rows, date(2026, 10, 1), date(2026, 10, 31))
        val = {x: k[x]["valeur"] for x in k}
        self.assertEqual(val["nb_jours"], 31)
        self.assertEqual((val["ecart_theorique_l"], val["vol_probable_l"]), (70.0, 30.0))   # écart = Σ vidange / fuite / écart de stock
        self.assertEqual((val["estimation_conso_mois_l"], val["estimation_conso_prec_l"], val["savings_l"]), (1200.0, 900.0, -300.0))
        self.assertEqual((val["estimation_stock_fin_l"], val["estimation_stock_fin_prec_l"]), (600.0, 800.0))
        self.assertEqual(val["estimation_livraison_l"], 730.0)                                 # 600 + 100 + 50 − 20
        self.assertEqual(k["estimation_conso_mois_l"]["libelle"], "Estimation Conso Fuel OCTOBRE 2026 Sites ESCO (Litres)")
        self.assertEqual(k["estimation_conso_prec_l"]["libelle"], "Estimation Conso Fuel SEPTEMBRE 2026 Sites ESCO (Litres)")
        self.assertEqual(k["savings_l"]["libelle"], "Savings (Projeté sur 31 jours)")


class GeFiltersTests(SimpleTestCase):
    """Filtres de l'écran Suivi Conso : Fabriquant GE, Type de GE, Source de donnée GE (n.d. = « AUCUN »)."""

    def test_famille_de_source_et_filtres(self):
        from fuel_tracking.services import conso_comparison as C
        from fuel_tracking.services import ge_info as G

        self.assertEqual(G.source_family("Fichier Base GE (Base GE.xlsx)"), "Fichier Base GE")
        self.assertEqual(G.source_family("Fichier de clôture (Output App Fuel, 2026-09-30 → 2026-10-31)"), "Fichier de clôture")
        self.assertEqual(G.source_family("Fichier de clôture (Closing, a → b) — type Base GE « X » : absent"),
                         "Fichier de clôture (type Base GE non reconnu)")
        self.assertEqual(G.source_family("Fabricant : Snowflake (SITE_DG) · Type : ENOC (registre des GE)"), "ENOC (registre des GE)")
        self.assertIsNone(G.source_family(None))
        rows = [{"ge": {"fabricant": "SDMO", "type": "K22", "source": "Fichier Base GE"}},
                {"ge": {"fabricant": None, "type": "GEP 22-6", "source": "Fichier de clôture"}},
                {"ge": {"fabricant": None, "type": None, "source": None}}]
        f = lambda **p: C._filter(rows, {**{k: None for k in ("pays", "zone", "typologie", "typologie_energie", "statut_bilan",  # noqa: E731
                                                              "source_runtime", "source_puissance", "source_target", "site",
                                                              "correspondance", "statut_certification", "qualite")}, **p})
        self.assertEqual(len(f(fabricant_ge="AUCUN")), 2)
        self.assertEqual(f(type_ge="gep 22-6"), [rows[1]])
        self.assertEqual(f(source_ge="Fichier Base GE"), [rows[0]])


class ColumnFiltersTests(SimpleTestCase):
    """Filtres de colonnes « comme Excel » : valeur affichée → clé ; vides distincts de 0 ; valeurs selon les autres filtres."""

    def test_cles_filtres_et_valeurs(self):
        from fuel_tracking.services import conso_column_filters as CF

        self.assertEqual((CF.vkey(None), CF.vkey(0), CF.vkey(Decimal("1234.500")), CF.vkey([22.0, 30.0]), CF.vkey("  SDMO  K22 ")),
                         ("", "0", "1234.5", "22 / 30", "SDMO K22"))
        rows = [{"site_id": "A", "site_name": "a", "estimation_theorique": {"type_ge": "K22", "conso_theorique_l": 10.0}},
                {"site_id": "B", "site_name": "b", "estimation_theorique": {"type_ge": "K22", "conso_theorique_l": None}},
                {"site_id": "C", "site_name": "c", "estimation_theorique": {"type_ge": None, "conso_theorique_l": 0.0}}]
        idx = CF.index(rows)
        f = CF.parse('{"estimation_theorique.type_ge": ["K22"], "inconnue.x": ["1"]}')
        self.assertEqual(list(f), ["estimation_theorique.type_ge"])                      # colonne inconnue ignorée
        self.assertEqual([s for s in "ABC" if CF.keep(idx, f, s)], ["A", "B"])
        vals = CF.distinct(idx, f, "ABC", "estimation_theorique.conso_theorique_l")      # parmi les sites K22 seulement
        self.assertEqual(vals, [{"valeur": "10", "nb": 1}, {"valeur": "", "nb": 1}])     # (Vides) en dernier, 0 ≠ vide
        self.assertEqual(CF.distinct(idx, f, "ABC", "estimation_theorique.type_ge"),     # sa propre colonne : tous les choix
                         [{"valeur": "K22", "nb": 2}, {"valeur": "", "nb": 1}])
        self.assertEqual(CF.parse("pas du json"), {})

    def test_avec_ou_sans_ge(self):
        from fuel_tracking.services import conso_comparison as C

        rows = [{"ge": {"type": "K22"}}, {"ge": {"type": None}}]
        self.assertEqual(C._filter(rows, {"avec_ge": "oui"}), [rows[0]])
        self.assertEqual(C._filter(rows, {"avec_ge": "non"}), [rows[1]])


class ConsoPondereeTests(SimpleTestCase):
    """% du temps par niveau de puissance (crête / médiane / minimale, niveau le plus proche) et conso théorique pondérée."""

    def test_bandes_niveau_le_plus_proche(self):
        from fuel_tracking.services.stock_initial_sources import _bandes

        # min 5, médiane 10, max 14 : chaque valeur va au niveau le plus proche (égalité → médiane)
        r = _bandes("p_ge", [14, 13, 10, 10, 10, 11, 9, 10, 5, 7], 10.0)   # 14, 13 → crête ; 5, 7 → minimale ; le reste → médiane
        self.assertEqual((r["p_ge_pct_crete"], r["p_ge_pct_mediane"], r["p_ge_pct_min"]), (20.0, 60.0, 20.0))
        self.assertEqual((r["p_ge_crete_moy_kw"], r["p_ge_min_moy_kw"]), (13.5, 6.0))
        # BKL_0659 (redresseur 3,18 / 3,65 / 3,85) : min et max mesurés → pourcentage non nul (et plus 0 % / 100 % / 0 %)
        r = _bandes("p_rect", [3.18, 3.3, 3.6, 3.65, 3.7, 3.85], 3.65)
        self.assertGreater(r["p_rect_pct_min"], 0)
        self.assertGreater(r["p_rect_pct_crete"], 0)
        self.assertAlmostEqual(r["p_rect_pct_min"] + r["p_rect_pct_mediane"] + r["p_rect_pct_crete"], 100.0, places=1)
        # pondération par les heures de marche du jour (générateur)
        r = _bandes("p_ge", [14, 10, 5], 10.0, [1, 8, 1])
        self.assertEqual((r["p_ge_pct_crete"], r["p_ge_pct_mediane"], r["p_ge_pct_min"]), (10.0, 80.0, 10.0))
        # une seule valeur : 100 % médiane ; aucune valeur : n.d., jamais 0
        self.assertEqual(_bandes("p_grid", [2.0], 2.0)["p_grid_pct_mediane"], 100.0)
        self.assertIsNone(_bandes("p_grid", [], None)["p_grid_pct_crete"])

    def test_exemple_du_fuel_manager(self):
        """360 h de marche : 3 % à la crête (CPH 4 L/h), 90 % à la médiane (3 L/h), 7 % à la minimale (2 L/h) → 1 065,6 L."""
        from fuel_tracking.services.stock_initial_sources import theoretical_conso

        # courbe linéaire CPH = 10·x (a = 0, b = 10, c = 0) et PRP 10 kW : CPH (L/h) = P (kW) × 1
        e = {"p_ge_kw": 3.0, "p_rect_kw": None, "p_load_dc_kw": None, "p_batt_kw": None, "prp_kw": [10.0], "courbes_cph": [(0.0, 10.0, 0.0)],
             "tm_retenu_h": 360.0, "type_ge": "T", "p_ge_pct_crete": 3.0, "p_ge_pct_mediane": 90.0, "p_ge_pct_min": 7.0,
             "p_ge_crete_moy_kw": 4.0, "p_ge_min_moy_kw": 2.0}
        r = theoretical_conso(e)
        self.assertEqual(r["conso_theorique_l"], 1080.0)                       # conso théorique actuelle : CPH médian × 360 h, inchangée
        self.assertEqual(r["conso_ponderee_l"], 1065.6)                        # 43,2 + 972 + 50,4
        self.assertEqual([d["litres"] for d in r["conso_ponderee_detail"]], [43.2, 972.0, 50.4])
        self.assertEqual([d["heures"] for d in r["conso_ponderee_detail"]], [10.8, 324.0, 25.2])

    def test_raisons_quand_non_calculable(self):
        from fuel_tracking.services.stock_initial_sources import theoretical_conso

        base = {"p_ge_kw": 3.0, "prp_kw": [10.0], "courbes_cph": [(0.0, 10.0, 0.0)], "tm_retenu_h": 100.0, "type_ge": "T"}
        r = theoretical_conso(dict(base))
        self.assertIsNone(r["conso_ponderee_l"])
        self.assertIn("répartition du temps", r["conso_ponderee_motif"])
        r = theoretical_conso(dict(base, p_ge_pct_crete=10.0, p_ge_pct_mediane=90.0, p_ge_pct_min=0.0, p_ge_crete_moy_kw=11.0, p_ge_min_moy_kw=None))
        self.assertIsNone(r["conso_ponderee_l"])
        self.assertIn("105 % de la PRP", r["conso_ponderee_motif"])            # crête au-delà de la PRP : jamais plafonnée en silence
        r = theoretical_conso(dict(base, tm_retenu_h=0))
        self.assertEqual(r["conso_ponderee_l"], 0.0)                           # GE à l'arrêt


class StockVsTheoreticalTests(MvpBase):
    """Bloc « ANALYSE VARIATION DE STOCK Vs ESTIMATION THÉORIQUE » : règles du fichier Output App Fuel d'Ops (octobre 2026)."""

    @staticmethod
    def row(theo=1848.47, ini=1000.0, fin=400.0, src="ENOC", **rav):
        rv = {"source": src, **dict.fromkeys(("eydon_l", "carte_total_l", "ajout_l", "retrait_l", "vole_l", "fuite_l", "vole_retenu_l", "vidange_retenu_l"), 0.0), **rav}
        return {"site_id": "S_1", "stock_initial_sources": {"retenue_l": ini}, "stock_final_sources": {"retenue_l": fin},
                "ravitaillement": rv, "estimation_theorique": {"conso_retenue_l": theo, "conso_retenue_motif": None if theo is not None else "Puissance retenue n.d."}}

    def test_variation_delta_and_flag(self):
        from fuel_tracking.services.stock_initial_sources import stock_vs_theoretical as A

        a = A(self.row(theo=1000.0, eydon_l=600.0, carte_total_l=100.0, ajout_l=50.0, retrait_l=20.0, vole_retenu_l=10.0, vidange_retenu_l=5.0))
        self.assertEqual(a["variation_l"], 1000 + 600 + 100 + 50 - 20 - 10 - 5 - 400)   # 1 315 L
        self.assertEqual(a["delta_l"], 1000 - 1315)
        self.assertEqual(a["grande_difference"], "Oui")                                    # |−315| > 100

    def test_threshold_strictly_above_100(self):
        from fuel_tracking.services.stock_initial_sources import stock_vs_theoretical as A

        self.assertEqual(A(self.row(theo=700.0))["delta_l"], 100.0)                 # variation 600 L → DELTA 100 L
        self.assertEqual(A(self.row(theo=700.0))["grande_difference"], "Non")      # 100 L pile : pas au-dessus du seuil
        self.assertEqual(A(self.row(theo=700.5))["grande_difference"], "Oui")
        self.assertEqual(A(self.row(theo=499.0))["grande_difference"], "Oui")      # DELTA −101 : écart dans l'autre sens
        self.assertEqual(A(self.row(theo=550.0))["grande_difference"], "Non")

    def test_missing_values_stay_null(self):
        from fuel_tracking.services.stock_initial_sources import stock_vs_theoretical as A

        a = A(self.row(theo=None))
        self.assertEqual((a["conso_theorique_retenue_l"], a["delta_l"], a["grande_difference"]), (None, None, None))
        self.assertEqual(a["variation_l"], 600.0)                                          # la variation reste calculée
        self.assertIn("Puissance retenue n.d.", a["motif"])
        a = A(self.row(fin=None))
        self.assertEqual((a["variation_l"], a["delta_l"], a["grande_difference"]), (None, None, None))
        self.assertIn("stock final retenu n.d.", a["variation_motif"])
        a = A(self.row(src=None))
        self.assertIsNone(a["variation_l"])
        self.assertIn("ENOC", a["variation_motif"])
        a = A(self.row(theo=0.0, ini=0.0, fin=0.0))                                        # 0 reste 0
        self.assertEqual((a["variation_l"], a["delta_l"], a["grande_difference"]), (0.0, 0.0, "Non"))

    def test_negative_variation_kept(self):
        from fuel_tracking.services.stock_initial_sources import stock_vs_theoretical as A

        a = A(self.row(theo=50.0, ini=100.0, fin=300.0))
        self.assertEqual((a["variation_l"], a["delta_l"], a["grande_difference"]), (-200.0, 250.0, "Oui"))
        self.assertEqual(a["alerte"], "Variation négative")                               # alerte à part, prioritaire
        self.assertEqual(a["alerte_detail"], "Le stock a augmenté de 200 L de plus que les livraisons enregistrées : c'est impossible. "
                         "Une livraison ou un ajout manque dans ENOC, ou un relevé de stock (début ou fin) est faux. "
                         "À corriger avant de comparer avec la conso théorique.")
        self.assertEqual(A(self.row(theo=30.0, ini=100.0, fin=104.0))["alerte"], "Variation négative")   # même petite (−4 L)
        a = A(self.row(theo=None, ini=100.0, fin=270.0))                                  # sans conso théorique : alertée quand même
        self.assertEqual((a["alerte"], a["delta_l"]), ("Variation négative", None))

    def test_totals_count_oui(self):
        from unittest import mock

        from fuel_tracking.services import stock_initial_sources as S

        def fake_enrich(rows, fetch=True, seuil=None, **_seuils):
            for r, (v, d, g) in zip(rows, [(600.0, 150.0, "Oui"), (300.0, -20.0, "Non"), (None, None, None)]):
                r["analyse_variation"] = {"variation_l": v, "delta_l": d, "grande_difference": g, "conso_theorique_retenue_l": None}

        rows = [{"site_id": f"S_{i}", "stock": {}} for i in range(3)]
        with mock.patch.object(S, "enrich", side_effect=fake_enrich):
            t = S.totals(rows)
        self.assertEqual(t["analyse_variation"]["variation_l"], {"total": 900.0, "sites": 2})
        self.assertEqual(t["analyse_variation"]["delta_l"], {"total": 130.0, "sites": 2})
        self.assertEqual(t["analyse_variation"]["conso_theorique_retenue_l"], {"total": None, "sites": 0})
        self.assertEqual(t["analyse_variation"]["grande_difference"], {"total": 1, "sites": 2, "oui": True, "valeur": "Oui"})

    def test_filter_keys(self):
        from fuel_tracking.services import conso_column_filters as CF

        r = {"site_id": "S_1", "analyse_variation": {"grande_difference": "Oui", "delta_l": 150.25, "variation_l": None}}
        idx = CF.index([r])["S_1"]
        self.assertEqual((idx["analyse_variation.grande_difference"], idx["analyse_variation.delta_l"], idx["analyse_variation.variation_l"]),
                         ("Oui", "150.25", ""))


class AlerteAppFuelTests(MvpBase):
    """Alerte App Fuel : conforme si |variation − théorique| ≤ max(50 L ; 5 % × théorique) (process validation conso fuel)."""

    row = staticmethod(StockVsTheoreticalTests.row)

    def test_exemples_du_process(self):
        from fuel_tracking.services.stock_initial_sources import stock_vs_theoretical as A

        a = A(self.row(theo=620.0, ini=1000.0, fin=400.0))           # variation 600 L : écart 20 L, tolérance max(50 ; 31) = 50 L
        self.assertEqual((a["tolerance_l"], a["alerte"]), (50.0, "Conforme"))
        a = A(self.row(theo=620.0, ini=1300.0, fin=400.0))           # variation 900 L : écart 280 L pour 50 L tolérés
        self.assertEqual(a["alerte"], "En écart")
        self.assertIn("280 L > tolérance 50 L", a["alerte_motif"])
        self.assertEqual(a["alerte_detail"], "Le stock a baissé de 900 L alors que le GE aurait dû consommer 620 L : 280 L de trop "
                         "(tolérance 50 L). À vérifier sur site : vol, stock relevé faux ou mouvement mal saisi dans ENOC.")
        a = A(self.row(theo=620.0, ini=1000.0, fin=400.0))
        self.assertEqual(a["alerte_detail"], "Écart de 20 L entre le stock consommé (600 L) et la conso théorique du GE (620 L) : "
                         "dans la tolérance 50 L. Rien à faire.")

    def test_tolerance_5_pct_and_limits(self):
        from fuel_tracking.services.stock_initial_sources import stock_vs_theoretical as A

        a = A(self.row(theo=2000.0, ini=1500.0, fin=400.0))          # variation 1 100 L, écart 900 L, tolérance 100 L
        self.assertEqual((a["tolerance_l"], a["alerte"]), (100.0, "En écart"))
        self.assertIn("900 L de moins que prévu (tolérance 100 L = 5 % de la conso théorique)", a["alerte_detail"])
        self.assertIn("site qui fonctionne anormalement", a["alerte_detail"])
        self.assertEqual(A(self.row(theo=2000.0, ini=2500.0, fin=400.0))["alerte"], "Conforme")   # écart 100 L = tolérance
        self.assertEqual(A(self.row(theo=2000.0, ini=2501.0, fin=400.0))["alerte"], "En écart")   # écart 101 L
        self.assertEqual(A(self.row(theo=0.0, ini=50.0, fin=0.0))["alerte"], "Conforme")          # 0 L théorique : 50 L tolérés

    def test_nd_never_conforme(self):
        from fuel_tracking.services.stock_initial_sources import stock_vs_theoretical as A

        a = A(self.row(theo=None))
        self.assertEqual((a["alerte"], a["tolerance_l"]), (None, None))
        self.assertIn("Puissance retenue n.d.", a["alerte_motif"])
        a = A(self.row(fin=None))
        self.assertIsNone(a["alerte"])
        self.assertIn("stock final retenu n.d.", a["alerte_motif"])
        self.assertTrue(a["alerte_detail"].startswith("Calcul impossible : "))

    def test_seuil_choisi_a_l_ecran(self):
        from fuel_tracking.services import stock_initial_sources as S

        r = self.row(theo=2000.0, ini=2550.0, fin=400.0)              # variation 2 150 L : écart 150 L
        defaut = S.stock_vs_theoretical(r)
        self.assertEqual((defaut["seuil_code"], defaut["tolerance_l"], defaut["alerte"]), ("50_5", 100.0, "En écart"))
        self.assertEqual(defaut["tolerance_formule"], "max(50 L ; 5 % × 2 000 L) = 100 L")
        a = S.stock_vs_theoretical(r, "50_10")                       # max(50 ; 200) = 200 L : conforme
        self.assertEqual((a["tolerance_l"], a["alerte"]), (200.0, "Conforme"))
        self.assertIn("tolérance 200 L = 10 % de la conso théorique", a["alerte_detail"])
        a = S.stock_vs_theoretical(r, "100_0")                       # 100 L fixe
        self.assertEqual((a["tolerance_l"], a["alerte"], a["tolerance_formule"]), (100.0, "En écart", "100 L fixe = 100 L"))
        self.assertIn("150 L > tolérance 100 L (100 L fixe)", a["alerte_motif"])
        a = S.stock_vs_theoretical(self.row(theo=0.0, ini=50.0, fin=0.0), "0_5")   # 5 % de 0 L : aucune marge
        self.assertEqual((a["tolerance_l"], a["alerte"]), (0.0, "En écart"))
        self.assertEqual(S.stock_vs_theoretical(r, "abc")["seuil_code"], "50_5")   # code inconnu : règle du process
        opts = S.seuils_alerte_options("100_10")
        self.assertEqual((opts["code"], opts["defaut"]), ("100_10", "50_5"))
        self.assertIn({"code": "50_5", "libelle": S.SEUILS_ALERTE["50_5"]}, opts["options"])

    def test_totals_count_ecart(self):
        from unittest import mock

        from fuel_tracking.services import stock_initial_sources as S

        def fake_enrich(rows, fetch=True, seuil=None, **_seuils):
            for r, v in zip(rows, ["En écart", "Conforme", None, "En écart", "Variation négative"]):
                r["analyse_variation"] = {"alerte": v}

        rows = [{"site_id": f"S_{i}", "stock": {}} for i in range(5)]
        with mock.patch.object(S, "enrich", side_effect=fake_enrich):
            t = S.totals(rows)
        self.assertEqual(t["analyse_variation"]["alerte"], {"total": 2, "sites": 4, "oui": True, "valeur": "En écart",
                                                            "autres": {"Variation négative": 1}})


class MonthlyAnalysisTests(MvpBase):
    """ANALYSE ESTIMATION CONSOMMATION FUEL MENSUELLE Vs MOIS PRÉCÉDENT (formules Output App Fuel d'Ops, colonnes BX → CB)."""

    @staticmethod
    def row(var=620.0, debut="2026-10-01", fin="2026-10-31"):
        return {"site_id": "S_1", "stock": {}, "periode": {"debut": debut, "fin": fin},
                "analyse_variation": {"variation_l": var, "variation_motif": None if var is not None else "stock final retenu n.d."}}

    def test_formules_ops(self):
        from fuel_tracking.services import stock_initial_sources as S

        lines = {"S_1": {"fin": {"periode": ["2026-09-30", "2026-10-31"]},
                         "n1": {"periode": ["2026-08-30", "2026-10-01"], "conso_closing_l": 640.0, "fichier": "Closing sept"}}}
        a = S.monthly_analysis(self.row(), lines)
        self.assertEqual(a["nb_jours"], 31)                         # 31/10 − 30/09
        self.assertEqual(a["conso_moyenne_l_j"], 20.0)              # 620 ÷ 31
        self.assertEqual((a["mois_n_libelle"], a["jours_mois_n"]), ("OCTOBRE 2026", 31))
        self.assertEqual(a["estimation_mois_l"], 620.0)             # 20 × 31
        self.assertEqual((a["mois_n1_libelle"], a["jours_n1"]), ("SEPTEMBRE 2026", 32))
        self.assertEqual(a["equivalent_n1_l"], 620.0)               # 640 ÷ 32 × 31
        self.assertEqual(a["delta_l"], 0.0)
        self.assertEqual((a["alerte"], a["seuil_alerte_l"]), ("Conforme", 50.0))      # C10 : max(50 L ; 5 %) par défaut

    def test_alerte_app_fuel_seuil_200(self):
        """Consigne du fichier Output App Fuel (colonne CB) : vert si −200 < Delta < 200 L, rouge si ≥ 200 L ou ≤ −200 L."""
        from fuel_tracking.services import stock_initial_sources as S

        al = lambda d: S.monthly_alert(d, 1000.0, 1000.0 - d, "OCTOBRE 2026", "SEPTEMBRE 2026")[0]  # noqa: E731
        self.assertEqual([al(x) for x in (0.0, 199.99, -199.99, 200.0, -200.0, 1688.48, -993.69)],
                         ["Conforme", "Conforme", "Conforme", "En écart", "En écart", "En écart", "En écart"])
        _, motif, detail = S.monthly_alert(250.0, 1250.0, 1000.0, "OCTOBRE 2026", "SEPTEMBRE 2026")
        self.assertEqual(motif, "écart 250 L ≥ seuil 200 L (Delta octobre 2026 Vs septembre 2026)")
        self.assertIn("supérieure de 250 L", detail)
        self.assertIn("inférieure de 300 L", S.monthly_alert(-300.0, 700.0, 1000.0, "OCTOBRE 2026", "SEPTEMBRE 2026")[2])
        # variation de stock négative : prioritaire ; Delta absent : pas d'alerte (jamais « Conforme » par défaut)
        self.assertEqual(S.monthly_alert(-50.0, -620.0, 570.0, "OCTOBRE 2026", "SEPTEMBRE 2026", var=-620.0)[0], "Variation négative")
        self.assertEqual(S.monthly_alert(None, None, 570.0, "OCTOBRE 2026", "SEPTEMBRE 2026"), (None, None, None))

    def test_seuil_mensuel_choisi_a_l_ecran(self):
        """Même liste de formules que la partie variation, base = Equivalent conso mois N-1 ; défaut max(50 L ; 5 %), comme la certification (C10, 29/12/2026)."""
        from fuel_tracking.services import stock_initial_sources as S

        def lines(c1):   # équivalent N-1 = c1 ÷ 31 × 31 = c1
            return {"S_1": {"fin": {"periode": ["2026-09-30", "2026-10-31"]},
                            "n1": {"periode": ["2026-08-31", "2026-10-01"], "conso_closing_l": c1}}}
        a = S.monthly_analysis(self.row(var=1643.0), lines(1400.0))                  # 53 L/j × 31 − 1 400 = 243 L
        self.assertEqual((a["equivalent_n1_l"], a["delta_l"]), (1400.0, 243.0))
        self.assertEqual((a["tolerance_l"], a["seuil_code"], a["alerte"]), (70.0, "50_5", "En écart"))   # défaut : règle de certification
        self.assertTrue(a["tolerance_formule"].startswith("max(50 L ; 5 % × 1"), a["tolerance_formule"])
        self.assertEqual(S.monthly_analysis(self.row(var=1643.0), lines(1400.0), seuil="200_0")["tolerance_formule"], "200 L fixe = 200 L")   # au choix
        a = S.monthly_analysis(self.row(var=1643.0), lines(1400.0), seuil="50_10")   # max(50 ; 10 % × 1 400) = 140 L
        self.assertEqual((a["tolerance_l"], a["seuil_alerte_l"], a["alerte"]), (140.0, 140.0, "En écart"))
        self.assertTrue(a["tolerance_formule"].startswith("max(50 L ; 10 % × 1"), a["tolerance_formule"])
        self.assertIn("seuil 140 L (max(50 L ; 10 % × 1", a["alerte_motif"])
        a = S.monthly_analysis(self.row(var=1519.0), lines(1400.0), seuil="100_5")   # max(100 ; 70) = 100 L, écart 119 L
        self.assertEqual((a["tolerance_l"], a["alerte"]), (100.0, "En écart"))
        a = S.monthly_analysis(self.row(var=1488.0), lines(1400.0), seuil="100_5")   # écart 88 L
        self.assertEqual(a["alerte"], "Conforme")
        a = S.monthly_analysis(self.row(var=1643.0), lines(1400.0), seuil="0_10")    # 10 % × 1 400 = 140 L
        self.assertEqual(a["tolerance_l"], 140.0)
        a = S.monthly_analysis(self.row(var=-50.0), lines(1400.0), seuil="0_10")     # variation négative : prioritaire
        self.assertEqual(a["alerte"], "Variation négative")
        self.assertEqual(S.monthly_analysis(self.row(var=1643.0), lines(1400.0), seuil="xx")["seuil_code"], "50_5")
        a = S.monthly_analysis(self.row(), {"S_1": {"fin": {"periode": ["2026-09-30", "2026-10-31"]}, "n1": None}}, seuil="50_5")
        self.assertEqual((a["tolerance_l"], a["alerte"]), (None, None))              # équivalent N-1 n.d. : seuil n.d.
        self.assertIn("équivalent N-1 n.d.", a["tolerance_motif"])
        o = S.seuils_mensuels_options("50_5")
        self.assertEqual((o["code"], o["defaut"], o["options"][0]["code"]), ("50_5", "50_5", "50_5"))
        self.assertIn({"code": "50_5", "libelle": "max(50 L ; 5 % de l'équivalent N-1) — règle du process"}, o["options"])
        self.assertEqual(len(o["options"]), len(S.SEUILS_ALERTE) + 1)

    def test_absent_jamais_zero(self):
        from fuel_tracking.services import stock_initial_sources as S

        lines = {"S_1": {"fin": {"periode": ["2026-09-30", "2026-10-31"]}, "n1": None}}
        a = S.monthly_analysis(self.row(var=None), lines)
        self.assertIsNone(a["conso_moyenne_l_j"])
        self.assertIn("variation de stock n.d.", a["conso_moyenne_motif"])
        self.assertIsNone(a["equivalent_n1_l"])
        self.assertEqual(a["equivalent_n1_motif"], "aucune ligne de closing de septembre 2026 pour ce site")
        self.assertIsNone(a["delta_l"])
        self.assertIn("équivalent N-1 n.d.", a["delta_motif"])
        self.assertIsNone(a["alerte"])
        self.assertTrue(a["alerte_detail"].startswith("Calcul impossible : "))
        lines["S_1"]["n1"] = {"periode": ["2026-08-30", "2026-10-01"], "conso_closing_l": None}
        self.assertEqual(S.monthly_analysis(self.row(), lines)["equivalent_n1_motif"],
                         "Qtité cons considérée vide dans le fichier de closing N-1")

    def test_mois_dynamiques(self):
        from datetime import date

        from fuel_tracking.services import stock_initial_sources as S

        lab = S.monthly_labels(date(2026, 9, 30), date(2026, 11, 1))
        self.assertEqual((lab["mois_n_libelle"], lab["mois_n1_libelle"], lab["jours_mois_n"]), ("OCTOBRE 2026", "SEPTEMBRE 2026", 31))
        lab = S.monthly_labels(date(2027, 1, 1), date(2027, 1, 31))
        self.assertEqual((lab["mois_n_libelle"], lab["mois_n1_libelle"], lab["jours_mois_n1"]), ("JANVIER 2027", "DÉCEMBRE 2026", 31))
        lab = S.monthly_labels(date(2028, 3, 1), date(2028, 3, 31))
        self.assertEqual((lab["mois_n1_libelle"], lab["jours_mois_n1"]), ("FÉVRIER 2028", 29))

    def test_ligne_n1_du_mois_precedent(self):
        from fuel_tracking.services import stock_initial_sources as S

        cand = {("2026-07-30", "2026-08-30"): {"conso_closing_l": 1.0}, ("2026-08-30", "2026-10-01"): {"conso_closing_l": 2.0},
                ("2026-08-30", "2026-09-28"): {"conso_closing_l": 3.0}, ("2026-10-01", "2026-10-31"): {"conso_closing_l": 4.0}}
        n1 = S._line_month_n1(cand, self.row(), "2026-10-01")
        self.assertEqual((n1["conso_closing_l"], n1["periode"]), (2.0, ["2026-08-30", "2026-10-01"]))   # finit au relevé initial
        self.assertIsNone(S._line_month_n1({("2026-10-01", "2026-10-31"): {}}, self.row(), "2026-10-01"))


class TargetAnalysisTests(SimpleTestCase):
    """ANALYSE ESTIMATION CONSOMMATION FUEL MENSUELLE Vs TARGET (fichier Output App Fuel, colonnes CE → CH ; décisions du 01/12/2026)."""

    @staticmethod
    def row(est=1718.5278, var=1385.9):
        return {"site_id": "KLK_0497", "stock": {}, "periode": {"debut": "2026-10-01", "fin": "2026-10-31"},
                "analyse_variation": {"variation_l": var}, "analyse_mensuelle": {"estimation_mois_l": est}}

    def test_formules_ops_et_source_closing(self):
        from fuel_tracking.services import stock_initial_sources as S

        lines = {"KLK_0497": {"fin": {"target_mensuel_l": 724.8333333333334, "target_source": "Fichier de closing (Akt Inv.)",
                                      "fichier": "Closing octobre"}}}
        a = S.target_analysis(self.row(), lines, {}, None)
        self.assertAlmostEqual(a["target_l_j"], 23.381720, places=5)              # CE = 724,83 ÷ 31
        self.assertAlmostEqual(a["target_mois_l"], 724.833, places=3)             # CF = CE × 31
        self.assertAlmostEqual(a["delta_l"], -993.695, places=2)                  # CG = CF − BZ (Ops : −993,69)
        self.assertEqual(a["alerte"], "En écart")
        self.assertIn("au-dessus du target", a["alerte_detail"])
        self.assertTrue(a["target_source"].startswith("Fichier de closing"))

    def test_snowflake_prioritaire_puis_absent(self):
        from fuel_tracking.services import stock_initial_sources as S

        lines = {"KLK_0497": {"fin": {"target_mensuel_l": 724.83}}}
        a = S.target_analysis(self.row(est=1600.0), lines, {"KLK_0497": 1550.0}, None)
        self.assertEqual((a["target_mois_l"], a["delta_l"], a["alerte"]), (1550.0, -50.0, "Conforme"))
        self.assertTrue(a["target_source"].startswith(S.SRC_TARGET_SF))
        a = S.target_analysis(self.row(), {}, {}, None)
        self.assertEqual((a["target_l_j"], a["target_mois_l"], a["delta_l"], a["alerte"]), (None, None, None, None))
        self.assertIn("target fuel absent de Snowflake pour 2026-10", a["target_motif"])

    def test_target_zero_compare_comme_ops_et_variation_negative(self):
        from fuel_tracking.services import stock_initial_sources as S

        lines = {"KLK_0497": {"fin": {"target_mensuel_l": 0.0}}}
        a = S.target_analysis(self.row(est=150.0), lines, {}, None)
        self.assertEqual((a["target_mois_l"], a["delta_l"], a["alerte"]), (0.0, -150.0, "En écart"))
        self.assertEqual(S.target_analysis(self.row(est=150.0), lines, {}, None, seuil="200_0")["alerte"], "Conforme")
        a = S.target_analysis(self.row(est=250.0), lines, {}, None)
        self.assertEqual(a["alerte"], "En écart")
        a = S.target_analysis(self.row(est=-300.0, var=-300.0), lines, {}, None)
        self.assertEqual(a["alerte"], "Variation négative")

    def test_seuil_target_choisi_a_l_ecran(self):
        """Même liste de formules que la partie variation, base = Fuel target [L/mois] ; défaut max(50 L ; 5 %), comme la certification (C10, 29/12/2026)."""
        from fuel_tracking.services import stock_initial_sources as S

        lines = {"KLK_0497": {"fin": {"target_mensuel_l": 1400.0}}}
        a = S.target_analysis(self.row(est=1650.0), lines, {}, None)              # écart 250 L
        self.assertEqual((a["tolerance_l"], a["seuil_code"], a["alerte"]), (70.0, "50_5", "En écart"))   # défaut : règle de certification
        a = S.target_analysis(self.row(est=1650.0), lines, {}, None, seuil="50_10")   # max(50 ; 10 % × 1 400) = 140 L
        self.assertEqual((a["tolerance_l"], a["alerte"]), (140.0, "En écart"))
        self.assertTrue(a["tolerance_formule"].startswith("max(50 L ; 10 % × 1"), a["tolerance_formule"])
        a = S.target_analysis(self.row(est=1650.0), lines, {}, None, seuil="0_10")    # 10 % × 1 400 = 140 L
        self.assertEqual(a["tolerance_l"], 140.0)
        a = S.target_analysis(self.row(est=1500.0), lines, {}, None, seuil="100_5")   # max(100 ; 70) = 100 L, écart 100 L
        self.assertEqual((a["tolerance_l"], a["alerte"]), (100.0, "En écart"))
        a = S.target_analysis(self.row(est=1450.0), lines, {}, None, seuil="100_5")   # écart 50 L
        self.assertEqual(a["alerte"], "Conforme")
        self.assertIn("sous le seuil de 100 L (max(100 L ; 5 % × 1", a["alerte_detail"])
        a = S.target_analysis(self.row(est=1650.0), lines, {}, None, seuil="xx")      # code inconnu : défaut
        self.assertEqual(a["seuil_code"], "50_5")
        a = S.target_analysis(self.row(), {}, {}, None, seuil="50_5")                 # target n.d. : seuil n.d.
        self.assertEqual((a["tolerance_l"], a["alerte"]), (None, None))
        self.assertIn("target n.d.", a["tolerance_motif"])
        o = S.seuils_target_options("50_5")
        self.assertEqual((o["code"], o["defaut"], o["options"][0]["code"]), ("50_5", "50_5", "50_5"))
        self.assertIn({"code": "50_5", "libelle": "max(50 L ; 5 % du target) — règle du process"}, o["options"])
        self.assertEqual(len(o["options"]), len(S.SEUILS_ALERTE) + 1)

    def test_lecture_onglet_akt_inv(self):
        from fuel_tracking.services import closing_targets as CT

        rows = [["x"], ["Site ID", "Site Name", "Reference Monthly Fuel Targets"],
                ["KLK_0497", "DIANKE_SOUF", 724.8333], ["ZIG_0349", "DAMBONDIR", 0.0], ["DKR_0001", "A", ""], [None, None, 5]]
        t = CT.parse_akt_targets(rows)
        self.assertEqual(t, {"KLK_0497": 724.8333, "ZIG_0349": 0.0, "DKR_0001": None})   # case vide : None, jamais 0
        self.assertEqual(CT.target_context(t, "klk_0497", None)["target_mensuel_l"], 724.8333)
        self.assertEqual(CT.target_context(t, "DKR_0001", "DKR_0001"), {})
        self.assertEqual(CT.parse_akt_targets([["Site ID", "Autre"]]), {})

    def test_colonne_output_app_fuel(self):
        from fuel_tracking.services import output_app_fuel as OAF

        h = ["ID du site", "Nom du site", "Date de Relevé Initiale", "Qtité laissée à la date initiale\n(relevé de terrain)",
             "Date de Relevé Finale", "Qtité laissée retenue", "Source de donnée de stock", "Fuel target  [L/jr] ", "Fuel target  [L/mois] "]
        n, idx = OAF.find_header([h])
        self.assertEqual(idx["target_mois"], 8)


def targets_workbook(date_facture=datetime(2026, 10, 1)) -> dict:
    """Fichier « ESCO Senegal — Fuel & Grid Targets » réduit (mêmes onglets et en-têtes que l'original)."""
    akt = [[None], [None], [None], [None, "Date Facture", date_facture], [None], [None], [None],
           ["Site ID", "Site Name", "Typologie facturée", "Puissance Facturée", "Redevance O&M", "Redevance Fuel facturée",
            "Redevance Grid facturée"],
           ["KLK_0497", "DIANKE", "A_Ax_S6", 1000, "Oui", "Oui", "0"],      # KPIs présent → KPIs
           ["DKR_0002", "B", "D2_GG S3 GE", 1500, "Oui", "Oui", "Oui"],    # KPIs absent → abaque
           ["ZIG_0349", "C", "A_Ax_S6", 1000, "Oui", 0, "Oui"],            # redevance 0 → pas de target
           ["THS_0001", "D", "X_INCONNUE", 1000, "Oui", "Oui", "0"],       # ni KPIs ni abaque → non calculable
           ["DKR_0003", "E", "A_Ax_S6", 1300, "Oui", "Oui", "0"]]          # puissance hors abaque
    kpi = [[None]] * 5 + [["Site ID", "Site Name", "Statut", "Batch", "Configuration", "Zone", "typo", "Load", None,
                           "Genset fuel conso [L/y] -->"]] + [
        ["KLK_0497", "DIANKE", None, None, None, None, "A_Ax_S6", 1000, None, 8698.0]]
    abq = [[None], [None, "Genset fuel conso [L/yr]"], [None, None, 1000, 1500, 2000],
           [None, "A_Ax_S6", 4000, 5000, 6000], [None, "D2_GG S3 GE ", 7000, 8400, 9000], [None],
           [None, "Grid Purchase [kWh/year]"], [None, None, 1000, 1500, 2000], [None, "A_Ax_S6", 1, 2, 3]]
    return {"Akt Inv. Senegal": akt, "KPIs par site": kpi, "Senegal grid&fuel": abq}


class TargetCalcTests(SimpleTestCase):
    """Target fuel calculé (fichier Fuel & Grid Targets) : redevance Oui → KPIs par site sinon abaque, ÷ 12 ; redevance 0 → aucun."""

    def test_calcul_par_site(self):
        from fuel_tracking.services import fuel_targets_calc as TC

        wb = targets_workbook()
        d, akt = TC.parse_akt(wb["Akt Inv. Senegal"])
        self.assertEqual(d, date(2026, 10, 1))
        res = TC.compute(akt, TC.parse_kpis(wb["KPIs par site"]), TC.parse_abaque(wb["Senegal grid&fuel"]))
        self.assertEqual((res["KLK_0497"]["target_annuel_l"], res["KLK_0497"]["methode"]), (8698.0, TC.M_KPI))
        self.assertAlmostEqual(res["KLK_0497"]["target_mensuel_l"], 724.833333, places=5)     # = Ops octobre (724,83)
        self.assertEqual((res["DKR_0002"]["target_annuel_l"], res["DKR_0002"]["methode"]), (8400.0, TC.M_ABQ))   # libellé avec espace final
        self.assertEqual((res["ZIG_0349"]["target_mensuel_l"], res["ZIG_0349"]["motif"]), (None, TC.MOTIF_NON_FACTUREE))  # ni KPIs ni New Target
        self.assertIsNone(res["THS_0001"]["target_mensuel_l"])
        self.assertIn("absente de l'abaque", res["THS_0001"]["motif"])
        self.assertIn("puissance facturée 1300", res["DKR_0003"]["motif"])

    def test_bloc_grid_non_lu_comme_fuel(self):
        from fuel_tracking.services import fuel_targets_calc as TC

        ab = TC.parse_abaque(targets_workbook()["Senegal grid&fuel"])
        self.assertEqual(ab["a_ax_s6"], {1000.0: 4000.0, 1500.0: 5000.0, 2000.0: 6000.0})

    def test_priorite_dans_le_bloc_vs_target(self):
        from fuel_tracking.services import fuel_targets_calc as TC
        from fuel_tracking.services import stock_initial_sources as S

        row = TargetAnalysisTests.row
        calc = {"fichier": "Targets.xlsx", "date_facture": "2026-10-01", "sites": {
            "KLK_0497": {"target_mensuel_l": 724.8333333, "methode": TC.M_KPI, "typologie_facturee": "A_Ax_S6", "puissance_facturee": 1000.0},
            "ZIG_0349": {"target_mensuel_l": None, "motif": TC.MOTIF_NON_FACTUREE, "typologie_facturee": "A_Ax_S6",
                         "puissance_facturee": 1000.0}}}
        closing = {"KLK_0497": {"fin": {"target_mensuel_l": 999.0}}, "ZIG_0349": {"fin": {"target_mensuel_l": 500.0}}}
        a = S.target_analysis(row(), closing, {}, None, calc)
        self.assertAlmostEqual(a["target_mois_l"], 724.833, places=3)                    # calculé avant le closing
        self.assertEqual((a["typologie_facturee"], a["puissance_facturee"]), ("A_Ax_S6", 1000.0))
        self.assertIn("Akt Inv. Senegal", a["facturation_source"])
        self.assertTrue(a["target_source"].startswith(TC.SRC_CALC))
        a = S.target_analysis(row(), closing, {"KLK_0497": 1550.0}, None, calc)
        self.assertAlmostEqual(a["target_mois_l"], 724.833, places=3)                    # KPIs par site avant Snowflake (v3)
        z = dict(row(), site_id="ZIG_0349")
        a = S.target_analysis(z, closing, {}, None, calc)
        self.assertEqual((a["target_mois_l"], a["delta_l"], a["alerte"]), (None, None, None))   # pas de repli sur le closing
        self.assertIn("pas de paiement de la Sonatel", a["target_motif"])
        self.assertEqual((a["typologie_facturee"], a["puissance_facturee"]), ("A_Ax_S6", 1000.0))   # affichées même sans target
        o = dict(row(), site_id="OTH_0001")
        a = S.target_analysis(o, {"OTH_0001": {"fin": {"target_mensuel_l": 300.0}}}, {}, None, calc)
        self.assertEqual(a["target_mois_l"], 300.0)                                      # site absent du fichier : closing
        self.assertEqual((a["typologie_facturee"], a["puissance_facturee"]), (None, None))
        self.assertIn("site absent du fichier Fuel & Grid Targets", a["typologie_facturee_motif"])
        a = S.target_analysis(row(), {}, {}, None, None)
        self.assertIn("aucun fichier Fuel & Grid Targets importé applicable à 2026-10", a["puissance_facturee_motif"])



class TerrainCheckTests(SimpleTestCase):
    """Contrôle du relevé de terrain contre FMS / contrôleur / day_dg_on / day_rectifier_on (cas réels de l'audit d'octobre 2026)."""

    e = staticmethod(lambda **kw: {**RuntimeCorrectifsTests.e(), "tm_jours_periode": 30, **kw})

    def test_ecart_et_coherence(self):
        from fuel_tracking.services.stock_initial_sources import retained_runtime as R

        # ZIG_0008 : terrain 354,02 h, day_dg_on 0 h → en écart ; le temps de marche retenu reste le relevé de terrain
        o = R(self.e(tm_terrain_h=354.02, tm_dg_on_h=0.0, tm_dg_on_jours=30))
        self.assertEqual((o["tm_terrain_controle"], o["tm_source"]), ("En écart", "relevé de terrain"))
        self.assertIn("vs Alarme day_dg_on FMS 0 h : écart +354.02 h", o["tm_terrain_controle_motif"])
        # THS_0051 : terrain 240,33 h vs FMS 241,51 h → cohérent (écart 1,18 h ≤ 10 h)
        o = R(self.e(tm_terrain_h=240.33, tm_index_fms_h=241.51))
        self.assertEqual((o["tm_terrain_controle"], o["tm_terrain_controle_motif"]), ("Cohérent", None))
        self.assertEqual(o["tm_terrain_controle_detail"][0]["source"], "Index Compteur FMS")
        # tolérance 20 % : 100 h vs 85 h cohérent, 100 h vs 75 h en écart
        self.assertEqual(R(self.e(tm_terrain_h=100.0, tm_dg_on_h=85.0, tm_dg_on_jours=30))["tm_terrain_controle"], "Cohérent")
        self.assertEqual(R(self.e(tm_terrain_h=100.0, tm_dg_on_h=75.0, tm_dg_on_jours=30))["tm_terrain_controle"], "En écart")

    def test_sources_non_comparees(self):
        from fuel_tracking.services.stock_initial_sources import retained_runtime as R

        o = R(self.e(tm_terrain_h=100.0, tm_dg_on_h=20.0, tm_dg_on_jours=10))        # 33 % de visibilité : non comparée
        self.assertEqual(o["tm_terrain_controle"], "Non comparable")
        self.assertIn("Alarme day_dg_on FMS", o["tm_terrain_controle_motif"])
        o = R(self.e(tm_terrain_h=100.0, tm_rectifier_h=300.0, tm_rectifier_dispo_pct=100.0, tm_rectifier_off_grid=False))
        self.assertEqual(o["tm_terrain_controle"], "Non comparable")                  # redresseur d'un site réseau : non comparé
        o = R(self.e(tm_terrain_h=100.0, tm_rectifier_h=300.0, tm_rectifier_dispo_pct=100.0, tm_rectifier_off_grid=True))
        self.assertEqual(o["tm_terrain_controle"], "En écart")
        o = R(self.e(tm_dg_on_h=50.0, tm_dg_on_jours=30))                              # pas de relevé : jamais « Cohérent »
        self.assertEqual(o["tm_terrain_controle"], None)
        self.assertIn("absent", o["tm_terrain_controle_motif"])


class RuntimeInvestigationsOct2026Tests(SimpleTestCase):
    """Investigations Energy Desk vs EnerTrack (octobre 2026) : compteur contrôleur sous-estimé, 0 h confirmé par le terrain,
    plus de 24 h par jour. Cas réels du classeur « Root causes »."""

    e = staticmethod(lambda **kw: {**RuntimeCorrectifsTests.e(), **kw})

    def test_controleur_sous_estime_par_terrain(self):
        from fuel_tracking.services.stock_initial_sources import retained_runtime as R

        # DBL_2323 : contrôleur 83 h, terrain 107 h (écart 24 h > 21,4 h toléré) → terrain retenu
        o = R(self.e(tm_controleur_h=83.0, tm_controleur_jours=28, tm_terrain_h=107.0, tm_dg_on_h=85.0, tm_dg_on_jours=28))
        self.assertEqual((o["tm_retenu_h"], o["tm_source"], o["tm_compteur_a_verifier"]), (107.0, "relevé de terrain", True))
        self.assertIn("< relevé de terrain 107 h", o["tm_controleur_ecart_motif"])
        self.assertEqual(o["tm_sources_ecartees"], ["compteur contrôleur GE (sous-estimé)"])
        # TMB_0115 : 17 h vs 25 h, écart 8 h ≤ 10 h → contrôleur gardé
        o = R(self.e(tm_controleur_h=17.0, tm_controleur_jours=28, tm_terrain_h=25.0))
        self.assertEqual(o["tm_source"], "Compteur contrôleur GE (index panel GE final − initial)")

    def test_controleur_sous_estime_par_alarmes_concordantes(self):
        from fuel_tracking.services.stock_initial_sources import retained_runtime as R

        # DKR_0262 : contrôleur 146 h, day_dg_on 350 h = day_rectifier_on 350 h (hors réseau) → day_dg_on retenu
        o = R(self.e(tm_controleur_h=146.0, tm_controleur_jours=27, tm_dg_on_h=350.0, tm_dg_on_jours=27,
                     tm_rectifier_h=350.0, tm_rectifier_dispo_pct=95.0, tm_jours_periode=27))
        self.assertEqual((o["tm_retenu_h"], o["tm_source"]), (350.0, "Alarme day_dg_on FMS"))
        # KLK_2116 : contrôleur 28 h, day_dg_on 277 h, redresseur 583 h : alarmes NON concordantes → contrôleur gardé
        # (la variation de stock mesurée, 76 L, confirme le contrôleur)
        o = R(self.e(tm_controleur_h=28.0, tm_controleur_jours=40, tm_dg_on_h=277.0, tm_dg_on_jours=40,
                     tm_rectifier_h=583.0, tm_rectifier_dispo_pct=95.0, tm_jours_periode=42))
        self.assertEqual((o["tm_retenu_h"], o["tm_compteur_a_verifier"]), (28.0, False))
        # site réseau : le redresseur ne compte pas → une seule alarme ne suffit pas à écarter le contrôleur
        o = R(self.e(tm_controleur_h=146.0, tm_controleur_jours=27, tm_dg_on_h=350.0, tm_dg_on_jours=27,
                     tm_rectifier_h=350.0, tm_rectifier_dispo_pct=95.0, tm_rectifier_off_grid=False, tm_jours_periode=27))
        self.assertEqual(o["tm_retenu_h"], 146.0)

    def test_zero_heure_confirme_par_terrain(self):
        from fuel_tracking.services.stock_initial_sources import retained_runtime as R

        # KLK_0668 : index FMS 0 h, contrôleur 0 h, terrain 0 h, day_dg_on 321 h → 0 h (FMS) retenu, plus 321 h
        o = R(self.e(tm_index_fms_h=0.0, tm_controleur_h=0.0, tm_controleur_jours=40, tm_terrain_h=0.0,
                     tm_dg_on_h=321.0, tm_dg_on_jours=40, tm_jours_periode=42))
        self.assertEqual((o["tm_retenu_h"], o["tm_source"], o["tm_compteur_a_verifier"]), (0.0, "FMS", False))
        # sans relevé de terrain, la règle « 0 h alors qu'une autre source tourne » s'applique toujours
        o = R(self.e(tm_index_fms_h=0.0, tm_dg_on_h=321.0, tm_dg_on_jours=40, tm_jours_periode=42))
        self.assertEqual(o["tm_retenu_h"], 321.0)

    def test_plus_de_24h_par_jour(self):
        from fuel_tracking.services.stock_initial_sources import retained_runtime as R

        # KLK_0497 : 1 250 h de relevé de terrain sur 25 jours (600 h max) → écarté, day_dg_on retenu
        o = R(self.e(tm_terrain_h=1250.0, tm_dg_on_h=8.0, tm_dg_on_jours=25, tm_jours_periode=25))
        self.assertEqual((o["tm_retenu_h"], o["tm_source"]), (8.0, "Alarme day_dg_on FMS"))
        self.assertIn("600 h", o["tm_terrain_ecart_motif"])
        self.assertEqual(o["tm_sources_ecartees"], ["relevé de terrain (plus de 24 h par jour)"])
        # un relevé impossible ne sert pas de référence pour écarter le contrôleur
        o = R(self.e(tm_controleur_h=4.0, tm_controleur_jours=28, tm_terrain_h=740.0, tm_jours_periode=28))
        self.assertEqual(o["tm_retenu_h"], 4.0)


class DiagnosticTempsMarcheCommandTests(SimpleTestCase):
    def test_sortie(self):
        from io import StringIO
        from unittest import mock

        from django.core.management import call_command

        from fuel_tracking.services import stock_initial_sources as S

        def enrich(rows, fetch=False):
            for r in rows:
                r["estimation_theorique"] = {"tm_jours_periode": 28, "tm_controleur_h": 82.67, "tm_controleur_visibilite_pct": 100.0,
                                             "tm_terrain_h": 107.0, "tm_terrain_visibilite_pct": 100.0, "tm_retenu_h": 107.0,
                                             "tm_source": "relevé de terrain", "tm_controleur_ecart_motif": "sous-estimé"}
        out = StringIO()
        with mock.patch("fuel_tracking.management.commands.diagnose_conso_theorique.screen_rows", lambda a, b: [{"site_id": "DBL_2323"}]), \
                mock.patch.object(S, "enrich", enrich):
            call_command("diagnostic_temps_marche", "--mois", "2026-10", "--sites", "DBL_2323,XXX_0001", stdout=out)
        txt = out.getvalue()
        self.assertIn("règles du 03/12/2026 présentes", txt)
        self.assertIn("RETENU : 107.0 h — relevé de terrain", txt)
        self.assertIn("XXX_0001 : absent", txt)


class TotalConsoPondereeTests(SimpleTestCase):
    def test_total_conso_ponderee(self):
        from fuel_tracking.services.stock_initial_sources import totals

        rows = [{"estimation_theorique": {"conso_ponderee_l": 1065.6}}, {"estimation_theorique": {"conso_ponderee_l": 0.0}},
                {"estimation_theorique": {"conso_ponderee_l": None}}]
        t = totals(rows, enriched=True)["estimation_theorique"]["conso_ponderee_l"]
        self.assertEqual(t, {"total": 1065.6, "sites": 2})   # n.d. jamais compté comme 0 ; 0 L compté


class TerrainRuntimeEnocTests(SimpleTestCase):
    """Relevé de terrain : fichier de clôture, sinon index compteur saisi dans ENOC (décision du 04/12/2026)."""

    def test_ordre_des_paires(self):
        from fuel_tracking.services.stock_initial_sources import terrain_runtime as T

        F, E = "fichier de clôture", "relevé ENOC"
        self.assertEqual(T((100, F), (150, F), (90, E), (400, E), 30), (50.0, None, F))            # fichier d'abord
        self.assertEqual(T((None, F), (None, F), (1000, E), (1236.5, E), 35), (236.5, None, E))    # ENOC si fichier absent
        self.assertEqual(T((1000, F), (None, F), (None, E), (1042.57, E), 28),
                         (42.57, None, f"{F} (initial) / {E} (final)"))                              # paire mixte
        h, m, src = T((None, F), (None, F), (100, E), (1350, E), 25)                                # 1 250 h en 25 j : impossible
        self.assertEqual((h, src), (None, None))
        self.assertIn("incohérent", m)
        self.assertEqual(T((None, F), (None, F), (None, E), (None, E), 30), (None, None, None))
        self.assertIn("absent", T((100, F), (None, F), (None, E), (None, E), 30)[1])


class PanelIndexFigeTests(TestCase):
    """Index compteur panel GE figé : carte panel en perte de communication (décision du 04/12/2026)."""

    def _fact(self, d, ts=None, h=None, site="KLK_0497"):
        from fuel_tracking.models import FuelSiteDailyFacts as F

        F.objects.create(country="Senegal", data_id=1, site_id=site, date=d, tracker_last_ts=ts, dg_total_running_h=h)

    def test_derniere_mesure_avant_le_releve(self):
        from datetime import datetime, timezone as tz

        from fuel_tracking.services.stock_initial_sources import panel_freshness

        # mesures jusqu'au 21/10 14:05, puis plus rien ; GENSET_REPORT recopie 1 035 h jusqu'au 25/10 (jour du relevé)
        self._fact(date(2026, 10, 20), datetime(2026, 10, 20, 23, 55, tzinfo=tz.utc), 1030)
        self._fact(date(2026, 10, 21), datetime(2026, 10, 21, 14, 5, tzinfo=tz.utc), 1035)
        for j in (22, 23, 24, 25):
            self._fact(date(2026, 10, j), None, 1035)
        o = panel_freshness({("KLK_0497", date(2026, 10, 25))})[("KLK_0497", date(2026, 10, 25))]
        self.assertTrue(o["index_fige"])
        self.assertIn("dernière mesure reçue le 21/10/2026 à 14:05, relevé du 25/10/2026", o["index_fige_motif"])
        # le 21/10 lui-même : mesure du jour → index valable
        o = panel_freshness({("KLK_0497", date(2026, 10, 21))})[("KLK_0497", date(2026, 10, 21))]
        self.assertEqual((o["index_fige"], o["index_fige_motif"]), (False, None))

    def test_sans_mesure_panel_controle_impossible(self):
        from fuel_tracking.services.stock_initial_sources import panel_freshness

        self._fact(date(2026, 10, 25), None, 1035, site="ORG_0176")
        o = panel_freshness({("ORG_0176", date(2026, 10, 25))})[("ORG_0176", date(2026, 10, 25))]
        self.assertIsNone(o["index_fige"])   # jamais « figé » par défaut : index gardé, raison affichée
        self.assertIn("non vérifiable", o["index_fige_motif"])

    def test_index_fige_non_retenu_dans_le_releve(self):
        from datetime import datetime, timezone as tz

        from fuel_tracking.services.stock_initial_sources import _fetch_snowflake

        self._fact(date(2026, 10, 21), datetime(2026, 10, 21, 14, 5, tzinfo=tz.utc), 1035)
        self._fact(date(2026, 10, 25), None, 1035)
        out, _ = _fetch_snowflake({("KLK_0497", date(2026, 10, 25))})
        v = out[("KLK_0497", date(2026, 10, 25))]
        self.assertEqual((v["index_h"], v["index_fige"]), (1035.0, True))


class ComparerEnergyRuntimeTests(SimpleTestCase):
    """Audit extraction energy_runtime (équipe data) : lecture du fichier et agrégation sur la période du site."""

    def test_lecture_et_agregation(self):
        import os
        import tempfile

        from fuel_tracking.management.commands import comparer_energy_runtime as C

        head = ("COUNTRY\tSITE_ID\tLOCAL_DATE\tGE_STATUS_1_RUNTIME_HOURS\tGE_ACTIVE_POWER_HOURS\tGE_REPORTED_ENERGY_KWH\tGE_MAX_POWER_KW\t"
                "GE_MIN_POSITIVE_POWER_KW\tGE_MEDIAN_ACTIVE_POWER_KW\tGE_LOW_POWER_DURATION_HOURS\tGE_MIDDLE_POWER_DURATION_HOURS\t"
                "GE_HIGH_POWER_DURATION_HOURS")
        lignes = ["energy_runtime — Senegal — octobre26", "", head,
                  "Senegal\tMBR_1582\t2026-10-02\t10\t10\t200\t22\t15\t20\t1\t8\t1",
                  "Senegal\tMBR_1582\t2026-10-03\t2\t2\t30\t18\t12\t16\t0.2\t1.6\t0.2",
                  "Senegal\tMBR_1582\t2026-10-04\t0\t0\t0\t\t\t\t0\t0\t0"]
        fd, path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lignes))
        try:
            rows = list(C.read_rows(path))
        finally:
            os.remove(path)
        self.assertEqual([r["LOCAL_DATE"] for r in rows], ["2026-10-02", "2026-10-03", "2026-10-04"])
        ag = C.aggregate([{k: C._num(r.get(k)) for k in C.NUM} for r in rows])
        self.assertEqual((ag["ge_status1_h"], ag["ge_kwh"], ag["ge_max_kw"], ag["ge_min_kw"]), (12.0, 230.0, 22.0, 12.0))
        self.assertEqual(ag["ge_mediane_kw"], 20.0)                    # médiane pondérée par les heures actives (10 h à 20 kW)
        self.assertEqual((ag["ge_pct_bas"], ag["ge_pct_milieu"], ag["ge_pct_haut"]), (10.0, 80.0, 10.0))
        self.assertIsNone(ag["rect_max_kw"])                           # colonne absente : n.d., jamais 0


class Ge5MinTests(SimpleTestCase):
    """Méthode « 5 minutes » de l'équipe data (energy_runtime) : agrégation sur la période du site."""

    def test_agregation(self):
        from fuel_tracking.services.stock_initial_sources import _ge_5min

        jours = [dict(ge5_points=288, ge5_active_points=120, ge5_status1_points=118, ge5_status_points=288, ge5_low_points=12,
                      ge5_high_points=12, ge5_median_kw=20, ge5_min_kw=15, ge5_max_kw=22.3),
                 dict(ge5_points=288, ge5_active_points=24, ge5_status1_points=24, ge5_status_points=288, ge5_low_points=2,
                      ge5_high_points=3, ge5_median_kw=16, ge5_min_kw=12, ge5_max_kw=18),
                 dict(ge5_points=288, ge5_active_points=0, ge5_status1_points=0, ge5_status_points=288, ge5_low_points=0,
                      ge5_high_points=0, ge5_median_kw=None, ge5_min_kw=None, ge5_max_kw=None)]
        o = _ge_5min(jours)
        self.assertEqual((o["p5_ge_kw"], o["p5_ge_min_kw"], o["p5_ge_max_kw"], o["p5_ge_jours"]), (20.0, 12.0, 22.3, 2))
        self.assertEqual((o["p5_ge_pct_bas"], o["p5_ge_pct_milieu"], o["p5_ge_pct_haut"]), (9.7, 79.9, 10.4))
        self.assertEqual((o["p5_ge_heures_actives"], o["tm_ge_status1_h"]), (12.0, 11.83))

    def test_valeurs_impossibles_ecartees(self):
        """05/12/2026 : 429 496,73 kW (sentinelle 2^32 du panel) affiché en min / médiane / max : jamais une puissance de GE."""
        from fuel_tracking.services.stock_initial_sources import _ge_5min

        bad = dict(ge5_points=288, ge5_active_points=288, ge5_status1_points=0, ge5_status_points=288, ge5_low_points=0,
                   ge5_high_points=0, ge5_median_kw=429496.7296, ge5_min_kw=429496.7296, ge5_max_kw=429496.7296)
        o = _ge_5min([bad] * 3)
        self.assertEqual((o["p5_ge_kw"], o["p5_ge_min_kw"], o["p5_ge_max_kw"]), (None, None, None))
        self.assertIn("3 jour(s) de mesure écarté(s)", o["p5_ge_motif"])
        # un jour valide + un jour sentinelle ; max aberrant d'un jour valide écarté ; plafond du GE (cap) appliqué
        good = dict(bad, ge5_active_points=100, ge5_median_kw=11.2, ge5_min_kw=7.0, ge5_max_kw=429496.7296)
        good2 = dict(good, ge5_median_kw=12.0, ge5_min_kw=8.0, ge5_max_kw=14.9)
        o = _ge_5min([bad, good, good2])
        self.assertEqual((o["p5_ge_min_kw"], o["p5_ge_max_kw"], o["p5_ge_jours"]), (7.0, 14.9, 2))
        self.assertIn("1 jour(s) écarté(s)", o["p5_ge_motif"])
        o = _ge_5min([good, good2, dict(good2, ge5_median_kw=40.0, ge5_max_kw=45.0)], cap=20.16)   # GE 24 kVA : 105 % × 24 × 0,8
        self.assertEqual((o["p5_ge_max_kw"], o["p5_ge_jours"]), (14.9, 2))

    def test_panel_sans_mesure_de_puissance(self):
        from fuel_tracking.services.stock_initial_sources import _ge_5min

        # MBR_1582 du 02 au 06/10 : 288 pas par jour, puissance à 0, 55 pas au statut 1
        o = _ge_5min([dict(ge5_points=288, ge5_active_points=0, ge5_status1_points=11, ge5_status_points=288)] * 5)
        self.assertIsNone(o["p5_ge_kw"])                     # jamais 0 kW inventé
        self.assertIn("ne mesure pas la puissance", o["p5_ge_motif"])
        self.assertEqual(o["tm_ge_status1_h"], 4.58)
        o = _ge_5min([])
        self.assertIn("aucune mesure", o["p5_ge_motif"])
        self.assertIsNone(o["tm_ge_status1_h"])


class StockEstimateTests(SimpleTestCase):
    """ESTIMATION STOCK FUEL (fichier Output App Fuel, colonnes CJ / CK) : valeurs de lignes réelles du fichier d'octobre 2026."""

    @staticmethod
    def row(ini, d0, fin, d1, moy, c1=None, j1=None, n1_motif=None, moy_motif=None):
        r = {"site_id": "S1", "stock": {}, "periode": {"debut": "2026-10-01", "fin": "2026-10-31"},
             "stock_initial_sources": {"retenue_l": ini}, "stock_final_sources": {"retenue_l": fin},
             "analyse_mensuelle": {"conso_moyenne_l_j": moy, "conso_moyenne_motif": moy_motif, "conso_n1_l": c1, "jours_n1": j1,
                                   "equivalent_n1_motif": n1_motif}}
        return r, {"S1": {"fin": {"periode": [d0, d1]}}}

    def test_lignes_du_fichier_ops(self):
        from fuel_tracking.services.stock_initial_sources import stock_estimate as E

        # ligne 15 : relevé initial le 05/10 (après le 1er) → tel quel ; final le 30/10 → − 55,44 × 1 j
        o = E(*self.row(1087.9721, "2026-10-05", 70.78, "2026-10-30", 55.43638))
        self.assertEqual(o["stock_debut_mois_l"], 1087.972)
        self.assertAlmostEqual(o["stock_fin_mois_l"], 15.346, places=2)                 # CK fichier : 15,35
        self.assertIn("55.44 L/j × 1 j", o["stock_fin_calcul"])
        # ligne 16 : initial le 27/09 → − conso N-1 (9,9649 ÷ 31 L/j) × 3 j ; final le 28/10 → − 41,31 × 3 j
        o = E(*self.row(645.0, "2026-09-27", 2134.35, "2026-10-28", 41.31134, c1=9.964906, j1=31))
        self.assertAlmostEqual(o["stock_debut_mois_l"], 644.036, places=2)              # CJ fichier : 644,04
        self.assertAlmostEqual(o["stock_fin_mois_l"], 2010.416, places=1)               # CK fichier : 2 010,41
        self.assertEqual((o["stock_debut_jours"], o["stock_fin_jours"]), (3, 3))
        self.assertEqual((o["stock_debut_releve_l"], o["stock_debut_date_releve"], o["stock_debut_date_estimee"], o["stock_fin_date_estimee"]),
                         (645.0, "2026-09-27", "2026-09-30", "2026-10-31"))
        # ligne 17 : initial le 30/09 → tel quel ; final le 03/11 (après la fin du mois) → tel quel
        o = E(*self.row(200.0, "2026-09-30", 159.84, "2026-11-03", 36.48))
        self.assertEqual((o["stock_debut_mois_l"], o["stock_fin_mois_l"]), (200.0, 159.84))
        self.assertIn("postérieur au 31/10/2026", o["stock_fin_calcul"])

    def test_plancher_et_absents(self):
        from fuel_tracking.services.stock_initial_sources import stock_estimate as E

        o = E(*self.row(100.0, "2026-09-30", 20.0, "2026-10-25", 10.0))
        self.assertEqual((o["stock_fin_mois_l"], o["stock_fin_plancher"]), (0.0, True))   # 20 − 60 → 0 L, signalé
        self.assertIn("plancher 0 L", o["stock_fin_calcul"])
        o = E(*self.row(100.0, "2026-09-24", None, "2026-10-25", None, n1_motif="aucune ligne de closing de septembre 2026",
                        moy_motif="variation de stock n.d."))
        self.assertIsNone(o["stock_debut_mois_l"])                                         # jamais un taux de 0 L/j
        self.assertIn("aucune ligne de closing de septembre 2026", o["stock_debut_motif"])
        self.assertEqual((o["stock_fin_mois_l"], o["stock_fin_motif"]), (None, "Stock final retenu n.d."))
        o = E(*self.row(100.0, None, 50.0, "2026-10-31", None))
        self.assertEqual(o["stock_debut_motif"], "Date de Relevé Initiale absente")
        self.assertEqual(o["stock_fin_mois_l"], 50.0)                                      # relevé le 31 : pas besoin du taux


class NewTargetSenegalTests(SimpleTestCase):
    """Onglet « New Target Senegal » : après KPIs par site, avant l'abaque, même sans redevance fuel (règle v3), ÷ 12."""

    @staticmethod
    def wb():
        wb = targets_workbook()
        wb["New Target Senegal"] = [[None], ["CODE SITE ORANGE", "SITE NAME", "New/Old", "Genset fuel conso [L/y]", "Juillet"],
                                    ["ZIG_0349", "C", "New", 2400.0, 999.0],     # redevance 0 → New Target quand même
                                    ["KLK_0497", "DIANKE", "New", 6000.0, 1.0],  # KPIs (8698) reste prioritaire
                                    ["NEW_0001", "X", "New", 1200.0, None],      # absent d'Akt → ajouté
                                    ["DKR_0002", "B", "Old", None, None]]        # case vide → règle habituelle (abaque)
        return wb

    def test_parse_et_priorite(self):
        from fuel_tracking.services import fuel_targets_calc as TC

        wb = self.wb()
        new = TC.parse_new(wb["New Target Senegal"])
        self.assertEqual(new, {"ZIG_0349": 2400.0, "KLK_0497": 6000.0, "NEW_0001": 1200.0, "DKR_0002": None})
        _, akt = TC.parse_akt(wb["Akt Inv. Senegal"])
        res = TC.compute(akt, TC.parse_kpis(wb["KPIs par site"]), TC.parse_abaque(wb["Senegal grid&fuel"]), new)
        self.assertEqual((res["ZIG_0349"]["target_mensuel_l"], res["ZIG_0349"]["methode"], res["ZIG_0349"]["motif"]),
                         (200.0, TC.M_NEW, None))
        self.assertAlmostEqual(res["KLK_0497"]["target_mensuel_l"], 724.833333, places=5)        # KPIs avant New Target
        self.assertEqual(res["KLK_0497"]["methode"], TC.M_KPI)
        self.assertEqual((res["NEW_0001"]["target_mensuel_l"], res["NEW_0001"]["redevance_fuel"]), (100.0, None))
        self.assertEqual((res["DKR_0002"]["target_annuel_l"], res["DKR_0002"]["methode"]), (8400.0, TC.M_ABQ))
        self.assertEqual(res["THS_0001"]["target_mensuel_l"], None)                       # hors New Target : inchangé

    def test_regle_v3_reference_closing(self):
        """Ordre KPIs par site → New Target → abaque (redevance Oui), = « Reference Monthly Fuel Targets » du closing
        d'octobre 2026 (THS_0046 : KPIs 3488 → 290,67 ; New Target 2483 ignoré)."""
        from fuel_tracking.services import fuel_targets_calc as TC

        akt = {"THS_0046": {"redevance": "Oui", "typologie": "A_Ax_S6", "puissance": 1000, "row": 1, "doublons": 0},
               "DBL_0102": {"redevance": 0, "typologie": "A_Ax_S6", "puissance": 1000, "row": 2, "doublons": 0},
               "DKR_0028": {"redevance": 0, "typologie": "A_Ax_S6", "puissance": 1000, "row": 3, "doublons": 0},
               "ZIG_0219": {"redevance": "Oui", "typologie": "A_Ax_S6", "puissance": 1000, "row": 4, "doublons": 0}}
        abq = {"a_ax_s6": {1000.0: 2666.0}}
        res = TC.compute(akt, {"THS_0046": 3488.0, "DBL_0102": 700.0}, abq, {"THS_0046": 2483.0, "DBL_0102": 999.0})
        self.assertEqual((round(res["THS_0046"]["target_mensuel_l"], 2), res["THS_0046"]["methode"]), (290.67, TC.M_KPI))
        self.assertEqual((round(res["DBL_0102"]["target_mensuel_l"], 2), res["DBL_0102"]["methode"]), (58.33, TC.M_KPI))  # redevance 0
        self.assertEqual((res["DKR_0028"]["target_mensuel_l"], res["DKR_0028"]["motif"]), (None, TC.MOTIF_NON_FACTUREE))
        self.assertEqual((round(res["ZIG_0219"]["target_mensuel_l"], 2), res["ZIG_0219"]["methode"]), (222.17, TC.M_ABQ))
        self.assertEqual(TC.RULE, "target-fuel-calc-v3")

    def test_kpis_avant_snowflake(self):
        from fuel_tracking.services import fuel_targets_calc as TC
        from fuel_tracking.services import stock_initial_sources as S

        row = dict(TargetAnalysisTests.row(), site_id="THS_0046")
        calc = {"fichier": "T.xlsx", "date_facture": "2026-10-01", "sites": {"THS_0046": {"target_mensuel_l": 290.67, "methode": TC.M_KPI}}}
        a = S.target_analysis(row, {}, {"THS_0046": 1550.0}, None, calc)
        self.assertEqual(a["target_mois_l"], 290.67)
        self.assertIn(TC.M_KPI, a["target_source"])
        calc["sites"]["THS_0046"]["methode"] = TC.M_ABQ                                  # abaque : Snowflake passe avant
        self.assertEqual(S.target_analysis(row, {}, {"THS_0046": 1550.0}, None, calc)["target_mois_l"], 1550.0)

    def test_new_target_avant_snowflake(self):
        from fuel_tracking.services import fuel_targets_calc as TC
        from fuel_tracking.services import stock_initial_sources as S

        row = dict(TargetAnalysisTests.row(), site_id="ZIG_0349")
        calc = {"fichier": "Targets.xlsx", "date_facture": "2026-10-01", "sites": {
            "ZIG_0349": {"target_mensuel_l": 200.0, "methode": TC.M_NEW, "redevance_fuel": "0", "typologie_facturee": "A_Ax_S6",
                         "puissance_facturee": 1000.0}}}
        a = S.target_analysis(row, {}, {"ZIG_0349": 1550.0}, None, calc)
        self.assertEqual(a["target_mois_l"], 200.0)
        self.assertIn(TC.M_NEW, a["target_source"])


class RuntimeCorrectifsTests(MvpBase):
    """Correctifs du temps de marche GE (01/12/2026) : C1 compteur contrôleur, C2 compteur figé, C3 RECTIFIER_REPORT, C4 0 h → 0 L."""

    e = staticmethod(lambda **kw: {**RuntimeVisibilityTests.e(), "tm_controleur_h": None, "tm_controleur_jours": 0,
                                   "prp_kw": [20.0], "_kwh_jours": [], **kw})

    def test_c1_controleur_apres_index_fms(self):
        from fuel_tracking.services.stock_initial_sources import retained_runtime as R

        o = R(self.e(tm_controleur_h=120.5, tm_controleur_jours=28, tm_terrain_h=100.0, tm_dg_on_h=90.0, tm_dg_on_jours=30))
        self.assertEqual((o["tm_retenu_h"], o["tm_source"], o["tm_controleur_visibilite_pct"]),
                         (120.5, "Compteur contrôleur GE (index panel GE final − initial)", 100.0))   # 2 index : 100 %
        o = R(self.e(tm_index_fms_h=118.0, tm_controleur_h=120.5, tm_controleur_jours=28))
        self.assertEqual(o["tm_source"], "FMS")                                           # Index FMS reste premier

    def test_c2_compteur_fige_kwh(self):
        from fuel_tracking.services.stock_initial_sources import retained_runtime as R

        # 3 000 kWh ÷ 50 h = 60 kW > 22 kW (PRP 20 kW + 10 %) : index FMS figé → relevé de terrain (3 000 ÷ 200 = 15 kW)
        o = R(self.e(tm_index_fms_h=50.0, tm_terrain_h=200.0, _kwh_jours=[100.0] * 30))
        self.assertEqual((o["tm_retenu_h"], o["tm_source"], o["tm_compteur_a_verifier"], o["tm_kwh_ge"]),
                         (200.0, "relevé de terrain", True, 3000.0))
        self.assertIn("PRP + 10 %", o["tm_index_fms_ecart_motif"])
        self.assertIn("Index Compteur FMS", o["tm_compteur_motif"])
        # jour aberrant (> 24 h × 105 % × PRP = 504 kWh) écarté du total
        o = R(self.e(tm_index_fms_h=50.0, _kwh_jours=[600.0, 100.0]))
        self.assertEqual((o["tm_kwh_ge"], o["tm_retenu_h"], o["tm_compteur_a_verifier"]), (100.0, 50.0, False))

    def test_c2_zero_heure_avec_marche(self):
        from fuel_tracking.services.stock_initial_sources import retained_runtime as R

        # KLD_0203 : index FMS 0 h, relevé de terrain 704 h → terrain retenu, compteur à vérifier
        o = R(self.e(tm_index_fms_h=0.0, tm_terrain_h=704.08))
        self.assertEqual((o["tm_retenu_h"], o["tm_source"], o["tm_compteur_a_verifier"]), (704.08, "relevé de terrain", True))
        self.assertIn("relevé de terrain indique 704.08 h", o["tm_index_fms_ecart_motif"])
        # 0 h avec kWh produits et aucune autre source : n.d. (jamais un chiffre faux)
        o = R(self.e(tm_index_fms_h=0.0, _kwh_jours=[40.0]))
        self.assertEqual((o["tm_retenu_h"], o["tm_source"], o["tm_compteur_a_verifier"]), (None, None, True))
        self.assertIn("aucune autre source cohérente", o["tm_compteur_motif"])
        # 0 h cohérent (aucun kWh, aucune autre source en marche) : 0 h retenu
        o = R(self.e(tm_index_fms_h=0.0, tm_dg_on_h=0.0, tm_dg_on_jours=30))
        self.assertEqual((o["tm_retenu_h"], o["tm_source"], o["tm_compteur_a_verifier"]), (0.0, "FMS", False))

    def test_c4_zero_heure_zero_litre(self):
        from fuel_tracking.services.stock_initial_sources import theoretical_conso

        o = theoretical_conso({"tm_retenu_h": 0.0, "prp_kw": [], "courbes_cph": []})     # puissance et PRP n.d.
        self.assertEqual(o["conso_theorique_l"], 0.0)
        self.assertIn("0 h", o["conso_theorique_motif"])
        self.assertEqual(o["p_retenue_kw"], None)
        o = theoretical_conso({"tm_retenu_h": None, "prp_kw": [], "courbes_cph": []})
        self.assertIsNone(o["conso_theorique_l"])                                         # n.d. reste n.d.

    def test_c1_c2_faits_journaliers(self):
        from datetime import date, timedelta

        from fuel_tracking.models import FuelSiteDailyFacts as F
        from fuel_tracking.services import stock_initial_sources as S

        d0 = date(2026, 9, 30)
        for k, (dse, kwh) in enumerate([(9, 50), (10, 60), (30, 70), (None, None)]):   # 30 h : hors bornes ; 30/09 exclu
            F.objects.create(country="Senegal", data_id=7, site_id="CTL_1", date=d0 + timedelta(days=k), dse_runtime_h=dse,
                             dg_production_kwh=kwh)
        rows = [{"site_id": "CTL_1", "stock": {"date_initial": "2026-09-30", "date_final": "2026-10-03"}}]
        lines = {"CTL_1": {"ini": {"periode": ["2026-09-30", "2026-10-03"]}, "fin": {"periode": ["2026-09-30", "2026-10-03"]}}}
        out = S._fms_runtimes(rows, lines)["CTL_1"]
        self.assertEqual((out["ctrl"], out["ctrl_jours"], out["kwh_jours"]), (10.0, 1, [60.0, 70.0]))

    def test_c3_rectifier_report_hors_reseau(self):
        from datetime import date
        from unittest import mock

        from django.core.cache import cache

        from fuel_tracking.models import FuelSiteInventory as INV
        from fuel_tracking.services import stock_initial_sources as S

        cache.clear()
        INV.objects.create(country="Senegal", data_id=41, site_id="OFF_9", grid_supply="OFF GRID", dg_count=1)
        rt = {"OFF_9": {"jours": 3, "_span": (date(2026, 9, 30), date(2026, 10, 3)), "rect": None, "rect_off_grid": True},
              "ON_9": {"jours": 3, "_span": (date(2026, 9, 30), date(2026, 10, 3)), "rect": None, "rect_off_grid": False}}
        raw = [(41, date(2026, 9, 30), 2.0, 10.0),      # jour initial : exclu
               (41, date(2026, 10, 1), 2.0, 10.0),      # 5 h
               (41, date(2026, 10, 2), 1.0, 30.0),      # 30 h → borné à 24 h
               (41, date(2026, 10, 3), 0.0, 5.0)]       # puissance 0 : non compté
        cur = mock.Mock(fetchall=mock.Mock(return_value=raw))
        conn = mock.Mock(cursor=mock.Mock(return_value=cur))
        with mock.patch("fuel_tracking.services.fuel_daily_facts_snowflake._connect", return_value=conn):
            self.assertIsNone(S._rect_report_fill(rt, fetch=True))
        self.assertEqual((rt["OFF_9"]["rect"], rt["OFF_9"]["rect_jours"], rt["OFF_9"]["rect_dispo_pct"], rt["OFF_9"]["rect_source"]),
                         (29.0, 2, 66.7, S.RECT_HOURS_SRC_REPORT))
        self.assertIsNone(rt["ON_9"]["rect"])                                              # sur réseau : jamais lu
        self.assertIn("SELECT", cur.execute.call_args[0][0])
        # 2ᵉ lecture : cache, aucun appel Snowflake
        rt2 = {"OFF_9": {"jours": 3, "_span": (date(2026, 9, 30), date(2026, 10, 3)), "rect": None, "rect_off_grid": True}}
        with mock.patch("fuel_tracking.services.fuel_daily_facts_snowflake._connect", side_effect=AssertionError):
            S._rect_report_fill(rt2, fetch=False)
        self.assertEqual(rt2["OFF_9"]["rect"], 29.0)

    def test_c3_snowflake_indisponible(self):
        from datetime import date
        from unittest import mock

        from django.core.cache import cache

        from fuel_tracking.models import FuelSiteInventory as INV
        from fuel_tracking.services import stock_initial_sources as S

        cache.clear()
        INV.objects.create(country="Senegal", data_id=42, site_id="OFF_8", grid_supply="OFF GRID", dg_count=1)
        rt = {"OFF_8": {"jours": 3, "_span": (date(2026, 9, 30), date(2026, 10, 3)), "rect": None, "rect_off_grid": True}}
        with mock.patch("fuel_tracking.services.fuel_daily_facts_snowflake._connect", side_effect=RuntimeError("x")):
            err = S._rect_report_fill(rt, fetch=True)
        self.assertIn("RECTIFIER_REPORT", err)
        self.assertIsNone(rt["OFF_8"]["rect"])                                             # n.d., jamais 0
        self.assertIn("Snowflake indisponible", rt["OFF_8"]["rect_motif"])


class TargetCalcImportTests(TmpRootMixin, TestCase):
    def setUp(self):
        super().setUp()
        from django.core.cache import cache

        cache.clear()

    def test_reimport_meme_fichier_apres_changement_de_regle(self):
        """Fichier importé avec l'ancienne règle : le réimporter (même empreinte) le recalcule au lieu d'un rejet « doublon » ;
        une fois recalculé avec la règle en vigueur, un nouveau réimport redevient un doublon."""
        from fuel_tracking.models import FuelImportBatch as B, FuelRegistryCorrection
        from fuel_tracking.services import fuel_targets_calc as TC
        from fuel_tracking.services import stock_import_pipeline as P

        data = xlsx(targets_workbook())
        v1 = P.process_bytes(data, "Targets.xlsx", "TARGET_FUEL", origin="UPLOAD")
        B.objects.filter(pk=v1.pk).update(summary={**v1.summary, "regle": "target-fuel-calc-v1"})
        v2 = P.process_bytes(data, "Targets.xlsx", "TARGET_FUEL", origin="UPLOAD")
        self.assertEqual((v2.status, v2.summary["regle"], v2.relaunch_of_id), ("ACCEPTED", TC.RULE, v1.pk), v2.status_message)
        self.assertIn("target-fuel-calc-v1", v2.relaunch_reason)
        self.assertTrue(FuelRegistryCorrection.objects.filter(entity="BATCH", entity_id=v1.pk, action="RELAUNCH").exists())
        self.assertEqual(TC.batch_for("2026-10").pk, v2.pk)                     # le lot recalculé est celui en vigueur
        again = P.process_bytes(data, "Targets.xlsx", "TARGET_FUEL", origin="UPLOAD")
        self.assertEqual((again.status, again.duplicate_of_id), ("REJECTED", v1.pk))
        self.assertEqual(TC.batch_for("2026-10").pk, v2.pk)

    def test_import_et_lecture_par_mois(self):
        from fuel_tracking.models import FuelImportRow, FuelSiteTarget
        from fuel_tracking.services import fuel_targets_calc as TC
        from fuel_tracking.services import stock_import_pipeline as P

        b = P.process_bytes(xlsx(targets_workbook()), "ESCO Senegal_Fuel & Grid Targets.xlsx", "TARGET_FUEL", origin="UPLOAD")
        self.assertEqual(b.status, "ACCEPTED", b.status_message)
        self.assertEqual({k: b.summary[k] for k in ("format", "date_facture", "sites", "redevance_non_facturee", "targets_kpis",
                                                     "targets_abaque", "non_calculables")},
                         {"format": TC.FORMAT, "date_facture": "2026-10-01", "sites": 5, "redevance_non_facturee": 1,
                          "targets_kpis": 1, "targets_abaque": 1, "non_calculables": 2})
        self.assertEqual(FuelImportRow.objects.filter(batch=b).count(), 5)
        self.assertFalse(FuelSiteTarget.objects.exists())                 # écran Comparaison non touché
        self.assertIsNone(TC.targets_for("2026-09"))                      # date facture postérieure au mois
        t = TC.targets_for("2026-11")
        self.assertAlmostEqual(t["sites"]["KLK_0497"]["target_mensuel_l"], 724.833333, places=5)
        self.assertEqual(t["sites"]["ZIG_0349"]["motif"], TC.MOTIF_NON_FACTUREE)

    def test_api_liste_par_site(self):
        from fuel_tracking.services import fuel_targets_calc as TC
        from fuel_tracking.services import stock_import_pipeline as P

        api = APIClient()
        api.force_authenticate(get_user_model().objects.create_user(username="lecteur_targets", password="x"))
        r = api.get("/api/fuel-tracking/stock/targets-calcules/")
        self.assertEqual((r.status_code, r.data["fichier"], r.data["data"]), (200, None, []))   # aucun fichier : rien d'inventé
        P.process_bytes(xlsx(targets_workbook()), "Targets.xlsx", "TARGET_FUEL", origin="UPLOAD")
        r = api.get("/api/fuel-tracking/stock/targets-calcules/")
        self.assertEqual((r.data["fichier"]["date_facture"], r.data["fichier"]["sites"], r.data["pagination"]["total"]), ("2026-10-01", 5, 5))
        klk = next(x for x in r.data["data"] if x["site_id"] == "KLK_0497")
        self.assertEqual((klk["typologie_facturee"], klk["puissance_facturee"], klk["redevance_fuel"], klk["statut"], klk["methode"]),
                         ("A_Ax_S6", 1000.0, "Oui", "target", TC.M_KPI))
        r = api.get("/api/fuel-tracking/stock/targets-calcules/", {"filtre": "non_facturee"})
        self.assertEqual([x["site_id"] for x in r.data["data"]], ["ZIG_0349"])
        self.assertEqual(r.data["data"][0]["typologie_facturee"], "A_Ax_S6")       # typologie / puissance affichées même sans target
        r = api.get("/api/fuel-tracking/stock/targets-calcules/", {"q": "dkr"})
        self.assertEqual(sorted(x["site_id"] for x in r.data["data"]), ["DKR_0002", "DKR_0003"])
        self.assertEqual(api.get("/api/fuel-tracking/stock/targets-calcules/", {"filtre": "x"}).status_code, 400)

    def test_fichier_sans_onglets_reconnus(self):
        from fuel_tracking.services import stock_import_pipeline as P

        b = P.process_bytes(xlsx({"Feuil1": [["a", "b"]]}), "autre.xlsx", "TARGET_FUEL", origin="UPLOAD")
        self.assertEqual(b.status, "FAILED")
        self.assertIn("fichier de target fuel non reconnu", b.status_message)


class EnocReadingRefuelTests(SimpleTestCase):
    """Relevé ENOC retenu : le plus récent du jour entre gardien et refueling (règle validée le 30/11/2026)."""

    @staticmethod
    def mov(**kw):
        base = {"id": 1, "site_id_resolved": "MBR_1018", "enoc_reference": "FUEL-X", "type_family": "TOTAL_CARD", "raw_status": "done",
                "requested_at": None, "actual_operation_at": None, "planned_at": None, "approved_at": None, "tank_level_before_l": None,
                "tank_level_before_cm": None, "tank_level_after_l": None, "tank_level_after_cm": None, "actual_quantity_l": None,
                "approved_quantity_l": None, "generator_hourmeter_before_h": None, "generator_hourmeter_after_h": None}
        return {**base, **kw}

    def test_cas_enoc_des_captures(self):
        from fuel_tracking.services import stock_initial_sources as S

        d = date(2026, 11, 19)
        gv = self.mov(enoc_reference="FUEL-261119-GV", requested_at=datetime(2026, 11, 19, 17, 34), tank_level_before_l=0,
                      generator_hourmeter_before_h=0, actual_operation_at=datetime(2026, 11, 19, 22, 1), tank_level_after_l=100,
                      tank_level_after_cm=13.5, actual_quantity_l=100, generator_hourmeter_after_h=15295)
        hn = self.mov(id=2, site_id_resolved="MBR_1272", enoc_reference="FUEL-261119-HN", raw_status="validated",
                      requested_at=datetime(2026, 11, 19, 23, 4), planned_at=datetime(2026, 11, 19, 23, 3), tank_level_before_l=2,
                      approved_quantity_l=100, generator_hourmeter_before_h=135)
        rr = S.refuel_readings([gv, hn])
        r1 = S.enoc_reading(None, rr[("MBR_1018", d)])
        self.assertEqual((r1["litres"], r1["compteur"], r1["source"], r1["releve"]["type"]), (100.0, 15295.0, S.SRC_REFUEL, "apres"))
        self.assertEqual(r1["ecartes"], ["niveau avant 0 L sans hauteur (FUEL-261119-GV)"])   # 0 L sans cm : pas une mesure
        r2 = S.enoc_reading(None, rr[("MBR_1272", d)])
        self.assertEqual((r2["litres"], r2["releve"]["type"]), (2.0, "avant"))               # avant 23:04 plus récent que prévu 23:03
        self.assertIn({"heure": "2026-11-19T23:03", "type": "apres_estime", "litres": 102.0, "compteur": None, "quantite_l": 100.0,
                       "ref": "FUEL-261119-HN", "mouvement": 2, "famille": "TOTAL_CARD"}, rr[("MBR_1272", d)])

    def test_ticket_sans_niveau_apres_terrain_sinon_avant_plus_approuve(self):
        """FUEL-261001-OA (STL_0982) : validé, non clôturé, niveau avant « — L / 3 cm », 200 L approuvés. Règle du 03/12/2026 :
        une hauteur en cm n'est jamais lue comme des litres ; sans niveau après livraison → relevé de terrain s'il existe,
        sinon niveau avant (L) + quantité approuvée."""
        from fuel_tracking.services import stock_initial_sources as S

        d = date(2026, 10, 2)
        oa = self.mov(site_id_resolved="STL_0982", enoc_reference="FUEL-261001-OA", raw_status="validated",
                      requested_at=datetime(2026, 10, 1, 18, 56), planned_at=datetime(2026, 10, 2, 0, 0), approved_at=datetime(2026, 10, 5, 13, 33),
                      tank_level_before_l=None, tank_level_before_cm=3, approved_quantity_l=200)
        self.assertEqual(S.refuel_readings([oa]), {})                                     # 3 cm seuls : ni « 3 L », ni estimation 203 L
        g = S.enoc_reading(None, S.refuel_readings([oa]).get(("STL_0982", d)))
        self.assertEqual(S.enoc_litres_retenables(g, 477.0), (None, None))
        # copie ENOC avec la hauteur recopiée dans le champ litres (3 L / 3 cm) : écartée, jamais 3 + 200 = 203 L
        rr = S.refuel_readings([{**oa, "tank_level_before_l": 3}])[("STL_0982", date(2026, 10, 1))]
        self.assertEqual([x["type"] for x in rr], ["ecarte"])
        self.assertIn("hauteur recopiée en litres", rr[0]["motif"])
        # même ticket avec un niveau avant EN LITRES : estimation avant + approuvée, mais le relevé de terrain passe devant
        oa_l = {**oa, "tank_level_before_l": 50}
        g = S.enoc_reading(None, S.refuel_readings([oa_l])[("STL_0982", d)])
        self.assertEqual((g["litres"], g["releve"]["type"]), (250.0, "apres_estime"))
        lit, motif = S.enoc_litres_retenables(g, 477.0)
        self.assertIsNone(lit)
        self.assertIn("non clôturé : relevé de terrain retenu", motif)
        self.assertEqual(S.enoc_litres_retenables(g, None), (250.0, None))               # pas de terrain : avant + approuvée
        # ticket clôturé avec niveau après : la valeur ENOC reste prioritaire sur le terrain
        clos = {**oa_l, "raw_status": "done", "actual_operation_at": datetime(2026, 10, 2, 10, 0), "tank_level_after_l": 248, "actual_quantity_l": 200}
        g = S.enoc_reading(None, S.refuel_readings([clos])[("STL_0982", d)])
        self.assertEqual(S.enoc_litres_retenables(g, 477.0), (248.0, None))

    def test_ticket_cloture_sans_niveau_apres_terrain_prioritaire(self):
        """SUIVI-2610-0095 (STL_0633) : ticket « Terminée », niveau avant 20 L / 1 cm, 100 L approuvés, clôture non détaillée
        (aucun niveau après mesuré). Règle du 04/12/2026 : estimation 120 L seulement ; le relevé de terrain (1 312 L) passe devant."""
        from fuel_tracking.services import stock_initial_sources as S

        d = date(2026, 10, 2)
        base = self.mov(site_id_resolved="STL_0633", enoc_reference="SUIVI-2610-0095", raw_status="done",
                        requested_at=datetime(2026, 10, 2, 0, 0), actual_operation_at=datetime(2026, 10, 2, 0, 0),
                        tank_level_before_l=20, tank_level_before_cm=1, approved_quantity_l=100, generator_hourmeter_before_h=1615.57)
        for cas in (base,                                                                # aucun niveau après
                    {**base, "tank_level_after_l": 120, "actual_quantity_l": 100},       # niveau après = avant + quantité, sans cm
                    {**base, "tank_level_after_l": 118, "field_sources": {"level_after_l": "request.level_after_liters"}}):  # lu dans la demande
            g = S.enoc_reading(None, S.refuel_readings([cas])[("STL_0633", d)])
            self.assertEqual((g["litres"], g["releve"]["type"]), (120.0 if cas.get("tank_level_after_l") != 118 else 120.0, "apres_estime"))
            lit, motif = S.enoc_litres_retenables(g, 1312.0)
            self.assertIsNone(lit)
            self.assertIn("clôturé sans niveau après ravitaillement déclaré", motif)
            # règle du 05/12/2026 : ticket clôturé sans niveau après → relevé de terrain ; pas de terrain → rien d'ENOC
            lit, motif = S.enoc_litres_retenables(g, None)
            self.assertIsNone(lit)
            self.assertIn("pas de relevé de terrain", motif)
        # niveau après mesuré à la jauge (hauteur en cm) : ENOC reste prioritaire
        mes = {**base, "tank_level_after_l": 120, "tank_level_after_cm": 15, "actual_quantity_l": 100}
        g = S.enoc_reading(None, S.refuel_readings([mes])[("STL_0633", d)])
        self.assertEqual((g["releve"]["type"], S.enoc_litres_retenables(g, 1312.0)), ("apres", (120.0, None)))

    def test_algo_enoc_du_05_12_2026(self):
        """Algo du Fuel Manager (05/12/2026). Ticket non clôturé : relevé de terrain, sinon niveau avant + quantité approuvée.
        Ticket clôturé : niveau après déclaré, sinon relevé de terrain. Cas KLK_0497 (SUIVI-2610-0185, « Terminée », import du
        suivi refueling, niveau avant 40 L / 2 cm, 200 L approuvés, pas de niveau après) : 1 088 L du terrain, jamais 40 L."""
        from fuel_tracking.services import stock_initial_sources as S

        d = date(2026, 10, 5)
        klk = self.mov(site_id_resolved="KLK_0497", enoc_reference="SUIVI-2610-0185", raw_status="done",
                       requested_at=datetime(2026, 10, 5), approved_at=datetime(2026, 10, 5), actual_operation_at=datetime(2026, 10, 5),
                       tank_level_before_l=40, tank_level_before_cm=2, approved_quantity_l=200, generator_hourmeter_before_h=325,
                       comment="Import suivi refueling Octobre 2026 (Ajout Total) - Appoint Carburant")
        g = S.enoc_reading(None, S.refuel_readings([klk])[("KLK_0497", d)])
        lit, motif = S.enoc_litres_retenables(g, 1088.0)
        self.assertIsNone(lit)
        self.assertIn("relevé de terrain retenu", motif)
        self.assertEqual(g["compteur"], 325.0)                                          # le compteur reste utilisable
        # ticket clôturé dont le jour du relevé ne porte que le niveau AVANT (opération le lendemain) : terrain, jamais l'avant
        lend = {**klk, "comment": None, "actual_operation_at": datetime(2026, 10, 6, 9, 0), "tank_level_after_l": 235,
                "tank_level_after_cm": 30, "actual_quantity_l": 200}
        g = S.enoc_reading(None, S.refuel_readings([lend])[("KLK_0497", d)])
        self.assertEqual((g["releve"]["type"], S.enoc_litres_retenables(g, 1088.0)[0]), ("avant", None))
        # le lendemain, le niveau après déclaré est retenu, même si un relevé de terrain existe
        g = S.enoc_reading(None, S.refuel_readings([lend])[("KLK_0497", date(2026, 10, 6))])
        self.assertEqual(S.enoc_litres_retenables(g, 1088.0), (235.0, None))
        # ticket NON clôturé (validé) le jour de la demande : terrain s'il existe, sinon avant + approuvée
        val = {**klk, "raw_status": "validated", "actual_operation_at": None, "comment": None, "planned_at": datetime(2026, 10, 7)}
        g = S.enoc_reading(None, S.refuel_readings([val])[("KLK_0497", d)])
        self.assertEqual(g["releve"]["type"], "avant")
        self.assertIsNone(S.enoc_litres_retenables(g, 1088.0)[0])
        self.assertEqual(S.enoc_litres_retenables(g, None), (240.0, None))
        # gardien : inchangé
        self.assertEqual(S.enoc_litres_retenables(S.enoc_reading({"litres": 55.0, "heure": "2026-10-05T08:00"}, None), 1088.0), (55.0, None))

    def test_ticket_importe_suivi_refueling(self):
        """SUIVI-2610-0095 tel qu'il est dans notre copie ENOC (sortie enoc_ticket du 04/12/2026) : opération du 02/10 avec
        niveau après 120 L / 5 cm et compteur 1 796 h, mais demande créée le 03/12 par l'import du fichier « Suivi refueling »
        → pas une clôture technicien : terrain (1 312 L) prioritaire ; niveau avant daté du 02/10, jamais du 03/12."""
        from datetime import timezone as tz

        from fuel_tracking.services import stock_initial_sources as S

        m = self.mov(site_id_resolved="STL_0633", enoc_reference="SUIVI-2610-0095", raw_status="done",
                     requested_at=datetime(2026, 12, 3, 12, 4, tzinfo=tz.utc), approved_at=datetime(2026, 10, 2, tzinfo=tz.utc),
                     planned_at=datetime(2026, 10, 2, tzinfo=tz.utc), actual_operation_at=datetime(2026, 10, 2, tzinfo=tz.utc),
                     approved_quantity_l=100, actual_quantity_l=100, tank_level_before_l=20, tank_level_before_cm=1,
                     tank_level_after_l=120, tank_level_after_cm=5, generator_hourmeter_before_h=1615.57,
                     generator_hourmeter_after_h=1796, field_sources={"level_after_l": "operation.level_after_l"},
                     comment="Import suivi refueling Octobre 2026 (Ajout Total) - Appoint carburant")
        rr = S.refuel_readings([m])
        self.assertNotIn(("STL_0633", date(2026, 12, 3)), rr)                           # rien daté du jour de l'import
        g = S.enoc_reading(None, rr[("STL_0633", date(2026, 10, 2))])
        self.assertEqual((g["litres"], g["releve"]["type"], g["compteur"]), (120.0, "apres_estime", 1796.0))
        lit, motif = S.enoc_litres_retenables(g, 1312.0)
        self.assertIsNone(lit)
        self.assertIn("import du suivi refueling", motif)
        # même ticket détecté sans l'observation : créé plus d'un jour après l'opération
        g = S.enoc_reading(None, S.refuel_readings([{**m, "comment": None}])[("STL_0633", date(2026, 10, 2))])
        self.assertEqual(g["releve"]["type"], "apres_estime")
        # ticket clôturé par le technicien (créé avant l'opération) avec 120 L / 5 cm : ENOC prioritaire
        tech = {**m, "comment": None, "requested_at": datetime(2026, 10, 1, 18, 0, tzinfo=tz.utc)}
        g = S.enoc_reading(None, S.refuel_readings([tech])[("STL_0633", date(2026, 10, 2))])
        self.assertEqual(S.enoc_litres_retenables(g, 1312.0), (120.0, None))

    def test_plus_recent_entre_gardien_et_refueling(self):
        from fuel_tracking.services import stock_initial_sources as S

        refuel = [{"type": "apres", "heure": "2026-11-19T22:01", "litres": 100.0, "compteur": None}]
        r = S.enoc_reading({"litres": 40.0, "compteur": 900.0, "heure": "2026-11-19T08:00"}, refuel)
        self.assertEqual((r["litres"], r["source"], r["compteur"], r["source_compteur"]), (100.0, S.SRC_REFUEL, 900.0, S.SRC_GUARD))
        r = S.enoc_reading({"litres": 40.0, "compteur": None, "heure": "2026-11-19T23:30"}, refuel)
        self.assertEqual((r["litres"], r["source"]), (40.0, S.SRC_GUARD))
        r = S.enoc_reading(None, None)
        self.assertEqual((r["litres"], r["compteur"], r["source"]), (None, None, None))

    def test_niveau_apres_incoherent_et_rejet(self):
        from fuel_tracking.services import stock_initial_sources as S

        t = datetime(2026, 7, 16, 10, 0)
        bad = self.mov(requested_at=t, tank_level_before_l=6, actual_operation_at=t + timedelta(hours=2), tank_level_after_l=16,
                       actual_quantity_l=200)
        rej = self.mov(id=3, raw_status="rejected", requested_at=t, tank_level_before_l=500)
        rr = S.refuel_readings([bad, rej])[("MBR_1018", t.date())]
        r = S.enoc_reading(None, rr)
        self.assertEqual((r["litres"], r["releve"]["type"]), (6.0, "avant"))   # après 16 L ≠ 6 + 200 : écarté ; rejetée ignorée
        self.assertIn("niveau après écarté", r["ecartes"][0])

    def test_compteur_garde_sans_niveau(self):
        from fuel_tracking.services import stock_initial_sources as S

        t = datetime(2026, 9, 30, 9, 0)
        # niveau avant absent, compteur avant 4 210 h ; niveau après 0 L sans cm, compteur après 4 212,5 h
        sans = self.mov(requested_at=t, generator_hourmeter_before_h=4210, actual_operation_at=t + timedelta(hours=3),
                        tank_level_after_l=0, actual_quantity_l=150, generator_hourmeter_after_h=4212.5)
        r = S.enoc_reading(None, S.refuel_readings([sans])[("MBR_1018", t.date())])
        self.assertEqual((r["litres"], r["source"]), (None, None))                       # aucun niveau utilisable : jamais 0
        self.assertEqual((r["compteur"], r["source_compteur"], r["releve_compteur"]["type"]), (4212.5, S.SRC_REFUEL, "apres"))
        # niveau après incohérent : niveau écarté, compteur après gardé
        bad = self.mov(id=2, requested_at=t, tank_level_before_l=6, actual_operation_at=t + timedelta(hours=2), tank_level_after_l=16,
                       actual_quantity_l=200, generator_hourmeter_after_h=880)
        r = S.enoc_reading(None, S.refuel_readings([bad])[("MBR_1018", t.date())])
        self.assertEqual((r["litres"], r["releve"]["type"], r["compteur"]), (6.0, "avant", 880.0))
        # compteur 0 h et niveau absent : rien
        self.assertEqual(S.refuel_readings([self.mov(id=3, requested_at=t, generator_hourmeter_before_h=0)]), {})

    def test_stock_final_ticket_non_cloture_livraison_ajoutee(self):
        """14/12/2026 (KLK_0870) : stock final = ticket validé non clôturé, niveau avant 312 L + 1 688 L approuvés = 2 000 L. La
        livraison est dans le stock final : elle doit être ajoutée aux entrées, par le même chemin que l'écran (_releve_detail)."""
        from datetime import datetime

        from fuel_tracking.services import stock_initial_sources as S

        t = datetime(2026, 11, 19, 18, 14)
        from datetime import timedelta

        # refueling prévu deux jours plus tard : le jour du relevé n'a que le niveau AVANT du ticket (cas de la prod)
        m = self.mov(id=9, enoc_reference="FUEL-261119-YG", type_family="TRUCK", raw_status="validated", requested_at=t,
                     planned_at=t + timedelta(days=2), tank_level_before_l=312, tank_level_before_cm=40, approved_quantity_l=1688)
        g = S.enoc_reading(None, S.refuel_readings([m])[("MBR_1018", t.date())])
        self.assertEqual((g["releve"]["type"], g["releve"]["cloture"]), ("avant", False))
        litres, motif = S.enoc_litres_retenables(g, None)
        self.assertEqual((litres, motif), (2000.0, None))
        r = {"ravitaillement": {"carte_total_l": 0.0, "eydon_l": 0.0},
             "stock_final_sources": {"source": S.SRC_REFUEL, "retenue_l": litres, "releve_enoc": S._releve_detail(g)}}
        S.refuel_double_count(r, {})
        self.assertEqual(r["ravitaillement"]["eydon_l"], 1688.0)
        self.assertEqual([c["delta_l"] for c in r["ravitaillement"]["corrections_refueling"]], [1688.0])

    def test_double_comptage(self):
        from fuel_tracking.services import stock_initial_sources as S

        apres = {"type": "apres", "ref": "FUEL-A", "mouvement": 7, "famille": "TOTAL_CARD", "quantite_l": 100.0}
        r = {"ravitaillement": {"carte_total_l": 300.0, "eydon_l": 0.0},
             "stock_initial_sources": {"source": S.SRC_REFUEL, "releve_enoc": {"releve": apres}},
             "stock_final_sources": {"source": S.SRC_REFUEL, "releve_enoc": {"releve": {**apres, "mouvement": 8, "ref": "FUEL-B",
                                                                                         "type": "apres_estime", "famille": "TRUCK"}}}}
        S.refuel_double_count(r, {7: 100.0})
        rv = r["ravitaillement"]
        self.assertEqual((rv["carte_total_l"], rv["eydon_l"]), (200.0, 100.0))   # initial : retiré ; final non compté : ajouté
        self.assertEqual([c["delta_l"] for c in rv["corrections_refueling"]], [-100.0, 100.0])
        r2 = {"ravitaillement": {"carte_total_l": 300.0}, "stock_final_sources": {"source": S.SRC_FMS, "releve_enoc": {"releve": apres}}}
        S.refuel_double_count(r2, {})
        self.assertEqual((r2["ravitaillement"]["carte_total_l"], r2["ravitaillement"]["corrections_refueling"]), (300.0, None))


class FuelSensorReliabilityTests(SimpleTestCase):
    """Fiabilité Fuel Sensor (affichage seulement) : % de jours fiables sur les 30 jours finissant à la date du relevé, FMS seul."""

    @staticmethod
    def day(**kw):
        return {"statut": "OK", "valides": 288, "aberrants": 0, "premier_l": 500.0, "dernier_l": 500.0, "remplissage": False, **kw}

    def test_taux_et_motifs(self):
        from fuel_tracking.services import stock_initial_sources as S

        d = date(2026, 9, 30)
        days = {d - timedelta(days=i): self.day() for i in range(30)}
        self.assertEqual(S.fms_reliability(days, d)["fiabilite_pct"], 100.0)
        days[d - timedelta(days=1)] = self.day(valides=200)                  # 69 % des mesures
        days[d - timedelta(days=2)] = self.day(statut="LOW_QUALITY")
        days[d - timedelta(days=3)] = self.day(aberrants=2)
        days[d - timedelta(days=4)] = self.day(premier_l=420.0)              # saut de 80 L sans remplissage
        days[d - timedelta(days=5)] = self.day(premier_l=420.0, remplissage=True)   # remplissage : pas un saut
        del days[d - timedelta(days=6)]                                      # pas de données ce jour-là
        f = S.fms_reliability(days, d)
        self.assertEqual((f["fiabilite_jours_fiables"], f["fiabilite_pct"]), (25, 83.3))
        self.assertEqual(f["fiabilite_ecarts"], {"pas de données FMS": 1, "statut qualité non OK": 1, "moins de 90 % de mesures valides": 1,
                                                 "pic isolé / point négatif / hors capacité": 1, "saut de niveau sans remplissage": 1})
        self.assertEqual((f["fiabilite_debut"], f["fiabilite_fin"]), ("2026-09-01", "2026-09-30"))
        self.assertEqual(len(f["fiabilite_criteres"]), 4)

    def test_sans_capteur_nd_jamais_zero(self):
        from fuel_tracking.services import stock_initial_sources as S

        f = S.fms_reliability({date(2026, 8, 1): self.day()}, date(2026, 9, 30))
        self.assertIsNone(f["fiabilite_pct"])
        self.assertIn("aucune donnée FMS", f["fiabilite_motif"])
        self.assertEqual(S._fiab_fields({}, "S_1", None)["fms_fiabilite"]["fiabilite_motif"], "date de relevé absente")


class RuntimeVisibilityTests(MvpBase):
    """Temps de marche GE : visibilité (%) de chaque source ; seules les sources vues sur plus de 50 % de la période sont retenues."""

    @staticmethod
    def e(**kw):
        base = {"tm_jours_periode": 30, "tm_index_fms_h": None, "tm_terrain_h": None, "tm_dg_on_h": None, "tm_dg_on_jours": 0,
                "tm_rectifier_h": None, "tm_rectifier_dispo_pct": None, "tm_rectifier_off_grid": True}
        return {**base, **kw}

    def test_visibility_per_source(self):
        from fuel_tracking.services.stock_initial_sources import retained_runtime as R

        o = R(self.e(tm_index_fms_h=7.3, tm_terrain_h=7.0, tm_dg_on_h=0.0, tm_dg_on_jours=12, tm_rectifier_h=480.3, tm_rectifier_dispo_pct=83.4))
        self.assertEqual((o["tm_index_fms_visibilite_pct"], o["tm_terrain_visibilite_pct"], o["tm_dg_on_visibilite_pct"],
                          o["tm_rectifier_visibilite_pct"]), (100.0, 100.0, 40.0, 83.4))
        self.assertEqual((o["tm_retenu_h"], o["tm_source"]), (7.3, "FMS"))
        self.assertIn("40 % ≤ 50 %", o["tm_dg_on_ecart_motif"])

    def test_dg_on_below_50_pct_no_longer_retained(self):
        from fuel_tracking.services.stock_initial_sources import retained_runtime as R

        # avant : 0,00 h day_dg_on retenu ; 15 jours sur 30 = 50 % → pas « plus de 50 % » → écarté, redresseur hors réseau retenu
        o = R(self.e(tm_dg_on_h=0.0, tm_dg_on_jours=15, tm_rectifier_h=412.83, tm_rectifier_dispo_pct=90.0))
        self.assertEqual((o["tm_retenu_h"], o["tm_source"]), (412.83, "Alarme day_rectifier_on FMS"))
        self.assertEqual(o["tm_sources_ecartees"], ["Alarme day_dg_on FMS (50 %)"])
        o = R(self.e(tm_dg_on_h=6.08, tm_dg_on_jours=16))                               # 53,3 % → retenu
        self.assertEqual((o["tm_retenu_h"], o["tm_source"], o["tm_dg_on_visibilite_pct"]), (6.08, "Alarme day_dg_on FMS", 53.3))

    def test_nothing_visible_enough_is_nd(self):
        from fuel_tracking.services.stock_initial_sources import retained_runtime as R

        o = R(self.e(tm_dg_on_h=0.0, tm_dg_on_jours=3, tm_rectifier_h=10.0, tm_rectifier_dispo_pct=20.0))
        self.assertEqual((o["tm_retenu_h"], o["tm_source"]), (None, None))            # jamais 0 par défaut
        self.assertEqual(len(o["tm_sources_ecartees"]), 2)
        o = R(self.e())
        self.assertEqual((o["tm_retenu_h"], o["tm_dg_on_visibilite_pct"], o["tm_sources_ecartees"]), (None, None, None))

    def test_rectifier_on_grid_still_excluded(self):
        from fuel_tracking.services.stock_initial_sources import retained_runtime as R

        o = R(self.e(tm_rectifier_h=400.0, tm_rectifier_dispo_pct=95.0, tm_rectifier_off_grid=False))
        self.assertEqual((o["tm_retenu_h"], o["tm_rectifier_visibilite_pct"]), (None, 95.0))


class AnalyseSyntheseTests(MvpBase):
    """Synthèse de l'analyse variation de stock Vs estimation théorique : groupes exclusifs, sommes sans inventer de 0."""

    def test_groupes(self):
        from fuel_tracking.services.closing_kpis import analyse_synthese

        A = lambda alerte, t, v, d: {"analyse_variation": {"alerte": alerte, "conso_theorique_retenue_l": t, "variation_l": v, "delta_l": d}}  # noqa: E731
        rows = [A("Conforme", 620.0, 600.0, 20.0), A("Conforme", 100.0, 90.0, 10.0),
                A("En écart", 620.0, 900.0, -280.0), A("Variation négative", 50.0, -200.0, 250.0),
                A("Variation négative", None, -170.0, None),        # alerte prioritaire sur « sans conso théorique »
                A(None, None, 76.84, None), A(None, None, None, None),
                A(None, 30.0, None, None)]
        out = analyse_synthese(rows)
        g = {x["cle"]: x for x in out["groupes"]}
        self.assertEqual((g["certifies"]["sites"], g["certifies"]["conso_theorique_l"], g["certifies"]["variation_l"], g["certifies"]["delta_l"]),
                         (2, 720.0, 690.0, 30.0))
        self.assertEqual((g["alerte"]["sites"], g["alerte"]["conso_theorique_l"], g["alerte"]["sites_theorique"], g["alerte"]["variation_l"],
                          g["alerte"]["delta_l"]), (3, 670.0, 2, 530.0, -30.0))
        self.assertEqual(g["alerte"]["dont"], {"En écart": 1, "Variation négative": 2, "sans conso théorique": 1})
        self.assertEqual((g["sans_theorique"]["sites"], g["sans_theorique"]["conso_theorique_l"], g["sans_theorique"]["variation_l"],
                          g["sans_theorique"]["delta_l"]), (2, None, 76.8, None))           # jamais 0 inventé
        self.assertEqual((g["non_calculables"]["sites"], g["non_calculables"]["conso_theorique_l"]), (1, 30.0))
        self.assertEqual(out["total"]["sites"], len(rows))
        self.assertEqual(sum(x["sites"] for x in out["groupes"]), len(rows))
        # Même périmètre : seuls les 4 sites qui ont les deux valeurs (négative comprise) ; le Total mélange 6 et 6 sites
        m = out["meme_perimetre"]
        self.assertEqual((m["sites"], m["conso_theorique_l"], m["variation_l"]), (4, 1390.0, 1390.0))
        self.assertEqual(m["variation_pct_theorique"], 100.0)


class FuelSensorAvantTests(MvpBase):
    """Colonne « Avant » : ancien calcul (baisses signalées par Snowflake), affichée à côté du nouveau pour comparaison."""

    def test_ancien_calcul(self):
        from fuel_tracking.services.stock_initial_sources import _fuel_sensor_conso_avant as A

        r = A([{"measured_conso_l": 0}] * 28, 28)                   # BKL_0675 : aucune baisse signalée → 0 L
        self.assertEqual((r["conso_fuel_sensor_avant_l"], r["conso_fuel_sensor_avant_baisses"], r["conso_fuel_sensor_avant_reserve"]),
                         (0.0, 0, False))
        r = A([{"measured_conso_l": 0}, {"measured_conso_l": 40.5}, {"measured_conso_l": None}], 4)
        self.assertEqual((r["conso_fuel_sensor_avant_l"], r["conso_fuel_sensor_avant_baisses"], r["conso_fuel_sensor_avant_reserve"]),
                         (40.5, 1, True))
        r = A([], 10)
        self.assertIsNone(r["conso_fuel_sensor_avant_l"])                   # jamais 0 sans mesure


class AuditCorrectifsConsoTests(SimpleTestCase):
    """Commande audit_correctifs_conso : rapport lecture seule (correctifs appliqués, écart à l'objectif, litres manquants)."""

    @staticmethod
    def row(sid, var=None, fs=None, tsrc=None, **e):
        base = {"conso_theorique_l": None, "p_retenue_kw": 5.0, "taux_charge": 0.4, "cph_l_h": 2.0, "tm_retenu_h": None,
                "tm_compteur_a_verifier": False, "tm_rectifier_off_grid": False, "conso_fuel_sensor_l": fs}
        return {"site_id": sid, "estimation_theorique": {**base, **e}, "analyse_variation": {"variation_l": var},
                "analyse_target": {"target_mois_l": 100.0, "target_source": tsrc}, "inventaire": {}}

    def test_rapport(self):
        from fuel_tracking.management.commands.audit_correctifs_conso import CAT_FLAG, CAT_TM_INCOHERENT, CAT_ZERO, report

        rows = [self.row("A", var=500.0, fs=480.0, tsrc="Fichier Fuel & Grid Targets (New Target Senegal …)", conso_theorique_l=150.0,
                         tm_retenu_h=75.0, tm_source="FMS"),
                self.row("B", var=300.0, conso_theorique_l=290.0, tm_retenu_h=145.0, tm_compteur_a_verifier=True,
                         tm_source="relevé de terrain"),
                self.row("C", var=120.0, conso_theorique_l=0.0, tm_retenu_h=0.0, tm_source="FMS"),
                self.row("D", var=200.0, tm_compteur_a_verifier=True, tm_controleur_h=3.0),
                self.row("E", p_retenue_kw=None, tm_rectifier_off_grid=True, tm_rectifier_h=10.0,
                         tm_rectifier_source="GOLD.RECTIFIER_REPORT (énergie ÷ puissance moyenne)")]
        lines, det = report(rows, 1000.0, {"id": 10, "fichier": "T.xlsx", "regle": "target-fuel-calc-v3", "targets_new": 335,
                                           "targets_new_sans_redevance": 29, "targets_kpis": 404, "targets_kpis_sans_redevance": 24,
                                           "targets_abaque": 12})
        txt = "\n".join(lines)
        self.assertEqual([d["categorie"] for d in det], ["Calculé", CAT_FLAG, CAT_ZERO, CAT_TM_INCOHERENT,
                                                         "n.d. — 1. Puissance retenue n.d."])
        self.assertIn("Conso théorique : 440 L sur 3 site(s) / 5", txt)          # n.d. jamais compté comme 0
        self.assertIn("écart 560 L (44 % atteint)", txt)
        self.assertIn("Targets du fichier : KPIs par site 404 (dont 24 sans redevance fuel), New Target 335 (dont 29 sans redevance fuel), abaque 12", txt)
        self.assertIn("C2 compteur à vérifier    : 2 site(s) (dont 1 sans autre source cohérente → n.d.)", txt)
        self.assertIn("C3 RECTIFIER_REPORT       : 1 site(s) hors réseau sur 1", txt)
        self.assertIn("C4 0 h → 0 L              : 1 site(s)", txt)
        self.assertIn("1 site(s) à 0 L (GE à l'arrêt) avec une variation de stock > 50 L : heures possiblement manquantes", txt)
        self.assertIn("1 site(s) calculé(s) à moins de la moitié de la variation de stock", txt)   # A : 150 L pour 500 L
        self.assertEqual(det[0]["target_source"], "New Target Senegal")

    def test_ancienne_regle_et_correctifs_absents(self):
        from fuel_tracking.management.commands.audit_correctifs_conso import report

        r = {"site_id": "X", "estimation_theorique": {"conso_theorique_l": 10.0}, "analyse_target": {}, "analyse_variation": {}}
        txt = "\n".join(report([r], 80000.0, {"id": 8, "fichier": "T.xlsx", "regle": "target-fuel-calc-v1"})[0])
        self.assertIn("ANCIENNE RÈGLE : réimporter le fichier", txt)
        self.assertIn("CORRECTIFS C1-C4 ABSENTS", txt)


class AuditVariationStockTests(SimpleTestCase):
    """Audit : section 4, composantes de la variation de stock et analyse des variations négatives."""

    @staticmethod
    def row(sid, ini, fin, var, src_i="Fuel Sensor FMS (Snowflake)", src_f="Fuel Sensor FMS (Snowflake)", **rv):
        return {"site_id": sid, "estimation_theorique": {"conso_theorique_l": 10.0, "tm_compteur_a_verifier": False},
                "analyse_target": {}, "inventaire": {}, "analyse_variation": {"variation_l": var},
                "stock_initial_sources": {"retenue_l": ini, "source": src_i, "date": "2026-09-30"},
                "stock_final_sources": {"retenue_l": fin, "source": src_f, "date": "2026-10-31"},
                "ravitaillement": {"eydon_l": 0, "carte_total_l": 0, "ajout_l": 0, "retrait_l": 0, "vole_retenu_l": 0,
                                   "vidange_retenu_l": 0, **rv}}

    def test_section_variation(self):
        from fuel_tracking.management.commands.audit_correctifs_conso import report

        rows = [self.row("OK_1", 500.0, 300.0, 400.0, eydon_l=200.0),                          # 500 + 200 − 300 = 400
                self.row("NEG_1", 100.0, 400.0, -300.0, src_f="Relevé de terrain (fichier de clôture)"),   # aucune livraison
                self.row("NEG_2", 200.0, 900.0, -100.0, carte_total_l=600.0),                  # livraison sous-saisie
                {**self.row("ND_1", None, 300.0, None), "analyse_variation": {"variation_l": None,
                                                                               "variation_motif": "stock initial retenu n.d."}}]
        txt = "\n".join(report(rows, 1000.0, None)[0])
        self.assertIn("Variation calculée sur 3 site(s) / 4", txt)
        self.assertIn("stock initial retenu n.d. (1)", txt)
        self.assertIn("Stock initial retenu 800 L + EYDON 200 L + CARTE TOTAL 600 L", txt)
        self.assertIn("= Variation 0 L  (sites avec au moins une livraison : 2 / 3)", txt)
        self.assertIn("Sites à variation NÉGATIVE (2 site(s))", txt)
        self.assertIn("1 site(s) sans aucune livraison enregistrée dont le stock final dépasse le stock initial (-300 L)", txt)
        self.assertIn("1 site(s) avec livraison(s) mais stock final > stock initial + entrées − sorties (-100 L)", txt)
        self.assertIn("Fuel Sensor FMS → relevé de terrain : 1 site(s), -300 L", txt)
        self.assertIn("2026-09-30 → 2026-10-31 : 3", txt)
        self.assertIn("NEG_1      100 L [Fuel Sensor FMS] + 0 L − 0 L − 400 L [relevé de terrain] = -300 L", txt)

    def test_section_releve_terrain(self):
        import os
        import tempfile

        import openpyxl

        from fuel_tracking.management.commands.audit_correctifs_conso import XLSX_TERRAIN, report, write_xlsx

        ko = [{"source": "day_dg_on", "h": 0.0, "ecart_h": 120.0, "tolerance_h": 24.0, "ecart_pct": 100.0, "coherent": False},
              {"source": "index FMS", "h": 118.0, "ecart_h": 2.0, "tolerance_h": 24.0, "ecart_pct": 1.7, "coherent": True}]
        rows = [AuditCorrectifsConsoTests.row("T1", tm_terrain_h=120.0, tm_source="index FMS", tm_terrain_controle="En écart",
                                              tm_terrain_controle_motif="terrain 120 h vs day_dg_on 0 h", tm_terrain_controle_detail=ko),
                AuditCorrectifsConsoTests.row("T2", tm_terrain_h=50.0, tm_terrain_controle="Cohérent",
                                              tm_terrain_controle_detail=[dict(ko[1], h=50.0, ecart_h=0.0)]),
                AuditCorrectifsConsoTests.row("T3")]
        lines, det = report(rows, 1000.0, None)
        txt = "\n".join(lines)
        self.assertIn("-- 5. Relevé de terrain Vs FMS", txt)
        self.assertIn("Sites : 3 — ", txt)
        self.assertIn("Relevé de terrain absent 1", txt)                         # absent jamais compté comme cohérent
        self.assertIn("vs day_dg_on", txt)
        self.assertIn("1 site(s) comparé(s), 0 cohérent(s), 1 en écart (terrain − source cumulé +120 h)", txt)
        self.assertIn("T1         terrain 120 h vs day_dg_on 0 h — retenu : index FMS", txt)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.xlsx")
            write_xlsx(p, lines, det)
            ws = openpyxl.load_workbook(p)["Relevé terrain vs FMS"]
            self.assertEqual([c.value for c in ws[1]], [h for h, _ in XLSX_TERRAIN])
            self.assertEqual([(ws.cell(i, 1).value, ws.cell(i, 5).value) for i in (2, 3)], [("T1", "En écart"), ("T2", "Cohérent")])
            self.assertEqual(ws.max_row, 3)

    def test_comparaison_avec_audit_precedent(self):
        import os
        import tempfile

        import openpyxl

        from fuel_tracking.management.commands.audit_correctifs_conso import compare_section, read_previous, report, write_xlsx

        R = AuditCorrectifsConsoTests.row
        avant = [R("A", conso_theorique_l=100.0, tm_retenu_h=50.0), R("B", conso_theorique_l=40.0, tm_retenu_h=20.0),
                 R("GONE", conso_theorique_l=10.0, tm_retenu_h=5.0)]
        avant[1]["analyse_target"]["target_mois_l"] = None
        apres = [R("A", conso_theorique_l=120.0, tm_retenu_h=60.0), R("B", conso_theorique_l=40.0, tm_retenu_h=20.0), R("NEW")]
        apres[0]["analyse_target"]["target_mois_l"] = 150.0
        with tempfile.TemporaryDirectory() as d:
            p0, p1 = os.path.join(d, "avant.xlsx"), os.path.join(d, "apres.xlsx")
            lines, det = report(avant, 1000.0, None)
            write_xlsx(p0, lines, det)
            prev = read_previous(p0)
            self.assertEqual(prev["A"]["target"], 100.0)
            self.assertIsNone(prev["B"]["target"])
            lines, det = report(apres, 1000.0, None)
            more, comp = compare_section(prev, det, "avant.xlsx")
            by = {c["site_id"]: c for c in comp}
            self.assertEqual((by["A"]["changement_target"], by["A"]["ecart_target_l"], by["A"]["ecart_conso_l"]), ("Hausse", 50.0, 20.0))
            self.assertEqual(by["B"]["changement_target"], "Gagne une valeur")
            self.assertEqual((by["NEW"]["presence"], by["GONE"]["presence"]), ("Nouveau site", "Absent maintenant"))
            self.assertEqual(by["NEW"]["changement_conso"], "Toujours n.d.")          # n.d. des deux côtés : jamais 0
            txt = "\n".join(more)
            self.assertIn("-- 6. Comparaison avec l'audit précédent (avant.xlsx) --", txt)
            self.assertIn("Target du mois : 2 site(s), 200 L → 3 site(s), 350 L (écart 150 L)", txt)
            write_xlsx(p1, lines + more, det, comp)
            wb = openpyxl.load_workbook(p1)
            self.assertEqual(wb.sheetnames[1], "Comparaison")
            self.assertEqual(wb["Comparaison"].max_row, 5)

            # Onglet « Différences » : chaque valeur modifiée, site par site et champ par champ (n.d. jamais lu comme 0)
            from fuel_tracking.management.commands.audit_correctifs_conso import field_differences

            diffs = field_differences(prev, det)
            got = {(x["site_id"], x["champ"]): x for x in diffs}
            self.assertEqual((got[("A", "Conso théorique (L)")]["changement"], got[("A", "Conso théorique (L)")]["ecart"]), ("Hausse", 20.0))
            self.assertEqual(got[("A", "TM retenu (h)")]["ecart"], 10.0)
            self.assertEqual(got[("B", "Target du mois (L)")]["changement"], "Gagne une valeur")
            self.assertFalse(any(x["site_id"] == "B" and x["champ"] == "Conso théorique (L)" for x in diffs))   # inchangé
            self.assertEqual((got[("NEW", "(site)")]["changement"], got[("GONE", "(site)")]["changement"]),
                             ("Nouveau site", "Absent maintenant"))
            self.assertIn("Différences champ par champ", txt)
            write_xlsx(p1, lines + more, det, comp, diffs)
            wb = openpyxl.load_workbook(p1)
            self.assertEqual(wb.sheetnames[:3], ["Synthèse", "Comparaison", "Différences"])
            ws = wb["Différences"]
            self.assertEqual([c.value for c in ws[1]][:8], ["Site ID", "Nom du site", "Région", "Champ", "Avant", "Après",
                                                            "Écart (après − avant)", "Changement"])
            self.assertEqual(ws.max_row, len(diffs) + 1)
            by_site = {c.value: r for r, c in enumerate(wb["Comparaison"]["A"], start=1)}
            hdr = [c.value for c in wb["Comparaison"][1]]
            self.assertGreaterEqual(wb["Comparaison"].cell(by_site["A"], hdr.index("Nb de champs modifiés") + 1).value, 2)

    def test_excel_onglet_variation_negative(self):
        import os
        import tempfile

        import openpyxl

        from fuel_tracking.management.commands.audit_correctifs_conso import report, write_xlsx

        lines, det = report([self.row("NEG_1", 100.0, 400.0, -300.0), self.row("OK_1", 500.0, 300.0, 200.0)], 1000.0, None)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.xlsx")
            write_xlsx(p, lines, det)
            wb = openpyxl.load_workbook(p)
            self.assertEqual(wb.sheetnames, ["Synthèse", "Par site", "Variation négative", "Relevé terrain vs FMS"])
            ws = wb["Variation négative"]
            self.assertEqual((ws.max_row, ws["A2"].value, ws["Q2"].value), (2, "NEG_1", -300.0))


class FiabiliteCapteursImportTests(TestCase):
    """Fichier « Fiabilité capteurs » du Fuel Manager : Site Id, Site name, fuel sensor fiable (Oui/Non), débitmètre fiable (Oui/Non)."""

    def _xlsx(self, rows):
        import io

        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.title = "Fiabilité"
        ws.append(["Site Id", "Site name",
                   "Statut de fiabilité [capteur remontant les données exactes du niveau de carburant] du fuel sensor (Oui/Non)",
                   "Statut de fiabilité [capteur remontant les données exactes du débit de carburant] du débitmètre (Oui/Non)"])
        for r in rows:
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    def test_import_and_latest_file_wins(self):
        from core.models import Site
        from fuel_tracking.services import fiabilite_capteurs as FC
        from fuel_tracking.services import stock_import_pipeline as P

        for sid in ("DKR_0001", "DKR_0002", "DKR_0003"):
            Site.objects.create(site_id=sid, name=sid)
        b = P.process_bytes(self._xlsx([["DKR_0001", "Dakar 1", "Oui", "Non"], ["DKR_0002", "Dakar 2", "non", ""],
                                         ["DKR_0003", "Dakar 3", "peut-être", "Oui"], ["DKR_0001", "doublon", "Non", "Non"],
                                         ["THS_9999", "inconnu", "Oui", "Oui"]]), "fiabilite.xlsx", "FIABILITE_CAPTEURS", origin="UPLOAD", move_files=False)
        st = FC.statuts()
        self.assertEqual(st["DKR_0001"]["fuel_sensor"], True)            # première occurrence conservée
        self.assertEqual(st["DKR_0001"]["debitmetre"], False)
        self.assertEqual((st["DKR_0002"]["fuel_sensor"], st["DKR_0002"]["debitmetre"]), (False, None))   # vide = non renseigné
        self.assertNotIn("DKR_0003", st)                                  # « peut-être » : ligne rejetée, jamais devinée
        # Lot R2 (17/12/2026) : site inconnu de Gestion des sites → ligne EN ATTENTE, jamais chargée (avant : identifiant brut)
        self.assertNotIn("THS_9999", st)
        self.assertEqual((b.summary["rejetees"], b.summary["doublons"], b.summary["sites_inconnus"]), (1, 1, 1))
        from fuel_tracking.models import FuelImportRow
        from fuel_tracking.services.sites_en_attente import reprendre

        self.assertEqual(FuelImportRow.objects.get(batch=b, site_id_raw="THS_9999").validation_status, "PENDING")
        Site.objects.create(site_id="THS_9999", name="Thiès")            # le site est créé : la ligne est reprise sans réimport
        self.assertEqual(reprendre(), {"FIABILITE_CAPTEURS": ["THS_9999"]})
        self.assertEqual(FC.statuts()["THS_9999"]["fuel_sensor"], True)
        P.process_bytes(self._xlsx([["DKR_0001", "Dakar 1", "Non", "Non"]]), "fiabilite_v2.xlsx", "FIABILITE_CAPTEURS", origin="UPLOAD", move_files=False)
        st = FC.statuts()
        self.assertEqual(st["DKR_0001"]["fuel_sensor"], False)           # le dernier fichier remplace le précédent
        self.assertNotIn("DKR_0002", st)

    def test_format_fuel_manager_oui_non_non_installe(self):
        """Fichier « ESCO_SN_Fuel_Sensor_Level_Status » du 02/12/2026 : 5 colonnes, OUI / NON / NON INSTALLE, pas de colonne débitmètre."""
        import io

        from openpyxl import Workbook

        from fuel_tracking.services import fiabilite_capteurs as FC
        from fuel_tracking.services import stock_import_pipeline as P

        wb = Workbook()
        ws = wb.active
        ws.title = "Database"
        ws.append(["Site ID", "Site Name", "Fuel Level [Liters]", "Last data receiving time and date - from FS [dd-mm-yyyy hh:mm]",
                   "Données Fuel Sensor Fiables\n[OUI/NON/NON INSTALLE]"])
        for r in (["DKR_0028", "ALMADIES08", "0DG", None, "NON INSTALLE"], ["DKR_0047", "CICAD01", 20, "02-12-2026 13:35", "NON"],
                  ["DKR_0099", "X", 310, "02-12-2026 10:00", "OUI"], ["DKR_0100", "Y", "NM", 0, "PAS INSTALLE"]):
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        b = P.process_bytes(buf.getvalue(), "ESCO_SN_Fuel_Sensor_Level_Status_v02122026.xlsx", "FIABILITE_CAPTEURS", origin="UPLOAD", move_files=False)
        self.assertEqual((b.summary["fuel_sensor_oui"], b.summary["fuel_sensor_non"], b.summary["fuel_sensor_non_installe"], b.summary["rejetees"]), (1, 3, 2, 0))
        st = FC.statuts()
        self.assertEqual([st[k]["statut"] for k in ("DKR_0028", "DKR_0047", "DKR_0099", "DKR_0100")], ["NON INSTALLÉ", "NON", "OUI", "NON INSTALLÉ"])
        self.assertEqual((st["DKR_0099"]["fuel_sensor"], st["DKR_0028"]["fuel_sensor"]), (True, False))
        c = FC.champs_site(st, "DKR_0047")
        self.assertEqual((c["fuel_sensor_fiable"], c["fuel_sensor_fiable_detail"]["derniere_donnee_fs"], c["fuel_sensor_fiable_detail"]["niveau_l_fichier"]),
                         ("NON", "02-12-2026 13:35", 20))
        self.assertIn("absent du fichier", FC.champs_site(st, "THS_0001")["fuel_sensor_fiable_detail"]["motif"])

    def test_no_file_means_no_status(self):
        from fuel_tracking.services import fiabilite_capteurs as FC

        self.assertEqual(FC.statuts(), {})


from fuel_tracking.services import stock_initial_sources as S  # noqa: E402


class RegleReleves1012Tests(SimpleTestCase):
    """Règles du 10/12/2026 : demande de refueling non clôturée sans quantité approuvée (0 = pas d'approbation) et relevé
    au-delà de la capacité de la cuve (20 000 L si inconnue) écartés du stock retenu."""

    def test_demande_non_cloturee_quantite_approuvee_zero_ecartee(self):
        g = {"litres": 2000.0, "source": S.SRC_REFUEL,
             "releve": {"type": "avant", "ref": "FUEL-261119-YG", "cloture": False, "approuve_l": None, "litres": 2000.0}}
        v, motif = S.enoc_litres_retenables(g, None)
        self.assertIsNone(v)
        self.assertIn("pas une mesure", motif)
        self.assertIsNone(S._approuve({"approved_quantity_l": 0}))
        self.assertEqual(S._approuve({"approved_quantity_l": 300}), 300.0)

    def test_plafond_capacite(self):
        self.assertFalse(S.stock_plausible(111311.0, None)[0])
        self.assertTrue(S.stock_plausible(15000.0, None)[0])
        self.assertFalse(S.stock_plausible(1700.0, 1027.95)[0])
        self.assertTrue(S.stock_plausible(1050.0, 1027.95)[0])
        cand, motifs = S._plausibles(1000.0, (None, S.SRC_FMS), (1700.0, S.SRC_REFUEL), (900.0, S.SRC_TERRAIN))
        self.assertEqual(S._first_of(*cand), (900.0, S.SRC_TERRAIN))
        self.assertEqual(len(motifs), 1)


class OptionsParDefautTests(TestCase):
    """15/12/2026 (décision de l'utilisateur) : option A désactivée (ponction comptée dès sa validation), option B activée."""

    def test_options_actives_par_defaut(self):
        from django.conf import settings

        from fuel_tracking.services import stock_initial_sources as S

        self.assertFalse(settings.FUEL_PONCTION_FAITES_SEULEMENT)
        self.assertTrue(settings.FUEL_ESTIME_INCOHERENT_ECARTE)
        self.assertFalse(S.ponctions_faites_seulement())
        self.assertTrue(S.estime_incoherent_ecarte())
        with override_settings(FUEL_PONCTION_FAITES_SEULEMENT=True, FUEL_ESTIME_INCOHERENT_ECARTE=False):
            self.assertTrue(S.ponctions_faites_seulement())
            self.assertFalse(S.estime_incoherent_ecarte())

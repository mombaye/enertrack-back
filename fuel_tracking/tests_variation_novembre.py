"""Correctifs de la variation de stock de novembre 2026 (14/12/2026) :
  1. relevés Loliforce / SCSS en cm avec cuve seulement proposée → litres estimés « avec réserve » admis comme stock ;
  2. fenêtre R-08 du relevé de fin portée à J+5 (réglage FUEL_PARAM_END_WINDOW) ;
  3. comparaison variation / théorie sur les sites cohérents, variations négatives comptées à part."""
from datetime import date, datetime
from decimal import Decimal

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from fuel_tracking.models import FuelStockObservation as Obs
from fuel_tracking.services import stock_initial_sources as S
from fuel_tracking.services.closing_kpis import comparaison_significative

JOUR = date(2026, 11, 19)


def _obs(event, tank, **kw):
    base = dict(site_id="KLD_0530", tank_id=tank, source_type="LOLIFORCE", source_event_id=event,
                observation_datetime=timezone.make_aware(datetime(2026, 11, 19)), level_raw="16 cm", level_value=16,
                level_unit="CM", validation_status="PENDING", source_reference="Loliforce · KOLDA · ligne 9")
    base.update(kw)
    return Obs.objects.create(**base)


class GuardEstimateTests(TestCase):
    def test_cm_avec_cuve_proposee_donne_un_stock_estime_avec_reserve(self):
        _obs("E1", "1", estimated_liters=Decimal("412.5"), estimation_mode="CM_CONVERTI_CUVE_PROPOSEE_RESERVE")
        r = S.guard_file_readings({("KLD_0530", JOUR)})[("KLD_0530", JOUR)][0]
        self.assertEqual((r["type"], r["litres"]), ("gardien_fichier_estime", 412.5))
        g = S.enoc_reading(None, None, [r])
        self.assertEqual(g["source"], S.SRC_GUARD_FILE_EST)
        self.assertEqual(S.enoc_litres_retenables(g, None), (412.5, None))

    def test_litres_mesures_restent_prioritaires_et_non_estimes(self):
        _obs("M1", "1", level_raw="300 L", level_value=300, level_unit="L", level_liters=Decimal("300"), validation_status="VALIDATED")
        r = S.guard_file_readings({("KLD_0530", JOUR)})[("KLD_0530", JOUR)][0]
        self.assertEqual((r["type"], r["litres"]), ("gardien_fichier", 300.0))

    def test_une_cuve_sans_valeur_ne_donne_jamais_de_somme_partielle(self):
        _obs("P1", "1", estimated_liters=Decimal("200"), estimation_mode="CM_CONVERTI_CUVE_PROPOSEE_RESERVE")
        _obs("P2", "2")   # cuve 2 en cm sans aucune conversion possible
        self.assertEqual(S.guard_file_readings({("KLD_0530", JOUR)}), {})

    def test_mode_d_estimation_inconnu_ou_reglage_coupe_rien_n_est_retenu(self):
        _obs("X1", "1", estimated_liters=Decimal("200"), estimation_mode="ESTIMATION_ENERGY_DESK_RESERVE")
        self.assertEqual(S.guard_file_readings({("KLD_0530", JOUR)}), {})
        Obs.objects.all().delete()
        _obs("X2", "1", estimated_liters=Decimal("200"), estimation_mode="CM_CONVERTI_CUVE_PROPOSEE_RESERVE")
        with override_settings(FUEL_GUARD_CM_ESTIME=False):
            self.assertEqual(S.guard_file_readings({("KLD_0530", JOUR)}), {})

    def test_releve_rejete_ignore(self):
        _obs("R1", "1", estimated_liters=Decimal("200"), estimation_mode="CM_CONVERTI_CUVE_PROPOSEE_RESERVE", validation_status="REJECTED")
        self.assertEqual(S.guard_file_readings({("KLD_0530", JOUR)}), {})


class EndWindowTests(SimpleTestCase):
    def test_fenetre_par_defaut_jusqu_au_cinq_du_mois_suivant(self):
        self.assertEqual(S.end_window(), (-15, 5))

    def test_fenetre_reglable(self):
        with override_settings(FUEL_PARAM_END_WINDOW=(-15, 1)):
            self.assertEqual(S.end_window(), (-15, 1))


class ComparaisonSignificativeTests(SimpleTestCase):
    def test_variations_negatives_comptees_a_part(self):
        items = [
            {"conso_theorique_retenue_l": 100.0, "variation_l": 120.0},
            {"conso_theorique_retenue_l": 200.0, "variation_l": 180.0},
            {"conso_theorique_retenue_l": 100.0, "variation_l": -300.0},   # stock qui monte sans livraison : à corriger
            {"conso_theorique_retenue_l": None, "variation_l": 50.0},     # sans théorique : hors comparaison
            {"conso_theorique_retenue_l": 80.0, "variation_l": None},      # sans variation : hors comparaison
        ]
        c = comparaison_significative(items)
        self.assertEqual((c["sites"], c["conso_theorique_l"], c["variation_l"]), (2, 300.0, 300.0))
        self.assertEqual(c["variation_pct_theorique"], 100.0)
        self.assertEqual(c["ratio_median"], 1.05)   # médiane de 1,2 et 0,9
        self.assertEqual(c["negatives"], {"sites": 1, "variation_l": -300.0})

    def test_aucun_site_comparable_valeurs_nulles_jamais_zero(self):
        c = comparaison_significative([{"conso_theorique_retenue_l": None, "variation_l": None}])
        self.assertEqual((c["sites"], c["variation_l"], c["variation_pct_theorique"], c["ratio_median"]), (0, None, None, None))
        self.assertEqual(c["negatives"], {"sites": 0, "variation_l": None})

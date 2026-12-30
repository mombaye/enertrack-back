"""Trois règles de Suivi Conso validées le 30/12/2026 : mois Grid incomplet, index AC revenu en arrière, load du mois absent."""
import re
from datetime import date
from decimal import Decimal as D
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient

from core.models import Site
from esco.services.ecrans import candidats_efficacite, conso_synthese
from estimation.models import EstimationBatch, EstimationResult
from financial.models import FinancialConsoMonthly, FinancialEvaluation, FinancialFeeRule, SiteMonthlyLoad
from financial.services.conso_service import FinancialConsoService

CONNEXION = "certification.services.snowflake_service.SnowflakeService._connect"


class FauxCurseur:
    """Répond à chaque requête de la synchro ; `grid`, `acm` et `reculs` sont les lignes rendues par Snowflake."""

    def __init__(self, grid=(), acm=(), reculs=()):
        self.rep, self.sql, self.lignes = {"grid_kwh": grid, "span_days": acm, "AS reculs": reculs}, [], []

    def cursor(self):
        return self

    def close(self):
        pass

    def execute(self, sql, params=()):
        assert sql.lstrip().upper().startswith("SELECT") and sql.count("%s") == len(params), sql
        self.sql.append(sql)
        self.lignes = next((v for k, v in self.rep.items() if k in sql), [])

    def fetchall(self):
        return self.lignes


def lire(**k):
    faux = FauxCurseur(**k)
    with mock.patch(CONNEXION, return_value=faux):
        valeurs, erreurs = FinancialConsoService._fetch_remote_bulk(["A"], 2026, 10, 2026, 10)
    assert not any(erreurs.values()), erreurs
    return valeurs[("A", 2026, 10)], faux


class LectureSnowflake(SimpleTestCase):
    def grid(self, kwh, nb, mesures):
        v, _ = lire(grid=[("A", 2026, 10, kwh, nb, mesures)])
        return v["fms_grid_kwh"], v["grid_mode"], v.get("grid_jours_conso")

    def test_mois_grid_incomplet_ramene_au_mois(self):
        self.assertEqual(self.grid(3100, 31, 31), (D("3100"), "exact", 31))               # mois complet : somme telle quelle
        self.assertEqual(self.grid(2500, 25, 25), (D("3100"), "extrapol", 25))            # 6 jours manquants
        self.assertEqual(self.grid(2500, 25, 31), (D("2500"), "exact", 31))               # 6 jours à 0 kWh, compteur en marche : vrais zéros
        self.assertEqual(self.grid(2500, 25, 28), (D("2767.857"), "extrapol", 28))        # 3 vrais zéros, 3 jours manquants
        self.assertEqual(self.grid(1000, 10, 14), (D("3100"), "extrapol", 10))            # moins de 20 jours : règle d'avant, inchangée
        self.assertEqual(self.grid(2500, 25, 40)[1:], ("exact", 31))                      # jours en double : jamais plus que le mois
        self.assertEqual(self.grid(200, 2, 2), (None, "none", None))

    def test_requete_grid(self):
        _, f = lire(grid=[("A", 2026, 10, 1, 25, 25)])
        sql = re.sub(r"\s+", " ", next(s for s in f.sql if "grid_kwh" in s))
        self.assertIn("COALESCE(METERING_AC_UNAVAILABILITY_H, 0) < 23) AS jours_mesures", sql)
        self.assertIn("GRID_ENERGY_CONSO_PER_DAY >= 0", sql)

    def test_index_ac_revenu_en_arriere(self):
        acm = [("A", 2026, 10, 89987, 31, 30)]
        v, f = lire(acm=acm, reculs=[("A", 2026, 10, 0)])
        self.assertEqual((v["fms_acm_kwh"], v["acm_reculs"]), (D("89987"), 0))
        v, _ = lire(acm=acm, reculs=[("A", 2026, 10, 2)])
        self.assertEqual((v["fms_acm_kwh"], v["acm_reculs"]), (None, 2))
        self.assertIn("PARTITION BY SITE_ID, YEAR(DATE), MONTH(DATE) ORDER BY DATE", next(s for s in f.sql if "AS reculs" in s))


class EcranSuiviConso(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(get_user_model().objects.create_user(username="u", email="u@x.test", password="x"))
        self.site = Site.objects.create(site_id="DKR_0001", name="A", zone="DKR", invoice_payment="Aktivco", grid_fee=True,
                                        billing_typology="D2_GG S1", site_type="OUTDOOR")
        FinancialFeeRule.objects.create(typology="D2_GG S1", configuration="OUTDOOR", load_w=1500, redevance=1, cible_kwh_j=D("36"))
        SiteMonthlyLoad.objects.create(site=self.site, year=2026, month=9, load_w=1400)

    def lire(self, mois=11, **p):
        return self.client.get("/api/financial/suivi-conso/", {"year_start": 2026, "month_start": mois, "year_end": 2026, "month_end": mois, **p})

    def ligne(self, sid="DKR_0001", **p):
        return next(r for r in self.lire(**p).data["results"] if r["site_id"] == sid)

    def test_dernier_load_connu_et_signale(self):
        r = self.ligne()
        self.assertEqual((r["conso_target"], r["load_w"], r["load_repris_de"], r["target_origine"], r["hors_catalogue"]),
                         ("1080.000", 1400, "2026-09", "DERNIER_CONNU", True))
        self.assertEqual(r["solar_target"], "1008.000")                                   # min(1,4 kW ; 1,453 kW) × 24 h × 30 j
        self.assertEqual((r["redevance"], r["marge"]), (None, None))
        self.assertEqual(FinancialEvaluation.objects.count(), 0)                          # la redevance et la marge attendent le vrai load

    def test_load_du_mois_l_emporte(self):
        SiteMonthlyLoad.objects.create(site=self.site, year=2026, month=11, load_w=1500)
        r = self.ligne()
        self.assertEqual((r["load_w"], r["load_repris_de"], r["target_origine"], r["hors_catalogue"]), (1500, None, "MOIS", False))
        regle = FinancialFeeRule.objects.create(typology="X", configuration="INDOOR", load_w=900, redevance=1, cible_kwh_j=D("10"))
        FinancialEvaluation.objects.create(site=self.site, year=2026, month=11, typology="X", configuration="INDOOR", load_w=900, fee_rule=regle)
        r = self.ligne()                                                                  # évaluation du mois : jamais remplacée
        self.assertEqual((r["conso_target"], r["load_w"], r["typology"], r["target_origine"]), ("300.000", 900, "X", "EVALUATION"))

    def test_load_trop_ancien_ou_hors_perimetre(self):
        SiteMonthlyLoad.objects.update(year=2025, month=10)
        r = self.ligne()
        self.assertEqual((r["conso_target"], r["load_w"], r["load_repris_de"], r["target_origine"]), (None, None, None, None))
        b = Site.objects.create(site_id="DKR_0002", name="B", zone="DKR", invoice_payment="Sonatel", grid_fee=True, billing_typology="D2_GG S1", site_type="OUTDOOR")
        SiteMonthlyLoad.objects.create(site=b, year=2026, month=10, load_w=1400)
        self.assertIsNone(self.ligne("DKR_0002")["conso_target"])

    def test_index_revenu_en_arriere_sans_repli_sur_l_estimation(self):
        lot = EstimationBatch.objects.create(year=2026, month=11, status="DONE")
        EstimationResult.objects.create(batch=lot, site=self.site, source_utilisee="HISTO", acm_conso_kwh=89987, conso_estimee_kwh=700)
        m = FinancialConsoMonthly.objects.create(site=self.site, year=2026, month=11, fms_grid_kwh=930, grid_mode="extrapol", grid_jours_conso=25, acm_reculs=2)
        r = self.ligne()
        self.assertEqual((r["fms_acm_kwh"], r["fms_acm_src"]), (None, None))
        self.assertIn("revenu en arrière 2 fois", r["fms_acm_motif"])
        self.assertEqual((r["fms_grid_kwh"], r["fms_grid_jours"], r["fms_grid_ramene"]), ("930.000", 25, True))
        self.assertEqual(r["conso_estimee_kwh"], "700.000")                               # l'estimation ne bouge pas
        m.acm_reculs, m.grid_mode, m.grid_jours_conso = 0, "exact", 30
        m.save()
        r = self.ligne()
        self.assertEqual((r["fms_acm_kwh"], r["fms_acm_src"], r["fms_acm_motif"], r["fms_grid_ramene"]), ("89987.000", "estimation", None, False))

    def test_export(self):
        FinancialConsoMonthly.objects.create(site=self.site, year=2026, month=11, fms_grid_kwh=930, grid_mode="extrapol", grid_jours_conso=25, acm_reculs=1)
        lignes = self.lire(export="csv").content.decode("utf-8-sig").splitlines()
        self.assertTrue(lignes[0].endswith("Hors Cat.,Grid : jours mesurés,Grid ramené au mois entier,ACM : motif si vide,Load repris du mois,Origine du load"), lignes[0])
        self.assertRegex(lignes[1], r",25,OUI,.*revenu en arrière 1 fois.*,2026-09,DERNIER_CONNU$")

    def test_synthese_et_vague_d_efficacite(self):
        FinancialConsoMonthly.objects.create(site=self.site, year=2026, month=11, fms_grid_kwh=930, grid_mode="exact")
        k = conso_synthese((2026, 11))["kpis"]
        self.assertEqual((k["nb_sites"], k["sans_target"], k["target_load_repris"]), (1, 0, 1))
        self.assertFalse(candidats_efficacite()["disponible"])

    def test_synchro_enregistre_les_signalements(self):
        cle = ("DKR_0001", 2026, 11)
        val = {"fms_grid_kwh": D("930"), "fms_acm_kwh": None, "grid_mode": "extrapol", "grid_jours_conso": 25, "acm_reculs": 2}
        ok = {"snowflake": None, "solar": None, "reseau": None}
        with mock.patch.object(FinancialConsoService, "_fetch_remote_bulk", return_value=({cle: val}, ok)):
            call_command("sync_financial_conso", month="2026-11", stdout=StringIO())
        m = FinancialConsoMonthly.objects.get()
        self.assertEqual((m.fms_grid_kwh, m.grid_mode, m.grid_jours_conso, m.acm_reculs), (930, "extrapol", 25, 2))
        with mock.patch.object(FinancialConsoService, "_fetch_remote_bulk", return_value=({cle: {}}, {**ok, "snowflake": "injoignable"})):
            call_command("sync_financial_conso", month="2026-11", stdout=StringIO())
        m.refresh_from_db()
        self.assertEqual((m.grid_jours_conso, m.acm_reculs), (25, 2))                     # source en panne : rien n'est effacé

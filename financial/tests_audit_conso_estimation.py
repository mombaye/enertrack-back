"""L'audit de Conso & estimation doit valider un mois juste et trouver chaque erreur introduite exprès (30/12/2026)."""
import tempfile
from datetime import date, timedelta
from decimal import Decimal as D
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from billing.models import ImportBatch, MonthlySynthesis, SonatelInvoice
from core.models import Site
from estimation.models import EstimationBatch, EstimationResult
from financial.management.commands.audit_conso_estimation import cible_solaire, ecran_target, mois_acm, mois_grid, part_facture
from financial.models import FinancialConsoMonthly, FinancialConsoSyncRun, FinancialEvaluation, FinancialFeeRule, SiteMonthlyLoad

CONNEXION = "certification.services.snowflake_service.SnowflakeService._connect"
J = [date(2026, 11, 1) + timedelta(days=i) for i in range(30)]


class FauxSnowflake:
    """Répond aux trois lectures de l'audit avec des jours bruts ; refuse tout ce qui n'est pas un SELECT."""

    def __init__(self, grid, acm, solaire, autres=()):
        self.tables, self.autres, self.lignes = {"GRID_REPORT": grid, "AC_METER": acm, "JOIN_SOLAR": solaire}, autres, []

    def cursor(self):
        return self

    def close(self):
        pass

    def execute(self, sql, params):
        assert sql.lstrip().upper().startswith("SELECT"), sql
        if "DISTINCT" in sql:
            self.lignes = [(x,) for x in self.autres]
            return
        *sites, debut, fin = params
        table = next(v for k, v in self.tables.items() if k in sql)
        self.lignes = [r for r in table if r[0] in sites and debut <= r[1] <= fin]

    def fetchall(self):
        return self.lignes


class AuditConsoEstimation(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="DKR_0001", name="Dakar 1", zone="DKR", invoice_payment="Aktivco", grid_fee=True)
        self.grid = [("DKR_0001", j, D("40"), D("22"), 1, 30, D("0")) for j in J]
        self.acm = [("DKR_0001", j, 1, D(1000 + 40 * i), D(1000 + 40 * i)) for i, j in enumerate(J)]
        self.solaire = [("DKR_0001", j, 5.0) for j in J]
        self.mois = FinancialConsoMonthly.objects.create(
            site=self.site, year=2026, month=11, fms_grid_kwh=1200, grid_mode="exact", fms_acm_kwh=1160, solar_kwh=150, unavail_hours=0,
            grid_jours_mesures=30, grid_dispo_h_jour=22, grid_coupures=30, grid_coupures_min=900)
        FinancialConsoSyncRun.objects.create(status="SUCCESS", finished_at=timezone.now())
        lot = ImportBatch.objects.create(source_filename="f.xlsx")
        self.facture = SonatelInvoice.objects.create(batch=lot, site=self.site, numero_compte_contrat="C1", numero_facture="F1", conso_facturee=2000,
                                                     payment_status="PAID", date_debut_periode=date(2026, 10, 16), date_fin_periode=date(2026, 12, 14))
        self.part = MonthlySynthesis.objects.create(source=self.facture, numero_compte_contrat="C1", numero_facture="F1", year=2026, month=11,
                                                    period_start=date(2026, 10, 16), period_end=date(2026, 12, 14), period_total_days=60, days_covered=30, conso=1000)
        self.regle = FinancialFeeRule.objects.create(typology="D2_GG S1", configuration="OUTDOOR", load_w=1500, redevance=1, cible_kwh_j=D("36"))
        self.evaluation = FinancialEvaluation.objects.create(site=self.site, year=2026, month=11, typology="D2_GG S1", configuration="OUTDOOR", load_w=1400,
                                                             fee_rule=self.regle, hors_catalogue=True)
        SiteMonthlyLoad.objects.create(site=self.site, year=2026, month=11, load_w=1400)
        self.lot = EstimationBatch.objects.create(year=2026, month=11, status="DONE")
        self.estimation = EstimationResult.objects.create(
            batch=self.lot, site=self.site, source_utilisee="GRID", etape="1", mesure_brute_kwh=1080, mesure_jours=27, nb_jours_mois=30,
            grid_conso_kwh=1200, k_utilise=D("1.02"), conso_estimee_kwh=1224)

    def audit(self, autres=(), **o):
        sortie = StringIO()
        with mock.patch(CONNEXION, side_effect=lambda: FauxSnowflake(self.grid, self.acm, self.solaire, autres)):
            call_command("audit_conso_estimation", mois=["2026-11"], stdout=sortie, **o)
        return sortie.getvalue()

    def ko(self, texte, **o):
        t = self.audit(**o)
        self.assertRegex(t, rf"KO +{texte}")
        return t

    def test_mois_juste(self):
        avant = FinancialConsoMonthly.objects.values().get()
        t = self.audit()
        self.assertNotRegex(t, r"\n  KO ")
        self.assertIn("2026-11 : les 7 valeurs enregistrées sont celles de Snowflake", t)
        self.assertIn("conso facturée = somme des factures au prorata des jours : 1 vérifiée(s)", t)
        self.assertIn("conso estimée = formule de son étape : 1 vérifiée(s)", t)
        self.assertIn("target = cible du catalogue × jours du mois : 1 vérifiée(s)", t)
        self.assertIn("facturée 1 000 kWh · Snowflake 1 200 kWh · solaire 150 kWh (cible 1 008 kWh) · estimée 1 224 kWh", t)
        self.assertIn("Target : 0 NOK · 1 OK · 0 sans target · 0 sans donnée · écart moyen -7.4 %", t)
        self.assertEqual(FinancialConsoMonthly.objects.values().get(), avant)                  # rien n'est modifié
        self.assertEqual((get_user_model().objects.count(), FinancialConsoSyncRun.objects.count()), (0, 1))

    def test_valeur_fausse_absente_ou_restee(self):
        FinancialConsoMonthly.objects.update(fms_grid_kwh=1300)
        self.assertIn("Conso Grid (kWh) : Snowflake 1200.00, EnerTrack 1300.00", self.ko("2026-11 : 1 écart"))
        FinancialConsoMonthly.objects.update(fms_grid_kwh=None)
        self.assertIn("Snowflake 1200.00, EnerTrack n.d.", self.ko("2026-11 : 1 écart"))
        FinancialConsoMonthly.objects.update(fms_grid_kwh=1200)
        self.solaire = []
        self.assertIn("Solaire (kWh) : Snowflake n.d., EnerTrack 150.00", self.ko("2026-11 : 1 écart"))

    def test_site_jamais_lu(self):
        FinancialConsoMonthly.objects.all().delete()
        self.ko("2026-11 : 7 écart")
        self.grid = self.acm = self.solaire = []
        self.assertIn("« dkr_0001 » sur Snowflake", self.ko("1 site.s. non lus car écrits autrement", autres=["dkr_0001"]))
        Site.objects.create(site_id="DKR_0002", name="B", invoice_payment="Aktivco", grid_fee=True)
        t = self.audit()
        self.assertIn("2 site(s) sans aucun relevé sur Snowflake", t)
        Site.objects.create(site_id="dkr_0002", name="B bis", invoice_payment="Aktivco", grid_fee=True)
        self.assertIn("- dkr_0002  : même site que DKR_0002", self.audit(autres=["DKR_0002"]))

    def test_jour_en_double_et_index_qui_recule(self):
        self.grid.append(self.grid[4])
        self.assertIn("Grid : 1 jour(s) en double, dont le 05/11", self.ko("1 site-mois avec un jour compté deux fois"))
        self.grid.pop()
        self.acm = [(s, j, n, a if i < 15 else D(40 * (i - 15) + 1), a if i < 15 else D(40 * (i - 15) + 1)) for i, (s, j, n, a, _) in enumerate(self.acm)]
        t = self.ko("2026-11 : 1 écart")                                                       # l'ancienne valeur fausse est encore en base
        self.assertIn("Conso ACM (kWh) : Snowflake n.d., EnerTrack 1160.00", t)
        self.assertRegex(t, r"À VOIR ACM : index qui recule sur 1 site-mois .*affichés n.d.")
        FinancialConsoMonthly.objects.update(fms_acm_kwh=None, acm_reculs=1)
        self.assertNotRegex(self.audit(), r"\n  KO ")

    def test_mois_grid_incomplet(self):
        del self.grid[25:]
        self.assertNotIn("Conso Grid (kWh) :", self.ko("2026-11 : 3 écart"))                    # 1 000 kWh en 25 jours → 1 200 ; seul l'état du réseau est à relire
        self.assertIn("1 site-mois clos de 20 jours ou plus, mais incomplets, ramenés au mois entier (200 kWh ajoutés)", self.audit())

    def test_load_repris_d_un_mois_precedent(self):
        FinancialEvaluation.objects.update(fee_rule=None, load_w=None, hors_catalogue=False)
        SiteMonthlyLoad.objects.update(month=9)
        Site.objects.update(billing_typology="D2_GG S1", site_type="OUTDOOR")
        t = self.audit()
        self.assertIn("target sans load dans l'évaluation = catalogue avec le dernier load connu, sinon le load mesuré : 1 vérifiée(s)", t)
        self.assertIn("1400 W, load de 2026-09", t)
        self.assertNotIn("sans target :", t)
        with mock.patch("financial.services.loads.LOAD_MAX_MOIS", 1):                        # l'écran ne reprend plus le load : l'audit le voit
            self.ko("target sans load dans l'évaluation")

    def test_calculs_faux(self):
        MonthlySynthesis.objects.update(conso=1100)
        self.assertIn("écran 1100.00, factures 1000.00 kWh", self.ko("conso facturée = somme"))
        EstimationResult.objects.update(conso_estimee_kwh=1300)
        self.assertIn("étape 1 : enregistré 1300.00, recalculé 1224.00 kWh", self.ko("conso estimée = formule"))
        FinancialFeeRule.objects.create(typology="D2_GG S1", configuration="OUTDOOR", load_w=1400, redevance=1, cible_kwh_j=D("30"))
        self.assertIn("écran 1080.00, catalogue actuel 900.00 kWh", self.ko("target = cible du catalogue"))

    def test_code_en_minuscules_lu_en_majuscules(self):
        Site.objects.update(site_id="dkr_0001")
        self.assertIn("les 7 valeurs enregistrées sont celles de Snowflake", self.audit())

    def test_cause_des_targets_et_factures_absentes(self):
        FinancialEvaluation.objects.update(fee_rule=None, load_w=None)
        SiteMonthlyLoad.objects.update(year=2025, month=10)                                    # plus de 12 mois : non repris
        Site.objects.update(billing_typology="D2_GG S1", site_type="OUTDOOR")
        SonatelInvoice.objects.update(payment_status=None)
        t = self.ko(r"1 site\(s\) sans target : 1 manque : load")
        self.assertRegex(t, r"KO +loads du mois non importés ; dernier mois disponible : 2025-10")
        self.assertIn("aucune facture payée ou impayée pour ce mois ; factures écartées : 1 sans statut de paiement ; dernière période facturée : n.d.", t)
        SonatelInvoice.objects.update(payment_status="PAID", date_debut_periode=date(2026, 8, 1), date_fin_periode=date(2026, 9, 30))
        MonthlySynthesis.objects.all().delete()
        self.assertIn("aucune facture importée ; dernière période facturée : 30/09/2026", self.audit())
        FinancialEvaluation.objects.all().delete()
        self.ko("évaluation financière du mois non calculée")

    def test_factures_qui_se_chevauchent(self):
        SonatelInvoice.objects.create(batch=self.facture.batch, site=self.site, numero_compte_contrat="C1", numero_facture="F2", conso_facturee=0,
                                      payment_status="UNPAID", date_debut_periode=date(2026, 11, 11), date_fin_periode=date(2026, 11, 20))
        self.assertIn("contrat C1 : 10 jours facturés deux fois (F1, F2)", self.audit())

    def test_synchro_en_erreur_et_csv(self):
        FinancialConsoSyncRun.objects.update(solar_error="injoignable")
        with tempfile.NamedTemporaryFile(suffix=".csv") as fh:
            FinancialConsoMonthly.objects.update(fms_grid_kwh=1300)
            self.assertIn("en erreur : solaire", self.ko("dernière synchro", csv=fh.name))
            self.assertIn("DKR_0001;2026-11;Conso Grid (kWh)", open(fh.name, encoding="utf-8-sig").read())

    def test_mois_mal_ecrit(self):
        with self.assertRaises(CommandError):
            call_command("audit_conso_estimation", mois=["11-2026"], stdout=StringIO())


class CalculsRefaits(SimpleTestCase):
    def test_grid(self):
        def jour(i, kwh, dispo=24.0, muet=0.0):
            return {"jour": J[i], "kwh": kwh, "dispo": dispo, "coupures": 1.0, "minutes": 10.0, "muet": muet}
        r = mois_grid([jour(i, 10.0) for i in range(10)], 30)
        self.assertEqual((r["fms_grid_kwh"], r["grid_coupures"]), (300, 10))                    # 10 jours : ramené au mois
        self.assertIsNone(mois_grid([jour(0, 10.0), jour(1, 10.0)], 30)["fms_grid_kwh"])        # 2 jours : n.d.
        r = mois_grid([jour(0, None, 0.0, 24.0), jour(1, 12.0, 0.0), *[jour(i, 10.0, 20.0) for i in range(2, 6)]], 30)
        self.assertEqual((r["grid_jours_mesures"], r["grid_dispo_h_jour"]), (4, 20))            # compteur muet et 0 h avec conso écartés

    def test_acm_facture_solaire_target(self):
        r = mois_acm([(J[0], 1, 100, 100), (J[5], 1, 150, 150), (J[10], 1, 200, 200)], 30)
        self.assertEqual((r["fms_acm_kwh"], r["recule"]), (300, False))
        r = mois_acm([(J[0], 1, 900, 900), (J[1], 1, 950, 950), (J[2], 1, 10, 10), (J[3], 1, 60, 60)], 30)
        self.assertEqual((r["recule"], r["cumul"]), (True, 100))
        self.assertEqual(part_facture(date(2026, 10, 16), date(2026, 12, 14), 2026, 11), 0.5)
        self.assertEqual(part_facture(date(2026, 10, 1), date(2026, 10, 31), 2026, 11), 0)
        self.assertAlmostEqual(cible_solaire("D2_GG S1", 2000, 30), 1.453 * 720)
        self.assertIsNone(cible_solaire("T2_BTS", 2000, 30))
        vide = dict.fromkeys(("conso_facturee_kwh", "fms_grid_kwh", "fms_acm_kwh", "conso_estimee_kwh", "conso_target"))
        self.assertEqual(ecran_target(vide)[0], "SANS_TARGET")
        self.assertEqual(ecran_target({**vide, "conso_target": "100"})[0], "SANS_DONNEE")
        self.assertEqual(ecran_target({**vide, "conso_target": "100", "conso_facturee_kwh": "0", "fms_acm_kwh": "150"}), ("NOK", 50))

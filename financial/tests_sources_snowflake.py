"""31/12/2026 : les rubriques GRID lisent toutes la mesure mensuelle Snowflake (détail d'un site, fiche 360, sources)."""
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.utils import timezone

from billing.models import ContractMonth, MonthlySynthesis, SonatelInvoice
from certification.models import CertificationBatch, CertificationResult
from core.models import Site
from esco.services import ecrans as ECR
from esco.services.fraicheur import sources_import
from esco.tests_ecrans_grid import EcransBase
from financial.models import FinancialConsoMonthly, FinancialConsoSyncRun

D = Decimal
URL = "/api/financial/evaluations/{}/detail/"


class SourcesSnowflake(EcransBase):
    def setUp(self):
        super().setUp()
        self.facture("C1", "70000", "F1")                                     # octobre 2026
        MonthlySynthesis.objects.update(conso=D("1000"))
        ContractMonth.objects.update_or_create(numero_compte_contrat="C1", year=2026, month=10,
                                               defaults={"montant_hors_tva": D("70000"), "energie_calculee": D("60000")})
        self.cb = CertificationBatch.objects.create(import_batch=self.batch, echeance_year=2026, echeance_month=10, status="DONE",
                                                    finished_at=timezone.now())
        self.cr = CertificationResult.objects.create(cert_batch=self.cb, invoice=SonatelInvoice.objects.get(numero_facture="F1"), site=self.site,
                                                     status="CERTIFIED_FMS", fms_available=True, acm_available=True, conso_fms_periode=D("4321"))
        self.mois = FinancialConsoMonthly.objects.create(site=self.site, year=2026, month=10, fms_grid_kwh=D("900"), fms_acm_kwh=D("950"), solar_kwh=D("120"),
                                                         grid_mode="extrapol", grid_jours_conso=25, grid_jours_mesures=28, grid_dispo_h_jour=D("22.7"),
                                                         grid_coupures=3, grid_coupures_min=250)

    def detail(self, site="DKR_0001", **q):
        r = self.api.get(URL.format(site), {"year": 2026, **q}).json()
        return {x["month"]: x for x in r["conso_comparison"]["rows"]}, r

    def test_le_detail_montre_la_mesure_du_mois_pas_celle_de_la_facture(self):
        x = self.detail()[0][10]
        self.assertEqual((D(x["conso_fms"]), D(x["conso_acm"]), x["solar_kwh"]), (900, 950, 120.0))      # et non 4 321, période de facture
        self.assertEqual((D(x["conso_facturee"]), x["ratio_fms"]), (1000, "0.900"))                    # kWh / kWh, plus jamais kWh / FCFA
        self.assertEqual((x["fms_grid_ramene"], x["fms_grid_jours"], x["fms_acm_motif"]), (True, 25, None))
        self.assertEqual((x["grid_dispo_h_jour"], x["grid_coupures"], x["grid_etat"]), (22.7, 3, "MESURE"))
        suivi = ECR._lignes_conso(2026, 10, site="DKR_0001")[0]
        self.assertEqual((D(suivi["fms_grid_kwh"]), D(suivi["conso_facturee_kwh"]), suivi["grid_dispo_h_jour"]), (900, 1000, 22.7))

    def test_facture_impayee_comptee_comme_dans_le_suivi_conso(self):
        SonatelInvoice.objects.update(payment_status="UNPAID")
        self.assertEqual(D(self.detail()[0][10]["conso_facturee"]), 1000)
        SonatelInvoice.objects.update(payment_status="CANCELLED")
        self.assertIsNone(self.detail()[0][10]["conso_facturee"])

    def test_mois_mesure_sans_facture_et_mesures_absentes(self):
        FinancialConsoMonthly.objects.create(site=self.site, year=2026, month=11, fms_grid_kwh=None, fms_acm_kwh=None, acm_reculs=2, solar_kwh=D("0"),
                                             grid_jours_mesures=1)
        FinancialConsoMonthly.objects.create(site=self.site, year=2026, month=12, grid_jours_mesures=0)          # rien de mesuré : pas de ligne
        lignes, r = self.detail()
        self.assertEqual(sorted(lignes), [10, 11])
        x = lignes[11]
        self.assertEqual((x["conso_facturee"], x["conso_fms"], x["conso_acm"], x["solar_kwh"], x["nb_jours"]), (None, None, None, 0.0, 30))
        self.assertIn("revenu en arrière 2 fois", x["fms_acm_motif"])
        self.assertEqual((x["grid_dispo_h_jour"], x["grid_etat"]), (None, "ND"))
        self.assertIn("1 jour mesuré", x["grid_motif"])
        self.assertEqual([b["month"] for b in r["billing"]["rows"]], [10])                             # l'onglet des factures ne change pas

    def test_site_sans_contrat_a_ses_mesures(self):
        s = Site.objects.create(site_id="DKR_0077", name="Tiers", zone="DKR", raccordement_grid="Off grid")
        self.assertEqual(self.detail("DKR_0077")[0], {})
        FinancialConsoMonthly.objects.create(site=s, year=2026, month=11, fms_grid_kwh=D("310"), grid_mode="exact", grid_jours_mesures=30, grid_dispo_h_jour=0)
        x = self.detail("DKR_0077")[0][11]
        self.assertEqual((D(x["conso_fms"]), x["ratio_fms"], x["grid_etat"], x["grid_dispo_h_jour"]), (310, None, "HORS_RESEAU", None))

    def test_fiche_360_source_et_reseau(self):
        lire = lambda: ECR.historique_site("DKR_0001", aujourd_hui=date(2026, 12, 5))["lignes"][0]  # noqa: E731
        x = lire()
        self.assertEqual((x["efms_kwh"], x["mesure_source"], x["grid_dispo_h_jour"], x["grid_coupures"]), (900.0, "Grid", 22.7, 3))
        FinancialConsoMonthly.objects.update(fms_grid_kwh=None)
        self.assertEqual((lire()["efms_kwh"], lire()["mesure_source"]), (950.0, "ACM"))
        FinancialConsoMonthly.objects.update(fms_acm_kwh=None, acm_reculs=1, grid_dispo_h_jour=None)
        x = lire()
        self.assertEqual((x["efms_kwh"], x["mesure_source"], x["grid_dispo_h_jour"]), (None, None, None))
        self.assertIn("revenu en arrière", x["mesure_motif"])
        self.assertTrue(x["grid_motif"])

    def test_source_certification_datee_de_la_derniere_campagne_mesuree(self):
        lire = lambda: next(x for x in sources_import() if x["cle"] == "efms")  # noqa: E731
        x = lire()
        self.assertEqual((x["libelle"], x["etat"], x["periode"]), ("Mesures de certification (Snowflake)", "A_JOUR", "2026-10"))
        CertificationBatch.objects.update(finished_at=timezone.now() - timedelta(days=41))
        self.assertEqual(lire()["etat"], "EN_RETARD")
        CertificationResult.objects.update(fms_available=False)
        self.assertEqual((lire()["etat"], lire()["derniere_date"]), ("JAMAIS", None))

    def verifier(self, *a):
        out = StringIO()
        try:
            call_command("verifier_sources_grid", "--mois", "2026-10", *a, stdout=out)
            return 0, out.getvalue()
        except SystemExit as e:
            return e.code, out.getvalue()

    def test_commande_de_controle(self):
        FinancialConsoSyncRun.objects.create(status="SUCCESS", finished_at=timezone.now())
        code, t = self.verifier("--sans-snowflake")
        self.assertEqual(code, 0, t)
        self.assertEqual(t.count("1 sites sur 1 affichent la mesure et le réseau de Snowflake"), 2)
        cle = f"DKR_0001|{self.cr.invoice.date_debut_periode}|{self.cr.invoice.date_fin_periode}"
        for valeur, attendu in ((D("4321"), "OK    1 mesures sur 1"), (D("4400"), "INFO  0 mesures sur 1")):
            with mock.patch("certification.services.snowflake_efms.SnowflakeEfmsService.prefetch_pairs", return_value=({cle: {"periode": valeur}}, {})), \
                    mock.patch("certification.services.snowflake_service.SnowflakeService._connect") as conn:
                conn.return_value.cursor.return_value.fetchone.return_value = (timezone.localdate(),)
                self.assertIn(attendu, self.verifier()[1])
        with mock.patch("certification.services.snowflake_service.SnowflakeService._connect", side_effect=RuntimeError("compte secret")), \
                mock.patch("certification.services.snowflake_efms.SnowflakeEfmsService.prefetch_pairs", side_effect=RuntimeError("compte secret")):
            code, t = self.verifier()
        self.assertEqual(code, 1)
        self.assertIn("Snowflake injoignable (RuntimeError)", t)
        self.assertNotIn("secret", t)

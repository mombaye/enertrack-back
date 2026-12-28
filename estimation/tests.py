"""Estimation : chiffrage par le moteur tarifaire unique (TR-03, ES-08, ES-09) et pipeline v1.0."""
from datetime import date
from decimal import Decimal as D
from unittest import mock

from django.core.cache import cache
from django.test import TestCase

from billing.models import ContractSiteLink, ImportBatch, SonatelInvoice, TariffRate
from core.models import Site
from estimation.models import EstimationBatch, EstimationResult
from estimation.tasks import _compute_montant_from_conso, estimer_site, finalize_estimation_batch, preparer_batch

JUILLET = (date(2026, 7, 1), date(2026, 7, 31))


class Base(TestCase):
    def setUp(self):
        cache.clear()
        self.site = Site.objects.create(site_id="DKR_0001", name="S1", analysis_load=1500)
        ContractSiteLink.objects.create(numero_compte_contrat="C1", site=self.site)
        self.batch = ImportBatch.objects.create(source_filename="t.xlsx")
        for cat, k1, k2, k3, pf in [("PGP", "140.74", "232.23", None, "2868"),
                                    ("MTLU", "91.93", "151.72", None, "9881"),
                                    ("PMP", "165.00", "191.01", "210.81", "0")]:
            TariffRate.objects.create(category=cat, energie_k1=D(k1), energie_k2=D(k2),
                                      energie_k3=D(k3) if k3 else None, prime_fixe=D(pf),
                                      date_debut=date(2000, 1, 1), date_fin=date(9999, 12, 31))

    def facture(self, police="PGP", n=None, d1=date(2026, 6, 1), d2=date(2026, 6, 30), conso="3000", k=(None, None),
                **kw):
        k1, k2 = k
        idx = {}
        if k1 is not None:
            idx = dict(ancien_index_k1=D("0"), nouvel_index_k1=D(str(k1)), ancien_index_k2=D("0"),
                       nouvel_index_k2=D(str(k2)))
        return SonatelInvoice.objects.create(
            batch=self.batch, numero_compte_contrat="C1", numero_facture=n or f"F{police}{d1}", site=self.site,
            type_de_tarif=police, date_debut_periode=d1, date_fin_periode=d2,
            nb_jour_facturation=(d2 - d1).days + 1, conso_facturee=D(conso), **idx, **kw)


class MontantEstimeTests(Base):
    def test_bt_tranches_proratisees_et_redevance(self):
        self.facture("PMP")
        r = _compute_montant_from_conso(self.site, D("12129"), 64, date(2026, 7, 1))
        self.assertIsNone(r["error"])
        self.assertAlmostEqual(float(r["montant_nrj"]), 2543625, delta=2)   # arrondis SENELEC par poste
        self.assertAlmostEqual(float(r["montant_redevance"]), 3044, delta=1)

    def test_client_special_part_k2_par_defaut(self):
        self.facture("PGP", puissance_souscrite=D("17"), puissance_max_relevee=D("10"))
        r = _compute_montant_from_conso(self.site, D("1000"), 31, date(2026, 7, 1))
        energie, prime = 830 * 140.74 + 170 * 232.23, 2868 * 17 * 31 / 30
        # A6.4 : énergie seule et abonnement (prime fixe × PS) séparés ; la somme des postes = montant HTVA
        self.assertAlmostEqual(float(r["montant_nrj"]), energie, delta=0.01)
        self.assertAlmostEqual(float(r["montant_abonnement"]), prime, delta=0.01)
        self.assertAlmostEqual(float(r["montant_tco"]), (energie + prime) * 0.025, delta=0.01)
        self.assertEqual((r["montant_cosphi"], r["cosphi_source"]), (0, "NON_MESURE"))
        somme = sum(float(r[k]) for k in ("montant_nrj", "montant_abonnement", "montant_cosphi", "montant_redevance", "montant_tco"))
        self.assertAlmostEqual(somme, float(r["montant_estime"]), delta=0.01)

    def test_part_k2_lue_et_majoration_transfo(self):
        self.facture("MTLU", puissance_souscrite=D("34"), puissance_transfo=D("50"))
        r = _compute_montant_from_conso(self.site, D("1000"), 31, date(2026, 7, 1), part_k2=D("0.22"))
        ma = round(0.022 * 1000 + 0.19 * 24 * 31)        # H1 = 24 h × 31 j
        ma_k1 = round(ma * 0.78)
        attendu = (780 + ma_k1) * 91.93 + (220 + ma - ma_k1) * 151.72
        self.assertAlmostEqual(float(r["montant_nrj"]), attendu, delta=0.05)
        self.assertAlmostEqual(float(r["montant_abonnement"]), 9881 * 34 * 31 / 30, delta=0.05)

    def test_tarif_introuvable(self):
        self.facture("MTG")
        r = _compute_montant_from_conso(self.site, D("1"), 31, date(2026, 7, 1))
        self.assertIn("Tarif introuvable", r["error"])
        self.assertTrue(r["unknown_tariff"])


class PipelineV1Tests(Base):
    def setUp(self):
        super().setUp()
        self.eb = EstimationBatch.objects.create(year=2026, month=7)

    def run_site(self, mesures=None, erreur=None):
        lire = mock.patch("estimation.services.fms_v1.lire_mesures",
                          side_effect=erreur) if erreur else \
            mock.patch("estimation.services.fms_v1.lire_mesures", return_value=mesures or {})
        with lire:
            preparer_batch(self.eb, [self.site])
            self.eb.refresh_from_db()
            r = EstimationResult.objects.create(batch=self.eb, site=self.site)
            estimer_site(r)
            r.save()
        return r

    def test_etape_1_mesure_x_k_et_chiffrage(self):
        self.facture("PGP", conso="3000", k=(2490, 510), puissance_souscrite=D("17"))
        r = self.run_site({("DKR_0001", *JUILLET): {"grid_kwh": D("2900"), "grid_jours": 29}})
        self.assertEqual((r.etape, r.confiance), ("1", "A"))
        self.assertEqual(r.source_utilisee, EstimationResult.Source.GRID)
        self.assertEqual(self.eb.k_origine, "DEFAUT")              # < 100 sites : K = 1,00
        self.assertAlmostEqual(float(r.conso_estimee_kwh), 3100, places=3)   # 2 900 × 31 / 29
        self.assertEqual(r.part_k2, D("0.1700"))                    # 510 / 3 000
        self.assertIn("COSPHI_NOT_MEASURED", r.indicateurs)
        self.assertIsNotNone(r.montant_estime)

    def test_facture_du_mois_estime_jamais_utilisee(self):
        self.facture("PGP", n="JUIL", d1=date(2026, 7, 1), d2=date(2026, 7, 31), conso="9999")
        r = self.run_site()
        self.assertNotEqual(r.source_utilisee, EstimationResult.Source.HISTO)
        self.assertEqual(r.etape, "4")                               # charge 1 500 W × 24 × 31
        self.assertEqual(r.conso_estimee_kwh, D("1116"))

    def test_fms_indisponible_historique_et_erreur_tracee(self):
        self.facture("PGP", conso="3000")
        r = self.run_site(erreur=RuntimeError("Snowflake injoignable"))
        self.assertIn("Snowflake injoignable", self.eb.fms_erreur)
        self.assertEqual(r.etape, "2b")
        self.assertAlmostEqual(float(r.conso_estimee_kwh), 3100, places=3)   # 100 kWh/j × 31
        self.assertIn("FMS indisponible", r.error_message)

    def test_tarif_inconnu_signale(self):
        self.facture("ZZZ", conso="3000")
        r = self.run_site()
        self.assertIn("UNKNOWN_TARIFF", r.indicateurs)
        self.assertIsNone(r.montant_estime)

    def test_finalisation_repartition_par_etape(self):
        self.facture("PGP", conso="3000")
        self.run_site()
        finalize_estimation_batch([], self.eb.id)
        self.eb.refresh_from_db()
        self.assertEqual(self.eb.repartition_etapes, {"2b": 1})
        self.assertEqual(self.eb.count_histo, 1)


class PipelineV11Tests(Base):
    def setUp(self):
        super().setUp()
        self.eb = EstimationBatch.objects.create(year=2026, month=7)

    def run_site(self, mesures=None):
        with mock.patch("estimation.services.fms_v1.lire_mesures", return_value=mesures or {}):
            preparer_batch(self.eb, [self.site])
            self.eb.refresh_from_db()
            r = EstimationResult.objects.create(batch=self.eb, site=self.site)
            estimer_site(r)
            r.save()
        return r

    def test_k_site_et_c27_sur_les_periodes_facturees(self):
        self.facture("PGP", n="AVRIL", d1=date(2026, 4, 1), d2=date(2026, 4, 30), conso="3000")
        self.facture("PGP", n="MAI", d1=date(2026, 5, 1), d2=date(2026, 5, 31), conso="3100")
        self.facture("PGP", n="JUIN", d1=date(2026, 6, 1), d2=date(2026, 6, 30), conso="3000")
        r = self.run_site({
            ("DKR_0001", *JUILLET): {"grid_kwh": D("2500"), "grid_jours": 31},
            ("DKR_0001", date(2026, 6, 1), date(2026, 6, 30)): {"grid_kwh": D("2500"), "grid_jours": 30},
            ("DKR_0001", date(2026, 5, 1), date(2026, 5, 31)): {"grid_kwh": D("2600"), "grid_jours": 31},
            ("DKR_0001", date(2026, 4, 1), date(2026, 4, 30)): {"grid_kwh": D("2500"), "grid_jours": 30},
        })
        # rapports 1,2 / 1,1923 / 1,2 → médiane 1,2, stables à ±10 % (A4.2) ; mesure 2 500 à −19 % de H → étape 1
        self.assertEqual((r.etape, r.k_source, r.k_periodes), ("1", "SITE", 3))
        self.assertEqual(r.k_brut, D("1.2"))
        self.assertAlmostEqual(float(r.k_utilise), 1.2, places=6)
        self.assertAlmostEqual(float(r.conso_estimee_kwh), 3000, places=2)
        self.assertEqual(r.diagnostic["k_periodes"][0], ["2026-06-01", "2026-06-30"])
        self.assertIn("METER_UNDER_PERSISTENT", r.indicateurs)       # +16,7 % puis +16,1 %
        self.assertAlmostEqual(float(r.c27_ecart), 0.1667, places=4)

    def test_load_pwc_du_rapport_pwm_avant_load_propose(self):
        from energy.models import Country, Site as ESite
        from pwmreport.models import PwmReport
        es = ESite.objects.create(country=Country.objects.create(name="Sénégal"), site_id="DKR_0001", site_name="S1")
        PwmReport.objects.create(country=es.country, site=es, period_start=date(2026, 6, 1),
                                 period_end=date(2026, 6, 30), total_pwc_avg_load_w=D("2000"),
                                 total_pwm_avg_w=D("1800"))
        r = self.run_site()
        self.assertEqual((r.etape, r.load_rang, r.load_source, r.load_w), ("4", 3, "PWC", D("2000.00")))
        self.assertEqual(r.conso_estimee_kwh, D("1488"))             # 2 kW × 24 × 31, F = 1,00 par défaut
        self.assertIn("F_DEFAULT", r.indicateurs)
        self.assertEqual(r.source_utilisee, EstimationResult.Source.THEORIQUE)

    def test_load_m1_puis_traitement_manuel(self):
        self.site.analysis_load = None
        self.site.save()
        r = self.run_site()
        self.assertEqual((r.etape, r.indicateurs), ("NC", ["NO_LOAD_MANUAL"]))
        juin = EstimationBatch.objects.create(year=2026, month=6)
        EstimationResult.objects.create(batch=juin, site=self.site, load_w=D("1000"))
        EstimationResult.objects.filter(batch=self.eb).delete()
        r = self.run_site()
        self.assertEqual((r.load_source, r.load_rang), ("LOAD_M1", 5))


class ControleAPosterioriTests(Base):
    def test_es11_et_c25(self):
        from certification.models import CertificationBatch, CertificationResult
        from estimation.services.controle import controle_a_posteriori

        eb = EstimationBatch.objects.create(year=2026, month=7)
        EstimationResult.objects.create(batch=eb, site=self.site, etape="1", confiance="A",
                                        conso_estimee_kwh=D("3255"), montant_estime=D("500000"))
        inv = self.facture("PGP", n="JUIL", d1=date(2026, 7, 1), d2=date(2026, 7, 31), conso="3100",
                           montant_hors_tva=D("495000"))
        non_cert = controle_a_posteriori(eb)
        self.assertEqual((non_cert["global"]["nb_sites"], non_cert["factures_non_certifiees"]), (0, 1))
        cb = CertificationBatch.objects.create(import_batch=self.batch, echeance_year=2026, echeance_month=8)
        CertificationResult.objects.create(cert_batch=cb, invoice=inv, site=self.site,
                                           status=CertificationResult.Status.CERTIFIED_FMS)
        c = controle_a_posteriori(eb)
        self.assertEqual(c["global"]["nb_sites"], 1)
        self.assertAlmostEqual(c["global"]["biais"], 0.05, places=4)     # 3 255 / 3 100 − 1
        self.assertEqual(c["global"]["part_10pct"], 1.0)
        self.assertEqual(c["par_etape"]["1"]["nb_sites"], 1)
        self.assertAlmostEqual(c["c25"]["ecart"], 0.0101, places=4)
        self.assertFalse(c["c25"]["conforme"])                           # > ±1 %


class ComparaisonFichierExterneTests(Base):
    """Deux comparaisons face à la facture certifiée : EnerTrack et fichier estimé importé."""

    def _setup(self, avec_fichier=True):
        from certification.models import CertificationBatch, CertificationResult
        from estimation.models import ExternalEstimationUpload

        eb = EstimationBatch.objects.create(year=2026, month=7)
        EstimationResult.objects.create(batch=eb, site=self.site, etape="1", confiance="A",
                                        conso_estimee_kwh=D("3300"), montant_estime=D("500000"))
        s2 = Site.objects.create(site_id="DKR_0002", name="S2")
        EstimationResult.objects.create(batch=eb, site=s2, etape="2b", confiance="B",
                                        conso_estimee_kwh=D("1000"), montant_estime=D("200000"))
        inv = self.facture("PGP", n="JUIL", d1=date(2026, 7, 1), d2=date(2026, 7, 31), conso="3100",
                           montant_hors_tva=D("495000"))
        inv2 = SonatelInvoice.objects.create(
            batch=self.batch, numero_compte_contrat="C2", numero_facture="JUIL2", site=s2, type_de_tarif="PGP",
            date_debut_periode=date(2026, 7, 1), date_fin_periode=date(2026, 7, 31), nb_jour_facturation=31,
            conso_facturee=D("1200"), montant_hors_tva=D("240000"))
        cb = CertificationBatch.objects.create(import_batch=self.batch, echeance_year=2026, echeance_month=8)
        for i, s in ((inv, self.site), (inv2, s2)):
            CertificationResult.objects.create(cert_batch=cb, invoice=i, site=s,
                                               status=CertificationResult.Status.CERTIFIED_FMS)
        if avec_fichier:
            # Fichier : DKR_0001 par code seul (site non rattaché), DKR_0002 absent du fichier
            ExternalEstimationUpload.objects.create(year=2026, month=7, site_id_raw="dkr_0001 ",
                                                    conso_kwh=D("3131"), montant=D("480000"))
            ExternalEstimationUpload.objects.create(year=2026, month=7, site_id_raw="AUTRE_9",
                                                    conso_kwh=D("50"), montant=D("1"))
        return eb

    def test_sans_fichier(self):
        from estimation.services.controle import controle_a_posteriori
        c = controle_a_posteriori(self._setup(avec_fichier=False))
        self.assertEqual(c["comparaison_facture"], {"fichier_importe": False})

    def test_deux_pourcentages(self):
        from estimation.services.controle import controle_a_posteriori
        c = controle_a_posteriori(self._setup())["comparaison_facture"]
        self.assertTrue(c["fichier_importe"])
        self.assertEqual(c["sites_fichier"], 2)
        # Sites communs : DKR_0001 seul. EnerTrack +6,5 % (hors ±5 %), fichier +1,0 % (dans ±5 %)
        com = c["sites_communs"]
        self.assertEqual((com["enertrack"]["nb_sites"], com["externe"]["nb_sites"]), (1, 1))
        self.assertEqual(com["enertrack"]["part_5pct"], 0.0)
        self.assertEqual(com["externe"]["part_5pct"], 1.0)
        self.assertAlmostEqual(com["externe"]["biais"], 0.01, places=4)
        self.assertAlmostEqual(com["montants"]["externe"]["ecart"], 480000 / 495000 - 1, places=4)
        # Par source : EnerTrack mesuré sur ses 2 sites facturés, le fichier sur 1
        self.assertEqual(c["par_source"]["enertrack"]["nb_sites"], 2)
        self.assertEqual(c["par_source"]["externe"]["nb_sites"], 1)
        self.assertEqual(c["par_source"]["montants"]["enertrack"]["nb_sites"], 2)

    def test_detail_site(self):
        from estimation.services.controle import controle_a_posteriori
        sites = {s["site_id"]: s for s in controle_a_posteriori(self._setup())["sites"]}
        self.assertEqual(sites["DKR_0001"]["externe_kwh"], 3131.0)
        self.assertAlmostEqual(sites["DKR_0001"]["ecart_externe"], 0.01, places=4)
        self.assertIsNone(sites["DKR_0002"]["externe_kwh"])

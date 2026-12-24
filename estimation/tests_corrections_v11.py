"""Note Energy Desk « Corrections à apporter » du 22/12/2026 : A1 périmètre et rapport, A3 validation de S, A8."""
from datetime import date, timedelta
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from billing.models import ContractSiteLink, ImportBatch, SonatelInvoice
from core.models import Site
from estimation.models import EstimationBatch, EstimationResult, ExternalEstimationUpload
from estimation.services import batch_auto
from estimation.tasks import finalize_estimation_batch, perimetre_batch, rapport_batch


class PerimetreTests(TestCase):
    def setUp(self):
        self.ib = ImportBatch.objects.create(source_filename="t.xlsx")
        self.in_scope = Site.objects.create(site_id="DKR_1", name="A", invoice_payment="Aktivco", grid_fee=True)
        self.hors = Site.objects.create(site_id="DKR_2", name="B", invoice_payment="Aktivco", grid_fee=False)
        self.facture = Site.objects.create(site_id="THS_3", name="C")
        self.prov = Site.objects.create(site_id="STL_4", name="D")
        self.rien = Site.objects.create(site_id="KLK_5", name="E", scope_status="IN_SCOPE")   # off-grid probable
        for site, d in ((self.facture, date(2026, 8, 1)), (self.hors, date(2026, 9, 1)),
                        (self.rien, date(2025, 1, 1))):                                # > 6 mois : ignorée
            SonatelInvoice.objects.create(batch=self.ib, numero_compte_contrat="X", numero_facture=f"F{site.pk}",
                                          site=site, date_debut_periode=d, date_fin_periode=d + timedelta(days=29),
                                          conso_facturee=D("1000"))
        ExternalEstimationUpload.objects.create(year=2026, month=10, site=self.prov, site_id_raw="STL_4",
                                                conso_kwh=D("900"), source_raw="gFMS")
        ExternalEstimationUpload.objects.create(year=2026, month=10, site=None, site_id_raw="TMB_9",
                                                conso_kwh=D("500"), source_raw="Estimation Théorique")
        # mesuré en prod le 24/12 : lignes off-grid à 0 kWh et fournisseurs tiers, hors périmètre
        self.offgrid = Site.objects.create(site_id="DKR_6", name="F")
        self.tiers = Site.objects.create(site_id="DKR_7", name="G")
        ExternalEstimationUpload.objects.create(year=2026, month=10, site=self.offgrid, site_id_raw="DKR_6",
                                                conso_kwh=D("0"), source_raw="Hors Scope/ Off-grid / Sntl")
        ExternalEstimationUpload.objects.create(year=2026, month=10, site=self.tiers, site_id_raw="DKR_7",
                                                conso_kwh=D("800"), source_raw="Fournisseurs Tiers")
        ExternalEstimationUpload.objects.create(year=2026, month=10, site=None, site_id_raw="KLK_8",
                                                conso_kwh=None, source_raw="No Grid")

    def test_A1_perimetre_elargi_avec_motifs(self):
        p = perimetre_batch(2026, 11)
        motifs = {s.site_id: m for s, m in p["sites"].values()}
        self.assertEqual(motifs, {"DKR_1": "IN_SCOPE", "THS_3": "FACTURE_6M", "STL_4": "PROVISION_GM"})
        self.assertEqual(list(p["hors"].values()), [self.hors])
        self.assertEqual(p["hors_signales"], ["DKR_2"])          # hors périmètre mais facturé : à confirmer (B1)
        self.assertEqual(p["inconnus"], ["TMB_9"])                # KLK_8 « No Grid » : pas compté
        self.assertEqual(p["provision_gm_nb"], 2)
        self.assertEqual(p["provision_gm_ecartees"],
                         {"Hors Scope/ Off-grid / Sntl": 1, "Fournisseurs Tiers": 1, "No Grid": 1})

    def test_A1_rapport_de_completude(self):
        b = EstimationBatch.objects.create(year=2026, month=11, s_brut=D("1.25"), s_hors_bornes=True,
                                           rapport={"provision_gm_ids": [self.prov.pk, self.rien.pk]})
        EstimationResult.objects.create(batch=b, site=self.in_scope, etape="1", conso_estimee_kwh=D("10"),
                                        montant_estime=D("1"), perimetre="IN_SCOPE", indicateurs=["K_CAP"])
        EstimationResult.objects.create(batch=b, site=self.facture, etape="2b", conso_estimee_kwh=D("10"),
                                        perimetre="FACTURE_6M", motif_nc="CONTRAT_ABSENT",
                                        indicateurs=["HISTO_OUTLIER"])
        EstimationResult.objects.create(batch=b, site=self.prov, etape="NC", motif_nc="AUCUNE_SOURCE",
                                        perimetre="PROVISION_GM")
        EstimationResult.objects.create(batch=b, site=self.hors, etape="0", conso_estimee_kwh=D("0"),
                                        montant_estime=D("0"), perimetre="HORS_SCOPE")
        r = rapport_batch(b)
        self.assertEqual((r["attendus"], r["estimes"], r["non_estimes"], r["hors_scope"]), (3, 1, 2, 1))
        self.assertEqual(r["nc_par_motif"], {"CONTRAT_ABSENT": 1, "AUCUNE_SOURCE": 1})
        self.assertEqual(r["provision_gm_absents_sans_motif"], 1)          # KLK_5 provisionné, absent du batch
        self.assertEqual((r["indicateurs"]["K_CAP"], r["indicateurs"]["HISTO_OUTLIER"]), (1, 1))
        self.assertEqual((r["s"]["brut"], r["s"]["hors_bornes"], r["s"]["valide"]), ("1.25", True, False))
        self.assertNotIn("provision_gm_ids", r)


@override_settings(GRID_ESTIMATION_DESTINATAIRES=["desk@example.com"],
                   EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class BatchAutoTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_A8_lance_m_moins_1_une_seule_fois(self):
        with mock.patch("estimation.views.launch_estimation_batch.delay") as delay:
            delay.return_value.id = "t1"
            r = batch_auto.lancer_batch_mensuel(date(2027, 1, 2))
        self.assertTrue(r["lance"])
        b = EstimationBatch.objects.get(year=2026, month=12)
        self.assertTrue(b.lance_auto)
        EstimationBatch.objects.filter(pk=b.pk).update(status=EstimationBatch.Status.DONE)
        r = batch_auto.lancer_batch_mensuel(date(2027, 1, 2))
        self.assertEqual((r["lance"], r["motif"]), (False, "déjà terminé"))

    def test_A8_alerte_echec_et_retard_une_fois(self):
        echec = EstimationBatch.objects.create(year=2026, month=10, lance_auto=True,
                                               status=EstimationBatch.Status.FAILED)
        lent = EstimationBatch.objects.create(year=2026, month=11, lance_auto=True,
                                              status=EstimationBatch.Status.RUNNING)
        EstimationBatch.objects.create(year=2026, month=9, status=EstimationBatch.Status.FAILED)   # manuel : rien
        self.assertEqual(batch_auto.surveiller_batchs_auto(timezone.now()), [echec.id])
        self.assertEqual(batch_auto.surveiller_batchs_auto(timezone.now() + timedelta(hours=25)), [lent.id])
        self.assertEqual(batch_auto.surveiller_batchs_auto(timezone.now() + timedelta(hours=30)), [])
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("a échoué", mail.outbox[0].subject)

    def test_A8_rapport_envoye_a_la_fin_d_un_batch_auto(self):
        b = EstimationBatch.objects.create(year=2026, month=11, lance_auto=True,
                                           status=EstimationBatch.Status.RUNNING, s_brut=D("1.2"),
                                           s_hors_bornes=True)
        finalize_estimation_batch([], b.id)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("validation Energy Desk requise", mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].to, ["desk@example.com"])


class ValidationSTests(TestCase):
    def setUp(self):
        U = get_user_model()
        self.desk = U.objects.create_user(username="desk", email="desk@x.sn", password="x", role_esco="NRJ_DESK")
        self.autre = U.objects.create_user(username="om", email="om@x.sn", password="x", role_esco="OM")
        self.b = EstimationBatch.objects.create(year=2026, month=11, s_brut=D("1.25"), s_hors_bornes=True,
                                                status=EstimationBatch.Status.DONE)
        self.c = APIClient()
        self.url = f"/api/estimation/batches/{self.b.id}/valider-s/"

    def test_A3_validation_reservee_au_nrj_desk(self):
        self.c.force_authenticate(self.autre)
        self.assertEqual(self.c.post(self.url).status_code, 403)
        self.c.force_authenticate(self.desk)
        r = self.c.post(self.url)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["rapport"]["s"]["valide"])
        self.assertIsNotNone(r.json()["s_valide_le"])
        self.assertEqual(self.c.post(self.url).status_code, 409)

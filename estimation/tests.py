"""Estimation : chiffrage par le moteur tarifaire unique (dossier v1.1, TR-03)."""
from datetime import date
from decimal import Decimal as D

from django.test import TestCase

from billing.models import ContractSiteLink, ImportBatch, SonatelInvoice, TariffRate
from core.models import Site
from estimation.tasks import _compute_montant_from_conso


class MontantEstimeTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="DKR_0001", name="S1")
        ContractSiteLink.objects.create(numero_compte_contrat="C1", site=self.site)
        self.batch = ImportBatch.objects.create(source_filename="t.xlsx")
        for cat, k1, k2, k3, pf in [("PGP", "140.74", "232.23", None, "2868"),
                                    ("PMP", "165.00", "191.01", "210.81", "0")]:
            TariffRate.objects.create(category=cat, energie_k1=D(k1), energie_k2=D(k2),
                                      energie_k3=D(k3) if k3 else None, prime_fixe=D(pf),
                                      date_debut=date(2000, 1, 1), date_fin=date(9999, 12, 31))

    def facture(self, police, **kw):
        SonatelInvoice.objects.create(batch=self.batch, numero_compte_contrat="C1", numero_facture="F" + police,
                                      site=self.site, type_de_tarif=police, date_debut_periode=date(2026, 6, 1), **kw)

    def test_bt_tranches_proratisees_et_redevance(self):
        self.facture("PMP")
        r = _compute_montant_from_conso(self.site, D("12129"), 64, date(2026, 7, 1))
        self.assertIsNone(r["error"])
        self.assertAlmostEqual(float(r["montant_nrj"]), 2543625, delta=2)   # arrondis SENELEC par poste
        self.assertAlmostEqual(float(r["montant_redevance"]), 3044, delta=1)

    def test_client_special_k1_prime_fixe_tco(self):
        self.facture("PGP", puissance_souscrite=D("17"), puissance_max_relevee=D("10"))
        r = _compute_montant_from_conso(self.site, D("1000"), 31, date(2026, 7, 1))
        nrj = 1000 * 140.74 + 2868 * 17 * 31 / 30
        self.assertAlmostEqual(float(r["montant_nrj"]), nrj, delta=0.01)
        self.assertAlmostEqual(float(r["montant_tco"]), nrj * 0.025, delta=0.01)

    def test_tarif_introuvable(self):
        self.facture("MTG")
        r = _compute_montant_from_conso(self.site, D("1"), 31, date(2026, 7, 1))
        self.assertIn("Tarif introuvable", r["error"])

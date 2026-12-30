from datetime import date

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from billing.models import ImportBatch, MonthlySynthesis, SonatelInvoice
from core.models import Site


class PartFactureTests(TestCase):
    """La part d'un mois porte la facture entière et son statut : la fenêtre d'explication de Suivi Conso refait le calcul."""

    def test_facture_entiere_et_statut(self):
        site = Site.objects.create(site_id="DKR_0001", name="A", invoice_payment="Aktivco", grid_fee=True)
        lot = ImportBatch.objects.create(source_filename="f.xlsx")
        for numero, statut in (("F1", "PAID"), ("F2", None)):
            inv = SonatelInvoice.objects.create(batch=lot, site=site, numero_compte_contrat="1", numero_facture=numero, conso_facturee=2000, payment_status=statut,
                                                date_debut_periode=date(2026, 10, 16), date_fin_periode=date(2026, 12, 14))
            MonthlySynthesis.objects.create(source=inv, numero_compte_contrat="1", numero_facture=numero, year=2026, month=11, period_start=date(2026, 10, 16),
                                            period_end=date(2026, 12, 14), period_total_days=60, days_covered=30, conso=1000)
        c = APIClient()
        c.force_authenticate(get_user_model().objects.create_superuser("adm", "a@example.com", "x"))
        r = c.get("/api/sonatel-billing/monthly/", {"site": "DKR_0001", "year": 2026, "month": 11, "page_size": 100})
        self.assertEqual(r.status_code, 200)
        par = {x["numero_facture"]: x for x in r.json()["results"]}
        self.assertEqual((par["F1"]["conso_facture"], par["F1"]["conso"], par["F1"]["payment_status"]), ("2000.000", "1000.000", "PAID"))
        self.assertIsNone(par["F2"]["payment_status"])

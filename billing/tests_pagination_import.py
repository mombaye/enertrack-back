"""Non-régression : ?page_size= respecté, import de factures réservé aux utilisateurs connectés, filtre ?kind=."""
from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from billing.models import ImportBatch


class PaginationImportBatchTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="u-pag", password="x")
        kinds = [k for k, _ in ImportBatch._meta.get_field("kind").choices] or ["A", "B"]
        for i in range(25):
            ImportBatch.objects.create(kind=kinds[i % len(kinds)], source_filename=f"f{i}.xlsx")
        self.kinds = kinds

    def test_anonyme_refuse(self):
        self.assertIn(self.client.get("/api/sonatel-billing/batches/").status_code, (401, 403))

    def test_page_size_respecte(self):
        self.client.force_authenticate(self.user)
        r = self.client.get("/api/sonatel-billing/batches/", {"page_size": 25})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.data["results"]), 25)
        r = self.client.get("/api/sonatel-billing/batches/")
        self.assertEqual(len(r.data["results"]), 20)

    def test_filtre_kind(self):
        self.client.force_authenticate(self.user)
        k = self.kinds[0]
        r = self.client.get("/api/sonatel-billing/batches/", {"kind": k, "page_size": 100})
        attendu = ImportBatch.objects.filter(kind=k).count()
        self.assertTrue(0 < attendu < 25)
        self.assertEqual(r.data["count"], attendu)

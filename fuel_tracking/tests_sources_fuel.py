"""Lot R6 (addendum PO-1 § 6) : sources, alerte > 7 jours, journal des imports, closings manquants, couverture ENOC."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from fuel_tracking.models import FuelImportBatch, FuelImportRow, FuelStockSnapshot


class SourcesFuelTests(TestCase):
    def setUp(self):
        cache.clear()
        self.c = APIClient()
        self.c.force_authenticate(get_user_model().objects.create_user("u", "u@x.sn", "p", role="analyst"))

    def test_sources_journal_et_closing(self):
        now = timezone.now()
        today = timezone.localdate()
        m1 = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        old = FuelImportBatch.objects.create(source_type="BASE_GE", file_name="Base GE.xlsx", file_hash="a", status="ACCEPTED",
                                             received_at=now - timedelta(days=20))
        FuelImportBatch.objects.create(source_type="CLOSING", file_name="closing.xlsx", file_hash="b", status="ACCEPTED",
                                       received_at=now - timedelta(days=1), summary={"mois_declare": m1}, rows_rejected=3)
        FuelImportRow.objects.create(batch=old, row_number=2, raw_payload={}, validation_status="PENDING", messages=[{"code": "SITE_INCONNU"}])
        for sid, d in (("S1", today - timedelta(days=5)), ("S2", today - timedelta(days=40)), ("S3", None)):
            FuelStockSnapshot.objects.create(site_id=sid, has_genset=True, stock_enoc_l=Decimal(1) if d else None, stock_enoc_date=d)
        d = self.c.get("/api/fuel-tracking/sources/").json()
        S = {x["cle"]: x for x in d["sources"]}
        self.assertEqual((S["BASE_GE"]["statut"], S["BASE_GE"]["alerte"]), ("EN_RETARD", True))    # > 7 jours
        self.assertEqual((S["CLOSING"]["statut"], S["CLOSING"]["alerte"]), ("A_JOUR", False))
        self.assertEqual(S["BASE_CUVES"]["statut"], "JAMAIS")
        self.assertEqual(S["fuel_enoc"]["mode"], "Automatique")
        J = {x["fichier"]: x for x in d["journal"]}
        self.assertEqual((J["closing.xlsx"]["rejetees"], J["Base GE.xlsx"]["sites_inconnus"]), (3, 1))
        self.assertNotIn(m1, d["closing"]["manquants"])
        self.assertEqual(len(d["closing"]["manquants"]), 2)
        cov = d["closing"]["couverture_enoc"]
        self.assertEqual((cov["sites_avec_ge"], cov["sites_releve_enoc_recent"], cov["pct"], cov["closing_reference"]), (3, 1, 33.3, True))

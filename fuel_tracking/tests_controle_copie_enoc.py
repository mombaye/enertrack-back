"""controle_copie_enoc : comparaison MongoDB ENOC / copie eGrid (lecture seule), avec un faux MongoDB."""
from datetime import datetime
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from fuel_tracking.models import FuelEnocMovement, FuelEnocQualifiedMovement


class _Col:
    def __init__(self, docs):
        self.docs = docs

    def find(self, *a, **k):
        return list(self.docs)


class _Client:
    def __init__(self, reqs, ops):
        self.db = type("DB", (), {"fuel_requests": _Col(reqs), "fuel_operations": _Col(ops)})()

    def __getitem__(self, name):
        return self.db

    def close(self):
        pass


@override_settings(ENOC_MONGO_DB_NAME="enoc")
class ControleCopieEnocTests(TestCase):
    def run_cmd(self, reqs, ops, *refs):
        out = StringIO()
        with mock.patch("fuel_tracking.services.enoc_mongo_service._connect", return_value=_Client(reqs, ops)):
            call_command("controle_copie_enoc", "--mois", "2026-11", *refs, stdout=out)
        return out.getvalue()

    def test_demande_validee_absente_puis_ecart_de_statut(self):
        req = {"request_code": "FUEL-261130-GN", "status": "validated", "approved_quantity_liters": 100, "level_before_l": 0,
               "created_at": datetime(2026, 11, 30, 0, 18), "site_id": "KLK_2742"}
        txt = self.run_cmd([req], [], "FUEL-261130-GN")
        self.assertIn("MongoDB ENOC 1 | table brute eGrid 0 | table qualifiée 0", txt)
        self.assertIn("absentes de la table qualifiée : 1", txt)
        self.assertIn("demandes VALIDÉES avec quantité approuvée et niveau avant 0 L / 0 cm : 1", txt)

        raw = FuelEnocMovement.objects.create(source_id="FUEL-261130-GN", request_code="FUEL-261130-GN", status="pending")
        FuelEnocQualifiedMovement.objects.create(
            enoc_movement=raw, enoc_reference="FUEL-261130-GN", raw_status="pending", type_family="TOTAL_CARD",
            requested_at=timezone.make_aware(datetime(2026, 11, 30, 0, 18)), tank_level_before_l=0)
        txt = self.run_cmd([req], [], "FUEL-261130-GN")
        self.assertIn("statut — ex. FUEL-261130-GN (ENOC validated / eGrid pending)", txt)
        self.assertIn("quantité approuvée — ex. FUEL-261130-GN (ENOC 100.0 / eGrid None)", txt)
        self.assertIn("Rien n'a été modifié.", txt)

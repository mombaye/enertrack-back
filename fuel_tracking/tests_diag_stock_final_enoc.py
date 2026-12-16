"""diag_stock_final_enoc : classement des sites qui ont un ticket de refueling ENOC dans la fenêtre du relevé de fin."""
from datetime import date, datetime

from django.test import TestCase
from django.utils import timezone

from fuel_tracking.management.commands import diag_stock_final_enoc as D
from fuel_tracking.models import FuelEnocMovement, FuelEnocQualifiedMovement
from fuel_tracking.services import stock_initial_sources as S


def _row(source=None, retenue=None, date_fin="2026-11-30", date_ini="2026-10-31", **sf):
    return {"site_id": "X", "stock": {"date_initial": date_ini},
            "stock_final_sources": {"source": source, "retenue_l": retenue, "date": date_fin, **sf}}


class ClasserTests(TestCase):
    OK = {date(2026, 11, 28): (900.0, "FUEL-1")}

    def test_categories(self):
        self.assertEqual(D.classer("X", None, self.OK, [])[0], D.HORS_TABLEAU)
        self.assertEqual(D.classer("X", _row(), {}, ["niveau avant 0 L sans hauteur (FUEL-2)"]),
                         (D.INEXPLOITABLE, "niveau avant 0 L sans hauteur (FUEL-2)"))
        self.assertEqual(D.classer("X", _row(S.SRC_REFUEL, 900.0, "2026-11-28"), self.OK, [])[0], D.RETENU)
        self.assertEqual(D.classer("X", _row(S.SRC_FMS, 850.0, "2026-11-28"), self.OK, [])[0], D.AUTRE_SOURCE)
        self.assertEqual(D.classer("X", _row(S.SRC_FMS, 850.0, "2026-11-30"), self.OK, [])[0], D.AUTRE_DATE)
        self.assertEqual(D.classer("X", _row(date_ini="2026-11-28", date_fin="2026-11-30"), self.OK, [])[0], D.AVANT_DEBUT)
        c, d = D.classer("X", _row(None, None, "2026-11-28", hors_capacite_motifs=["900 L > capacité 500 L"]), self.OK, [])
        self.assertEqual((c, d.split(" ;")[0]), (D.ECARTE, "900 L > capacité 500 L"))


class TicketsFenetreTests(TestCase):
    def t(self, ref, statut, avant, approuve=200, jour=28, famille="TOTAL_CARD"):
        raw = FuelEnocMovement.objects.create(source_id=ref, request_code=ref, status=statut)
        at = timezone.make_aware(datetime(2026, 11, jour, 9, 0))
        FuelEnocQualifiedMovement.objects.create(enoc_movement=raw, enoc_reference=ref, raw_status=statut, type_family=famille,
                                                 site_id_resolved=ref[-1], requested_at=at, planned_at=at, approved_at=at,
                                                 approved_quantity_l=approuve, tank_level_before_l=avant)

    def test_exploitables(self):
        self.t("FUEL-A", "validated", 300)        # avant + approuvé = 500 L
        self.t("FUEL-B", "validated", 0)          # 0 L par défaut : inexploitable
        self.t("FUEL-C", "validated", 300, famille="PONCTION")   # ponction : hors champ
        self.t("FUEL-D", "validated", 300, jour=5)               # hors fenêtre
        tk = D.tickets_fenetre(date(2026, 11, 15), date(2026, 12, 5))
        self.assertEqual(tk["A"][0], {date(2026, 11, 28): (500.0, "FUEL-A")})
        self.assertEqual((tk["B"][0], bool(tk["B"][1])), ({}, True))
        self.assertNotIn("C", tk)
        self.assertNotIn("D", tk)


class AidesTests(TestCase):
    def test_sans_ref(self):
        self.assertEqual(D.sans_ref("niveau avant 0 L sans hauteur (FUEL-261205-TW)"), "niveau avant 0 L sans hauteur")
        self.assertEqual(D.sans_ref("ticket ENOC FUEL-261119-HN non clôturé sans quantité approuvée"),
                         "ticket ENOC non clôturé sans quantité approuvée")

    def test_raison_hors_tableau(self):
        sf = ({"A", "B", "C"}, {"A"})
        self.assertIn("majuscules", D.raison_hors_tableau("a", sf, set(), {"A"}))
        self.assertIn("dg_count = 0", D.raison_hors_tableau("B", sf, set(), set()))
        self.assertIn("inconnu", D.raison_hors_tableau("Z", sf, set(), set()))
        self.assertIn("Base GE", D.raison_hors_tableau("C", sf, {"C"}, set()))


class LignesBrutesTests(TestCase):
    def test_lignes(self):
        raw = FuelEnocMovement.objects.create(source_id="FUEL-X", request_code="FUEL-X", status="validated")
        at = timezone.make_aware(datetime(2026, 11, 28, 9, 0))
        FuelEnocQualifiedMovement.objects.create(enoc_movement=raw, enoc_reference="FUEL-X", raw_status="validated",
                                                 type_family="PONCTION", site_id_resolved="X", requested_at=at,
                                                 approved_quantity_l=40, tank_level_before_l=0)
        rows = {"X": _row(S.SRC_REFUEL, 500.0, "2026-11-28")}
        out = D.lignes_brutes(date(2026, 11, 15), date(2026, 12, 5), {"X": (D.RETENU, "")}, rows)
        self.assertEqual(out, ["S;X;1;1;Refueling ENOC;500;2026-11-28", "T;FUEL-X;X;validated;PONCTION;0;;;;40;;2026-11-28"])

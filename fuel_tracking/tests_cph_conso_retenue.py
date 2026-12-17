"""Lot R3 § 3.3 : sur un mois entier, la conso théorique CPH est comparée à la conso retenue de Suivis Consommations."""
from datetime import date
from decimal import Decimal
from unittest import mock

from django.test import TestCase

from fuel_tracking.services import cph_conso_retenue as R
from fuel_tracking.services import cph_engine as E

NOV = (date(2026, 11, 1), date(2026, 11, 30))


def row(sid, th, cph_days=30):
    return {"site_id": sid, "perimetre": E.PERIMETRE_GE, "conso_theorique_l": None if th is None else Decimal(th), "cph_days": cph_days,
            "rapprochement": {"statut": E.R_DONNEES_INCOMPLETES}, "rapprochement_statut": E.R_DONNEES_INCOMPLETES,
            "statut_rapprochement_calcul": E.SR_STOCK_ABSENT}


def val(retenue, motif=None):
    return {"retenue_l": retenue, "motif": motif, "stock_initial_l": 500, "stock_final_l": 300, "livraisons_l": 400,
            "rajouts_l": 0, "retraits_l": 0, "vols_l": 0, "vidanges_l": 0, "enoc": True}


class ConsoRetenueTests(TestCase):
    def test_mois_entier_compare_a_la_conso_retenue(self):
        rows = [row("A", "600"), row("B", "600"), row("C", "600"), row("D", None, 20)]
        m = R.appliquer(rows, *NOV, valeurs={"A": val(620), "B": val(900), "C": val(None, "stock final retenu n.d.")})
        self.assertEqual(m["source"], R.SOURCE_RETENUE)
        a, b, c, d = rows
        self.assertEqual((a["rapprochement_statut"], a["rapprochement"]["conso_stock_l"], a["rapprochement"]["ecart_l"]),
                         (E.R_CERTIFIE, Decimal("620"), Decimal("20")))
        self.assertEqual(a["statut_rapprochement_calcul"], E.SR_CALCULE)
        self.assertEqual(a["rapprochement"]["source_comparaison"], "CONSO_RETENUE")
        self.assertEqual(b["rapprochement_statut"], E.R_NON_CERTIFIE)                   # écart 300 L > max(50 ; 5 %)
        self.assertEqual(c["rapprochement_statut"], E.R_DONNEES_INCOMPLETES)            # une donnée absente reste —
        self.assertIn("stock final retenu n.d.", c["rapprochement"]["motifs"][0])
        self.assertIsNone(c["rapprochement"]["conso_stock_l"])
        self.assertEqual(d["rapprochement_statut"], E.R_CPH_NON_CALCULE)                # conso théorique incomplète : pas de verdict
        from fuel_tracking.views_cph import _blocage_code

        self.assertEqual(_blocage_code({**c, "data_issue": None, "perimetre": E.PERIMETRE_GE, "curve": object(), "runtime_days": 30,
                                        "day_status_counts": {}, "cph_status": E.CPH_COMPLET}), "OBSERVATION_INCOMPLETE")

    def test_periode_libre_inchangee(self):
        rows = [row("A", "600")]
        m = R.appliquer(rows, date(2026, 12, 1), date(2026, 12, 16), valeurs={"A": val(620)})
        self.assertEqual(m["source"], R.SOURCE_STOCK_CPH)
        self.assertEqual(rows[0]["rapprochement_statut"], E.R_DONNEES_INCOMPLETES)

    def test_suivis_conso_indisponible_garde_l_ancien_rapprochement(self):
        rows = [row("A", "600")]
        with mock.patch.object(R, "retenues", side_effect=RuntimeError("Redis")):
            m = R.appliquer(rows, *NOV)
        self.assertEqual((m["source"], rows[0]["rapprochement_statut"]), (R.SOURCE_STOCK_CPH, E.R_DONNEES_INCOMPLETES))
        self.assertIn("indisponible", m["motif"])

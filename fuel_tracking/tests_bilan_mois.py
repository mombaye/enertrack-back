"""Lot R5 (addendum PO-1 § 5) : bilan du mois qui boucle (CHECK = 0), périmètre identique début / fin, autonomie des cuves."""
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from fuel_tracking.services import bilan_mois as BM


def ligne(sid, ini, fin, eydon=0, carte=0, ajout=0, retrait=0, vol=0, vid=0, theo=None, statut=None, source="ENOC"):
    var = None
    if None not in (ini, fin, vol, vid):
        var = ini + eydon + carte + ajout - retrait - vol - vid - fin
    return {"site_id": sid, "stock_initial_sources": {"retenue_l": ini}, "stock_final_sources": {"retenue_l": fin},
            "ravitaillement": {"source": source, "eydon_l": eydon, "carte_total_l": carte, "ajout_l": ajout, "retrait_l": retrait,
                               "vole_retenu_l": vol, "vidange_retenu_l": vid},
            "analyse_variation": {"variation_l": var, "conso_theorique_retenue_l": theo,
                                  "certification": {"statut": statut, "seuil_l": 50}}}


class BilanMoisTests(SimpleTestCase):
    def test_bilan_boucle_et_ventile(self):
        rows = [ligne("A", 1000, 400, eydon=500, vol=100, theo=900, statut="CERTIFIE"),        # sorties 1100 = 1000 + 100
                ligne("B", 800, 600, carte=300, retrait=50, theo=300, statut="NON_CERTIFIE"),  # sorties 450, écart +150
                ligne("C", None, 500, theo=200)]                                              # hors bilan : stock début n.d.
        b = BM.bilan(rows)
        self.assertEqual((b["perimetre"]["dans_bilan"], b["perimetre"]["hors_bilan"]), (2, 1))
        t = b["totaux"]
        self.assertEqual((t["sorties_cuve_l"], t["conso_retenue_l"], t["pertes_qualifiees_l"]), (1550, 1450, 100))
        self.assertEqual(t["ecart_non_explique_l"], 250)   # A : 1000 − 900 ; B : 450 − 300
        self.assertEqual(b["check"]["valeur_l"], 0)          # A10
        self.assertTrue(b["check"]["boucle"])
        self.assertEqual([x["site_id"] for x in b["tickets"]["lignes"]], ["B"])
        c = next(x for x in b["lignes"] if x["site_id"] == "C")
        self.assertIsNone(c["sorties_cuve_l"])               # jamais 0 quand une donnée manque
        self.assertIn("stock début", c["motif"])

    def test_sans_mouvements_enoc_hors_bilan(self):
        b = BM.bilan([ligne("A", 100, 50, source="CLOSING")])
        self.assertEqual(b["perimetre"]["dans_bilan"], 0)
        self.assertEqual(b["check"]["valeur_l"], 0)

    def test_autonomie(self):
        today = date(2026, 12, 17)
        self.assertEqual(BM.autonomie(Decimal("300"), today - timedelta(days=2), Decimal("20"), today)["autonomie_j"], 15.0)
        a = BM.autonomie(Decimal("300"), today - timedelta(days=45), Decimal("20"), today)   # A5 : relevé de 45 j
        self.assertIsNone(a["autonomie_j"])
        self.assertIn("45 j", a["autonomie_motif"])
        self.assertIsNone(BM.autonomie(Decimal("300"), today, None, today)["autonomie_j"])
        self.assertIsNone(BM.autonomie(None, None, Decimal("20"), today)["autonomie_j"])


class CuvesCritiquesViewTests(TestCase):
    def test_tri_par_autonomie_et_inconnue_en_fin(self):
        from fuel_tracking.models import FuelStockBalance, FuelStockSnapshot

        today = timezone.localdate()
        for sid, stock, d in (("S1", 100, today), ("S2", 50, today), ("S3", 40, today - timedelta(days=45))):
            FuelStockSnapshot.objects.create(site_id=sid, has_genset=True, stock_snowflake_l=Decimal(stock), capacity_snowflake_l=Decimal(1000),
                                             stock_snowflake_pct=Decimal(stock) / 10, stock_snowflake_date=d)
        FuelStockSnapshot.objects.create(site_id="S4", has_genset=True, stock_snowflake_l=Decimal(500), stock_snowflake_pct=Decimal(50),
                                         stock_snowflake_date=today)   # 50 % : pas critique
        t0 = timezone.now() - timedelta(days=30)
        for sid, cj in (("S1", 10), ("S2", 25), ("S3", 5)):
            FuelStockBalance.objects.create(site_id=sid, observation_start=t0, observation_end=timezone.now(), conso_journaliere_l=Decimal(cj),
                                            statut_bilan="PRET_A_CERTIFIER")
        c = APIClient()
        c.force_authenticate(get_user_model().objects.create_user("u", "u@x.sn", "p", role="analyst"))
        d = c.get("/api/fuel-tracking/stock/cuves-critiques/").json()
        self.assertEqual([(x["site_id"], x["autonomie_j"]) for x in d["lignes"]], [("S2", 2.0), ("S1", 10.0), ("S3", None)])
        self.assertEqual(d["autonomie_inconnue"], 1)


class BilanMoisViewTests(TestCase):
    def test_endpoint_reprend_les_lignes_de_suivis_conso(self):
        from unittest import mock

        rows = [ligne("A", 1000, 400, eydon=500, vol=100, theo=900, statut="CERTIFIE")]
        c = APIClient()
        c.force_authenticate(get_user_model().objects.create_user("u", "u@x.sn", "p", role="analyst"))
        with mock.patch("fuel_tracking.views_comparison._cached_build", return_value={"rows": rows}), \
                mock.patch("fuel_tracking.services.stock_initial_sources.enriched_copy", side_effect=lambda r, **k: r):
            d = c.get("/api/fuel-tracking/consommations/bilan-mois/?date_debut=2026-11-01&date_fin=2026-11-30&lignes=1").json()
        self.assertTrue(d["check"]["boucle"])
        self.assertEqual((d["totaux"]["sorties_cuve_l"], len(d["lignes"])), (1100, 1))

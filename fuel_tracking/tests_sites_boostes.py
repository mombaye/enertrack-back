"""Sites facturés sans GE qui reçoivent du carburant (Pure Solar boostés…) — décision du 17/12/2026."""
from datetime import date, datetime
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone

from fuel_tracking.services import sites_boostes as SB

T = lambda d, h=9: timezone.make_aware(datetime(2026, 11, d, h))  # noqa: E731


@override_settings(FUEL_APP_STOCK_START="2026-11-01", FUEL_ENOC_VALIDEES_COMPTEES=True, FUEL_PONCTION_FAITES_SEULEMENT=False,
                   FUEL_SITES_BOOSTES=True)
class SitesBoostesTests(TestCase):
    def setUp(self):
        from fuel_tracking.models import FuelImportBatch as B, FuelImportRow as R

        b = B.objects.create(source_type="BASE_GE", file_name="Base_GE_VF7.xlsx", file_hash="d" * 64, file_size=1, status="ACCEPTED",
                             summary={"perimetre_ge": True})
        for n, (sid, statut, det, typ) in enumerate((("PS_0001", "Site facturé sans GE", "Pure Solar", None),
                                                     ("GG_0001", "Site facturé sans GE", "Good Grid - Solar", None),
                                                     ("PS_0003", "Site facturé sans GE", "Pure Solar", None),
                                                     ("GE_0001", "Site facturé avec GE", "Hybrid Solar", "SDMO - K22"))):
            R.objects.create(batch=b, row_number=n, site_id_raw=sid, site_id_resolved=sid, validation_status="ACCEPTED",
                             raw_payload={"type_ge": typ, "declare_ge": bool(typ), "nom": f"NOM {sid}",
                                          "inventaire": {"statut_facture_ge": statut, "details_typologie_facturee_standard": det}})
        self.n = 0
        # PS_0001 : livré 120 (clôturé) + validé 40 + ponction 60 depuis GE_0001 ; ticket rejeté et demande non validée ignorés
        self.ticket("PS_0001", "TRUCK", "closed", op=T(5), actual=120)
        self.ticket("PS_0001", "TRUCK", "validated", appr=T(12), approved=40)
        self.ticket("PS_0001", "PONCTION", "done", op=T(20), actual=60, source="GE_0001")
        self.ticket("PS_0001", "TRUCK", "rejected", appr=T(8), approved=500)
        self.ticket("PS_0001", "TRUCK", "new", approved=300)
        self.ticket("PS_0001", "TRUCK", "closed", op=timezone.make_aware(datetime(2026, 12, 2, 9)), actual=999)   # hors période
        # GG_0001 : ponction validée (sans site source) 70 L
        self.ticket("GG_0001", "PONCTION", "validated", appr=T(15), approved=70)
        # GE_0001 : site avec GE, jamais « boosté »
        self.ticket("GE_0001", "TRUCK", "closed", op=T(3), actual=400)

    def ticket(self, sid, fam, st, op=None, appr=None, actual=None, approved=None, source=None):
        from fuel_tracking.models import FuelEnocMovement as EM, FuelEnocQualifiedMovement as EQ

        self.n += 1
        EQ.objects.create(enoc_movement=EM.objects.create(source_id=f"B{self.n}"), enoc_reference=f"FUEL-B{self.n}",
                          site_id_resolved=sid, type_family=fam, raw_status=st, requested_at=T(1), actual_operation_at=op,
                          approved_at=appr, actual_quantity_l=None if actual is None else Decimal(actual),
                          approved_quantity_l=None if approved is None else Decimal(approved), ponction_source_site_resolved=source)

    def test_carburant_recu(self):
        r = SB.carburant_recu(date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual((r["PS_0001"]["livre_clos_l"], r["PS_0001"]["valide_l"], r["PS_0001"]["ponction_l"], r["PS_0001"]["recu_l"]),
                         (120.0, 40.0, 60.0, 220.0))
        self.assertEqual(r["GG_0001"]["recu_l"], 70.0)
        self.assertNotIn("PS_0003", r)

    def test_seuls_les_sites_sans_ge(self):
        b = SB.sites_boostes(date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(set(b), {"PS_0001", "GG_0001"})   # GE_0001 (avec GE) et PS_0003 (rien reçu) exclus
        self.assertEqual(b["PS_0001"]["sous_palier"], SB.SP_PS)
        self.assertEqual(b["GG_0001"]["sous_palier"], SB.SP_GG)
        self.assertEqual(b["PS_0001"]["nom"], "NOM PS_0001")

    @override_settings(FUEL_SITES_BOOSTES=False)
    def test_desactive(self):
        self.assertEqual(SB.sites_boostes(date(2026, 11, 1), date(2026, 11, 30)), {})

    @override_settings(FUEL_PONCTION_FAITES_SEULEMENT=True)
    def test_option_ponctions_faites(self):
        r = SB.carburant_recu(date(2026, 11, 1), date(2026, 11, 30))
        self.assertNotIn("GG_0001", r)   # ponction seulement validée
        self.assertEqual(r["PS_0001"]["ponction_l"], 60.0)

    def test_analyse_sans_cuve(self):
        bo = SB.sites_boostes(date(2026, 11, 1), date(2026, 11, 30))["PS_0001"]
        a = SB.analyse({"boost": bo})
        self.assertEqual(a["variation_l"], 220.0)
        self.assertIsNone(a["conso_theorique_retenue_l"])
        self.assertIsNone(a["delta_l"])
        self.assertIn("GE mobile", a["conso_theorique_motif"])
        self.assertIn("ponctions reçues 60 L", a["alerte_detail"])
        self.assertIsNone(SB.analyse({"boost": {**bo, "cuve_l": 1000.0}}))   # avec cuve : calcul normal
        self.assertIsNone(SB.analyse({}))

    def test_tableau(self):
        from fuel_tracking.services import conso_comparison as C

        rows = C.build(date(2026, 11, 1), date(2026, 11, 30), with_cph_quality=False)["rows"]
        par = {r["site_id"].upper(): r for r in rows}
        self.assertIn("PS_0001", par)
        self.assertIn("GG_0001", par)
        self.assertNotIn("PS_0003", par)
        self.assertEqual(par["PS_0001"]["boost"]["recu_l"], 220.0)
        self.assertTrue(par["PS_0001"]["correspondance"]["utilise"])
        self.assertIsNone(par["GE_0001"].get("boost"))
        d = C.build(date(2026, 11, 1), date(2026, 11, 30), {"type_site": "booste"}, with_cph_quality=False)
        self.assertEqual({r["site_id"].upper() for r in d["rows"]}, {"PS_0001", "GG_0001"})
        self.assertEqual(d["facettes"]["types_site"]["booste"], 2)
        self.assertEqual(d["facettes"]["types_site"]["sous_paliers"], {SB.SP_GG: 1, SB.SP_PS: 1})
        d = C.build(date(2026, 11, 1), date(2026, 11, 30), {"type_site": SB.SP_PS}, with_cph_quality=False)
        self.assertEqual([r["site_id"].upper() for r in d["rows"]], ["PS_0001"])
        d = C.build(date(2026, 11, 1), date(2026, 11, 30), {"type_site": "habituel"}, with_cph_quality=False)
        self.assertNotIn("PS_0001", {r["site_id"].upper() for r in d["rows"]})
        from fuel_tracking.services import stock_initial_sources as S

        en = {r["site_id"].upper(): r for r in S.enriched_copy(rows)}
        av = en["PS_0001"]["analyse_variation"]
        self.assertEqual((av["variation_l"], av["conso_theorique_retenue_l"], av["delta_l"]), (220.0, None, None))
        self.assertEqual(av["variation_source"], SB.VAR_SOURCE)
        self.assertEqual(en["GG_0001"]["analyse_variation"]["variation_l"], 70.0)
        self.assertFalse(en["GE_0001"]["analyse_variation"].get("site_booste"))


class SyntheseParTypeTests(TestCase):
    def test_lignes_par_type(self):
        from fuel_tracking.services.closing_kpis import analyse_synthese

        rows = [{"analyse_variation": {"alerte": "Conforme", "conso_theorique_retenue_l": 100.0, "variation_l": 95.0, "delta_l": 5.0}},
                {"analyse_variation": {"alerte": None, "conso_theorique_retenue_l": None, "variation_l": None, "delta_l": None}},
                {"boost": {"sous_palier": SB.SP_PS}, "analyse_variation": {"variation_l": 220.0, "conso_theorique_retenue_l": None}},
                {"boost": {"sous_palier": SB.SP_PS}, "analyse_variation": {"variation_l": 30.0, "conso_theorique_retenue_l": None}}]
        out = analyse_synthese(rows)
        pt = {g["cle"]: g for g in out["par_type"]}
        self.assertEqual(list(pt), ["habituel", SB.SP_PS])   # types sans site non affichés
        self.assertEqual((pt["habituel"]["sites"], pt["habituel"]["conso_theorique_l"], pt["habituel"]["dont"]),
                         (2, 100.0, {"certifiés": 1, "sans conso théorique": 1}))
        self.assertEqual((pt[SB.SP_PS]["sites"], pt[SB.SP_PS]["variation_l"], pt[SB.SP_PS]["conso_theorique_l"], pt[SB.SP_PS]["booste"]),
                         (2, 250.0, None, True))
        self.assertEqual(sum(g["sites"] for g in out["par_type"]), out["total"]["sites"])

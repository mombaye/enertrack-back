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

    def test_analyse_addendum_v11(self):
        bo = SB.sites_boostes(date(2026, 11, 1), date(2026, 11, 30))["PS_0001"]
        # sans bloc ravitaillement ENOC : carburant reçu de la détection
        a = SB.analyse({"boost": dict(bo)})
        self.assertIsNone(a["variation_l"])   # addendum v1.1 § 2.2 : aucune variation de stock
        self.assertIsNone(a["conso_theorique_retenue_l"])
        self.assertIsNone(a["delta_l"])
        self.assertIsNone(a["alerte"])
        self.assertEqual(a["conso_boost_l"], 220.0)
        # avec le bloc ravitaillement ENOC : EYDON + CARTE + Ajout − Retrait ; même avec une cuve, pas de variation
        r = {"boost": {**bo, "cuve_l": 1000.0}, "ravitaillement": {"source": "ENOC", "eydon_l": 160.0, "carte_total_l": 0.0,
                                                                   "ajout_l": 60.0, "retrait_l": 50.0}}
        a = SB.analyse(r)
        self.assertIsNone(a["variation_l"])
        self.assertEqual(a["conso_boost_l"], 170.0)
        c = r["boost"]["conso"]
        self.assertEqual((c["fuel_entre_l"], c["fuel_laisse_l"], c["controle"], c["classement"]),
                         (170.0, None, SB.CONTROLE_ABSENT, SB.CLASSEMENT))
        self.assertIsNone(SB.analyse({}))

    def test_cloture_sans_ge_et_anomalies(self):
        from unittest import mock

        # GE_0001 déclaré « sans GE et sans cuve » par la clôture alors que la Base GE lui donne un GE : boosté + incohérence
        with mock.patch("fuel_tracking.services.output_app_fuel.sites_without_genset", return_value={"GE_0001"}):
            b = SB.sites_boostes(date(2026, 11, 1), date(2026, 11, 30))
        self.assertIn("GE_0001", b)
        self.assertIn(SB.A_REFERENTIEL, b["GE_0001"]["anomalies"])
        self.assertTrue(b["GE_0001"]["declare_sans_ge_cloture"])
        self.assertIn(SB.A_REGION, b["PS_0001"]["anomalies"])   # aucune région dans la Base GE de test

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
        self.assertEqual((av["variation_l"], av["conso_theorique_retenue_l"], av["delta_l"]), (None, None, None))
        self.assertTrue(av["site_booste"])
        self.assertIsNone(par["PS_0001"]["stock"]["variation_l"])
        self.assertIsNotNone(en["GG_0001"]["boost"]["conso"]["conso_boost_l"])
        self.assertFalse(en["GE_0001"]["analyse_variation"].get("site_booste"))

    def test_acceptation_m1_m4(self):
        """M1 : hors total de variation et des 3 analyses, conso boost à part ; M3 : sans apport hors tableau ;
        M4 : ligne Finance dédiée avec nombre de sites (FCFA n.d.)."""
        from fuel_tracking.services import conso_comparison as C
        from fuel_tracking.services import stock_initial_sources as S
        from fuel_tracking.services.closing_kpis import analyse_synthese, table_kpis

        d0, d1 = date(2026, 11, 1), date(2026, 11, 30)
        rows = C.build(d0, d1, with_cph_quality=False)["rows"]
        self.assertNotIn("PS_0003", {r["site_id"].upper() for r in rows})   # M3
        en = S.enriched_copy(rows)
        syn = analyse_synthese(en)
        n_ge = sum(1 for r in en if not r.get("boost"))
        self.assertEqual(syn["total"]["sites"], n_ge)   # M1 : boostés hors du total
        self.assertEqual(sum(g["sites"] for g in syn["groupes"]), n_ge)
        self.assertEqual(syn["sites_boostes"]["sites"], 2)
        boost_total = sum(r["boost"]["conso"]["conso_boost_l"] for r in en if r.get("boost"))
        self.assertEqual(syn["sites_boostes"]["conso_boost_l"], round(boost_total, 1))
        k = table_kpis(en, d0, d1)
        self.assertEqual(k["ge_mobiles_l"]["valeur"], round(boost_total, 1))   # M4
        self.assertEqual(k["ge_mobiles_l"]["sites"], 2)
        self.assertIsNone(k["ge_mobiles_l"]["valeur_fcfa"])
        self.assertIn("2 sites", k["ge_mobiles_l"]["libelle"])
        v = SB.vue(en, d0, d1, tendance_mois=2)
        self.assertEqual(v["kpis"]["sites"], 2)
        self.assertEqual(v["kpis"]["conso_boost_l"], round(boost_total, 1))
        self.assertEqual(v["rows"][0]["statut"], SB.CONTROLE_ABSENT)
        self.assertEqual([t["mois"] for t in v["tendance"]], ["2026-10", "2026-11"])
        self.assertEqual(v["tendance"][-1]["sites"], 2)


class SyntheseParTypeTests(TestCase):
    def test_lignes_par_type(self):
        from fuel_tracking.services.closing_kpis import analyse_synthese

        rows = [{"analyse_variation": {"alerte": "Conforme", "conso_theorique_retenue_l": 100.0, "variation_l": 95.0, "delta_l": 5.0}},
                {"analyse_variation": {"alerte": None, "conso_theorique_retenue_l": None, "variation_l": None, "delta_l": None}},
                {"boost": {"sous_palier": SB.SP_PS}, "analyse_variation": {"variation_l": None, "conso_boost_l": 220.0,
                                                                           "conso_theorique_retenue_l": None, "site_booste": True}},
                {"boost": {"sous_palier": SB.SP_PS}, "analyse_variation": {"variation_l": None, "conso_boost_l": 30.0,
                                                                           "conso_theorique_retenue_l": None, "site_booste": True}}]
        out = analyse_synthese(rows)
        pt = {g["cle"]: g for g in out["par_type"]}
        self.assertEqual(list(pt), ["habituel", SB.SP_PS])   # types sans site non affichés
        self.assertEqual((pt["habituel"]["sites"], pt["habituel"]["conso_theorique_l"], pt["habituel"]["dont"]),
                         (2, 100.0, {"certifiés": 1, "sans conso théorique": 1}))
        self.assertEqual((pt[SB.SP_PS]["sites"], pt[SB.SP_PS]["variation_l"], pt[SB.SP_PS]["conso_boost_l"], pt[SB.SP_PS]["booste"]),
                         (2, None, 250.0, True))
        self.assertEqual(out["total"]["sites"], 2)   # addendum v1.1 : sites boostés hors du total
        self.assertEqual((out["sites_boostes"]["sites"], out["sites_boostes"]["conso_boost_l"]), (2, 250.0))

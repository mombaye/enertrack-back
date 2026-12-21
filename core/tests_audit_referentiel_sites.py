import io
from datetime import datetime, timezone as tz

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from core.management.commands import audit_referentiel_sites as A


class FusionTests(SimpleTestCase):
    def test_carburant_le_plus_recent_l_emporte(self):
        f = A.fusion({
            "gestion_sites": {"nom": "Ancien nom", "ge": "SANS_GE", "_date": datetime(2026, 1, 5, tzinfo=tz.utc)},
            "perimetre_ge": {"nom": "Nouveau nom", "ge": True, "_date": datetime(2026, 12, 1, tzinfo=tz.utc)},
            "inventaire": {"nom": "Nom Snowflake", "ge": 1, "_date": datetime(2026, 11, 1, tzinfo=tz.utc)},
        })
        self.assertEqual((f["nom"]["source"], f["nom"]["statut"]), ("perimetre_ge", "différent"))
        self.assertEqual((f["ge"]["retenu"], f["ge"]["statut"]), ("OUI", "différent"))

    def test_sans_carburant_gestion_des_sites_puis_pilotage(self):
        f = A.fusion({"gestion_sites": {"nom": "Thiès Nord", "zone": "THS"}, "pilotage_grid": {"nom": "THIES-NORD", "zone": "ths"}})
        self.assertEqual((f["nom"]["source"], f["nom"]["statut"]), ("gestion_sites", "concordant"))   # accents, casse, tirets ignorés
        self.assertEqual(f["zone"]["statut"], "concordant")
        f = A.fusion({"pilotage_grid": {"nom": "X", "contrat": 21138181493}})
        self.assertEqual((f["contrat"]["source"], f["contrat"]["statut"]), ("pilotage_grid", "une seule source"))

    def test_contrat_plusieurs_liens_et_zeros_de_tete(self):
        f = A.fusion({"gestion_sites": {"contrat": "0021138181493"}, "contrats": {"liste": ["21138181493", "999"]},
                      "pilotage_grid": {"contrat": 21138181493}})
        self.assertEqual(f["contrat"]["statut"], "concordant")
        f = A.fusion({"gestion_sites": {"contrat": "111"}, "contrats": {"liste": ["222"]}})
        self.assertEqual(f["contrat"]["statut"], "différent")

    def test_vide_n_est_pas_une_valeur(self):
        f = A.fusion({"gestion_sites": {"nom": "", "ge": None}, "perimetre_ge": {"nom": None, "ge": None}})
        self.assertEqual(f["nom"]["statut"], "absent")
        self.assertIsNone(f["ge"]["source"])
        self.assertEqual(A._ge(0), "NON")


class CommandeTests(TestCase):
    def setUp(self):
        from billing.models import ContractSiteLink
        from core.models import Site
        from fuel_tracking.models import FuelGenset, FuelSiteScope, FuelTankMaster
        from pilotage_grid.models import PgSite

        s = Site.objects.create(site_id="DKR_0001", name="Dakar Un", zone="DKR", statut_ge="SANS_GE", contract_number="123")
        Site.objects.create(site_id="THS_0002", name="Thies Deux", zone="THS")
        ContractSiteLink.objects.create(site=s, numero_compte_contrat="0123")
        FuelSiteScope.objects.create(site_id="dkr_0001", site_name="Dakar Un", has_genset=True, source="CURATED_OPS_LIST")
        FuelSiteScope.objects.create(site_id="KLD_0003", site_name="Kaolack", has_genset=True, source="CURATED_OPS_LIST")
        FuelGenset.objects.create(ge_id="DKR_0001-GE1", site_id="DKR_0001")
        FuelTankMaster.objects.create(site_id="DKR_0001", tank_id="1")
        PgSite.objects.create(site_key="DKR_0001", name="DAKAR UN", region="DKR", tarif="PMP", tension="BT", porteur="AKTIVCO", contrat=123)
        PgSite.objects.create(site_key="SANS_ID_1", name="", region="DKR", tarif="PMP", tension="BT", porteur="AKTIVCO")

    def test_jointure_lecture_seule(self):
        from core.models import Site

        S, F = A.charger()
        self.assertEqual(set(S), {"DKR_0001", "THS_0002", "KLD_0003"})   # SANS_ID non joignable ; casse ignorée
        f = A.fusion(S["DKR_0001"])
        self.assertEqual((f["ge"]["retenu"], f["ge"]["statut"]), ("OUI", "différent"))   # Fuel dit GE, Gestion dit sans GE
        self.assertEqual(f["nom"]["statut"], "concordant")
        self.assertEqual(f["contrat"]["statut"], "concordant")
        self.assertEqual(F["pilotage_grid"][0], 1)

        out = io.StringIO()
        call_command("audit_referentiel_sites", stdout=out)
        txt = out.getvalue()
        self.assertIn("dont absents de Gestion des sites : 1", txt)
        self.assertIn("Rien n'a été modifié", txt)
        self.assertEqual(Site.objects.get(site_id="DKR_0001").statut_ge, "SANS_GE")   # aucune écriture

import io
from datetime import date
from decimal import Decimal

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from core.services import referentiel_sites as R


class CibleTests(SimpleTestCase):
    def test_gestion_des_sites_garde_ses_valeurs_et_les_vides_sont_completes(self):
        srcs = {"perimetre": {"name": "Autre nom", "billing_typology": "A_Ax_PS", "installed_typology": "A_Ax_PS"},
                "pilotage": {"name": "X", "tarif_senelec": "PMP", "tension": "BT", "puissance_souscrite_kw": 17.2, "porteur_facture": "AKTIVCO"}}
        c = R.cible("DKR_0001", srcs, {"name": "Dakar Un", "zone": None, "billing_typology": "A_Ax_S6", "installed_typology": "",
                                       "contract_number": None})
        self.assertNotIn("name", c)                      # nom renseigné : gardé
        self.assertNotIn("billing_typology", c)          # typologie renseignée : gardée
        self.assertNotIn("installed_typology", c)        # catalogue « PS » : format différent, pas repris
        self.assertEqual(c["zone"], ("DKR", "prefixe"))
        self.assertEqual(c["tarif_senelec"], ("PMP", "pilotage"))   # champ propre au Pilotage GRID

    def test_nom_de_remplacement_corrige_par_la_configuration_fuel(self):
        c = R.cible("DBL_0426", {"perimetre": {"name": "DBL11"}}, {"name": "Remplace_Old_DBL11"})
        self.assertEqual(c["name"], ("DBL11", "perimetre"))

    def test_origine_des_sites_a_creer(self):
        self.assertEqual(R.origine({"inventaire": {}}), "FUEL")
        self.assertEqual(R.origine({"pilotage": {"derniere_facture": date.today().isoformat()}}), "PILOTAGE_GRID")
        self.assertIsNone(R.origine({"pilotage": {"derniere_facture": "2023-01-05"}}))   # plus facturé depuis un an
        self.assertIsNone(R.origine({"pilotage": {}}))
        self.assertIsNone(R.origine({"cloture": {}}))   # connu seulement d'un vieux bilan : pas créé


class SynchroTests(TestCase):
    def setUp(self):
        from billing.models import ContractSiteLink
        from core.models import Site
        from fuel_tracking.models import FuelGuardScope, FuelSiteInventory, FuelSiteScope, FuelTankMaster
        from pilotage_grid.models import PgSite

        s = Site.objects.create(site_id="DKR_0001", name="Remplace_Old_DAKAR1", zone="DKR", billing_typology="A_Ax_S6")
        Site.objects.create(site_id="THS_0002", name="Thies", zone=None, referentiel_champs_manuels=["zone"])
        ContractSiteLink.objects.create(site=s, numero_compte_contrat="2200123")
        FuelSiteScope.objects.create(site_id="DKR_0001", site_name="DAKAR1", has_genset=True, source="CURATED_OPS_LIST",
                                     billing_typology="A_Ax_PS", catalogue_typology="A_Ax_PS")
        FuelSiteInventory.objects.create(country="Senegal", data_id=1, site_id="KLD_0003", site_name="KAOLACK3", grid_supply="Grid")
        FuelSiteInventory.objects.create(country="Senegal", data_id=2, site_id="DKR_0001", site_name="DAKAR1", grid_supply="Blank")
        FuelTankMaster.objects.create(site_id="DKR_0001", tank_id="1", capacity_l=Decimal("1000"), fuel_sensor="OUI")
        FuelTankMaster.objects.create(site_id="DKR_0001", tank_id="2", capacity_l=Decimal("500.05"))
        FuelGuardScope.objects.create(site_id="DKR_0001", provider="SCSS", active_from=date(2026, 1, 1))
        PgSite.objects.create(site_key="DKR_0001", name="DAKAR UN", region="DKR", tarif="PMP", tension="BT", puissance_kw=17.2,
                              porteur="AKTIVCO", contrat=2200123)
        PgSite.objects.create(site_key="ZIG_0009", name="ZIGUI9", region="ZIG", tarif="PGP", tension="MT", porteur="SONATEL",
                              derniere_facture=date.today().isoformat())
        PgSite.objects.create(site_key="THS_0002", name="THIES", region="THS", tarif="ND", tension="BT", puissance_kw=0,
                              porteur="Non renseigné", derniere_facture="")   # site « provisions uniquement »
        PgSite.objects.create(site_key="MBR_0010", name="VIEUX", region="MBR", tarif="PGP", tension="BT", porteur="AKTIVCO",
                              derniere_facture="2022-03-01")
        PgSite.objects.create(site_key="SANS_ID_1", region="DKR", tarif="PMP", tension="BT", porteur="AKTIVCO")

    def test_essai_a_blanc_n_ecrit_rien(self):
        from core.models import Site, SiteReferentielChange

        r = R.synchroniser(appliquer=False)
        self.assertEqual(r["crees"], 2)
        self.assertEqual(Site.objects.count(), 2)
        self.assertEqual(SiteReferentielChange.objects.count(), 0)

    def test_application(self):
        from core.models import Site, SiteReferentielChange

        r = R.synchroniser(appliquer=True)
        self.assertEqual(r["crees_par_origine"], {"FUEL": 1, "PILOTAGE_GRID": 1})
        s = Site.objects.get(site_id="DKR_0001")
        self.assertEqual(s.name, "DAKAR1")                       # nom de remplacement corrigé
        self.assertEqual(s.billing_typology, "A_Ax_S6")          # valeur GRID gardée
        self.assertIsNone(s.installed_typology)
        self.assertEqual(s.contract_number, "2200123")           # vide complété par le lien contrat
        self.assertEqual((s.nb_cuves, s.capacite_cuves_l, s.fuel_sensor, s.gardiennage), (2, Decimal("1500.0"), "OUI", "SCSS"))   # 1 500,05 arrondi au dixième
        self.assertEqual(s.raccordement_grid, "")   # « Blank » de Snowflake = non connu
        self.assertEqual((s.tarif_senelec, s.tension, s.puissance_souscrite_kw, s.porteur_facture), ("PMP", "BT", 17.2, "AKTIVCO"))
        self.assertEqual(s.referentiel_sources["name"]["source"], "Périmètre GE (Fuel)")
        t = Site.objects.get(site_id="THS_0002")
        self.assertIsNone(t.zone)   # champ manuel : jamais écrit
        self.assertEqual((t.tarif_senelec, t.tension, t.puissance_souscrite_kw, t.porteur_facture), ("", "", None, ""))   # ND = inconnu
        self.assertFalse(Site.objects.filter(site_id="MBR_0010").exists())   # plus facturé depuis un an : pas créé
        n = Site.objects.get(site_id="KLD_0003")
        self.assertEqual((n.name, n.zone, n.raccordement_grid, n.referentiel_origine, n.referentiel_a_valider),
                         ("KAOLACK3", "KLD", "Grid", "FUEL", True))
        z = Site.objects.get(site_id="ZIG_0009")
        self.assertEqual((z.referentiel_origine, z.tarif_senelec), ("PILOTAGE_GRID", "PGP"))
        self.assertFalse(Site.objects.filter(site_id__startswith="SANS").exists())
        self.assertTrue(SiteReferentielChange.objects.filter(site_id="DKR_0001", champ="name", ancien="Remplace_Old_DAKAR1").exists())
        # Deuxième passage : plus rien à faire (idempotent)
        r2 = R.synchroniser(appliquer=True)
        self.assertEqual((r2["crees"], r2["sites_mis_a_jour"]), (0, 0))

    def test_garde_fou_creations(self):
        from unittest import mock

        from core.models import Site

        with mock.patch.object(R, "LIMITE_CREATIONS", 1):
            r = R.synchroniser(appliquer=True)
            self.assertTrue(r["bloque"])
            self.assertEqual(Site.objects.count(), 2)
            self.assertFalse(R.synchroniser(appliquer=True, forcer=True)["bloque"])
        self.assertEqual(Site.objects.count(), 4)

    def test_blank_deja_ecrit_remis_a_non_connu(self):
        from core.models import Site

        Site.objects.filter(site_id="DKR_0001").update(raccordement_grid="Blank")
        R.synchroniser(appliquer=True)
        self.assertEqual(Site.objects.get(site_id="DKR_0001").raccordement_grid, "")
        self.assertEqual(R.synchroniser(appliquer=False)["sites_mis_a_jour"], 0)

    def test_commande(self):
        out = io.StringIO()
        call_command("sync_referentiel_sites", stdout=out)
        self.assertIn("ESSAI À BLANC", out.getvalue())
        self.assertIn("Rien n'a été modifié", out.getvalue())

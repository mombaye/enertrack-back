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

    def test_base_ge_fait_foi_pour_la_typologie_et_la_configuration(self):
        srcs = {"base_ge": {"billing_typology": "A_Ax_GG S0", "site_type": "OUTDOOR"}, "perimetre": {"billing_typology": "A_Ax_PS"}}
        c = R.cible("KLD_2751", srcs, {"name": "X", "zone": "KLD", "billing_typology": "A_Ax_S1", "site_type": "INDOOR"})
        self.assertEqual((c["billing_typology"], c["site_type"]), (("A_Ax_GG S0", "base_ge"), ("OUTDOOR", "base_ge")))
        # case vide : rien n'est effacé ; même configuration écrite autrement : pas un changement
        c = R.cible("KLD_2751", {"base_ge": {"billing_typology": None, "site_type": "OUTDOOR"}},
                    {"name": "X", "zone": "KLD", "billing_typology": "A_Ax_S1", "site_type": "Outdoor"})
        self.assertNotIn("billing_typology", c)
        self.assertNotIn("site_type", c)
        # absent du fichier : les autres sources comblent toujours un vide
        self.assertEqual(R.cible("KLD_2751", {"perimetre": {"billing_typology": "A_Ax_PS"}}, {"name": "X"})["billing_typology"],
                         ("A_Ax_PS", "perimetre"))

    def test_orthographe_du_catalogue(self):
        o = R.orthographe(["A_Ax_GG_S0", "A_AX_GG", "A_Ax_GG", "A_Ax_S6", "D2_GG_S9", "D2_GG S9", "D2_GG S9"], {"A_Ax_GG S0", "A_Ax_GG"})
        self.assertEqual(o, {"A_Ax_GG_S0": "A_Ax_GG S0", "A_AX_GG": "A_Ax_GG", "A_Ax_GG": "A_Ax_GG", "A_Ax_S6": "A_Ax_S6",
                             "D2_GG_S9": "D2_GG S9", "D2_GG S9": "D2_GG S9"})   # hors catalogue : l'écriture la plus fréquente
        self.assertEqual([R.configuration(x) for x in ("Indoor", "OUT DOOR", "Rooftop", None)], ["INDOOR", "OUTDOOR", None, None])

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


class BaseGeReferenceTests(TestCase):
    """Fichier Base GE importé → typologie facturée et configuration de tous les sites, puis cibles (décision du 30/12/2026)."""

    def setUp(self):
        from core.models import Site
        from financial.models import FinancialFeeRule, SiteMonthlyLoad
        from fuel_tracking.models import FuelImportBatch as B, FuelImportRow as Row

        for typo, w, kj in (("A_Ax_GG S0", 2000, 40), ("A_Ax_GG S1", 2000, 30)):
            FinancialFeeRule.objects.create(typology=typo, configuration="OUTDOOR", load_w=w, redevance=100000, cible_kwh=kj * 30, cible_kwh_j=kj)
        for sid, typo, conf, manuels in (("DBL_2782", "A_Ax_GG_S0", None, []), ("KLD_2751", "A_Ax_GG S1", "OUTDOOR", []),
                                         ("KDG_2763", None, None, []), ("THS_0001", "A_Ax_GG S1", "OUTDOOR", ["billing_typology"]),
                                         ("THS_0002", "A_Ax_GG S1", "OUTDOOR", []), ("THS_0003", "A_Ax_GG S1", "OUTDOOR", [])):
            s = Site.objects.create(site_id=sid, name=sid, zone=sid[:3], billing_typology=typo, site_type=conf, invoice_payment="Aktivco",
                                    grid_fee=True, referentiel_champs_manuels=manuels)
            SiteMonthlyLoad.objects.create(site=s, year=2026, month=10, load_w=2000)
        b = B.objects.create(source_type="BASE_GE", file_name="Base_GE_VF8.xlsx", status="COMPLETED")
        lignes = [("DBL_2782", "A_Ax_GG_S0", "Outdoor"), ("KLD_2751", "A_Ax_GG S0", "Outdoor"), ("KDG_2763", None, None),
                  ("KDG_2763", "A_Ax_GG S0", "Outdoor"), ("THS_0001", "A_Ax_GG S0", "Outdoor"), ("THS_0002", None, None),
                  (None, "A_Ax_GG S0", "Outdoor")]
        for n, (sid, typo, conf) in enumerate(lignes):
            Row.objects.create(batch=b, row_number=n, site_id_raw=sid or "INCONNU_1", site_id_resolved=sid, validation_status="ACCEPTED",
                               raw_payload={"inventaire": {"typologie_facturee": typo, "indoor_outdoor": conf, "statut_facture_ge": "x"}})

    def _site(self, sid):
        from core.models import Site

        s = Site.objects.get(site_id=sid)
        return s.billing_typology, s.site_type

    def test_tous_les_sites_repris(self):
        from core.models import Site, SiteReferentielChange

        R.synchroniser(appliquer=True)
        self.assertEqual(self._site("DBL_2782"), ("A_Ax_GG S0", "OUTDOOR"))   # écriture du catalogue, configuration ajoutée
        self.assertEqual(self._site("KLD_2751"), ("A_Ax_GG S0", "OUTDOOR"))   # le fichier l'emporte
        self.assertEqual(self._site("KDG_2763"), ("A_Ax_GG S0", "OUTDOOR"))   # écrit deux fois : la ligne remplie
        self.assertEqual(self._site("THS_0001"), ("A_Ax_GG S1", "OUTDOOR"))   # corrigé à la main : gardé
        self.assertEqual(self._site("THS_0002"), ("A_Ax_GG S1", "OUTDOOR"))   # cases vides : gardé
        self.assertEqual(self._site("THS_0003"), ("A_Ax_GG S1", "OUTDOOR"))   # absent du fichier : gardé
        self.assertEqual(Site.objects.count(), 6)                             # aucun site créé depuis ce fichier
        self.assertEqual(Site.objects.get(site_id="KLD_2751").referentiel_sources["billing_typology"]["source"], "Base GE (Fuel)")
        self.assertTrue(SiteReferentielChange.objects.filter(site_id="KLD_2751", ancien="A_Ax_GG S1", nouveau="A_Ax_GG S0").exists())
        self.assertEqual(R.synchroniser(appliquer=True)["sites_mis_a_jour"], 0)

    def test_effet_sur_les_cibles_affiche_sans_ecrire(self):
        out = io.StringIO()
        call_command("sync_referentiel_sites", "--mois", "2026-10", stdout=out)
        t = out.getvalue()
        self.assertIn("Base_GE_VF8.xlsx — 5 sites", t)
        self.assertIn("avec cible : 4 → 6", t)
        self.assertIn("gagnent une cible : 2 — DBL_2782, KDG_2763", t)
        self.assertIn("cible différente : 1 — KLD_2751 (930 → 1240 kWh)", t)
        self.assertIn("absents du fichier Base GE : 1 — THS_0003", t)
        self.assertEqual(self._site("KLD_2751"), ("A_Ax_GG S1", "OUTDOOR"))   # essai à blanc
        out = io.StringIO()
        call_command("sync_referentiel_sites", "--appliquer", "--mois", "2026-10", stdout=out)
        self.assertIn("avec cible : 4 → 6", out.getvalue())                   # l'avant est lu avant l'écriture
        self.assertEqual(self._site("KLD_2751"), ("A_Ax_GG S0", "OUTDOOR"))

from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient


class BaseCompleteTests(TestCase):
    def setUp(self):
        from core.models import Site, SiteReferentielChange
        from pilotage_grid.models import PgSite, PgSiteMonth

        self.api = APIClient()
        self.api.force_authenticate(get_user_model().objects.create_user(username="b", email="b@x.sn", password="x", role="admin"))
        Site.objects.create(site_id="DKR_0001", name="Dakar", zone="DKR", statut_ge="GE_FIXE", nb_cuves=2,
                            capacite_cuves_l=Decimal("1500.0"), tarif_senelec="PGP", porteur_facture="AKTIVCO", gardiennage="SCSS")
        Site.objects.create(site_id="KLD_0003", name="Kaolack", zone="KLD", referentiel_origine="FUEL", referentiel_a_valider=True)
        Site.objects.create(site_id="CIV_0001", name="Abidjan", country="civ")
        pg = PgSite.objects.create(site_key="DKR_0001", name="DAKAR", region="DKR", tarif="PGP", tension="BT", porteur="AKTIVCO",
                                   contrat=123, derniere_facture="2026-11-20")
        for m, ttc, j in (("2026-09", 100, 30), ("2026-10", 300, 31), ("2026-11", 10, 1)):   # novembre partiel (1 jour)
            PgSiteMonth.objects.create(site=pg, month=m, ht=ttc, ttc=ttc, jours=j)
        SiteReferentielChange.objects.create(lot="L1", site_id="DKR_0001", champ="tarif_senelec", nouveau="PGP", source="Pilotage GRID")

    def test_liste_paginee_avec_pilotage(self):
        r = self.api.get("/api/core/base-complete/sites/", {"page_size": 1}).json()
        self.assertEqual(r["count"], 2)   # autre pays exclu
        self.assertIsNotNone(r["next"])
        d = r["results"][0]
        self.assertEqual((d["site_id"], d["pg_derniere_facture"], d["pg_ttc_dernier_mois"], d["pg_mois_complet"], d["pg_ttc_moyen_12m"]),
                         ("DKR_0001", "2026-11-20", 300, "2026-10", 200))   # mois partiel écarté
        k = self.api.get("/api/core/base-complete/sites/", {"page": 2, "page_size": 1}).json()["results"][0]
        self.assertEqual((k["site_id"], k["pg_ttc_dernier_mois"], k["tarif_senelec"]), ("KLD_0003", None, ""))   # absent = null

    def test_filtres_et_tri(self):
        g = lambda **p: [x["site_id"] for x in self.api.get("/api/core/base-complete/sites/", p).json()["results"]]
        self.assertEqual(g(a_valider="1"), ["KLD_0003"])
        self.assertEqual(g(statut_ge="none"), ["KLD_0003"])
        self.assertEqual(g(tarif="PGP"), ["DKR_0001"])
        self.assertEqual(g(ordering="-pg_ttc_dernier_mois"), ["DKR_0001", "KLD_0003"])
        self.assertEqual(g(ordering="champ_inconnu"), ["DKR_0001", "KLD_0003"])

    def test_synthese(self):
        s = self.api.get("/api/core/base-complete/synthese/").json()
        self.assertEqual((s["total"], s["a_valider"], s["avec_cuves"], s["capacite_totale_l"], s["avec_pilotage"]), (2, 1, 1, 1500.0, 1))
        self.assertEqual(s["par_statut_ge"], {"GE_FIXE": 1, "Non renseigné": 1})
        self.assertEqual(s["par_origine"], {"Gestion des sites": 1, "FUEL": 1})
        self.assertEqual(s["derniere_synchro"]["lot"], "L1")

    def test_fiche(self):
        f = self.api.get("/api/core/base-complete/sites/dkr_0001/").json()
        self.assertEqual(f["pilotage"]["mois"][0], {"month": "2026-11", "ht": 10, "ttc": 10, "k1": 0, "k2": 0, "jours": 1})
        self.assertEqual(f["journal"][0]["champ"], "tarif_senelec")
        self.assertIsNone(self.api.get("/api/core/base-complete/sites/KLD_0003/").json()["pilotage"])
        self.assertEqual(self.api.get("/api/core/base-complete/sites/CIV_0001/").status_code, 404)

    def test_non_connecte(self):
        self.assertEqual(APIClient().get("/api/core/base-complete/sites/").status_code, 401)


class BaseCompleteExcelTests(TestCase):
    setUp = BaseCompleteTests.setUp   # mêmes données, sans rejouer les tests de la liste

    def _export(self, **p):
        import io

        from openpyxl import load_workbook
        r = self.api.get("/api/core/base-complete/export/", p)
        self.assertEqual(r.status_code, 200)
        return load_workbook(io.BytesIO(r.content))

    def _fichier(self, wb):
        import io

        from django.core.files.uploadedfile import SimpleUploadedFile
        b = io.BytesIO()
        wb.save(b)
        return SimpleUploadedFile("base.xlsx", b.getvalue())

    def test_export_par_partie(self):
        ws = self._export()["Base complète"]
        parties = [c.value for c in ws[1] if c.value]
        self.assertEqual(parties[:3], ["Identification", "Inventaire (Base GE)", "Gestion des sites"])
        self.assertIn("Pilotage GRID", parties)
        libs = [c.value for c in ws[2]]
        self.assertEqual(libs[0], "Code site")
        self.assertEqual([ws.cell(r, 1).value for r in range(3, ws.max_row + 1)], ["DKR_0001", "KLD_0003"])   # autre pays exclu
        ligne = {libs[i]: c.value for i, c in enumerate(ws[3])}
        self.assertEqual((ligne["Statut GE"], ligne["TTC de ce mois (F)"], ligne["Capacité des cuves (L)"]), ("GE fixe", 300, 1500))
        self.assertEqual(self._export(tarif="PGP")["Base complète"].max_row, 3)   # filtres respectés

    def test_import_mise_a_jour_seule(self):
        from core.models import Site, SiteReferentielChange
        wb = self._export()
        ws = wb["Base complète"]
        col = {c.value: c.column for c in ws[2]}
        ws.cell(3, col["Nom"], "Dakar Plateau")           # modifié
        ws.cell(3, col["Zone"], None)                     # vidé : ne doit RIEN effacer
        ws.cell(3, col["Statut GE"], "Sans GE")           # lecture seule : ignoré
        ws.cell(3, col["Puissance souscrite (kW)"], "17,5")
        ws.cell(4, col["Zone"], "XXX")                    # invalide
        ws.append(["ZZZ_9999", "Nouveau"])                # inconnu : pas créé
        apercu = self.api.post("/api/core/base-complete/import/", {"fichier": self._fichier(wb)}, format="multipart").json()
        self.assertEqual((apercu["applique"], apercu["sites_modifies"], apercu["valeurs_modifiees"]), (False, 1, 2))
        self.assertEqual((apercu["nb_inconnus"], apercu["nb_invalides"]), (1, 1))
        self.assertEqual(apercu["colonnes_lecture_seule_ignorees"], {"Statut GE": 1})
        self.assertEqual(Site.objects.get(site_id="DKR_0001").name, "Dakar")   # aperçu : rien écrit
        r = self.api.post("/api/core/base-complete/import/", {"fichier": self._fichier(wb), "appliquer": "1"}, format="multipart").json()
        self.assertTrue(r["applique"])
        s = Site.objects.get(site_id="DKR_0001")
        self.assertEqual((s.name, s.zone, s.statut_ge, float(s.puissance_souscrite_kw)), ("Dakar Plateau", "DKR", "GE_FIXE", 17.5))
        self.assertEqual(sorted(s.referentiel_champs_manuels), ["name", "puissance_souscrite_kw"])
        self.assertFalse(Site.objects.filter(site_id="ZZZ_9999").exists())
        self.assertEqual(SiteReferentielChange.objects.filter(lot=r["lot"]).count(), 2)
        again = self.api.post("/api/core/base-complete/import/", {"fichier": self._fichier(wb), "appliquer": "1"}, format="multipart").json()
        self.assertEqual(again["valeurs_modifiees"], 0)   # idempotent

    def test_import_reserve_admin(self):
        u = get_user_model().objects.create_user(username="v", email="v@x.sn", password="x", role="viewer")
        api = APIClient()
        api.force_authenticate(u)
        self.assertEqual(api.post("/api/core/base-complete/import/", {}, format="multipart").status_code, 403)

    def test_import_fichier_invalide(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        r = self.api.post("/api/core/base-complete/import/", {"fichier": SimpleUploadedFile("x.xlsx", b"pas un excel")}, format="multipart")
        self.assertEqual(r.status_code, 400)


class BaseCompleteFuelTests(TestCase):
    """Bloc INVENTAIRE et GE lus dans le dernier fichier Base GE (comme le Suivi Conso), sans les copier dans core.Site."""
    setUp = BaseCompleteTests.setUp

    def _base_ge(self, nom, statut, typ):
        from fuel_tracking.models import FuelImportBatch as B, FuelImportRow as R
        b = B.objects.create(source_type="BASE_GE", file_name=nom, file_hash=nom.ljust(64, "x"), file_size=1, status="ACCEPTED")
        R.objects.create(batch=b, row_number=2, site_id_raw="DKR_0001", site_id_resolved="DKR_0001", validation_status="ACCEPTED",
                         raw_payload={"type_ge": typ, "fabricant_ge": "SDMO", "puissance_ge_kva": 22, "batterie_ah": 300,
                                      "inventaire": {"ville": "Dakar", "statut_facture_ge": statut, "site_class": "A"}})

    def test_inventaire_et_ge_du_dernier_fichier(self):
        self._base_ge("Base_GE_VF7.xlsx", "Site facturé avec GE", "SDMO - K22")
        g = lambda: {x["site_id"]: x for x in self.api.get("/api/core/base-complete/sites/").json()["results"]}   # noqa: E731
        d = g()
        self.assertEqual((d["DKR_0001"]["inv_ville"], d["DKR_0001"]["inv_statut_facture_ge"], d["DKR_0001"]["inv_site_class"]),
                         ("Dakar", "Site facturé avec GE", "A"))
        self.assertEqual((d["DKR_0001"]["ge_type"], d["DKR_0001"]["ge_fabricant"], d["DKR_0001"]["ge_puissance_kva"], d["DKR_0001"]["batterie_ah"]),
                         ("SDMO - K22", "SDMO", 22, 300.0))
        self.assertIsNone(d["DKR_0001"]["inv_priorite"])          # colonne absente du fichier → None, jamais 0
        self.assertIsNone(d["KLD_0003"]["inv_ville"])             # site absent du fichier
        self._base_ge("Base_GE_VF8.xlsx", "Site facturé sans GE", "SDMO - K33")   # nouveau fichier : il fait foi
        self.assertEqual(g()["DKR_0001"]["ge_type"], "SDMO - K33")
        import io

        from openpyxl import load_workbook
        ws = load_workbook(io.BytesIO(self.api.get("/api/core/base-complete/export/").content))["Base complète"]
        self.assertIn("Inventaire (Base GE)", [c.value for c in ws[1] if c.value])
        libs = [c.value for c in ws[2]]
        ligne = {libs[i]: c.value for i, c in enumerate(ws[3])}
        self.assertEqual((ligne["Ville"], ligne["Statut Site facturé avec ou sans GE"], ligne["Type de GE"]),
                         ("Dakar", "Site facturé sans GE", "SDMO - K33"))

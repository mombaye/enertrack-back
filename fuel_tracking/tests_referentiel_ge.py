"""Lot R2 (addendum PO-1, 17/12/2026) : référentiel unique des sites et des GE, liste « À corriger », critères A4 et A13."""
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from core.models import Site
from fuel_tracking.models import CphCurve, CphInventoryMapping, FuelConsommationMonthly, FuelGenset
from fuel_tracking.services import referentiel_ge as R

SRC = "fuel_tracking.services.referentiel_ge._sources"


def sources(**kw):
    base = {"stan": {}, "conso": {}, "conso_mois": "2026-11", "base": {}, "base_fichier": "Base GE VF5.xlsx", "base_types": {},
            "base_fab": {}, "sf": {}, "enoc": {}, "cloture": set(), "boost": set(), "fiab": {}, "absentes": []}
    base.update(kw)
    return base


class DeciderTests(TestCase):
    def test_fichiers_de_configuration_d_abord(self):
        """Décision du 17/12/2026 : Base GE puis clôture (Configuration) font foi ; Stan et Snowflake en repli seulement."""
        d = R.decider
        AVEC, SANS, HORS = "Site facturé avec GE", "Site facturé sans GE", "Site Hors Scope ESCO"
        self.assertEqual(d(None, True, False, False, None, False)[0], R.GE_FIXE)            # GE déclaré dans la Base GE
        self.assertEqual(d(None, False, False, False, AVEC, False)[0], R.GE_FIXE)
        st, src, contra = d(False, True, False, False, AVEC, False)                         # Base GE l'emporte sur Stan
        self.assertEqual(st, R.GE_FIXE)
        self.assertIn("Base GE", src)
        self.assertTrue(contra)
        st, _src, contra = d(True, False, True, False, SANS, False)                         # Base GE « sans GE » l'emporte
        self.assertEqual(st, R.SANS_GE)
        self.assertEqual(len(contra), 2)
        self.assertEqual(d(None, False, False, False, HORS, False)[0], R.SANS_GE)
        self.assertEqual(d(None, True, False, False, SANS, False)[0], R.GE_FIXE)            # GE installé non facturé
        st, src, contra = d(True, False, False, True, None, False, dans_base=False)         # absent de la Base : clôture
        self.assertEqual((st, bool(contra)), (R.SANS_GE, True))
        self.assertIn("Clôture", src)
        self.assertEqual(d(True, False, False, False, None, False, dans_base=False)[1], "Repli — fichier Stan : facturé avec GE")
        self.assertEqual(d(None, False, True, False, None, False, dans_base=False)[0], R.GE_FIXE)   # repli Snowflake
        self.assertEqual(d(None, False, False, False, None, False, dans_base=False)[0], None)     # jamais « sans GE » par défaut
        self.assertEqual(d(None, False, False, False, SANS, True)[0], R.GE_MOBILE)                 # sans GE + carburant reçu
        self.assertEqual(d(None, True, False, False, AVEC, True)[0], R.GE_FIXE)                    # un GE fixe n'est pas « boosté »


class CalculTests(TestCase):
    def setUp(self):
        cache.clear()
        for sid, zone, scope, conf in (("DKR_0001", "DKR", "IN_SCOPE", "Outdoor"), ("BKL_0086", "BKL", "OUT_OF_SCOPE", "outdoor"),
                                       ("KLK_0002", "KLD", "IN_SCOPE", "#N/A"), ("DBL_2207", "DBL", "IN_SCOPE", None),
                                       ("THS_0003", "THS", "IN_SCOPE", None)):
            Site.objects.create(site_id=sid, name=sid, zone=zone, scope_status=scope, configuration=conf)
        self.curve = CphCurve.objects.create(curve_id="OLY-GEP30", manufacturer="OLYMPIAN", model="GEP30-1", model_key="gep301",
                                             prp_kva=Decimal("30"), prp_kw=Decimal("24"), conso_25_l_h=Decimal("3"),
                                             conso_50_l_h=Decimal("4"), conso_75_l_h=Decimal("5.5"), conso_100_l_h=Decimal("7"),
                                             coef_a=Decimal("0"), coef_b=Decimal("4"), coef_c=Decimal("3"))
        self.map = CphInventoryMapping.objects.create(inventory_label="OLYMPIAN GEP30-1", inventory_label_normalized="olympian gep30-1",
                                                      inventory_kva=Decimal("30"), candidate_curve_ids=["OLY-GEP30"],
                                                      abaque_status="CANDIDAT_UNIQUE_A_VALIDER", match_status="A_VALIDER")
        self.src = sources(
            stan={"DKR_0001": True, "BKL_0086": True, "ABJ_0001": True},   # ABJ_0001 : vu par Stan seul, hors Gestion des sites
            conso={"DKR_0001": {"dg_count": "2", "has_genset_snowflake": True, "has_genset_enoc": True, "nb_ge_enoc": 2},
                   "THS_0003": {"dg_count": None, "has_genset_snowflake": False, "has_genset_enoc": True, "nb_ge_enoc": 1}},
            base={"DKR_0001": {"ge": True, "palier": "Site facturé avec GE"}, "BKL_0086": {"ge": True},
                  "DBL_2207": {"ge": True, "palier": "Site facturé avec GE"}, "ZZZ_9999": {"ge": True}},
            base_types={"DKR_0001": ("OLYMPIAN GEP30-1", 30), "BKL_0086": ("OLYMPIAN GEP30-1", 30)},
            base_fab={"DKR_0001": "FG WILSON", "BKL_0086": "FG Wilson"},
            sf={"DKR_0001": [(1, ("OLYMPIAN", "sf"), ("GEP30-1", "sf")), (2, ("SDMO", "sf"), ("K22", "sf"))]},
            cloture={"DBL_2207"})

    def calcul(self, **kw):
        with mock.patch(SRC, return_value=self.src):
            return R.calculer("2026-11", user="test", **kw)

    def test_statuts_ge_et_controles(self):
        r = self.calcul()
        st = dict(Site.objects.values_list("site_id", "statut_ge"))
        self.assertEqual(st, {"DKR_0001": R.GE_FIXE, "BKL_0086": R.GE_FIXE, "KLK_0002": None, "DBL_2207": R.GE_FIXE, "THS_0003": None})
        self.assertEqual(Site.objects.get(site_id="DKR_0001").nb_ge, 2)
        g1, g2 = FuelGenset.objects.filter(site_id="DKR_0001").order_by("numero")
        self.assertEqual((g1.plaque_lue, g1.fabricant, g1.kva, g1.statut_validation), ("OLYMPIAN GEP30-1", "FG WILSON", Decimal("30"), "A_VALIDER"))
        self.assertTrue(g1.plaque_source.startswith("Base GE"))
        self.assertEqual((g2.plaque_lue, g2.plaque_source), ("K22", "Snowflake"))
        codes = {(i["code"], i["site_id"]) for i in R.dernier_calcul()["issues"]}
        self.assertIn(("OUT_OF_SCOPE_AVEC_GE", "BKL_0086"), codes)           # A13
        self.assertIn(("GE_BASE_SANS_GE_CLOTURE", "DBL_2207"), codes)
        self.assertIn(("GE_SEULEMENT_ENOC", "THS_0003"), codes)
        self.assertIn(("MULTI_GE_SANS_COURBE", "DKR_0001"), codes)
        self.assertIn(("REGION_ERRONEE", "KLK_0002"), codes)
        self.assertIn(("SITE_INCONNU", "ZZZ_9999"), codes)                    # cité par la Base GE
        self.assertNotIn(("SITE_INCONNU", "ABJ_0001"), codes)                 # Stan seul : compté à part, pas listé
        self.assertEqual(r["hors_gestion_des_sites"], 1)
        fusions = " ".join(i["detail"] for i in R.dernier_calcul()["issues"] if i["code"] == "VALEURS_A_FUSIONNER")
        self.assertIn("« Outdoor »", fusions)
        self.assertIn("#N/A", fusions)
        self.assertIn("« FG WILSON »", fusions)
        self.assertEqual(r["statuts"][R.GE_FIXE], 3)
        self.assertEqual(R.sites_avec_ge(), {"DKR_0001", "BKL_0086", "DBL_2207"})

    def test_correction_manuelle_jamais_ecrasee(self):
        Site.objects.filter(site_id="DBL_2207").update(statut_ge=R.SANS_GE, statut_ge_manuel=True, statut_ge_maj_par="fm")
        self.calcul()
        s = Site.objects.get(site_id="DBL_2207")
        self.assertEqual((s.statut_ge, s.statut_ge_manuel), (R.SANS_GE, True))
        self.assertFalse(FuelGenset.objects.filter(site_id="DBL_2207", actif=True).exists())

    def test_dry_run_n_ecrit_rien(self):
        r = self.calcul(ecrire=False)
        self.assertTrue(r["issues"])
        self.assertFalse(Site.objects.exclude(statut_ge=None).exists())
        self.assertFalse(FuelGenset.objects.exists())

    def test_a4_valider_une_plaque_valide_tous_ses_sites(self):
        self.calcul()
        u = get_user_model().objects.create_user("mgr", "m@x.sn", "p", role="manager")
        c = APIClient()
        c.force_authenticate(u)
        resp = c.post(f"/api/fuel-tracking/cph/mappings/{self.map.pk}/validate/", {"curve_id": "OLY-GEP30", "comment": "plaque vue"},
                      format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["sites_touches"], ["BKL_0086", "DKR_0001"])
        for g in FuelGenset.objects.filter(plaque_normalisee="olympian gep30-1"):
            self.assertEqual((g.statut_validation, g.courbe_cph_id, g.modele_valide, g.valide_par), ("VALIDE", self.curve.pk, "GEP30-1", "mgr"))
        from fuel_tracking.models import CphMappingHistory

        self.assertIn("BKL_0086", CphMappingHistory.objects.latest("pk").comment)


class ImportConfigurationTests(TestCase):
    def test_recalcul_demande_apres_import_base_ge(self):
        from fuel_tracking.services import stock_import_pipeline as P

        with mock.patch("fuel_tracking.tasks.referentiel_ge.delay") as delay, self.captureOnCommitCallbacks(execute=True):
            P.demander_referentiel_ge()
        delay.assert_called_once()
        self.assertEqual(set(P.REFERENTIEL_SOURCES), {"BASE_GE", "CLOSING", "FIABILITE_CAPTEURS", "BASE_CUVES"})


class ApiTests(TestCase):
    def setUp(self):
        cache.clear()
        Site.objects.create(site_id="DKR_0001", name="A", zone="DKR")
        self.c = APIClient()

    def login(self, role):
        self.c.force_authenticate(get_user_model().objects.create_user(role, f"{role}@x.sn", "p", role=role))

    def test_analyste_ne_peut_ni_recalculer_ni_corriger(self):
        self.login("analyst")
        self.assertEqual(self.c.post("/api/fuel-tracking/referentiel-ge/recalculer/", {}, format="json").status_code, 403)
        self.assertEqual(self.c.post("/api/fuel-tracking/referentiel-ge/sites/DKR_0001/statut/", {"statut_ge": "GE_FIXE", "motif": "x"},
                                     format="json").status_code, 403)
        self.assertEqual(self.c.get("/api/fuel-tracking/referentiel-ge/").json()["calcule"], False)

    def test_correction_manuelle_tracee_et_serialiseur_en_lecture_seule(self):
        self.login("manager")
        r = self.c.post("/api/fuel-tracking/referentiel-ge/sites/DKR_0001/statut/", {"statut_ge": "GE_FIXE"}, format="json")
        self.assertEqual(r.status_code, 400)   # motif obligatoire
        r = self.c.post("/api/fuel-tracking/referentiel-ge/sites/DKR_0001/statut/", {"statut_ge": "GE_FIXE", "motif": "GE vu sur site"},
                        format="json")
        self.assertEqual((r.status_code, r.json()["statut_ge"], r.json()["manuel"], r.json()["maj_par"]), (200, "GE_FIXE", True, "manager"))
        from core.serializers import SiteSerializer

        self.assertIn("statut_ge", SiteSerializer.Meta.read_only_fields)
        d = self.c.get("/api/fuel-tracking/referentiel-ge/sites/DKR_0001/").json()
        self.assertEqual((d["statut_ge"], d["ge"], d["cuves"]), ("GE_FIXE", [], []))


class PerimetreGeTests(TestCase):
    """Lot R2 § 2.2 : un seul ensemble « sites avec GE » (statut GE fixe du référentiel) pour les 7 écrans Fuel."""

    def setUp(self):
        cache.clear()

    def test_referentiel_non_calcule_regle_de_l_ecran(self):
        from fuel_tracking.services import perimetre_ge as P

        Site.objects.create(site_id="DKR_0001", name="A")
        self.assertIsNone(P.ensemble())
        b = P.bloc(["DKR_0001"], regle_ecran="Snowflake")
        self.assertEqual((b["disponible"], b["sites_avec_ge"], b["calcules"]), (False, None, 1))
        self.assertTrue(P.garder(None, "XYZ"))

    def test_meme_ensemble_et_n_calcules_sur_m(self):
        from fuel_tracking.models import FuelStockSnapshot
        from fuel_tracking.services import perimetre_ge as P
        from fuel_tracking.services.conso_comparison import perimeter_sites

        Site.objects.create(site_id="DKR_0001", name="A", statut_ge="GE_FIXE")
        Site.objects.create(site_id="DKR_0002", name="B", statut_ge="GE_FIXE")
        Site.objects.create(site_id="DKR_0003", name="C", statut_ge="SANS_GE")
        Site.objects.create(site_id="DKR_0004", name="D", statut_ge="GE_MOBILE")
        self.assertEqual(P.ensemble(), {"DKR_0001", "DKR_0002"})          # GE fixe seulement (spec § 2.2)
        self.assertEqual(perimeter_sites("2026-11"), {"DKR_0001", "DKR_0002"})   # Suivis Conso et Validation conso
        b = P.bloc(["dkr_0001", "DKR_0003"])
        self.assertEqual((b["sites_avec_ge"], b["calcules"], b["hors_perimetre"]), (2, 1, 1))
        self.assertEqual(b["libelle"], "1 calculés sur 2 sites avec GE")
        self.assertEqual(P.bloc(["DKR_0001", "DKR_0002"])["libelle"], "2 sites avec GE")

        # Stock : le référentiel l'emporte sur has_genset (Snowflake / ENOC)
        FuelStockSnapshot.objects.create(site_id="DKR_0001", has_genset=False, stock_enoc_l=Decimal("100"))
        FuelStockSnapshot.objects.create(site_id="DKR_0003", has_genset=True, stock_enoc_l=Decimal("50"))
        c = APIClient()
        c.force_authenticate(get_user_model().objects.create_user("an", "a@x.sn", "p", role="admin"))
        d = c.get("/api/fuel-tracking/stock/").json()
        self.assertEqual((d["kpis"]["sites_avec_ge"], d["kpis"]["sites_sans_ge"]), (1, 1))
        self.assertEqual(d["perimetre_ge"]["libelle"], "1 calculés sur 2 sites avec GE")
        ge_only = c.get("/api/fuel-tracking/stock/?has_genset=true").json()
        self.assertEqual([r["site_id"] for r in ge_only["data"]], ["DKR_0001"])


class LotR3Tests(TestCase):
    """Lot R3 : file de validation par plaque (tri, annulation réversible), saisie de la puissance d'un GE, cible."""

    def setUp(self):
        cache.clear()
        self.edl = get_user_model().objects.create_user("edl", "e@x.sn", "p", role="analyst", role_fuel="ENERGY_DESK_LOCAL")
        self.sup = get_user_model().objects.create_user("sup", "s@x.sn", "p", role="analyst", role_fuel="SUPPORT_REGIONAL")
        self.c = APIClient()
        self.c.force_authenticate(self.edl)
        for sid in ("DKR_0001", "DKR_0002", "THS_0003"):
            Site.objects.create(site_id=sid, name=sid)
        self.curve = CphCurve.objects.create(curve_id="OLY-GEP30", manufacturer="OLYMPIAN", model="GEP30-1", model_key="gep301",
                                             prp_kva=Decimal("30"), prp_kw=Decimal("24"), conso_25_l_h=Decimal("3"),
                                             conso_50_l_h=Decimal("4"), conso_75_l_h=Decimal("5.5"), conso_100_l_h=Decimal("7"),
                                             coef_a=Decimal("0"), coef_b=Decimal("4"), coef_c=Decimal("3"))
        mk = lambda lab, kva: CphInventoryMapping.objects.create(   # noqa: E731
            inventory_label=lab, inventory_label_normalized=lab.lower(), inventory_kva=Decimal(kva),
            candidate_curve_ids=["OLY-GEP30"], abaque_status="CANDIDAT_UNIQUE_A_VALIDER", match_status="A_VALIDER")
        self.m1, self.m2 = mk("OLYMPIAN GEP30-1", "30"), mk("SDMO K22", "22")
        for sid, n, lab in (("DKR_0001", 1, "olympian gep30-1"), ("DKR_0002", 1, "olympian gep30-1"), ("THS_0003", 1, "sdmo k22")):
            FuelGenset.objects.create(ge_id=f"{sid}-GE{n}", site_id=sid, numero=n, plaque_lue=lab, plaque_normalisee=lab, kva=Decimal("30"))

    def test_file_triee_par_sites_puis_validation_reversible(self):
        with mock.patch("fuel_tracking.views_cph.compute_period_summary", return_value=[]):
            d = self.c.get("/api/fuel-tracking/cph/file-plaques/?start=2026-11-01&end=2026-11-30").json()
        self.assertEqual([(x["plaque"], x["nb_sites"]) for x in d["lignes"]], [("OLYMPIAN GEP30-1", 2), ("SDMO K22", 1)])
        r = self.c.post(f"/api/fuel-tracking/cph/mappings/{self.m1.pk}/validate/", {"curve_id": "OLY-GEP30", "comment": "plaque vue"},
                        format="json")
        self.assertEqual(r.json()["sites_touches"], ["DKR_0001", "DKR_0002"])   # A4 : tous les sites de la plaque
        self.assertEqual(FuelGenset.objects.get(ge_id="DKR_0002-GE1").statut_validation, "VALIDE")
        self.assertEqual(self.c.post(f"/api/fuel-tracking/cph/mappings/{self.m1.pk}/annuler/", {}, format="json").status_code, 400)
        r = self.c.post(f"/api/fuel-tracking/cph/mappings/{self.m1.pk}/annuler/", {"comment": "erreur de saisie"}, format="json")
        self.assertEqual((r.status_code, r.json()["match_status"]), (200, "A_VALIDER"))
        self.assertEqual(FuelGenset.objects.get(ge_id="DKR_0001-GE1").statut_validation, "A_VALIDER")
        from fuel_tracking.models import CphMappingHistory

        self.assertIn("DKR_0002", CphMappingHistory.objects.filter(mapping=self.m1, rule="annulation manuelle").get().comment)
        c = APIClient()
        c.force_authenticate(self.sup)   # A11 : support régional → 403
        self.assertEqual(c.post(f"/api/fuel-tracking/cph/mappings/{self.m1.pk}/annuler/", {"comment": "x"}, format="json").status_code, 403)

    def test_saisie_de_puissance_tracee_et_utilisee_en_dernier_recours(self):
        url = "/api/fuel-tracking/referentiel-ge/ge/DKR_0001-GE1/puissance/"
        self.assertEqual(self.c.post(url, {"puissance_kw": "12"}, format="json").status_code, 400)          # motif requis
        self.assertEqual(self.c.post(url, {"puissance_kw": "40", "motif": "x"}, format="json").status_code, 400)  # > 1,05 × 30 × 0,8
        r = self.c.post(url, {"puissance_kw": "12,5", "motif": "mesure pince"}, format="json")
        self.assertEqual((r.status_code, r.json()["puissance_saisie_kw"]), (200, 12.5))
        r = self.c.post(url, {"puissance_kw": "11", "motif": "nouvelle mesure"}, format="json")
        self.assertIn("avant : 12.50 kW", FuelGenset.objects.get(ge_id="DKR_0001-GE1").puissance_saisie_motif)
        c = APIClient()
        c.force_authenticate(self.sup)
        self.assertEqual(c.post(url, {"puissance_kw": "10", "motif": "x"}, format="json").status_code, 403)   # A11

        from fuel_tracking.services import cph_engine as E
        from fuel_tracking.services.cph_service import _puissance_saisie, _saisies_puissance

        ctx = E.SiteContext(site_id="DKR_0001", kind="OUTDOOR")
        _puissance_saisie(ctx, _saisies_puissance().get("DKR_0001"))
        self.assertEqual(ctx.puissance_saisie_kw, Decimal("11"))

        # Moteur : aucune puissance mesurée ce jour → la puissance saisie est utilisée, source tracée
        from datetime import date

        ctx.off_grid, ctx.dg_count = True, 1
        ctx.curve = E.Curve(curve_id="CPH-0014", label="DE22E3", status="VALIDÉ_CONSTRUCTEUR", prp_kva=Decimal("20"),
                            prp_kw=Decimal("16"), power_factor=Decimal("0.8"), a=Decimal("3.2"), b=Decimal("0"), c=Decimal("2.1"))
        d = date(2026, 10, 1)
        day = E.compute_site_period(ctx, {d: {"dse_runtime_h": 4}}, d, d, [], E.EngineSettings())["daily"][0]
        self.assertEqual((day["p_ge_kw"], day["power_source"]), (Decimal("11"), E.PW_SAISIE))
        self.assertIsNotNone(day["conso_l"])
        ctx.puissance_saisie_kw = None   # sans saisie : blocage inchangé (« une donnée absente reste — »)
        day = E.compute_site_period(ctx, {d: {"dse_runtime_h": 4}}, d, d, [], E.EngineSettings())["daily"][0]
        self.assertEqual((day["p_ge_kw"], day["motif_code"]), (None, E.MC_PUISSANCE_INDISPONIBLE))

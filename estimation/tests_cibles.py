"""Cible de l'estimation = cible de Suivi Conso, et cartes « Sites par source » (30/12/2026)."""
from datetime import date
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from core.models import GridTargetRule, Site
from estimation.models import EstimationBatch, EstimationResult
from estimation.services.cibles import cibles, sources_lot
from estimation.tasks import estimer_site, preparer_batch
from estimation.tests import JUILLET, Base
from financial.models import FinancialEvaluation, FinancialFeeRule, SiteMonthlyLoad


class CiblesTests(Base):
    def setUp(self):
        super().setUp()
        Site.objects.filter(pk=self.site.pk).update(analysis_load=None, billing_typology="T2", site_type="OUTDOOR")
        self.site.refresh_from_db()
        self.r1000, self.r1200 = (FinancialFeeRule.objects.create(typology="T2", configuration="OUTDOOR", load_w=w, redevance=D("1"), cible_kwh_j=D(j))
                                  for w, j in ((1000, "30"), (1200, "36")))

    def load(self, y, m, w):
        SiteMonthlyLoad.objects.create(site=self.site, year=y, month=m, load_w=w)

    def une(self, y=2026, m=7):
        return cibles([self.site], y, m)[self.site.pk]

    def test_load_du_mois_exact_puis_superieur(self):
        self.load(2026, 7, 1000)
        c = self.une()
        self.assertEqual((c["kwh"], c["origine"], c["load_mois"], c["motif"]), (D("930.000"), "MOIS", "2026-07", None))
        SiteMonthlyLoad.objects.update(load_w=1001)
        self.assertEqual(self.une()["kwh"], D("1116.000"))
        SiteMonthlyLoad.objects.update(load_w=1201)
        self.assertEqual((self.une()["kwh"], self.une()["motif"]), (None, "HORS_CATALOGUE"))

    def test_meme_valeur_que_suivi_conso_quand_le_mois_est_evalue(self):
        self.load(2026, 7, 1000)
        FinancialEvaluation.objects.create(site=self.site, year=2026, month=7, load_w=1200, typology="T2", configuration="OUTDOOR", fee_rule=self.r1200)
        c = self.une()
        self.assertEqual((c["kwh"], c["load_w"], c["origine"]), (D("1116.000"), 1200, "MOIS"))

    def test_dernier_load_connu_signale_jamais_un_mois_futur_ni_trop_ancien(self):
        self.load(2026, 8, 1200)
        self.assertEqual(self.une()["motif"], "SANS_LOAD")
        self.load(2025, 6, 1200)                                     # 13 mois avant
        self.assertEqual(self.une()["motif"], "SANS_LOAD")
        self.load(2026, 4, 1000)
        self.load(2025, 12, 1200)
        c = self.une()
        self.assertEqual((c["kwh"], c["origine"], c["load_mois"]), (D("930.000"), "DERNIER_CONNU", "2026-04"))
        self.site.analysis_load = 1200                               # même ordre que l'Évaluation financière
        self.assertEqual((self.une()["origine"], self.une()["kwh"]), ("REFERENTIEL", D("1116.000")))

    def test_motifs(self):
        self.load(2026, 7, 1000)
        self.site.site_type = None
        self.assertEqual(self.une()["motif"], "SANS_CONFIGURATION")
        self.site.billing_typology = None
        self.assertEqual(self.une()["motif"], "SANS_TYPOLOGIE")

    def test_dernier_load_connu_montre_mais_pas_utilise_pour_estimer(self):
        self.load(2026, 6, 1000)
        b = EstimationBatch.objects.create(year=2026, month=7, status="DONE")
        with mock.patch("estimation.services.fms_v1.lire_mesures", return_value={}), mock.patch("estimation.services.fms_v1.lire_loads", return_value={}):
            preparer_batch(b, [self.site])
            r = EstimationResult.objects.create(batch=b, site=self.site)
            estimer_site(r)
        self.assertEqual((r.source_utilisee, r.conso_estimee_kwh, r.target_conso_kwh), ("NC", None, D("930")))
        self.assertEqual(r.diagnostic["cible"]["origine"], "DERNIER_CONNU")

    def test_lot_d_avant_la_v1_complete_par_les_compteurs_relus(self):
        """Janvier à juin 2026 : seule la source utilisée était enregistrée (ACM 0 en janvier, Grid 1 en mars)."""
        b = EstimationBatch.objects.create(year=2026, month=3, status="DONE")
        def v12(grid, acm, facture):
            return {"v12": {"compteurs": {"grid": {"mesure": grid}, "acm": {"mesure": acm}}, "facture": facture}}
        for i, (x, d) in enumerate([({"acm_disponible": True}, v12(900.5, None, {"nb": 3})), ({"grid_disponible": True}, v12(None, 800, None)),
                                    ({}, v12(0, None, {"nb": 1})), ({}, {}), ({}, {"v12": None})]):
            EstimationResult.objects.create(batch=b, site=Site.objects.create(site_id=f"DKR_9{i}", name="x"), source_utilisee="NC", diagnostic=d, **x)
        d = sources_lot(b)
        self.assertEqual([d[k]["donnees"] for k in ("acm", "grid", "historique", "theorique")], [2, 3, 2, None])

    def test_estimation_et_cartes(self):
        GridTargetRule.objects.create(configuration="T2", site_type="OUTDOOR", load_band="", target_kwh_per_day=D("999"))   # ancienne grille : plus lue
        self.load(2026, 7, 1000)
        b = EstimationBatch.objects.create(year=2026, month=7, status="DONE")
        sites = [self.site, *(Site.objects.create(site_id=f"DKR_{i}", name="x") for i in (2, 3))]
        mesures = {("DKR_2", *JUILLET): {"acm_kwh": D("800"), "acm_jours": 31}}
        with mock.patch("estimation.services.fms_v1.lire_mesures", return_value=mesures), \
                mock.patch("estimation.services.fms_v1.lire_loads", return_value={}):
            preparer_batch(b, sites)
            b.refresh_from_db()
            for s in sites:
                r = EstimationResult.objects.create(batch=b, site=s)
                estimer_site(r)
                r.save()
        r = b.results.get(site=self.site)
        self.assertEqual((r.etape, r.source_utilisee, r.conso_estimee_kwh, r.target_conso_kwh), ("4", "TARGET", D("930"), D("930")))
        self.assertEqual((r.diagnostic["cible"]["load_w"], r.diagnostic["cible"]["origine"]), (1000, "MOIS"))
        self.assertEqual(b.results.get(site=sites[1]).acm_nb_points, 31)
        EstimationResult.objects.create(batch=b, etape="0", source_utilisee="HORS_SCOPE")
        b.results.update(target_conso_kwh=None)                      # lot d'avant la correction : la cible est relue
        api = APIClient()
        url = f"/api/estimation/batches/{b.id}/sources/"
        self.assertIn(api.get(url).status_code, (401, 403))
        api.force_authenticate(get_user_model().objects.create_user(username="a", email="a@a.sn", password="x"))
        with self.assertNumQueries(6):
            d = api.get(url).json()
        self.assertEqual(d["sites"], 3)
        self.assertEqual(d["acm"], {"donnees": 1, "utilises": 0, "confirme": 0, "theorique": 1})
        self.assertEqual(d["cible"], {"donnees": 1, "utilises": 1, "origines": {"MOIS": 1}, "motifs": {"SANS_LOAD": 2}})
        self.assertEqual((d["theorique"], d["nc"]), ({"donnees": 1, "utilises": 1}, 1))

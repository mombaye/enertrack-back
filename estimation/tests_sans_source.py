"""Bouton « Calculer les sites sans source » (30/12/2026) : règles en vigueur rejouées, puis proposition hors provision."""
from datetime import date
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from core.models import Site
from estimation.models import EstimationBatch, EstimationResult
from estimation.services import sans_source as S
from estimation.tests import JUILLET, Base
from financial.models import FinancialConsoMonthly, FinancialFeeRule, SiteMonthlyLoad


class SansSourceTests(Base):
    def setUp(self):
        super().setUp()
        Site.objects.update(analysis_load=None)
        self.site.refresh_from_db()
        self.lot = EstimationBatch.objects.create(year=2026, month=7, status="DONE", version_algo="1.1.1", k_reseau=D("1.05"), s_saison=D("1"),
                                                  rapport={"provision_gm_absents_sans_motif": 4})
        self.nc = EstimationResult.objects.create(batch=self.lot, site=self.site, etape="NC", source_utilisee="NC", motif_nc="AUCUNE_SOURCE")
        self.user = get_user_model().objects.create_user(username="g", email="g@x.sn", password="x", role="admin")
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        self.url = f"/api/estimation/batches/{self.lot.pk}/sans-source/"

    def lancer(self, mesure=None, loads=None, erreur=None, attendu=202):
        lues = {(self.site.site_id, *JUILLET): mesure} if mesure else {}
        with mock.patch("estimation.services.fms_v1.lire_mesures", return_value=lues, side_effect=erreur) as lire, \
             mock.patch("estimation.services.fms_v1.lire_loads", return_value=loads or {}), \
             mock.patch("estimation.tasks.calculer_sans_source.delay") as tache:
            rep = self.api.post(self.url)
            self.assertEqual(rep.status_code, attendu, rep.data)
            if attendu == 202:
                self.assertEqual(rep.data["etat"], "EN_COURS")
                S.calculer(*tache.call_args.args[:1], self.user)
        self.demandes = {p[0] for p in lire.call_args.args[0]} if lire.called else set()
        self.nc.refresh_from_db()
        self.lot.refresh_from_db()
        return self.nc.diagnostic.get("sans_source")

    def test_facture_arrivee_depuis_regles_en_vigueur(self):
        self.facture(conso="3000")
        autre = EstimationResult.objects.create(batch=self.lot, site=Site.objects.create(site_id="DKR_0002", name="S2"), etape="2b",
                                                source_utilisee="HISTO", conso_estimee_kwh=D("777"))
        self.assertEqual(self.lancer(), {"statut": "CALCULE"})
        self.assertEqual((self.nc.etape, self.nc.conso_estimee_kwh, self.nc.motif_nc), ("2b", D("3100"), None))
        self.assertGreater(self.nc.montant_estime, 0)
        self.assertEqual((self.lot.count_nc, self.lot.count_histo, self.lot.repartition_etapes), (0, 2, {"2b": 2}))
        self.assertEqual(self.lot.rapport["sans_source"]["bilan"], {"traites": 1, "calcules": 1, "proposes": 0, "sans_donnee": 0})
        self.assertEqual(self.lot.rapport["provision_gm_absents_sans_motif"], 4)
        # Les autres sites ne sont ni relus ni recalculés, et le journal garde la trace.
        autre.refresh_from_db()
        self.assertEqual((autre.conso_estimee_kwh, self.demandes), (D("777"), {"DKR_0001"}))
        self.assertEqual(self.lot.journal.get().action, "SANS_SOURCE")
        self.assertEqual(self.lancer(attendu=409), {"statut": "CALCULE"})       # plus rien à calculer

    def test_propositions_dans_l_ordre_sans_toucher_a_la_provision(self):
        SiteMonthlyLoad.objects.create(site=self.site, year=2026, month=5, load_w=1000)
        FinancialFeeRule.objects.create(typology="T2", configuration="OUTDOOR", load_w=1000, redevance=D("1"), cible_kwh_j=D("30"))
        Site.objects.update(billing_typology="T2", site_type="OUTDOOR")
        p = self.lancer()
        self.assertEqual((p["statut"], p["source"], p["kwh"], p["mois"]), ("PROPOSE", "CIBLE_DERNIER_LOAD", 930.0, "2026-05"))
        self.assertEqual((p["montant"], p["motif_montant"]), (None, "FACTURE_ABSENTE"))
        FinancialConsoMonthly.objects.create(site=self.site, year=2026, month=3, fms_grid_kwh=D("9999"))         # trop ancien
        self.assertEqual(self.lancer()["source"], "CIBLE_DERNIER_LOAD")
        FinancialConsoMonthly.objects.create(site=self.site, year=2026, month=5, fms_grid_kwh=D("3100"))
        FinancialConsoMonthly.objects.create(site=self.site, year=2026, month=6, fms_acm_kwh=D("600"))
        p = self.lancer()
        self.assertEqual((p["source"], p["kwh"], p["mois"], p["compteur"]), ("MOIS_PRECEDENT", 620.0, "2026-06", "ACM"))
        self.assertNotIn("k", p)
        p = self.lancer({"acm_kwh": D("100"), "acm_jours": 10, "acm_reculs": 0})
        self.assertEqual((p["source"], p["kwh"], p["jours"]), ("ACM_PARTIEL", 310.0, 10))
        self.assertEqual(self.lancer({"acm_kwh": D("100"), "acm_jours": 10, "acm_reculs": 1})["source"], "MOIS_PRECEDENT")
        p = self.lancer({"grid_kwh": D("200"), "grid_jours": 10, "acm_kwh": D("100"), "acm_jours": 10, "acm_reculs": 0})
        self.assertEqual((p["source"], p["kwh"], p["k"]), ("GRID_PARTIEL", 651.0, 1.05))                          # 200 × 31 / 10 × 1,05
        self.assertEqual(self.lancer({"grid_kwh": D("200"), "grid_jours": 2})["source"], "MOIS_PRECEDENT")
        self.assertEqual(self.lancer({"grid_kwh": D("0"), "grid_jours": 31})["source"], "MOIS_PRECEDENT")         # un 0 n'est pas proposé
        p = self.lancer({"grid_kwh": D("3100"), "grid_jours": 31})
        self.assertEqual((p["source"], p["kwh"]), ("COMPTEUR_NON_CONFIRME", 3255.0))
        # Rien n'entre dans la provision : le site reste NC, sans conso ni montant.
        self.assertEqual((self.nc.etape, self.nc.source_utilisee, self.nc.conso_estimee_kwh, self.nc.montant_estime), ("NC", "NC", None, None))
        self.assertEqual((self.lot.count_nc, self.lot.rapport["sans_source"]["bilan"]["proposes"]), (1, 1))

    def test_proposition_reprise_par_le_grid_manager(self):
        self.lancer({"grid_kwh": D("200"), "grid_jours": 10})
        EstimationBatch.objects.update(statut_provision="EN_REVUE_GM")
        corps = {"decision": "AJUSTE", "kwh": "651", "montant": "90000", "commentaire": "compteur 10 jours"}
        self.assertEqual(self.api.post(f"/api/estimation/results/{self.nc.pk}/decision/", corps).status_code, 200)
        ligne = self.api.get(self.url).data["lignes"][0]
        self.assertEqual((ligne["decision_gm"], ligne["valeur_validee_kwh"]), ("AJUSTE", 651.0))
        self.lancer(attendu=409)                                                 # site tranché : plus recalculé
        self.assertEqual(self.nc.valeur_validee_kwh, D("651"))

    def test_sans_donnee_dit_ce_qui_manque(self):
        self.assertEqual(self.lancer(), {"statut": "SANS_DONNEE", "manque": ["FACTURE", "COMPTEUR", "SANS_LOAD"]})
        etat = self.api.get(self.url).data
        self.assertEqual((etat["sites"], etat["etat"], etat["empechement"], etat["bilan"]["sans_donnee"]), (1, "TERMINE", None, 1))
        self.assertEqual((etat["lignes"][0]["site_id"], etat["lignes"][0]["statut"]), ("DKR_0001", "SANS_DONNEE"))

    def test_snowflake_en_panne_rien_ne_change(self):
        self.facture(conso="3000")
        self.assertIsNone(self.lancer(erreur=RuntimeError("panne")))
        etat = self.api.get(self.url).data
        self.assertEqual((self.nc.etape, etat["etat"]), ("NC", "ECHEC"))
        self.assertIn("rien n'a été changé", etat["message"])
        self.assertNotIn("panne", etat["message"])
        self.assertEqual(self.lancer(), {"statut": "CALCULE"})                   # peut être relancé

    def test_refus(self):
        for champs, texte in (({"statut_provision": "VALIDE"}, "validée"), ({"statut_provision": "CALCULE", "status": "RUNNING"}, "pas terminée"),
                              ({"status": "DONE", "version_algo": ""}, "ancien calcul")):
            EstimationBatch.objects.update(**champs)
            rep = self.api.post(self.url)
            self.assertEqual(rep.status_code, 409)
            self.assertIn(texte, rep.data["detail"])
        self.assertEqual(APIClient().post(self.url).status_code, 401)

    def test_un_seul_calcul_a_la_fois_et_lot_valide_pendant_la_lecture(self):
        S.demander(self.lot.pk, self.user)
        self.assertEqual(self.api.post(self.url).status_code, 409)
        self.facture(conso="3000")
        EstimationBatch.objects.update(statut_provision="VALIDE")
        with mock.patch("estimation.services.fms_v1.lire_mesures", return_value={}), mock.patch("estimation.services.fms_v1.lire_loads", return_value={}):
            self.assertEqual(S.calculer(self.lot.pk, self.user)["etat"], "ANNULE")
        self.nc.refresh_from_db()
        self.assertEqual((self.nc.etape, self.nc.conso_estimee_kwh), ("NC", None))

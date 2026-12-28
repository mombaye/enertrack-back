"""A7 (note grid v2) : score de fiabilité, circuit de validation du Grid Manager, contrôle a posteriori, script de vérification."""
import csv
from datetime import date
from decimal import Decimal as D
from io import StringIO
from pathlib import Path
from types import SimpleNamespace as NS

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient

from billing import senelec_engine as eng
from billing.models import GridParameter, ImportBatch, SonatelInvoice
from core.models import Site
from estimation import algo_v1
from estimation.models import EstimationBatch, EstimationResult, JournalProvision
from estimation.services import fiabilite as F
from estimation.services import validation as V
from estimation.tasks import perimetre_batch, rapport_batch
from estimation.views import LotVerrouille, _reset_and_launch

PARAMS = {**eng.DEFAULT_PARAMS, **algo_v1.DEFAULT_PARAMS_ESTIMATION}


def _r(**k):
    base = dict(etape="1", conso_estimee_kwh=D(1000), theorique_conso_kwh=D(1000), histo_kwh=D(1000), histo_nb_mois=3,
                k_utilise=D("1.05"), k_source="SITE", k_periodes=3, load_source="ACM", indicateurs=[])
    return NS(**{**base, **k})


class ScoreTests(SimpleTestCase):
    def s(self, **k):
        return F.score(_r(**k), D("1.0431"), PARAMS)[:2]

    def test_exemples_de_la_maquette(self):
        self.assertEqual(self.s(), (95, "A"))                                                   # DBL_2408 : A 95
        self.assertEqual(self.s(k_utilise=D("1.0431")), (85, "A"))                              # K site = K réseau
        self.assertEqual(self.s(etape="2a", indicateurs=["METER_OVER_PERSISTENT"]), (50, "C"))  # DKR_2839
        self.assertEqual(self.s(etape="2b", indicateurs=["ZERO_METER", "METER_UNDER"], theorique_conso_kwh=D(0)), (45, "D"))  # ORG_0034
        self.assertEqual(self.s(etape="2a", indicateurs=["METER_UNDER_PERSISTENT"], conso_estimee_kwh=D(19420),
                                histo_kwh=D(19420), theorique_conso_kwh=D(1779)), (25, "D"))    # BKL_1012
        self.assertEqual(self.s(k_utilise=D("1.25"), indicateurs=["METER_UNDER_PERSISTENT"]), (70, "B"))    # BKL_0184
        self.assertEqual(self.s(etape="NC", conso_estimee_kwh=None), (0, "NC"))

    def test_quantile_et_justesse(self):
        j = F._justesse([(110, 100), (90, 100), (100, 100), (130, 100), (100, 0)])
        self.assertEqual((j["sites_mois"], j["part_10pct"], j["biais"]), (4, 0.75, 0.075))
        self.assertAlmostEqual(j["p90"], 0.24)


class PertesTests(TestCase):
    def test_palier_315_corrige_et_ancienne_version_gardee(self):
        self.assertEqual(eng.coefficients_pertes(315, eng.get_params(date(2026, 7, 1)))[0], D("0.0124"))
        v = list(GridParameter.objects.filter(cle="PERTES_TRANSFO").order_by("date_debut").values_list("valeur", flat=True))
        self.assertEqual((v[0]["315"][0], v[1]["315"][0]), ("0.124", "0.0124"))
        self.assertEqual({k for k in v[0] if v[0][k] != v[1][k]}, {"275", "300", "315", "350", "375"})
        table = [eng.coefficients_pertes(k, eng.get_params())[0] for k in (250, 275, 300, 315, 350, 375, 400)]
        self.assertEqual(table, sorted(table, reverse=True))                                    # série décroissante


class CircuitTests(TestCase):
    def setUp(self):
        U = get_user_model()
        self.gm = U.objects.create_user(username="gm", email="gm@x.sn", password="x", role_esco="GRID_MANAGER")
        self.lecteur = U.objects.create_user(username="l", email="l@x.sn", password="x")
        self.sites = [Site.objects.create(site_id=f"DKR_{i}", name=f"S{i}", invoice_payment="Aktivco", grid_fee=True) for i in range(1, 5)]
        self.b = EstimationBatch.objects.create(year=2026, month=11, status="DONE", k_reseau=D("1.04"), s_saison=D("1"))
        k = dict(batch=self.b, theorique_conso_kwh=D(1000), indicateurs=[])
        s = self.sites
        self.r1 = EstimationResult.objects.create(site=s[0], etape="1", grid_conso_kwh=D(1000), k_utilise=D("1.10"), k_source="SITE",
            k_periodes=3, conso_estimee_kwh=D(1100), montant_estime=D(200000), histo_kwh=D(1100), histo_nb_mois=3, **k)
        self.hn = EstimationResult.objects.create(site=s[1], etape="2b", conso_estimee_kwh=D(9000), histo_kwh=D(9000), histo_nb_mois=3,
            montant_estime=D(900000), **k)
        self.nc = EstimationResult.objects.create(site=s[2], etape="NC", motif_nc="AUCUNE_SOURCE", **k)
        self.api = APIClient()
        self.api.force_authenticate(self.gm)

    def _post(self, url, corps, code=200):
        r = self.api.post(f"/api/estimation/{url}/", corps, format="json")
        self.assertEqual(r.status_code, code, getattr(r, "data", r.content))
        return r.data

    def test_circuit_complet(self):
        lot = f"batches/{self.b.id}"
        self._post(f"results/{self.hn.id}/decision", {"decision": "VALIDE"}, 409)                # revue pas ouverte
        d = self._post(f"{lot}/statut", {"action": "OUVRIR_REVUE"})
        self.assertEqual((d["statut"], d["bloquants"], d["totaux"]["sans_montant"]), ("EN_REVUE_GM", 3, 1))
        self.assertEqual({g["code"] for g in d["garde_fous"] if g["etat"] == "BLOQUANT"}, {"HORS_NORME", "SITES_ABSENTS", "SANS_MONTANT"})
        self.r1.refresh_from_db()
        self.assertEqual((self.r1.score_fiabilite, self.r1.classe_fiabilite), (95, "A"))        # lot ancien noté à l'ouverture
        self.assertIn("Validation impossible", self._post(f"{lot}/statut", {"action": "VALIDER"}, 409)["detail"])

        url = f"results/{self.hn.id}/decision"
        self._post(url, {"decision": "AJUSTE", "montant": "250000"}, 400)                         # commentaire obligatoire
        self._post(url, {"decision": "AJUSTE", "montant": "-5", "commentaire": "x"}, 400)
        r = self._post(url, {"decision": "AJUSTE", "montant": "250 000", "kwh": "1400,5", "commentaire": "historique gonflé"})
        self.assertEqual((r["decision_gm"], D(r["montant_valide"]), D(r["valeur_validee_kwh"])), ("AJUSTE", 250000, D("1400.5")))
        self._post(f"results/{self.nc.id}/decision", {"decision": "VALIDE"}, 400)                 # rien à garder
        self._post(f"results/{self.nc.id}/decision", {"decision": "AJUSTE", "kwh": "500", "commentaire": "x"}, 400)   # non chiffrable
        self._post(f"results/{self.nc.id}/decision", {"decision": "AJUSTE", "montant": 100000, "commentaire": "contrat tiers"})
        self._post(f"{lot}/derogation", {"code": "SANS_MONTANT", "motif": "x"}, 400)              # jamais dérogeable
        self._post(f"{lot}/derogation", {"code": "SITES_ABSENTS", "motif": ""}, 400)
        d = self._post(f"{lot}/derogation", {"code": "SITES_ABSENTS", "motif": "DKR_4 fermé"})
        self.assertEqual(d["bloquants"], 0)
        t = d["totaux"]
        self.assertEqual((t["calculee"], t["ajustements"], t["validee"]), (1100000, -550000, 550000))

        d = self._post(f"{lot}/statut", {"action": "VALIDER", "commentaire": "ok"})
        self.assertEqual((d["statut"], d["provision_validee"]), ("VALIDE", 550000))
        self._post(url, {"decision": "VALIDE"}, 409)                                               # figé
        with self.assertRaises(LotVerrouille):
            _reset_and_launch(2026, 11, None)
        self.assertEqual(self.api.post("/api/estimation/batches/launch/", {"year": 2026, "month": 11}).status_code, 409)
        self._post(f"{lot}/statut", {"action": "ROUVRIR"}, 400)
        self._post(f"{lot}/statut", {"action": "ROUVRIR", "commentaire": "oubli"})
        self._post(f"{lot}/statut", {"action": "VALIDER"})
        self._post(f"{lot}/statut", {"action": "TRANSMETTRE"})
        self._post(f"{lot}/statut", {"action": "ROUVRIR", "commentaire": "x"}, 409)

        j = JournalProvision.objects.get(site=self.sites[1])
        self.assertEqual((j.auteur, j.commentaire, j.valeur_avant["montant"], j.valeur_apres["montant"]),
                         (self.gm, "historique gonflé", 900000, 250000))
        self.assertEqual(len(self.api.get(f"/api/estimation/results/{self.hn.id}/journal/").data["journal"]), 1)
        x = self.api.get(f"/api/estimation/{lot}/export-provision/")
        self.assertTrue(x.content.startswith(b"PK"))

    def test_droits(self):
        self.api.force_authenticate(self.lecteur)
        self._post(f"batches/{self.b.id}/statut", {"action": "OUVRIR_REVUE"}, 403)
        self._post(f"results/{self.hn.id}/decision", {"decision": "VALIDE"}, 403)
        self.assertFalse(self.api.get(f"/api/estimation/batches/{self.b.id}/validation/").data["peut_valider"])

    def test_s_hors_bornes_bloque_la_revue(self):
        EstimationBatch.objects.filter(pk=self.b.pk).update(s_hors_bornes=True, statut_provision="A_VALIDER")
        self._post(f"batches/{self.b.id}/statut", {"action": "OUVRIR_REVUE"}, 409)

    def test_recalcul_efface_les_decisions_mais_garde_le_journal(self):
        from unittest import mock
        V.changer_statut(self.b.id, self.gm, "OUVRIR_REVUE")
        V.decider(self.r1, self.gm, "VALIDE")
        with mock.patch("estimation.views.launch_estimation_batch.delay", return_value=NS(id="t")):
            b, _, _ = _reset_and_launch(2026, 11, self.gm)
        self.assertEqual((b.statut_provision, b.results.count()), ("CALCULE", 0))
        self.assertEqual(set(b.journal.values_list("action", flat=True)), {"OUVRIR_REVUE", "SITE_VALIDE", "RECALCUL"})

    def test_filtres_de_revue_et_tri_par_risque(self):
        V.changer_statut(self.b.id, self.gm, "OUVRIR_REVUE")
        g = lambda q: [x["site_id"] for x in self.api.get(f"/api/estimation/results/?batch={self.b.id}&{q}").data["results"]]  # noqa: E731
        self.assertEqual(g("tri=risque"), ["DKR_3", "DKR_2", "DKR_1"])                            # sans montant d'abord
        self.assertEqual(g("classe=C,D"), ["DKR_2"])
        self.assertEqual(g("motif=HORS_NORME"), ["DKR_2"])
        self.assertEqual(g("sans_montant=1"), ["DKR_3"])
        self.assertEqual(g("recherche=s1"), ["DKR_1"])

    def test_formules(self):
        self.assertEqual(sum(v["ecarts"] for v in V.controle_formules(self.b).values()), 0)
        EstimationResult.objects.filter(pk=self.r1.pk).update(conso_estimee_kwh=D(1500))
        self.assertEqual(V.controle_formules(self.b)["etape_1_3"]["ecarts"], 1)

    def test_lot_m1_dans_le_perimetre(self):
        s = Site.objects.create(site_id="THS_9", name="Z")
        EstimationResult.objects.create(batch=self.b, site=s, etape="1", conso_estimee_kwh=D(10))
        z = Site.objects.create(site_id="THS_8", name="Y")
        EstimationResult.objects.create(batch=self.b, site=z, etape="NC")
        motifs = {x.site_id: m for x, m in perimetre_batch(2026, 12)["sites"].values()}
        self.assertEqual(motifs.get("THS_9"), "LOT_M1")
        self.assertNotIn("THS_8", motifs)

    def _facturer_octobre(self):
        o = EstimationBatch.objects.create(year=2026, month=10, status="DONE", k_reseau=D("1.04"), version_algo="1.1.1")
        ib = ImportBatch.objects.create(source_filename="t.xlsx")
        from certification.models import CertificationBatch, CertificationResult
        cb = CertificationBatch.objects.create(import_batch=ib)
        for i in range(25):
            s = Site.objects.create(site_id=f"KLK_{i}", name="k")
            EstimationResult.objects.create(batch=o, site=s, etape="1", conso_estimee_kwh=D(1100 + 10 * i), montant_estime=D(200000))
            inv = SonatelInvoice.objects.create(batch=ib, numero_compte_contrat=f"C{i}", numero_facture=f"F{i}", site=s,
                                                date_debut_periode=date(2026, 10, 1), date_fin_periode=date(2026, 10, 31),
                                                conso_facturee=D(1100), montant_hors_tva=D(190000))
            CertificationResult.objects.create(cert_batch=cb, invoice=inv, status="CERTIFIED_FMS")
        return o

    def test_fourchette_calibree_sur_le_lot_precedent(self):
        f = F.synthese(self.b)
        self.assertIsNone(f["fourchette"])                                                          # pas de facture : n.d.
        self._facturer_octobre()
        d = self.api.get(f"/api/estimation/batches/{self.b.id}/fiabilite/").data
        self.assertEqual(d["calibration"]["mois"], ["2026-10"])
        fo = d["fourchette"]
        self.assertTrue(fo["bas"] < fo["centre"] < fo["haut"] <= 1100000)
        attendu = (200000 * 95 + 900000 * 30) / 1100000                                             # NC sans montant : hors indice
        self.assertAlmostEqual(d["indice"], attendu, places=1)
        self.assertEqual([x["mois"] for x in d["suivi"]], ["2026-10", "2026-11"])
        self.assertEqual(rapport_batch(self.b)["fiabilite"]["indice"], d["indice"])

    def test_controle_a_posteriori_deux_ecarts(self):
        o = self._facturer_octobre()
        V.changer_statut(o.id, self.gm, "OUVRIR_REVUE")
        V.decider(o.results.first(), self.gm, "AJUSTE", montant="190000", commentaire="facture connue")
        c = self.api.get(f"/api/estimation/batches/{o.id}/controle/").data
        self.assertAlmostEqual(c["c25"]["ecart"], 200 / 190 - 1, places=4)
        self.assertLess(c["provision_validee"]["ecart"], c["c25"]["ecart"])
        self.assertEqual(c["provision_validee"]["nb_ajustes"], 1)

    def test_script_de_verification(self):
        self._facturer_octobre()
        out = StringIO()
        with self.assertRaises(SystemExit):                       # lots non rejoués, sites absents : des KO attendus
            call_command("verifier_note_grid", stdout=out)
        t = out.getvalue()
        self.assertNotIn("vérification en échec", t)
        for x in ("A1 —", "A9 —", "lot 2026-07 absent", "contrôle a posteriori d'octobre", "αa à 315 kVA = 0,0124", "Résumé"):
            self.assertIn(x, t)

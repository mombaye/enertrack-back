"""Nouveau calcul de l'estimation (v1.2) : règle, lecture Snowflake, enregistrement à côté, comparaison, commande."""
from datetime import date
from decimal import Decimal as D
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase
from rest_framework.test import APIClient

from billing.models import SonatelInvoice
from certification.models import CertificationBatch, CertificationResult
from core.models import Site
from estimation import algo_v12 as N
from estimation.algo_v1 import DEFAULT_PARAMS_ESTIMATION
from estimation.models import EstimationBatch, EstimationResult
from estimation.services import fms_v1, nouveau_calcul as NC
from estimation.tasks import estimer_site, finalize_estimation_batch, preparer_batch
from estimation.tests import JUILLET, Base

P = {**N.DEFAULT_PARAMS_V12, **DEFAULT_PARAMS_ESTIMATION}
AVRIL, MAI, JUIN = ((date(2026, m, 1), date(2026, m, f)) for m, f in ((4, 30), (5, 31), (6, 30)))
CONNEXION = "certification.services.snowflake_service.SnowflakeService._connect"


def factures(*consos, fin=date(2026, 6, 30)):
    return [{"conso": D(str(c)), "jours": 30, "fin": fin, "numero": f"F{i}"} for i, c in enumerate(consos)]


def calc(mesure=None, acm=None, pm=(), pa=(), fac=(3000, 3000, 3000), **k):
    return N.estimer(mesure, acm, list(pm), list(pa), factures(*fac, **k), 30, date(2026, 7, 1), P)


class RegleTests(SimpleTestCase):
    STABLE = [(3000, 2000), (3030, 2000), (2970, 2000)]           # le compteur lit toujours un tiers de moins

    def test_compteur_decale_mais_stable_est_corrige(self):
        s = calc(mesure=2200, pm=self.STABLE)
        self.assertEqual((s["etape"], s["score"], s["kwh"]), ("M1", 90, D("3300")))    # 2 200 × 1,5

    def test_deux_compteurs_d_accord_moyenne(self):
        s = calc(mesure=2200, acm=3400, pm=self.STABLE, pa=[(3000, 3000)] * 3)
        self.assertEqual((s["etape"], s["score"], s["kwh"]), ("M2", 95, D("3350")))    # (3 300 + 3 400) / 2

    def test_deux_compteurs_qui_se_contredisent_le_plus_stable(self):
        s = calc(mesure=2200, acm=4500, pm=self.STABLE, pa=[(3000, 3000)] * 3)
        self.assertEqual((s["etape"], s["kwh"]), ("M1", D("4500")))                    # rapport AC sans aucun écart

    def test_compteur_instable_derniere_facture(self):
        s = calc(mesure=2200, pm=[(3000, 2000), (3000, 3000), (3000, 1500)], fac=(3100, 3000, 3000))
        self.assertEqual((s["etape"], round(s["kwh"], 6), s["score"]), ("F", D("3100"), 81))     # la dernière, pas la moyenne

    def test_rattrapage_entre_deux_factures_moyenne_des_trois(self):
        """Décembre 2025 facturé trop haut, janvier trop bas : février ne reprend pas janvier."""
        s = calc(fac=(2250, 3510, 3000))                                               # −25 % puis +17 %
        self.assertEqual((s["etape"], round(s["kwh"], 6), s["facture"]["rattrapage"]), ("F", D("2920"), True))
        self.assertEqual(round(s["facture"]["kwh"], 6), D("2250"))                     # la dernière facture reste montrée
        self.assertEqual(round(calc(fac=(3600, 2400, 3000))["kwh"], 6), D("3000"))     # sens inverse
        for fac, attendu in (((2400, 2500, 3000), 2400), ((2400, 3000, 3000), 2400), ((2750, 3400, 3000), 2750), ((2250, 3510), 2250)):
            s = calc(fac=fac)                                                          # vraie baisse, un seul écart, ≤ 10 %, 2 factures
            self.assertEqual((round(s["kwh"], 6), s["facture"]["rattrapage"], s["facture"]["moyenne"]), (D(attendu), False, None))

    def test_rattrapage_sans_effet_si_un_compteur_est_stable(self):
        s = calc(mesure=2200, pm=self.STABLE, fac=(2250, 3510, 3000))
        self.assertEqual((s["etape"], s["kwh"]), ("M1", D("3300")))

    def test_compteur_moyennement_stable_et_proche_de_la_facture(self):
        s = calc(mesure=2100, pm=[(3000, 2000), (3240, 2000), (2790, 2000)])           # rapports à ±8 %
        self.assertEqual((s["etape"], s["score"], s["kwh"]), ("MF", 83, D("3075")))    # (3 150 + 3 000) / 2

    def test_garde_fou_mesure_trop_loin_de_la_facture(self):
        for mesure in (4100, 900):                                                     # × 1,5 = 6 150 et 1 350 : hors 0,5–2
            s = calc(mesure=mesure, pm=self.STABLE)
            self.assertEqual((s["etape"], s["kwh"], s["motif"]), ("F", D("3000"), "MESURE_LOIN_FACTURE"))

    def test_une_seule_periode_ou_rapport_non_credible_ne_suffit_pas(self):
        self.assertEqual(calc(mesure=2200, pm=self.STABLE[:1])["etape"], "F")
        self.assertEqual(calc(mesure=800, pm=[(3000, 800)] * 3)["etape"], "F")         # rapport 3,75

    def test_compteur_a_zero_n_est_pas_une_conso_nulle(self):
        s = calc(mesure=0, pm=self.STABLE)
        self.assertEqual((s["etape"], s["kwh"]), ("F", D("3000")))
        self.assertEqual(s["compteurs"]["grid"]["mesure"], D("0"))

    def test_sans_facture_non_calculable(self):
        s = calc(mesure=2200, fac=())
        self.assertEqual((s["kwh"], s["etape"], s["score"], s["motif"]), (None, None, None, "SANS_FACTURE"))

    def test_score_baisse_avec_l_instabilite_et_l_age_de_la_facture(self):
        self.assertEqual([calc(fac=f)["score"] for f in ((3000, 3000, 3000), (3500, 3000, 3000), (4000, 3000, 3000), (6000, 3000, 2000))],
                         [81, 56, 46, 27])
        self.assertEqual(calc(fac=(3000,))["score"], 55)
        self.assertEqual(calc(fin=date(2026, 4, 30))["score"], 81 - 16)

    def test_facture_suspecte_ecartee(self):
        s = calc(fac=(60000, 3000, 3000, 3000))                                        # > 5 × la médiane (règle A2)
        self.assertEqual((s["kwh"], s["facture"]["numero"]), (D("3000"), "F1"))


class SourceSnowflakeTests(Base):
    """Une fausse connexion répond selon la requête ; aucune écriture n'est possible."""

    def connexion(self, repondre):
        sql = []

        class Cur:
            def execute(self, q, p=()):
                sql.append(q)
                self.lignes = repondre(q, p)

            def fetchall(self):
                return self.lignes

        return mock.patch(CONNEXION, return_value=mock.Mock(cursor=lambda: Cur(), close=lambda: None)), sql

    def test_code_en_minuscules_lu_et_rendu_tel_que_saisi(self):
        Site.objects.create(site_id="klk_1052", name="K")

        def repondre(q, p):
            if "GRID_REPORT" in q:
                return [("KLK_1052", *JUILLET, D("900"), 31)] if "KLK_1052" in p else []
            if "COUNT_IF" in q:
                return [("KLK_1052", *JUILLET, 2)]
            return [("KLK_1052", *JUILLET, D("800"), 31)]
        con, sql = self.connexion(repondre)
        with con:
            m = fms_v1.lire_mesures([("klk_1052", *JUILLET)])
        self.assertEqual(m, {("klk_1052", *JUILLET): {"grid_kwh": D("900"), "grid_jours": 31, "acm_kwh": D("800"), "acm_jours": 31,
                                                      "acm_reculs": 2}})
        self.assertTrue(all(q.strip().upper().startswith("WITH") for q in sql))

    def test_code_normal_deja_pris_par_un_autre_site(self):
        for c in ("klk_1052", "KLK_1052"):
            Site.objects.create(site_id=c, name=c)
        self.assertEqual(fms_v1._ecritures({"klk_1052"}), {})

    def test_reculs_non_lus_ne_font_pas_perdre_les_mesures(self):
        def repondre(q, p):
            if "COUNT_IF" in q:
                raise RuntimeError("panne")
            return [("DKR_0001", *JUILLET, D("900"), 31)]
        con, _ = self.connexion(repondre)
        with con:
            m = fms_v1.lire_mesures([("DKR_0001", *JUILLET)])[("DKR_0001", *JUILLET)]
        self.assertEqual(m["grid_kwh"], D("900"))
        self.assertNotIn("acm_reculs", m)

    def test_load_moins_de_trois_jours_absent(self):
        con, sql = self.connexion(lambda q, p: [("DKR_0001", D("2100.5"), 31), ("DKR_0002", D("900"), 2)])
        with con:
            self.assertEqual(fms_v1.lire_loads(["DKR_0001", "DKR_0002"], *JUILLET), {"DKR_0001": (D("2100.5"), 31)})
        self.assertIn("AVERAGE_LOAD", sql[0])


class PipelineTests(Base):
    def setUp(self):
        super().setUp()
        self.eb = EstimationBatch.objects.create(year=2026, month=7, status="DONE")

    def passer(self, mesures=None, loads=None):
        lire = {"side_effect": loads} if isinstance(loads, Exception) else {"return_value": loads or {}}
        with mock.patch("estimation.services.fms_v1.lire_mesures", return_value=mesures or {}), \
                mock.patch("estimation.services.fms_v1.lire_loads", **lire):
            preparer_batch(self.eb, [self.site])
            self.eb.refresh_from_db()
            r = EstimationResult.objects.create(batch=self.eb, site=self.site)
            estimer_site(r)
            r.save()
        r.refresh_from_db()
        return r

    def trois_factures(self):
        for n, (d1, d2) in (("AVR", AVRIL), ("MAI", MAI), ("JUIN", JUIN)):
            self.facture("PGP", n=n, d1=d1, d2=d2, conso=str(100 * ((d2 - d1).days + 1)), puissance_souscrite=D("17"))

    def mesures(self, mois, *autres):
        """Compteur qui lit la moitié de la facture, sur 3 périodes."""
        out = {("DKR_0001", *JUILLET): {"grid_kwh": D(mois), "grid_jours": 31}}
        for d1, d2 in (AVRIL, MAI, JUIN):
            j = (d2 - d1).days + 1
            out[("DKR_0001", d1, d2)] = {"grid_kwh": D(50 * j), "grid_jours": j}
        return out

    def test_a_cote_de_l_estimation_en_vigueur(self):
        self.trois_factures()
        r = self.passer(self.mesures("1705"))                                          # × 2 = 3 410
        self.assertEqual((r.etape, r.source_utilisee), ("2a", "HISTO"))                # en vigueur : mesure rejetée
        self.assertEqual(r.conso_estimee_kwh, D("3100"))
        v = r.diagnostic["v12"]
        self.assertEqual((v["etape"], v["kwh"], v["score"]), ("M1", 3410.0, 90))
        self.assertAlmostEqual(v["montant"] / float(r.montant_estime), 1.1, delta=0.05)
        self.assertEqual(self.eb.rapport["factures_m1"], {"mois": "2026-06", "sites": 1, "avec": 1, "sans": 0})

    def test_nouveau_calcul_en_panne_estimation_intacte(self):
        self.trois_factures()
        with mock.patch("estimation.services.nouveau_calcul.calculer_site", side_effect=RuntimeError("x")), \
                self.assertLogs("estimation.tasks", "ERROR"):
            r = self.passer(self.mesures("1705"))
        self.assertEqual(r.conso_estimee_kwh, D("3100"))
        self.assertNotIn("v12", r.diagnostic)

    def test_index_ac_recule_compteur_ac_ignore(self):
        self.trois_factures()
        m = {k: {"acm_kwh": v["grid_kwh"], "acm_jours": v["grid_jours"]} for k, v in self.mesures("1705").items()}
        self.assertEqual(self.passer(m).diagnostic["v12"]["etape"], "M1")
        m[("DKR_0001", *JUILLET)]["acm_reculs"] = 1
        EstimationResult.objects.all().delete()
        cache.clear()
        v = self.passer(m).diagnostic["v12"]
        self.assertEqual((v["etape"], v["kwh"], v["acm_reculs"]), ("F", 3100.0, 1))

    def test_load_snowflake_avant_les_autres_loads(self):
        r = self.passer(loads={"DKR_0001": (D("2000"), 31)})
        self.assertEqual((r.etape, r.load_rang, r.load_source, r.load_w), ("4", 3, "LOAD_DC", D("2000.00")))
        self.assertEqual(self.eb.rapport["loads_snowflake"], {"sites": 1, "sur": 1, "erreur": None})

    def test_load_snowflake_en_panne_repli_sur_le_load_propose(self):
        r = self.passer(loads=RuntimeError("secret"))
        self.assertEqual((r.load_source, r.load_w), ("ANALYSIS_LOAD", D("1500.00")))
        self.assertNotIn("secret", str(self.eb.rapport))

    def test_api_comparaison_et_commande(self):
        self.trois_factures()
        self.facture("PGP", n="JUIL", d1=JUILLET[0], d2=JUILLET[1], conso="3400")
        r = self.passer(self.mesures("1705"))
        finalize_estimation_batch([], self.eb.id)
        self.eb.refresh_from_db()
        self.assertEqual(self.eb.rapport["factures_m1"]["avec"], 1)                    # gardé par le rapport final
        api = APIClient()
        self.assertIn(api.get(f"/api/estimation/batches/{self.eb.id}/nouveau-calcul/").status_code, (401, 403))
        api.force_authenticate(get_user_model().objects.create_user(username="a", email="a@a.sn", password="x"))
        c = api.get(f"/api/estimation/batches/{self.eb.id}/nouveau-calcul/").json()
        self.assertEqual((c["disponible"], c["nb_sites"], c["factures"]["nouveau"]["nb_sites"]), (True, 1, 0))   # non certifiée
        self.assertEqual(c["sites"][0]["ecart"], 0.1)
        self.assertEqual({k: c["seuils"][k] for k in ("histo_ecart", "histo_nb", "stabilite", "garde", "rattrapage")},
                         {"histo_ecart": 0.2, "histo_nb": 3.0, "stabilite": 0.05, "garde": [0.5, 2.0], "rattrapage": 0.1})   # onglet « Méthode calcul conso »
        # Mois par mois : facture non certifiée → parts absentes ; certifiée → mêmes chiffres que la comparaison du lot
        j = api.get("/api/estimation/batches/justesse/").json()
        self.assertEqual([(x["year"], x["month"], x["version_nouvelle"], x["actuel"]["nb_sites"], x["nouveau"]["part_10pct"]) for x in j],
                         [(2026, 7, N.VERSION, 0, None)])
        fj = SonatelInvoice.objects.get(numero_facture="JUIL")
        CertificationResult.objects.create(cert_batch=CertificationBatch.objects.create(import_batch=self.batch, echeance_year=2026, echeance_month=8),
                                           invoice=fj, site=self.site, status="CERTIFIED_SENELEC")
        j, c = api.get("/api/estimation/batches/justesse/").json(), api.get(f"/api/estimation/batches/{self.eb.id}/nouveau-calcul/").json()
        self.assertEqual((j[0]["actuel"], j[0]["nouveau"]), (c["factures"]["actuel"], c["factures"]["nouveau"]))
        self.assertEqual(j[0]["nouveau"]["nb_sites"], 1)
        self.assertEqual(api.get("/api/estimation/batches/factures-m1/?year=2026&month=7").json(),
                         {"mois": "2026-06", "sites": 1, "avec": 1, "sans": 0})
        self.assertEqual(api.get("/api/estimation/batches/factures-m1/?month=7").status_code, 400)

        # Commande : retrouve la même valeur, n'écrit que sur demande, ne touche jamais l'estimation
        EstimationResult.objects.filter(pk=r.pk).update(diagnostic={"k_brut": "2"})
        avant = EstimationResult.objects.values("conso_estimee_kwh", "montant_estime", "score_fiabilite", "computed_at").get(pk=r.pk)
        for options, attendu in (([], None), (["--enregistrer"], 3410.0)):
            out = StringIO()
            with mock.patch("estimation.services.fms_v1.lire_mesures", return_value=self.mesures("1705")):
                call_command("comparer_nouveau_calcul", "--de", "2026-07", "--a", "2026-07", *options, stdout=out)
            r.refresh_from_db()
            self.assertEqual((r.diagnostic.get("v12") or {}).get("kwh"), attendu)
            self.assertEqual(r.diagnostic["k_brut"], "2")
            self.assertIn("toutes les factures du mois (1 sites) — sites justes à ±10 % : actuel 100 % → nouveau 100 %", out.getvalue())
        self.assertEqual(EstimationResult.objects.values(*avant).get(pk=r.pk), avant)

    def test_commande_snowflake_en_panne_n_enregistre_rien(self):
        self.trois_factures()
        r = self.passer()
        out = StringIO()
        with mock.patch("estimation.services.fms_v1.lire_mesures", side_effect=RuntimeError("secret")):
            call_command("comparer_nouveau_calcul", "--de", "2026-07", "--a", "2026-08", "--enregistrer", stdout=out)
        self.assertIn("Snowflake n'a pas répondu", out.getvalue())
        self.assertIn("aucun lot terminé", out.getvalue())
        self.assertNotIn("secret", out.getvalue())
        self.assertEqual(EstimationResult.objects.get(pk=r.pk).diagnostic, r.diagnostic)

    def test_a_revoir(self):
        self.trois_factures()
        r = self.passer()
        self.assertEqual(NC.raison_revue(r, r.diagnostic["v12"]), "SANS_MESURE")
        v = {**r.diagnostic["v12"], "facture": {**r.diagnostic["v12"]["facture"], "recente": False}}
        self.assertEqual(NC.raison_revue(r, v), "FACTURE_M1_ABSENTE")
        self.assertIsNone(NC.raison_revue(r, {**v, "etape": "M2"}))

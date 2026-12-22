"""Lot R4 (addendum PO-1 § 4) : besoin par site, garde-fous, contrôles, cycle en 5 étapes, critères A5 à A9."""
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import Site
from fuel_tracking.services import commande_cycle as C

P = C.PARAMS_DEFAUT
J = date(2026, 12, 17)


class BesoinTests(SimpleTestCase):
    def test_besoin_arrondi_et_stock_final_positif(self):
        b = C.besoin_site({"conso_3m_l": 900, "jours_couverts": 90}, {"stock_l": 100, "date": J, "capacite_l": 2000}, 31, P, None, J)
        # 10 L/j × 31 = 310 + marge 46,5 − 100 = 256,5 → 300 L ; stock final = 100 + 300 − 310 = 90
        self.assertEqual((b["statut_calcul"], b["besoin_l"], b["stock_final_estime_l"]), ("CALCULE", 300.0, 90.0))

    def test_methode_fuel_manager_site_bkl_1012(self):
        """Fichier « Commande FUEL ESCO SENEGAL Décembre 2026 », site BKL_1012 : conso d'octobre 82,98 L, relevé 532,38 L le
        30/10, marge 75 L → stock début 446,72 L, besoin 82,98 L, aucune commande, stock final fin décembre 363,74 L."""
        ref = {"mois": "2026-10", "conso_l": 82.97592576494021, "jours": 31}
        b = C.besoin_site({}, {"stock_l": 532.3773597682817, "date": date(2026, 10, 30), "capacite_l": 6000}, 31, P, None,
                          date(2026, 11, 25), ref=ref, fin_mois_prec=date(2026, 11, 30), non_livre=0, marge_site=75)
        self.assertEqual((b["statut_calcul"], b["mois_ref"]), ("CALCULE", "2026-10"))
        self.assertAlmostEqual(b["conso_fin_mois_l"], 85.653, places=2)
        self.assertAlmostEqual(b["stock_debut_l"], 446.725, places=2)
        self.assertAlmostEqual(b["besoin_rationnel_l"], 82.976, places=2)
        self.assertEqual((b["commande_sans_marge_l"], b["besoin_l"]), (0.0, 0.0))
        self.assertAlmostEqual(b["stock_final_estime_l"], 363.749, places=2)

    def test_methode_fuel_manager_commande_non_livre_et_plafond(self):
        ref = {"mois": "2026-10", "conso_l": 310, "jours": 31}   # 10 L/j
        st = {"stock_l": 200, "date": date(2026, 11, 20), "capacite_l": 1000}
        b = C.besoin_site({}, st, 31, P, None, date(2026, 11, 25), ref=ref, fin_mois_prec=date(2026, 11, 30), non_livre=0, marge_site=100)
        # 200 − 11 j × 10 = 90 L au début ; 310 − 90 = 220 → 200 sans marge ; 310 + 100 − 90 = 320 → 300 avec marge (arrondi au plus proche)
        self.assertEqual((b["stock_debut_l"], b["commande_sans_marge_l"], b["besoin_l"], b["marge_l"]), (90.0, 200.0, 300.0, 100.0))
        self.assertEqual(b["stock_final_estime_l"], 80.0)
        b = C.besoin_site({}, st, 31, P, None, date(2026, 11, 25), ref=ref, fin_mois_prec=date(2026, 11, 30), non_livre=150, marge_site=100)
        self.assertEqual((b["stock_debut_l"], b["besoin_l"]), (240.0, 200.0))   # commandé non livré déduit (170 → 200)
        # 20 L de besoin net (< 25 L) : pas de marge, aucune commande
        b = C.besoin_site({}, {"stock_l": 0, "date": date(2026, 11, 20)}, 31, P, None, date(2026, 11, 25),
                          ref={"mois": "2026-10", "conso_l": 20, "jours": 31}, fin_mois_prec=date(2026, 11, 30), marge_site=75)
        self.assertEqual(b["besoin_l"], 0.0)
        # site du fichier : 40 L de besoin, marge 75 → 0 sans marge, 100 avec marge ; conso nulle → aucune commande
        b = C.besoin_site({}, {"stock_l": 0, "date": date(2026, 11, 20)}, 31, P, None, date(2026, 11, 25),
                          ref={"mois": "2026-10", "conso_l": 40, "jours": 31}, fin_mois_prec=date(2026, 11, 30), marge_site=75)
        self.assertEqual((b["commande_sans_marge_l"], b["besoin_l"]), (0.0, 100.0))
        b = C.besoin_site({}, {"stock_l": 23, "date": date(2026, 11, 20)}, 31, P, None, date(2026, 11, 25),
                          ref={"mois": "2026-10", "conso_l": 0, "jours": 31}, fin_mois_prec=date(2026, 11, 30), marge_site=75)
        self.assertEqual(b["besoin_l"], 0.0)
        b = C.besoin_site({}, {**st, "capacite_l": 350}, 31, P, None, date(2026, 11, 25), ref=ref, fin_mois_prec=date(2026, 11, 30),
                          non_livre=0, marge_site=100)
        self.assertTrue(b["plafonne_cuve"])
        self.assertEqual(b["besoin_l"], 200.0)   # 350 − 90 = 260 → 200 L (pas de 100 L)

    def test_a5_releve_de_45_jours(self):
        b = C.besoin_site({"conso_3m_l": 900, "jours_couverts": 90}, {"stock_l": 100, "date": J - timedelta(days=45)}, 31, P, None, J)
        self.assertEqual((b["statut_calcul"], b["besoin_l"]), ("RELEVE_REQUIS", None))   # jamais supposé nul
        self.assertIn("45 j", b["motif_calcul"])

    def test_a6_conso_aberrante_exclue(self):
        b = C.besoin_site({"conso_3m_l": 344.6 * 90, "jours_couverts": 90}, {"stock_l": 100, "date": J, "capacite_l": 3000}, 31, P, 60.0, J)
        self.assertEqual((b["statut_calcul"], b["besoin_l"], b["stock_final_estime_l"]), ("ABERRANT", None, None))
        b = C.besoin_site({"conso_3m_l": 900 * 90, "jours_couverts": 90}, {"stock_l": 100, "date": J, "capacite_l": 500}, 31, P, None, J)
        self.assertEqual(b["statut_calcul"], "ABERRANT")   # plus que la cuve par jour

    def test_stock_final_negatif_leve_une_erreur(self):
        with mock.patch.object(C, "arrondir", return_value=0.0), self.assertRaises(C.CalculIncoherent):   # défaut simulé
            C.besoin_site({"conso_3m_l": 900, "jours_couverts": 90}, {"stock_l": 0, "date": J}, 31, P, None, J)

    def test_sans_historique_certifie(self):
        self.assertEqual(C.besoin_site({}, {"stock_l": 1, "date": J}, 31, P, None, J)["statut_calcul"], "SANS_HISTORIQUE")

    def test_controles(self):
        codes = lambda *a: [c["code"] for c in C.controles_ligne(*a, P)]  # noqa: E731
        self.assertEqual(codes(700, 0, None, 0, "GE_FIXE"), ["SANS_CONSO", "ECART_20"])   # ADABERE
        self.assertEqual(codes(500, 450, 480, 1000, "GE_FIXE"), [])
        self.assertEqual(codes(500, None, None, None, "SANS_GE"), ["SANS_GE_FIXE", "SANS_BESOIN"])
        self.assertEqual(codes(500, 500, 300, 1000, "GE_FIXE"), ["ECART_20"])               # vs M-1
        self.assertEqual(codes(0, None, None, 0, "SANS_GE"), [])

    def test_mois_passe_calcule_au_25_du_mois_precedent(self):
        from datetime import date as D_
        self.assertEqual(C.date_calcul("2026-11", D_(2026, 12, 22)), (D_(2026, 10, 25), True))
        self.assertEqual(C.date_calcul("2026-12", D_(2026, 12, 22)), (D_(2026, 12, 22), False))   # mois en cours : inchangé
        self.assertEqual(C.date_calcul("2027-01", D_(2026, 12, 22)), (D_(2026, 12, 22), False))
        self.assertEqual(C.date_calcul("2026-03", D_(2026, 12, 22)), (D_(2026, 2, 25), True))

    def test_typologie_resumee_du_fichier(self):
        self.assertEqual([C.typo_resumee(t) for t in ("SECTEUR+SOLAIRE", "SOLAIRE+GE", "SOLAIRE", "SECTEUR", "Secteur + Solaire + GE", None)],
                         ["GG-SO", "Hybrid Solar", "PS", "GG-NG", "GG-WG-SO", ""])

    def test_typologie_et_rapprochement(self):
        t = C.controles_typologie([{"typologie": "Hybrid Solar", "quantite_validee_l": 2570}], {"Hybrid Solar": 1000}, P)
        self.assertEqual(t[0]["ecart_pct"], 157.0)
        self.assertTrue(C.rapprochement(1000, 850, P)["ticket"])
        self.assertFalse(C.rapprochement(1000, 950, P)["ticket"])
        self.assertIsNone(C.rapprochement(1000, None, P)["ecart_l"])


class CycleApiTests(TestCase):
    def setUp(self):
        cache.clear()
        U = get_user_model().objects
        self.fm = U.create_user("fm", "f@x.sn", "p", role="analyst", role_fuel="FUEL_MANAGER")
        self.edl = U.create_user("edl", "e@x.sn", "p", role="analyst", role_fuel="ENERGY_DESK_LOCAL")
        self.sup = U.create_user("sup", "s@x.sn", "p", role="analyst", role_fuel="SUPPORT_REGIONAL")
        for sid in ("ADABERE", "DKR_0001", "KLK_0670", "THS_0045"):
            Site.objects.create(site_id=sid, name=sid, statut_ge="GE_FIXE", billing_typology="Outdoor")
        from fuel_tracking.models import FuelSuiviCommandeSite

        FuelSuiviCommandeSite.objects.create(month_year="2026-12", site_id="ADABERE", commande_avec_marge_l=Decimal("700"),
                                             typologie_facturee="Outdoor")
        self.c = APIClient()

    def _calculer(self):
        cert = {"ADABERE": {"conso_3m_l": 0.0, "jours_couverts": 90, "mois_certifies": 3},
                "DKR_0001": {"conso_3m_l": 900.0, "jours_couverts": 90, "mois_certifies": 3},
                "KLK_0670": {"conso_3m_l": 344.6 * 90, "jours_couverts": 90, "mois_certifies": 3},
                "THS_0045": {"conso_3m_l": 900.0, "jours_couverts": 90, "mois_certifies": 3}}
        connue = {k: v["conso_3m_l"] for k, v in cert.items()}
        stocks = {"ADABERE": {"stock_l": 200.0, "date": J, "capacite_l": 2000.0}, "DKR_0001": {"stock_l": 100.0, "date": J, "capacite_l": 2000.0},
                  "KLK_0670": {"stock_l": 100.0, "date": J, "capacite_l": 300.0},
                  "THS_0045": {"stock_l": 100.0, "date": J - timedelta(days=45), "capacite_l": 2000.0}}
        with mock.patch.object(C, "historique_certifie", return_value=(cert, connue)), mock.patch.object(C, "stocks_actuels", return_value=stocks), \
                mock.patch("django.utils.timezone.localdate", return_value=J):
            self.c.force_authenticate(self.fm)
            r = self.c.post("/api/fuel-tracking/commandes/cycle/calculer/", {"mois": "2026-12"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_cycle_complet(self):
        self._calculer()
        with mock.patch("django.utils.timezone.localdate", return_value=J):
            d = self.c.get("/api/fuel-tracking/commandes/cycle/").json()             # A8 : mois en cours par défaut
        self.assertEqual(d["mois"], "2026-12")
        L = {x["site_id"]: x for x in d["lignes"]}
        self.assertEqual(L["THS_0045"]["statut_calcul"], "RELEVE_REQUIS")             # A5
        self.assertEqual((L["KLK_0670"]["statut_calcul"], L["KLK_0670"]["stock_final_estime_l"]), ("ABERRANT", None))   # A6
        self.assertEqual((L["ADABERE"]["quantite_validee_l"], L["ADABERE"]["bloquant"]), (700.0, True))
        self.assertEqual(d["kpis"]["bouclage_l"], 0)
        # Synthèse Commande (même forme que le fichier du Fuel Manager) : dernière ligne = TOTAL SITES, somme des lignes
        for bloc in ("categorie", "typologie"):
            tot = d["synthese"][bloc][-1]
            self.assertEqual((tot["label"], tot["nb_sites"]), ("TOTAL SITES", d["kpis"]["sites"]))
            self.assertEqual(tot["total_l"], d["kpis"]["besoin_total_l"])
        self.assertEqual(d["synthese"]["check_l"], 0)   # « Check » du fichier : catégories − typologies = 0
        self.assertIsNone(d["synthese"]["categorie"][0]["commande_hivernale_l"])   # saison des pluies non calculée : n.d.
        self.assertIn("taux_realisation_pct", d["suivi_livraisons"])
        self.assertEqual(sum(z["sites"] for z in d["zones"]["zones"]), d["kpis"]["sites"])
        # Lignes d'ajustement saisies → TOTAL COMMANDE = TOTAL SITES + ajustements
        r = self.c.post("/api/fuel-tracking/commandes/cycle/ajustements/", {"mois": "2026-12", "plafond_cartes_l": "45500", "rattrapage_l": ""}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.c.post("/api/fuel-tracking/commandes/cycle/ajustements/", {"mois": "2026-12", "anticipee_l": "x"}, format="json").status_code, 400)
        d2 = self.c.get("/api/fuel-tracking/commandes/cycle/?mois=2026-12").json()
        self.assertEqual(d2["synthese"]["total_commande"]["total_l"], round(d["kpis"]["besoin_total_l"] + 45500, 1))
        # A7 : validation Ops bloquée tant qu'ADABERE n'est pas justifié
        r = self.c.post("/api/fuel-tracking/commandes/cycle/valider-ops/", {"mois": "2026-12"}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("ADABERE", r.json()["sites"])
        self.assertEqual(self.c.post(f"/api/fuel-tracking/commandes/cycle/lignes/{L['ADABERE']['id']}/", {"quantite_l": 700}, format="json").status_code, 400)
        r = self.c.post(f"/api/fuel-tracking/commandes/cycle/lignes/{L['ADABERE']['id']}/", {"quantite_l": 700, "justification": "GE réparé, reprise"}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.c.post("/api/fuel-tracking/commandes/cycle/valider-ops/", {"mois": "2026-12"}, format="json").status_code, 200)
        # étape 3 : gel ; la quantité n'est plus modifiable
        self.assertEqual(self.c.post("/api/fuel-tracking/commandes/cycle/geler/", {"mois": "2026-12"}, format="json").status_code, 200)
        self.assertEqual(self.c.post(f"/api/fuel-tracking/commandes/cycle/lignes/{L['ADABERE']['id']}/", {"quantite_l": 1, "justification": "x"}, format="json").status_code, 409)
        self.assertEqual(self.c.post("/api/fuel-tracking/commandes/cycle/calculer/", {"mois": "2026-12"}, format="json").status_code, 400)
        bon = self.c.get("/api/fuel-tracking/commandes/cycle/bon/?mois=2026-12")
        self.assertIn("ADABERE;ADABERE;Outdoor;700", bon.content.decode())
        # A9 : livraisons ENOC rapprochées ligne à ligne
        with mock.patch.object(C, "livraisons_enoc", return_value={"ADABERE": 600.0}):
            d = self.c.get("/api/fuel-tracking/commandes/cycle/?mois=2026-12").json()
        L = {x["site_id"]: x for x in d["lignes"]}
        self.assertEqual((L["ADABERE"]["livre_l"], L["ADABERE"]["ecart_l"], L["ADABERE"]["ticket"]), (600.0, -100.0, True))
        # étape 5 : réservée à l'Energy Desk Manager local
        self.assertEqual(self.c.post("/api/fuel-tracking/commandes/cycle/cloturer/", {"mois": "2026-12"}, format="json").status_code, 403)
        self.c.force_authenticate(self.edl)
        self.assertEqual(self.c.post("/api/fuel-tracking/commandes/cycle/cloturer/", {"mois": "2026-12"}, format="json").status_code, 200)

    def test_support_regional_refuse(self):
        self._calculer()
        self.c.force_authenticate(self.sup)
        self.assertEqual(self.c.post("/api/fuel-tracking/commandes/cycle/calculer/", {"mois": "2026-12"}, format="json").status_code, 403)
        self.assertEqual(self.c.post("/api/fuel-tracking/commandes/cycle/valider-ops/", {"mois": "2026-12"}, format="json").status_code, 403)


class StocksADateTests(TestCase):
    def test_stocks_a_date_dernier_releve_connu(self):
        from datetime import date as D_, datetime as DT
        from django.utils import timezone
        from fuel_tracking.models import FuelStockObservation as O
        tz = timezone.get_current_timezone()
        for j, l, st in ((10, 300, "VALIDATED"), (20, 250, "PENDING"), (24, 999, "REJECTED"), (28, 100, "VALIDATED")):
            O.objects.create(source_type=O.SourceType.choices[0][0], source_event_id=f"t{j}", site_id="ABC_1", level_liters=l,
                             observation_datetime=DT(2026, 10, j, 9, tzinfo=tz), validation_status=st)
        s = C.stocks_a_date(D_(2026, 10, 25))
        self.assertEqual((s["ABC_1"]["stock_l"], s["ABC_1"]["date"]), (250.0, D_(2026, 10, 20)))
        self.assertNotIn("ABC_1", C.stocks_a_date(D_(2026, 10, 1)))

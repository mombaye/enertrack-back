"""Lot R4 (addendum PO-1 § 4) : besoin par site, garde-fous, contrôles, cycle en 5 étapes, critères A5 à A9."""
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import Site
from fuel_tracking.services import commande_cycle as C

P = C.PARAMS_DEFAUT
J = date(2026, 12, 17)


class BesoinTests(SimpleTestCase):
    def test_besoin_arrondi_et_stock_final_positif(self):
        b = C.besoin_site({"conso_3m_l": 900, "jours_couverts": 90}, {"stock_l": 100, "date": J, "capacite_l": 2000}, 31, P, None, J)
        # 10 L/j × 31 = 310 ; 310 − 100 = 210 L net → 200 sans marge ; 210 + 150 = 360 → 400 L ; stock final = 100 + 400 − 310 = 190
        self.assertEqual((b["statut_calcul"], b["commande_sans_marge_l"], b["besoin_l"], b["stock_final_estime_l"]), ("CALCULE", 200.0, 400.0, 190.0))

    def test_methode_fuel_manager_site_bkl_1012(self):
        """Fichier « Commande FUEL ESCO SENEGAL Décembre 2026 », site BKL_1012 : conso d'octobre 82,98 L, relevé 532,38 L le
        30/10, marge 75 L → stock début 446,72 L, besoin 82,98 L, aucune commande, stock final fin décembre 363,74 L."""
        ref = {"mois": "2026-10", "conso_l": 82.97592576494021, "jours": 31}
        b = C.besoin_site({}, {"stock_l": 532.3773597682817, "date": date(2026, 10, 30), "capacite_l": 6000}, 31, P, None,
                          date(2026, 11, 25), ref=ref, fin_mois_prec=date(2026, 11, 30), non_livre=0)
        self.assertEqual((b["statut_calcul"], b["mois_ref"]), ("CALCULE", "2026-10"))
        self.assertAlmostEqual(b["conso_fin_mois_l"], 85.653, places=2)
        self.assertAlmostEqual(b["stock_debut_l"], 446.725, places=2)
        self.assertAlmostEqual(b["besoin_rationnel_l"], 82.976, places=2)
        self.assertEqual((b["commande_sans_marge_l"], b["besoin_l"]), (0.0, 0.0))
        self.assertAlmostEqual(b["stock_final_estime_l"], 363.749, places=2)

    def _nov(self, conso, stock, jour=date(2026, 11, 20), non_livre=0, **st):
        """Commande de décembre passée le 25/11, conso d'octobre `conso` L (31 jours)."""
        return C.besoin_site({}, {"stock_l": stock, "date": jour, **st}, 31, P, None, date(2026, 11, 25),
                             ref={"mois": "2026-10", "conso_l": conso, "jours": 31}, fin_mois_prec=date(2026, 11, 30), non_livre=non_livre)

    def test_methode_fuel_manager_commande_non_livre_et_plafond(self):
        b = self._nov(310, 200, capacite_l=1000)   # 10 L/j
        # 200 − 11 j × 10 = 90 L au début ; 310 − 90 = 220 → 200 sans marge ; 220 + 150 = 370 → 400 avec marge
        self.assertEqual((b["stock_debut_l"], b["commande_sans_marge_l"], b["besoin_l"], b["marge_l"], b["marge_prevue_l"]), (90.0, 200.0, 400.0, 200.0, 150.0))
        self.assertEqual(b["stock_final_estime_l"], 180.0)
        b = self._nov(310, 200, non_livre=150)
        self.assertEqual((b["stock_debut_l"], b["besoin_l"]), (240.0, 100.0))   # 70 L net + 75 = 145 → 100
        # DBL_1577 du fichier : le commandé non livré couvre d'abord le manque du relevé, puis seulement le tout est ramené à 0
        b = self._nov(310, 50, non_livre=1000)
        self.assertEqual(b["stock_debut_l"], 940.0)                               # 50 − 110 + 1 000, et non 0 + 1 000
        b = self._nov(310, 200, capacite_l=350)
        self.assertTrue(b["plafonne_cuve"])
        self.assertEqual(b["besoin_l"], 200.0)   # 350 − 90 = 260 → 200 L (pas de 100 L)

    def test_quantites_du_fichier(self):
        """Besoin net → (sans marge, avec marge) lus dans les fichiers d'août et de décembre 2026 du Fuel Manager."""
        for net, sans, avec in ((-393, 0, 0), (20, 0, 0), (25, 0, 100), (52, 0, 100), (76, 0, 200), (77, 0, 200), (95, 0, 200), (100, 0, 200),   # noqa: E501
                                (106.8, 100, 300), (477, 500, 600), (501, 500, 700), (563, 600, 700), (600, 600, 800), (717, 700, 900),
                                (801, 800, 1000), (931, 900, 1100), (994, 1000, 2000), (1050, 2000, 2000), (1240, 2000, 2000), (1649, 2000, 2000)):
            self.assertEqual(C.quantites_fichier(net, P)[:2], (float(sans), float(avec)), net)
        self.assertEqual([C.quantites_fichier(n, P)[2] for n in (50, 500, 1500)], [75, 150, 300])
        self.assertEqual([C.voie(q) for q in (0, None, 900, 1000, 1100, 2000)], [None, None, "CARTE", "EYDON", "CARTE", "EYDON"])

    def test_conso_nulle_et_stock_final_jamais_negatif(self):
        self.assertEqual(self._nov(0, 23)["besoin_l"], 0.0)                       # conso nulle → aucune commande
        b = self._nov(20, 0)                                                      # 20 L de besoin : trop peu pour une livraison
        self.assertEqual((b["besoin_l"], b["stock_final_estime_l"]), (0.0, 0.0))

    def test_stock_de_cloture_utilisable_au_dela_de_30_jours(self):
        """Fichier : KLD_1171, stock de clôture relevé le 22/10 (34 j au 25/11), commandé quand même."""
        self.assertEqual(self._nov(310, 200, jour=date(2026, 10, 22))["statut_calcul"], "RELEVE_REQUIS")
        self.assertEqual(self._nov(310, 200, jour=date(2026, 10, 22), cloture=True)["statut_calcul"], "CALCULE")

    def test_conso_non_certifiee_utilisee_et_signalee(self):
        b = C.besoin_site({}, {"stock_l": 0, "date": J}, 31, P, None, J, ref={"mois": "2026-10", "conso_l": 310, "jours": 31, "certifie": False})
        self.assertEqual(b["statut_calcul"], "CALCULE")
        self.assertIn("non certifiée", b["motif_calcul"])

    def test_a5_releve_de_45_jours(self):
        b = C.besoin_site({"conso_3m_l": 900, "jours_couverts": 90}, {"stock_l": 100, "date": J - timedelta(days=45)}, 31, P, None, J)
        self.assertEqual((b["statut_calcul"], b["besoin_l"]), ("RELEVE_REQUIS", None))   # jamais supposé nul
        self.assertIn("45 j", b["motif_calcul"])

    def test_a6_conso_aberrante_exclue(self):
        b = C.besoin_site({"conso_3m_l": 344.6 * 90, "jours_couverts": 90}, {"stock_l": 100, "date": J, "capacite_l": 3000}, 31, P, 60.0, J)
        self.assertEqual((b["statut_calcul"], b["besoin_l"], b["stock_final_estime_l"]), ("ABERRANT", None, None))
        # au-dessus du centile sans dépasser son double : gros site réel, commandé comme dans le fichier (KDG_0998, 62 L/j)
        b = C.besoin_site({"conso_3m_l": 62 * 90, "jours_couverts": 90}, {"stock_l": 100, "date": J}, 31, P, 50.2, J)
        self.assertEqual(b["statut_calcul"], "CALCULE")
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

    def test_commande_arretee_au_25_du_mois_precedent(self):
        from datetime import date as D_
        for mois, jour, attendu in (("2026-11", D_(2026, 12, 29), (D_(2026, 10, 25), True)), ("2026-12", D_(2026, 12, 29), (D_(2026, 11, 25), True)),
                                    ("2026-03", D_(2026, 12, 29), (D_(2026, 2, 25), True)), ("2026-12", D_(2026, 12, 1), (D_(2026, 11, 25), True)),
                                    ("2026-12", D_(2026, 11, 26), (D_(2026, 11, 26), False)),   # en préparation : données du jour
                                    ("2027-01", D_(2026, 12, 29), (D_(2026, 12, 29), False))):
            self.assertEqual(C.date_calcul(mois, jour), attendu, (mois, jour))

    def test_mois_de_reference(self):
        from datetime import date as D_
        self.assertEqual(C.mois_complets("2026-12", D_(2026, 11, 25), 3), ["2026-10", "2026-09", "2026-08"])   # octobre, comme au fichier
        self.assertEqual(C.mois_complets("2026-11", D_(2026, 10, 25), 3), ["2026-09", "2026-08", "2026-07"])
        self.assertEqual(C.mois_complets("2027-01", D_(2026, 12, 29), 3), ["2026-11", "2026-10", "2026-09"])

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
        K = date(2026, 11, 25)   # commande de décembre : arrêtée au 25/11
        stocks = {"ADABERE": {"stock_l": 200.0, "date": K, "capacite_l": 2000.0}, "DKR_0001": {"stock_l": 100.0, "date": K, "capacite_l": 2000.0},
                  "KLK_0670": {"stock_l": 100.0, "date": K, "capacite_l": 300.0},
                  "THS_0045": {"stock_l": 100.0, "date": K - timedelta(days=45), "capacite_l": 2000.0}}
        with mock.patch.object(C, "historique_certifie", return_value=(cert, connue, {}, {})), mock.patch.object(C, "stocks_commande", return_value=(stocks, {})), \
                mock.patch.object(C, "mois_a_preparer", return_value=[]), mock.patch("django.utils.timezone.localdate", return_value=J):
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
            self.assertEqual(tot["total_l"], d["kpis"]["quantite_validee_total_l"])   # quantité modifiée à la main comprise, comme au fichier
        self.assertEqual(d["synthese"]["check_l"], 0)   # « Check » du fichier : catégories − typologies = 0
        self.assertIsNone(d["synthese"]["categorie"][0]["commande_hivernale_l"])   # saison des pluies non calculée : n.d.
        self.assertIn("taux_realisation_pct", d["suivi_livraisons"])
        self.assertEqual(sum(z["sites"] for z in d["zones"]["zones"]), d["kpis"]["sites"])
        # Lignes d'ajustement saisies → TOTAL COMMANDE = TOTAL SITES + ajustements
        r = self.c.post("/api/fuel-tracking/commandes/cycle/ajustements/", {"mois": "2026-12", "plafond_cartes_l": "45500", "rattrapage_l": ""}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.c.post("/api/fuel-tracking/commandes/cycle/ajustements/", {"mois": "2026-12", "anticipee_l": "x"}, format="json").status_code, 400)
        d2 = self.c.get("/api/fuel-tracking/commandes/cycle/?mois=2026-12").json()
        self.assertEqual(d2["synthese"]["total_commande"]["total_l"], round(d["kpis"]["quantite_validee_total_l"] + 45500, 1))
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
        self.assertIn("ADABERE;ADABERE;Outdoor;700;Carte TOTAL", bon.content.decode())
        # A9 : livraisons ENOC rapprochées ligne à ligne
        with mock.patch.object(C, "livraisons_enoc", return_value={"ADABERE": 600.0}):
            d = self.c.get("/api/fuel-tracking/commandes/cycle/?mois=2026-12").json()
        L = {x["site_id"]: x for x in d["lignes"]}
        self.assertEqual((L["ADABERE"]["livre_l"], L["ADABERE"]["ecart_l"], L["ADABERE"]["ticket"]), (600.0, -100.0, True))
        # étape 5 : réservée à l'Energy Desk Manager local
        self.assertEqual(self.c.post("/api/fuel-tracking/commandes/cycle/cloturer/", {"mois": "2026-12"}, format="json").status_code, 403)
        self.c.force_authenticate(self.edl)
        self.assertEqual(self.c.post("/api/fuel-tracking/commandes/cycle/cloturer/", {"mois": "2026-12"}, format="json").status_code, 200)

    def test_calcul_en_tache_de_fond_quand_les_mois_manquent(self):
        """Mois de référence pas encore calculés : 202 et suivi à l'écran, jamais une requête web coupée au bout de 3 minutes."""
        from fuel_tracking import tasks

        self.c.force_authenticate(self.fm)
        url = "/api/fuel-tracking/commandes/cycle/"
        with mock.patch.object(C, "mois_a_preparer", return_value=["2026-10"]), mock.patch.object(tasks.commande_cycle_calculer, "delay") as delay:
            r = self.c.post(url + "calculer/", {"mois": "2026-12"}, format="json")
            r2 = self.c.post(url + "calculer/", {"mois": "2026-12"}, format="json")      # second clic : pas de second calcul
        self.assertEqual((r.status_code, r2.status_code, r.json()["en_cours"]), (202, 202, True))
        delay.assert_called_once_with("2026-12", self.fm.pk)
        from celery.app.routes import MapRoute
        from django.conf import settings

        self.assertEqual(MapRoute(settings.CELERY_TASK_ROUTES)(tasks.commande_cycle_calculer.name)["queue"], "fuel")   # jamais derrière les synchros
        self.assertEqual(self.c.get(url + "?mois=2026-12").json()["calcul"]["statut"], "EN_COURS")
        with mock.patch.object(C, "calculer", side_effect=RuntimeError("x")), self.assertRaises(RuntimeError):
            tasks.commande_cycle_calculer("2026-12", self.fm.pk)
        self.assertEqual(self.c.get(url + "?mois=2026-12").json()["calcul"]["statut"], "ERREUR")
        with mock.patch.object(C, "historique_certifie", return_value=({}, {}, {}, {})):
            tasks.commande_cycle_calculer("2026-12", self.fm.pk)
        d = self.c.get(url + "?mois=2026-12").json()
        self.assertEqual((d["existe"], d["calcul"], d["calcule_par"]), (True, None, "fm"))
        with mock.patch.object(C, "mois_a_preparer", return_value=["2026-10"]), mock.patch.object(tasks.commande_cycle_calculer, "delay", side_effect=OSError), \
                mock.patch.object(C, "historique_certifie", return_value=({}, {}, {}, {})):   # file d'attente en panne : calcul direct
            self.assertEqual(self.c.post(url + "calculer/", {"mois": "2026-12"}, format="json").status_code, 200)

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


class CommandeNovembreDecembreTests(TestCase):
    """29/12/2026 : la commande de novembre, de décembre et du mois à venir se calcule de bout en bout, chacune à sa date et avec
    son mois de référence, comme les fichiers du Fuel Manager."""

    def setUp(self):
        cache.clear()
        U = get_user_model().objects
        self.fm = U.create_user("fm", "f@x.sn", "p", role="analyst", role_fuel="FUEL_MANAGER")
        U.create_user("edl", "e@x.sn", "p", role="analyst", role_fuel="ENERGY_DESK_LOCAL")   # rôles Fuel actifs (lot R7)
        for sid in ("SANS_LIV", "LIVRE", "ATTENTE", "SANS_NIV", "PONCTION", "SANS_CLO"):
            Site.objects.create(site_id=sid, name=sid, statut_ge="GE_FIXE", capacite_cuves_l=5000)
        self.n = 0
        self.c = APIClient()
        self.c.force_authenticate(self.fm)

    def _ticket(self, sid, statut, valide, fait=None, appr=None, reel=None, avant=None, apres=None, fam="TRUCK", brut="Truck"):
        from fuel_tracking.models import FuelEnocMovement, FuelEnocQualifiedMovement as EQ

        self.n += 1
        dt = lambda d: None if d is None else timezone.make_aware(timezone.datetime(*d, 9))  # noqa: E731
        raw = FuelEnocMovement.objects.create(source_id=f"t{self.n}")
        ok = statut == "closed" and fam != "PONCTION"
        EQ.objects.create(enoc_movement=raw, enoc_reference=f"T{self.n}", site_id_resolved=sid, raw_status=statut, type_family=fam, raw_movement_type=brut,
                          execution_state="ELIGIBLE_STOCK_REEL" if ok else "APPROUVEE", integration_status="INTEGRE" if ok else "NON_INTEGRABLE",
                          approved_at=dt(valide), actual_operation_at=dt(fait), approved_quantity_l=appr, actual_quantity_l=reel,
                          tank_level_before_l=avant, tank_level_after_l=apres)

    def _calculer(self, mois, jour=date(2026, 12, 29)):
        def build(a, b, _p):   # conso de 10 L/j chaque mois ; stock de fin 400 L, relevé le dernier jour
            veille = a - timedelta(days=1)
            return {"rows": [{"site_id": s, "stock_initial_sources": {"date": veille.isoformat()},
                              "stock_final_sources": {"date": b.isoformat(), "retenue_l": None if s == "SANS_CLO" else 400.0},
                              "analyse_variation": {"variation_l": 10.0 * b.day, "certification": {"statut": "CERTIFIE" if s != "LIVRE" else "A_VERIFIER"}}}
                             for s in ("SANS_LIV", "LIVRE", "ATTENTE", "SANS_NIV", "PONCTION", "SANS_CLO")]}
        lus = []
        with mock.patch("fuel_tracking.views_comparison._cached_build", side_effect=lambda a, b, p: lus.append(a.strftime("%Y-%m")) or build(a, b, p)), \
                mock.patch("fuel_tracking.services.stock_initial_sources.enriched_copy", side_effect=lambda r: r), \
                mock.patch.object(C, "mois_a_preparer", return_value=[]), mock.patch("django.utils.timezone.localdate", return_value=jour):
            r = self.c.post("/api/fuel-tracking/commandes/cycle/calculer/", {"mois": mois}, format="json")
            self.assertEqual(r.status_code, 200, r.content)
            d = self.c.get(f"/api/fuel-tracking/commandes/cycle/?mois={mois}").json()
        return d, {x["site_id"]: x for x in d["lignes"]}, lus

    @override_settings(FUEL_ENOC_VALIDEES_DOUBLON_JOURS=3)
    def test_decembre_arrete_au_25_novembre(self):
        self._ticket("LIVRE", "closed", (2026, 11, 8), (2026, 11, 10), 1000, 1000, avant=150, apres=1150)
        self._ticket("LIVRE", "closed", (2026, 12, 8), (2026, 12, 10), 1000, 1000, avant=10, apres=1010)          # après la commande : ignoré
        self._ticket("ATTENTE", "validated", (2026, 11, 20), appr=1000)                                           # jamais livré
        self._ticket("ATTENTE", "validated", (2026, 10, 20), appr=700)                                            # mois précédent : déjà dans la clôture
        self._ticket("LIVRE", "validated", (2026, 11, 9), appr=1000)                                              # même livraison saisie deux fois
        self._ticket("SANS_LIV", "validated", (2026, 11, 27), appr=2000)                                          # validé après la commande
        self._ticket("SANS_NIV", "closed", (2026, 11, 12), (2026, 11, 15), 300, 300)                              # livré sans niveau de cuve
        self._ticket("PONCTION", "closed", (2026, 11, 12), (2026, 11, 15), 200, -200, fam="PONCTION", brut="Ponction (Retrait)")
        d, L, lus = self._calculer("2026-12")
        self.assertEqual((d["parametres"]["date_calcul"], lus), ("2026-11-25", ["2026-10", "2026-09", "2026-08"]))
        x = L["SANS_LIV"]   # 400 L au 31/10 ; 31 jours jusqu'au 30/11 → 90 L ; 310 − 90 = 220 → 200 sans marge, 400 avec
        self.assertEqual((x["mois_ref"], x["conso_jour_l"], x["stock_actuel_l"], x["date_stock"], x["stock_debut_l"], x["non_livre_l"]),
                         ("2026-10", 10.0, 400.0, "2026-10-31", 90.0, 0.0))
        self.assertEqual((x["commande_sans_marge_l"], x["besoin_l"], x["voie"], x["stock_final_estime_l"]), (200.0, 400.0, "CARTE", 180.0))
        x = L["LIVRE"]      # avant + livré du dernier ticket reçu avant le 25/11 ; conso non certifiée : signalée, pas bloquée
        self.assertEqual((x["stock_actuel_l"], x["date_stock"], x["stock_debut_l"], x["besoin_l"]), (1150.0, "2026-11-10", 940.0, 0.0))
        self.assertIn("non certifiée", x["motif_calcul"])
        self.assertEqual(x["non_livre_l"], 0.0)
        x = L["ATTENTE"]    # 400 − 310 + 1 000 commandés non livrés
        self.assertEqual((x["non_livre_l"], x["stock_debut_l"], x["besoin_l"]), (1000.0, 1090.0, 0.0))
        self.assertEqual(L["SANS_NIV"]["stock_actuel_l"], 700.0)
        self.assertEqual(L["PONCTION"]["stock_actuel_l"], 200.0)
        self.assertEqual((L["SANS_CLO"]["statut_calcul"], L["SANS_CLO"]["besoin_l"]), ("RELEVE_REQUIS", None))   # jamais supposé nul
        self.assertEqual(d["kpis"]["carte_total_l"] + d["kpis"]["eydon_total_l"], d["kpis"]["quantite_validee_total_l"])
        self.assertEqual(self._calculer("2026-12", date(2026, 12, 1))[1]["LIVRE"]["besoin_l"], 0.0)              # même résultat quel que soit le jour

    def test_novembre_et_mois_a_venir(self):
        self._ticket("LIVRE", "closed", (2026, 10, 8), (2026, 10, 10), 500, 500, avant=100, apres=600)
        d, L, lus = self._calculer("2026-11")
        self.assertEqual((d["parametres"]["date_calcul"], lus), ("2026-10-25", ["2026-09", "2026-08", "2026-07"]))
        # 400 L au 30/09 ; 32 jours jusqu'au 31/10 → 80 L ; 30 j × 10 = 300 ; 220 net → 400 L
        self.assertEqual((L["SANS_LIV"]["mois_ref"], L["SANS_LIV"]["stock_debut_l"], L["SANS_LIV"]["besoin_l"]), ("2026-09", 80.0, 400.0))
        self.assertEqual((L["LIVRE"]["stock_actuel_l"], L["LIVRE"]["stock_debut_l"], L["LIVRE"]["besoin_l"]), (600.0, 380.0, 0.0))
        d, L, lus = self._calculer("2027-01")     # commande en préparation : données du jour
        self.assertEqual((d["parametres"]["date_calcul"], lus), ("2026-12-29", ["2026-11", "2026-10", "2026-09"]))
        self.assertEqual((L["SANS_LIV"]["mois_ref"], L["SANS_LIV"]["date_stock"], L["SANS_LIV"]["stock_debut_l"]), ("2026-11", "2026-11-30", 80.0))
        self.assertEqual(d["synthese"]["mois_prev"], "2026-12")

    def test_mois_de_reference_illisible(self):
        """Source en panne : refus avec le motif, et la commande déjà calculée reste intacte."""
        d, _L, _lus = self._calculer("2026-12")
        with mock.patch("fuel_tracking.views_comparison._cached_build", side_effect=RuntimeError("Snowflake")), \
                mock.patch.object(C, "mois_a_preparer", return_value=[]), self.assertLogs(C.logger, "ERROR"):
            r = self.c.post("/api/fuel-tracking/commandes/cycle/calculer/", {"mois": "2026-12"}, format="json")
            r2 = self.c.post("/api/fuel-tracking/commandes/cycle/calculer/", {"mois": "2026-11"}, format="json")
        self.assertEqual((r.status_code, r2.status_code), (400, 400))
        self.assertIn("2026-10 illisible", r.json()["detail"])
        self.assertEqual(self.c.get("/api/fuel-tracking/commandes/cycle/?mois=2026-12").json()["kpis"], d["kpis"])
        self.assertFalse(self.c.get("/api/fuel-tracking/commandes/cycle/?mois=2026-11").json()["existe"])

    def test_commande_de_verification(self):
        from io import StringIO

        from django.core.management import call_command
        from fuel_tracking.management.commands.calculer_commande_fuel import Command

        def build(a, b, _p):
            return {"rows": [{"site_id": "SANS_LIV", "stock_initial_sources": {"date": (a - timedelta(days=1)).isoformat()},
                              "stock_final_sources": {"date": b.isoformat(), "retenue_l": 400.0},
                              "analyse_variation": {"variation_l": 10.0 * b.day, "certification": {"statut": "CERTIFIE"}}}]}
        fm = {"SANS_LIV": {"conso": 310, "stock_actuel_l": 400, "non_livre_l": 0, "stock_debut_l": 90, "besoin_rationnel_l": 310,
                           "commande_sans_marge_l": 200, "besoin_l": 500},
              "ZZZ_0001": {k: 100 for k in ("conso", "stock_actuel_l", "non_livre_l", "stock_debut_l", "besoin_rationnel_l", "commande_sans_marge_l", "besoin_l")}}
        out = StringIO()
        with mock.patch("fuel_tracking.views_comparison._cached_build", side_effect=build), \
                mock.patch("fuel_tracking.services.stock_initial_sources.enriched_copy", side_effect=lambda r: r), \
                mock.patch.object(Command, "lire_fichier", return_value=fm), mock.patch("django.utils.timezone.localdate", return_value=date(2026, 12, 29)):
            call_command("calculer_commande_fuel", mois=["2026-12"], fichier="x.xlsb", stdout=out)
        s = out.getvalue()
        for attendu in ("Arrêtée au 2026-11-25", "avec marge 400 L sur 1 sites", "carte TOTAL 400 L", "Stock début livraison    identique sur 1/1",
                        "absents chez nous : 1 (100 L) ZZZ_0001", "SANS_LIV : 400 / 500 L"):
            self.assertIn(attendu, s)

    def test_mois_a_preparer_lit_le_cache(self):
        self.assertEqual(C.mois_a_preparer("2026-12", date(2026, 12, 29)), ["2026-10", "2026-09", "2026-08"])
        from fuel_tracking import views_comparison as V

        a, b = date(2026, 10, 1), date(2026, 10, 31)
        cache.set(V._build_key(a, b, V._build_params({"date_debut": a.isoformat(), "date_fin": b.isoformat()})), {"rows": []}, 60)
        self.assertEqual(C.mois_a_preparer("2026-12", date(2026, 12, 29)), ["2026-09", "2026-08"])

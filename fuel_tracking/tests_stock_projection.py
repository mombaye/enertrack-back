"""Suivis Stock — projection et sites à risque : mêmes règles que le classeur « Projection Stock & Sites a risque v5 »."""
from datetime import date, timedelta

from django.test import SimpleTestCase

from fuel_tracking.services import stock_projection as P

D = date(2026, 12, 16)
JOURS = [D - timedelta(days=P.FENETRE_J - 1 - i) for i in range(P.FENETRE_J)]
p = P.PARAMS_DEFAUT


class DecisionTests(SimpleTestCase):
    def test_seuil_plancher_200_et_jours_d_autonomie(self):
        self.assertEqual(P.decision(1000, 10, 2000, D, D, False, p)["seuil_l"], 200)      # 7 × 10 = 70 < 200
        self.assertEqual(P.decision(1000, 50, 2000, D, D, False, p)["seuil_l"], 350)      # 7 × 50

    def test_dates_marge_priorite_quantite(self):
        r = P.decision(1000, 50, 1500, D, D, False, p)  # seuil 350 ; (1000 − 350) / 50 = 13 j ; marge 13 − 5 = 8
        self.assertEqual(r["autonomie_j"], 20.0)
        self.assertEqual(r["jours_avant_seuil"], 13.0)
        self.assertEqual(r["date_passage_seuil"], D + timedelta(days=13))
        self.assertEqual(r["date_limite_commande"], D + timedelta(days=8))
        self.assertEqual(r["marge_j"], 8.0)
        self.assertEqual(r["priorite"], "4 · SOUS 14 J")
        self.assertEqual(r["date_rupture"], D + timedelta(days=20))
        self.assertEqual(r["quantite_a_commander_l"], 500)                                # min(1500 − 1000 ; 30 × 50)
        self.assertEqual(r["projection"][0], 950)
        self.assertEqual(r["projection"][-1], 0)                                          # 1000 − 30 × 50 → plancher 0
        self.assertEqual(r["alerte"], "OK")

    def test_sous_le_seuil_immediat(self):
        r = P.decision(100, 50, 1500, D, D, False, p)
        self.assertEqual((r["jours_avant_seuil"], r["priorite"], r["alerte"]), (0.0, "1 · IMMÉDIAT", "À RAVITAILLER"))

    def test_stock_inconnu_jamais_zero(self):
        r = P.decision(None, 50, 1500, D, None, False, p)
        self.assertEqual(r["priorite"], "n.d. · STOCK INCONNU")
        self.assertIsNone(r["quantite_a_commander_l"])
        self.assertEqual(r["projection"], [None] * P.HORIZON_J)

    def test_cuve_inconnue_quantite_nd(self):
        self.assertIsNone(P.decision(500, 50, None, D, D, False, p)["quantite_a_commander_l"])

    def test_sans_conso(self):
        self.assertEqual(P.decision(500, 0, 1000, D, D, False, p)["priorite"], "6 · SANS CONSO")

    def test_mesure_a_confirmer(self):
        self.assertEqual(P.decision(500, 10, 1000, D, D - timedelta(days=16), False, p)["mesure"], "À confirmer")
        self.assertEqual(P.decision(500, 10, 1000, D, D - timedelta(days=15), False, p)["mesure"], "Fiable")
        self.assertEqual(P.decision(500, 10, 1000, D, D, True, p)["mesure"], "À confirmer")   # bilan passé sous zéro


class GrilleTests(SimpleTestCase):
    def test_stock_jour_par_jour_livraison_et_recalage(self):
        conso = [10.0] * P.FENETRE_J
        d0 = JOURS[30]
        tickets = [P.Ticket(JOURS[32], "TRUCK", 300.0), P.Ticket(JOURS[35], "TOTAL_CARD", 100.0, jauge_avant_l=150.0, jauge_apres_l=260.0)]
        g = P.grille_stock(JOURS, conso, (d0, 200.0), tickets, 10.0)
        self.assertIsNone(g["stock"][29])
        self.assertEqual(g["stock"][30], 200)
        self.assertEqual(g["stock"][31], 190)
        self.assertEqual(g["stock"][32], 480)                     # 190 + 300 − 10
        self.assertEqual(g["stock"][35], 260)                     # recalé sur la jauge finale
        self.assertEqual(g["ecart"][35], -300)                    # 150 − (460 − 10)
        self.assertEqual(g["stock"][-1], 260 - 5 * 10)
        self.assertEqual(g["eydon"][32], 300)
        self.assertEqual(g["recale_le"], JOURS[35])

    def test_plancher_zero_signale(self):
        g = P.grille_stock(JOURS, [50.0] * P.FENETRE_J, (JOURS[38], 60.0), [], 50.0)
        self.assertEqual(g["stock"][-1], 0)
        self.assertTrue(g["sous_zero"])

    def test_ancre_avant_la_fenetre_et_ponction_sortante(self):
        avant = JOURS[0] - timedelta(days=3)
        g = P.grille_stock(JOURS, [None] * P.FENETRE_J, (avant, 500.0), [P.Ticket(JOURS[0] - timedelta(days=1), "PONCTION", -100.0)], 20.0)
        self.assertEqual(g["stock"][0], 500 - 20 - 120 - 20)      # 2 jours avant la fenêtre (dont ponction), puis le 1er jour

    def test_sans_ancre_tout_inconnu(self):
        g = P.grille_stock(JOURS, [10.0] * P.FENETRE_J, None, [P.Ticket(JOURS[5], "TRUCK", 300.0)], 10.0)
        self.assertEqual(g["stock"], [None] * P.FENETRE_J)
        self.assertEqual(g["eydon"][5], 300)


class StatutsTests(SimpleTestCase):
    def test_statut_ge(self):
        self.assertEqual(P.statut_ge(True, [], None, None, p), "SANS GE")
        self.assertEqual(P.statut_ge(False, [None] * 41, None, 5, p), "SANS DONNÉE")
        self.assertEqual(P.statut_ge(False, [5.0] * 3 + [None] * 38, 5, 5, p), "DONNÉES INSUFFISANTES")
        self.assertEqual(P.statut_ge(False, [7.0] * 41, 7, 5, p), "CRITIQUE")             # 7 > 5 × 1,2
        self.assertEqual(P.statut_ge(False, [5.0] * 41, 5, 5, p), "OK")
        self.assertEqual(P.statut_ge(False, [5.0] * 41, 5, None, p), "À SURVEILLER")      # pas de target

    def test_statut_conso(self):
        self.assertEqual(P.statut_conso("OK", None, 30, 25, 25, [25.0], p), "SANS CPH")
        self.assertEqual(P.statut_conso("OK", 2.5, 30, 40, 40, [40.0], p), "CRITIQUE")
        self.assertEqual(P.statut_conso("OK", 2.5, 30, 30, 30, [30.0], p), "OK")


class ApiTests(SimpleTestCase):
    """Chaîne complète (onglets 1 à 4 + Dashboard) sur un site fictif, sources mockées."""

    def _res(self):
        from unittest import mock

        daily = [{"date": d, "runtime_h": 4.0, "runtime_source": "TRACKER"} for d in JOURS]
        rows = [{"site_id": "KLK_0668", "site_name": "Kolda", "zone": "KOLDA", "ge_label": "SDMO 15", "ge_kva": 15,
                 "perimetre": "GE", "cph_moy_l_h": 2.5, "daily": daily},
                {"site_id": "DKR_0001", "site_name": "Sans relevé", "zone": "DAKAR", "perimetre": "GE", "cph_moy_l_h": 2.0, "daily": daily}]
        with mock.patch("fuel_tracking.services.cph_service.compute_period", return_value=rows), \
             mock.patch.object(P, "_ancres", return_value={"KLK_0668": {"date": D - timedelta(days=2), "stock_l": 150.0, "source": "Registre"}}), \
             mock.patch.object(P, "_tickets", return_value={}), mock.patch.object(P, "_capacites", return_value={"KLK_0668": 1000.0}), \
             mock.patch.object(P, "_targets", return_value={}), mock.patch.object(P, "_cph_fichier", return_value={}), \
             mock.patch.object(P, "prix_litre", return_value=636.0):
            return P.calculer(D)

    def test_chaine(self):
        res = self._res()
        k = {l["site_id"]: l for l in res["lignes"]}["KLK_0668"]
        self.assertEqual(k["conso_retenue_l_j"], 10.0)            # Rh 7 j 4 h × 2,5 L/h
        self.assertEqual(k["stock_l"], 130)                       # 150 − 2 × 10
        self.assertEqual(k["seuil_l"], 200)
        self.assertEqual(k["priorite"], "1 · IMMÉDIAT")
        self.assertEqual(k["quantite_a_commander_l"], 300)        # min(1000 − 130 ; 30 × 10)
        inc = {l["site_id"]: l for l in res["lignes"]}["DKR_0001"]
        self.assertIsNone(inc["stock_l"])
        tb = P.tableau_de_bord(res)
        self.assertEqual((tb["kpis"]["immediat"], tb["kpis"]["stocks_inconnus"], tb["kpis"]["stock_parc_l"]), (1, 1, 130))
        self.assertEqual(tb["kpis"]["valeur_parc_fcfa"], 130 * 636)
        self.assertEqual(tb["top"][0]["site_id"], "KLK_0668")
        self.assertEqual(tb["heatmap"][-1]["region"], "Parc")
        self.assertTrue(any("stock inconnu" in r for r in tb["retenir"]))

    def test_endpoints(self):
        from unittest import mock

        from django.contrib.auth.models import AnonymousUser
        from rest_framework.test import APIRequestFactory, force_authenticate

        from fuel_tracking.views_stock_projection import StockProjectionDetailView, StockProjectionView

        res = self._res()
        u = mock.Mock(is_authenticated=True)
        f = APIRequestFactory()
        with mock.patch.object(P, "calculer_cache", return_value=res):
            r = f.get("/x"); force_authenticate(r, user=u)
            self.assertEqual(StockProjectionView.as_view()(r).status_code, 200)
            for vue in ("runtime", "stock", "livraisons"):
                r = f.get("/x", {"vue": vue, "limit": 1}); force_authenticate(r, user=u)
                out = StockProjectionDetailView.as_view()(r)
                self.assertEqual(out.status_code, 200)
                self.assertEqual((out.data["count"], len(out.data["results"])), (2, 1))
            r = f.get("/x", {"vue": "stock"}); force_authenticate(r, user=u)
            self.assertEqual(StockProjectionDetailView.as_view()(r).data["results"][0]["site_id"], "KLK_0668")
            r = f.get("/x", {"vue": "autre"}); force_authenticate(r, user=u)
            self.assertEqual(StockProjectionDetailView.as_view()(r).status_code, 400)
        self.assertIsNotNone(AnonymousUser)


class ZoomTests(ApiTests):
    """Détail au clic sur les graphes : mêmes chiffres que le tableau de bord."""

    def test_seuil(self):
        res = self._res()
        tb = P.tableau_de_bord(res)
        j = tb["jours_projection"][0]
        z = P.zoom(res, "seuil", j)
        self.assertEqual(z["resume"]["sites"], tb["heatmap"][-1]["jours"][0])        # = ligne « Parc » de la carte
        self.assertEqual(z["lignes"][0]["site_id"], "KLK_0668")
        self.assertEqual(z["lignes"][0]["stock_jour_l"], 120)                        # 130 − 10
        self.assertEqual(z["resume"]["stock_jour_l"], tb["projection_parc_l"][0])
        self.assertEqual(P.zoom(res, "seuil", j, "DAKAR")["resume"]["sites"], 0)     # stock inconnu : jamais compté
        with self.assertRaises(ValueError):
            P.zoom(res, "seuil", D)

    def test_region_et_jour(self):
        res = self._res()
        z = P.zoom(res, "region", region="KOLDA")
        self.assertEqual((z["resume"]["immediat"], z["lignes"][0]["quantite_a_commander_l"]), (1, 300))
        h = P.zoom(res, "jour", res["jours"][-1])
        self.assertEqual(h["resume"]["conso_l"], P.tableau_de_bord(res)["historique"][-1]["conso_parc_l"])
        self.assertEqual(h["lignes"], [])                                            # aucun mouvement ce jour-là
        self.assertEqual(len(P.zoom(res, "jour", res["jours"][-1], tous=True)["lignes"]), 2)
        with self.assertRaises(ValueError):
            P.zoom(res, "jour", D + timedelta(days=3))

    def test_endpoint(self):
        from unittest import mock

        from rest_framework.test import APIRequestFactory, force_authenticate

        from fuel_tracking.views_stock_projection import StockProjectionZoomView

        res = self._res()
        f = APIRequestFactory()
        u = mock.Mock(is_authenticated=True)
        with mock.patch.object(P, "calculer_cache", return_value=res):
            r = f.get("/x", {"type": "seuil", "jour": str(D + timedelta(days=1))}); force_authenticate(r, user=u)
            out = StockProjectionZoomView.as_view()(r)
            self.assertEqual((out.status_code, out.data["count"]), (200, 1))
            r = f.get("/x", {"type": "seuil", "jour": "2000-01-01"}); force_authenticate(r, user=u)
            self.assertEqual(StockProjectionZoomView.as_view()(r).status_code, 400)


class FiltresEvolutionTests(ApiTests):
    """Filtres du tableau de bord, courbes d'évolution et fiche site : mêmes chiffres que le calcul."""

    def test_filtres(self):
        res = self._res()
        self.assertEqual(P.tableau_de_bord(P.filtrer(res, region="KOLDA"))["kpis"]["sites_suivis"], 1)
        self.assertEqual(P.tableau_de_bord(P.filtrer(res, mesure="Stock inconnu"))["kpis"]["stocks_inconnus"], 1)
        self.assertEqual(P.tableau_de_bord(P.filtrer(res, perimetre="sans_ge"))["kpis"]["sites_suivis"], 0)
        self.assertEqual(len(res["lignes"]), 2)                                          # le calcul d'origine n'est pas touché

    def test_series(self):
        res = self._res()
        s = P.series(res)
        tb = P.tableau_de_bord(res)
        self.assertEqual([x["stock_l"] for x in s["projection"]], tb["projection_parc_l"])
        self.assertEqual([x["sous_seuil"] for x in s["projection"]], tb["heatmap"][-1]["jours"])
        self.assertEqual(s["historique"][-1]["conso_l"], tb["historique"][-1]["conso_parc_l"])
        self.assertEqual(s["historique"][-1]["stock_l"], 130)                            # le site au stock inconnu n'est pas compté
        self.assertIn("evolution", P.zoom(res, "region", region="KOLDA"))

    def test_fiche_site(self):
        res = self._res()
        f = P.fiche_site(res, "klk_0668")
        self.assertEqual((f["stock_l"], f["seuil_l"], len(f["historique"]), len(f["projection"])), (130, 200, P.FENETRE_J, P.HORIZON_J))
        self.assertEqual(f["projection"][0]["stock_l"], 120)
        self.assertIsNone(P.fiche_site(res, "XXX"))

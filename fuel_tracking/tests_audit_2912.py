"""Tests manquants relevés à l'audit du 29/12/2026 : stock au 01/12 (T20), bilans d'analyse (T16), deux mois pleins (T17), certifié et
estimé jamais mélangés (T19), un seul compteur de certification (T21), livraison de novembre arrivée après la clôture (T34), import de la
conso de novembre (colonne FB, A6). Sites et litres fictifs, sauf le total de 215 457 L de la clôture de novembre."""
import os
from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from fuel_tracking.models import DemarrageChaineStock as Dem, FuelEnocQualifiedMovement as EQ, FuelStockBalance, LigneFinanceSite as L
from fuel_tracking.services import certification_terrain as CT
from fuel_tracking.services import chaine_comptable as CC
from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import cloture_mois as CL
from fuel_tracking.services import controle_enoc as K
from fuel_tracking.services import moteur_unique as MU
from fuel_tracking.services import periode_chaines as PC
from fuel_tracking.services.period_utils import day_bounds
from fuel_tracking.tests_chaine_comptable import Sources, admin, demarrage, envoyer, liv, rel
from fuel_tracking.tests_corrections_decembre import ticket
from fuel_tracking.tests_corrections_restantes import Base as _Base, D, D1, D31
from fuel_tracking.tests_import_cloture_s5 import ENTETE, LIGNES, fichier

TOTAL_NOV = 215457
CONSO = "/api/fuel-tracking/consommations/"
BILAN_MOIS = "/api/fuel-tracking/consommations/bilan-mois/"
PERIODE = "/api/fuel-tracking/chaine-comptable/periode/"
BILANS = "/api/fuel-tracking/stock/bilans/"


class _BaseAudit(_Base):
    """Scénario fictif, avec les appels de l'API faits au 05/01/2027."""
    cap = 200000.0

    def setUp(self):
        super().setUp()
        self.client_api, self.user = admin()

    def get(self, url, **p):
        with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 5)):
            r = self.client_api.get(url, p)
        self.assertEqual(r.status_code, 200, url)
        return r.json()

    def suivi(self, d1, d2):
        """Suivi Conso, appelé comme le Dashboard Fuel : une seule ligne demandée, les totaux portent sur tout le parc."""
        return self.get(CONSO, date_debut=d1.isoformat(), date_fin=d2.isoformat(), page=1, page_size=1)


class T20StockAu1erDecembre(_BaseAudit):
    # stock envoyé à la Finance (CM) de trois sites, total 215 457 L ; relevé de départ (CK) avant, au et après le 30/11
    CM = {"SIM_A": 120457, "SIM_B": 60540, "SIM_C": 34460}

    def parc(self, ck_b=60640, rythme=20):
        self.assertEqual(sum(self.CM.values()), TOTAL_NOV)
        demarrage("SIM_A", ce=D(2026, 11, 30), ck=120457, cm=self.CM["SIM_A"])
        demarrage("SIM_B", ce=D(2026, 11, 25), ck=ck_b, cm=self.CM["SIM_B"])
        demarrage("SIM_C", ce=D(2026, 12, 4), ck=34000, cm=self.CM["SIM_C"], posterieur=True)
        self.rythme.update(dict.fromkeys(self.CM, rythme))

    def test_t20_meme_stock_dans_toutes_les_vues(self):
        self.parc()
        self.base_ge("SIM_A", "SIM_B")          # SIM_C : hors du tableau (GE mobile), compté quand même dans les totaux
        x = self.mois()
        # stock de fin de novembre, et lignes Finance de décembre site par site : le CM, jamais la CK
        self.assertEqual(CC.chiffres_ecran("2026-11")["stock_fin_l"], TOTAL_NOV)
        self.assertEqual({s: y["stock_debut_l"] for s, y in x.items()}, self.CM)
        r = CC.resume("2026-12")
        self.assertEqual((r["totaux"]["stock_debut_l"], r["non_calculables"]["sites"], r["controles"]["continuite"]["ok"]), (TOTAL_NOV, 0, True))
        self.assertEqual(CC.chiffres_ecran("2026-12")["stock_debut_l"], TOTAL_NOV)
        self.assertEqual(PC.periode(D1, D31)["comptable"]["totaux"]["stock_debut_l"], TOTAL_NOV)
        # Suivi Conso de décembre : ligne Finance, bilan matière, repère du mois précédent
        d = self.suivi(D1, D31)
        v = d["vue_ensemble"]
        self.assertEqual(d["total"], 2)
        self.assertEqual(d["kpis_closing"]["kpis"]["estimation_stock_fin_prec_l"]["valeur"], TOTAL_NOV)
        self.assertEqual({y["cle"]: y["valeur"] for y in v["bilan"]["lignes"]}["stock_initial_l"], TOTAL_NOV)
        self.assertEqual({y["cle"]: y.get("precedent") for y in v["indicateurs"]}["stock_fin_l"], TOTAL_NOV)
        # Dashboard Fuel, carte « Stock fin de mois » de novembre : même appel, sur novembre
        n = self.suivi(D(2026, 11, 1), D(2026, 11, 30))
        self.assertEqual(n["kpis_closing"]["kpis"]["estimation_stock_fin_l"]["valeur"], TOTAL_NOV)

    def test_t20_export_finance(self):
        import openpyxl

        self.parc()
        self.mois()
        with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 5)):
            ws = openpyxl.load_workbook(BytesIO(CL.fichier_mois("2026-12")[1]), data_only=True)["Export Finance par site"]
        tetes = [c.value for c in ws[1]]
        i = next(k for k, t in enumerate(tetes) if str(t).startswith("Stock au 1er jour"))
        lignes = {r[0]: r[i] for r in ws.iter_rows(min_row=2, values_only=True) if r[0]}
        self.assertEqual({s: lignes[s] for s in self.CM}, self.CM)
        self.assertEqual({v for k, v in lignes.items() if str(k).startswith("Total")}, {TOTAL_NOV})

    def test_t20_site_non_calculable_dit_a_part_jamais_perdu(self):
        self.parc()
        self.rythme["SIM_B"] = None             # aucune donnée de marche, aucun relevé : décembre non calculable
        self.mois()
        r = CC.resume("2026-12")
        self.assertEqual((r["totaux"]["stock_debut_l"], r["non_calculables"]["stock_debut_l"]), (TOTAL_NOV - 60540, 60540))
        self.assertEqual(r["totaux_parc"]["stock_debut_l"], TOTAL_NOV)
        self.assertEqual(CC.chiffres_ecran("2026-11")["stock_fin_l"], TOTAL_NOV)

    def test_t20_periode_d_analyse_ge_a_l_arret(self):
        # relevés de départ égaux au stock envoyé, aucun litre consommé le 01/12 : l'analyse du 01/12 au 15/12 part aussi de 215 457 L
        self.parc(ck_b=60540, rythme=0)
        Dem.objects.filter(site_id="SIM_C").update(stock_releve_l=self.CM["SIM_C"])
        self.assertEqual(MU.chiffres_analyse(D1, D(2026, 12, 15))["stock_debut_l"], TOTAL_NOV)
        k = self.suivi(D1, D(2026, 12, 15))["kpis_closing"]["kpis"]
        self.assertEqual((k["estimation_stock_fin_prec_l"]["valeur"], k["estimation_stock_fin_prec_l"]["chaine"]), (TOTAL_NOV, "analyse"))

    def test_t20_periode_d_analyse_part_du_releve_reporte(self):
        # § 5.2 et T15 : l'analyse suit la chaîne terrain, relevé de départ reporté au 01/12 inclus, alors que le mois part du CM
        self.parc()
        p = PC.analyse(D1, D(2026, 12, 15))
        self.assertEqual({y["site_id"]: y["debut"]["stock_l"] for y in p["lignes"]},
                         {"SIM_A": 120457 - 20, "SIM_B": 60640 - 6 * 20, "SIM_C": 34000})
        attendu = 120437 + 60520 + 34000
        self.assertEqual(MU.chiffres_analyse(D1, D(2026, 12, 15))["stock_debut_l"], attendu)
        self.assertEqual(self.suivi(D1, D(2026, 12, 15))["kpis_closing"]["kpis"]["estimation_stock_fin_prec_l"]["valeur"], attendu)

    def test_t20_carte_bilan_du_mois_de_suivis_stock(self):
        # Suivis Stock, « Bilan du mois » : l'écran annonce les « mêmes valeurs que Suivis Consommations »
        self.parc()
        self.base_ge("SIM_A", "SIM_B")
        self.mois()
        self.assertEqual(self.get(BILAN_MOIS, date_debut="2026-12-01", date_fin="2026-12-31")["totaux"]["stock_debut_l"], TOTAL_NOV)


class T16BilansDAnalyse(_BaseAudit):
    def parc(self):
        demarrage("SIM_AVANT", ce=D(2026, 11, 5), ck=900, cm=400)
        demarrage("SIM_DEDANS", ce=D(2026, 11, 18), ck=800, cm=560)
        demarrage("SIM_FIN_NOV", ce=D(2026, 11, 30), ck=700, cm=700)
        demarrage("SIM_FIN_DEC", ce=D(2026, 12, 20), ck=650, cm=650, posterieur=True)
        demarrage("SIM_MUET", ce=D(2026, 11, 5), ck=500, cm=500)
        demarrage("SIM_SANS_CUVE", ck=0, cm=0, sans_cuve=True)
        self.rythme["SIM_MUET"] = None          # ni heures GE ni relevé de fin : rien pour calculer la conso

    def verifier(self, d1, d2, analyses, motifs):
        """Un bilan par site ayant une borne, un motif pour chacun des autres, et des compteurs qui disent la même chose que les lignes."""
        p = PC.analyse(d1, d2, au=D(2026, 12, 28))
        c, ls = p["compteurs"], {y["site_id"]: y for y in p["lignes"]}
        faits = {s for s, y in ls.items() if y["statut"] != cs.NON_CALCULABLE}
        self.assertEqual(faits, analyses)
        for s in faits:
            self.assertIsNotNone(ls[s]["debut"]["stock_l"], s)
            self.assertIsNotNone(ls[s]["fin"]["stock_l"], s)
            self.assertIsNotNone(ls[s]["conso_l"], s)
        self.assertEqual(set(ls) - faits, set(motifs))
        for s, debut_motif in motifs.items():
            self.assertEqual(ls[s]["libelle"], "NON CALCULABLE")
            self.assertTrue((ls[s]["motif"] or "").strip(), s)
            self.assertIn(debut_motif, ls[s]["motif"], s)
        self.assertGreater(c["sites"], 0)
        self.assertEqual((c["sites"], c["analyses"], c["non_calculables"], c["sans_cuve"]), (6, len(faits), len(motifs), 1))
        self.assertEqual(c["sites"], c["analyses"] + c["non_calculables"] + c["sans_cuve"])
        self.assertEqual((p["total"], sum(c["motifs"].values())), (len(ls), c["non_calculables"]))
        return p

    def test_t16_du_10_au_25_novembre(self):
        self.parc()
        p = self.verifier(D(2026, 11, 10), D(2026, 11, 25), {"SIM_AVANT", "SIM_DEDANS"},
                          {"SIM_FIN_NOV": "30/11/2026", "SIM_FIN_DEC": "20/12/2026", "SIM_MUET": "non estimable"})
        ls = {y["site_id"]: y for y in p["lignes"]}
        # 900 L le 05/11, 20 L/j : 800 L le 10/11, 500 L le 25/11 ; relevé du 18/11 : le bilan part de ce jour-là
        self.assertEqual((ls["SIM_AVANT"]["debut"]["stock_l"], ls["SIM_AVANT"]["fin"]["stock_l"], ls["SIM_AVANT"]["conso_l"]), (800, 500, 300))
        self.assertEqual((ls["SIM_DEDANS"]["debut"]["jour"], ls["SIM_DEDANS"]["conso_l"]), ("2026-11-18", 140))
        self.assertEqual(p["totaux"]["conso_l"], 440)

    def test_t16_du_1er_au_15_decembre(self):
        self.parc()
        self.verifier(D1, D(2026, 12, 15), {"SIM_AVANT", "SIM_DEDANS", "SIM_FIN_NOV"},
                      {"SIM_FIN_DEC": "20/12/2026", "SIM_MUET": "non estimable"})

    def test_t16_api_et_pagination(self):
        self.parc()
        pages = [self.get(PERIODE, debut="2026-11-10", fin="2026-11-25", page=i, limite=2) for i in (1, 2, 3)]
        self.assertEqual([y["site_id"] for p in pages for y in p["lignes"]], ["SIM_AVANT", "SIM_DEDANS", "SIM_FIN_DEC", "SIM_FIN_NOV", "SIM_MUET"])
        for p in pages:
            self.assertEqual((p["type"], p["total"], p["compteurs"]["sites"], p["compteurs"]["analyses"]), (PC.ANALYSE, 5, 6, 2))


class T17DeuxMoisPleins(TestCase):
    def test_t17_regularisation_et_compteurs_terrain(self):
        # même scénario que tests_addendum_v121_restes : 540 ; 1 300 ; 1 340 ; 500, dont 27,2 L de régularisation de novembre
        demarrage(ce=D(2026, 11, 25), ck=640, cm=540)
        g18 = rel(D(2026, 12, 18), 570, cs.GARDIENNAGE)
        t02 = cs.Donnee(D(2027, 1, 2), cs.REFUELING, quantite_l=400, niveau_apres_l=640)
        mv = {"SIM_01": [liv(D(2026, 12, 5)), liv(D(2027, 1, 2)), liv(D(2027, 1, 15), 500)]}
        _, u = admin()
        with Sources({"SIM_01": [g18]}, mv):
            CC.calculer_mois("2026-12", au=D(2027, 1, 5))
            envoyer("2026-12", u, D(2027, 1, 6))
        with Sources({"SIM_01": [g18, t02, rel(D(2027, 1, 30), 520, cs.GARDIENNAGE)]}, mv):
            CC.calculer_mois("2027-01", au=D(2027, 2, 5))
        p = PC.periode(D1, D(2027, 1, 31))
        t, k = p["comptable"]["totaux"], p["terrain"]
        self.assertEqual((t["stock_debut_l"], t["livraisons_l"], t["conso_declaree_l"], t["stock_fin_l"]), (540, 1300, 1340, 500))
        # janvier : 310 − 282,8 = 27,2 L pour décembre (T6) ; décembre : 540 − (640 − 470 × 5/23) = 2,2 L pour novembre (§ 4.7)
        par_mois = {m: float(v) for m, v in L.objects.values_list("mois", "regularisation_cloture_l")}
        self.assertAlmostEqual(par_mois["2027-01"], 27.2, places=1)
        self.assertAlmostEqual(par_mois["2026-12"], 540 - (640 - 470 * 5 / 23), places=2)
        # le cumul est la somme des deux exports mensuels, compris une seule fois dans la conso déclarée
        self.assertAlmostEqual(t["regularisation_cloture_l"], sum(par_mois.values()), places=1)
        self.assertAlmostEqual(t["conso_courante_l"] + t["regularisation_cloture_l"], 1340, places=1)
        self.assertEqual(k["compteurs"], {"certifies": 1, "a_qualifier": 1, "variation_negative": 0, "ouverts": 0, "autres": 0})
        self.assertEqual({(b["debut"]["jour"], b["fin"]["jour"]): b["statut"] for b in k["bilans"]},
                         {("2026-11-25", "2026-12-18"): cs.CERTIFIE, ("2026-12-18", "2027-01-30"): cs.A_QUALIFIER})


class T19CertifieEtEstime(TestCase):
    def test_t19_les_litres_certifies_n_incluent_pas_l_estime(self):
        # SIM_01 : aucun relevé après le 30/11, 31 j × 20 L = 620 L estimés ; SIM_02 : 700 + 400 − 470 = 630 L mesurés (théorique 620)
        demarrage("SIM_01")
        demarrage("SIM_02", ck=700, cm=700)
        mv = {s: [liv(D(2026, 12, 10))] for s in ("SIM_01", "SIM_02")}
        with Sources({"SIM_02": [rel(D31, 470)]}, mv):
            x = {y["site_id"]: y for y in CC.calculer_mois("2026-12", au=D(2027, 1, 5))["lignes"]}
        self.assertEqual({s: (y["stock_fin_l"], y["conso_declaree_l"]) for s, y in x.items()}, {"SIM_01": (380, 620), "SIM_02": (470, 630)})
        t = PC.terrain(D1, D31)
        self.assertEqual(t["compteurs"], {"certifies": 1, "a_qualifier": 0, "variation_negative": 0, "ouverts": 1, "autres": 0})
        self.assertEqual(t["variations_certifiees_l"], 630)
        r = CC.resume("2026-12")
        c = r["controles"]["cumul"]
        self.assertEqual((c["declare_l"], c["mesure_l"], c["estime_l"]), (1250, 630, 620))
        self.assertEqual((r["periodes_ouvertes"]["sites"], r["periodes_ouvertes"]["conso_estimee_non_certifiee_l"]), (1, 620))
        self.assertEqual((r["certification"]["sites"], r["certification"]["sites_certifies"]), (2, 1))


class T21UnSeulCompteur(_BaseAudit):
    SITES = ("SIM_CERT", "SIM_CERT_2", "SIM_ECART", "SIM_OUVERT", "SIM_MOBILE")

    def test_t21_bilan_de_stock_et_suivi_conso(self):
        for s in self.SITES:
            demarrage(s, ck=1000, cm=1000)
        # théorique 620 L : 380 L au 31/12 = pile ; 350 L = 30 L d'écart ; 100 L = 280 L d'écart ; SIM_OUVERT sans relevé
        for s, litres in (("SIM_CERT", 380), ("SIM_CERT_2", 350), ("SIM_ECART", 100), ("SIM_MOBILE", 380)):
            self.gardien(s, D31, litres)
        self.base_ge("SIM_CERT", "SIM_CERT_2", "SIM_ECART", "SIM_OUVERT")       # SIM_MOBILE : hors du tableau
        self.mois()
        a, b = day_bounds(D1, D31)
        for s in self.SITES:      # ancien bilan de la page : son propre statut (tout « prêt à certifier ») ne doit pas servir de compteur
            FuelStockBalance.objects.create(site_id=s, observation_start=a, observation_end=b, statut_bilan="PRET_A_CERTIFIER",
                                            niveau_certification="NON_CERTIFIE")
        k = CT.compteurs("2026-12")
        self.assertEqual((k["sites"], k["sites_certifies"]), (5, 3))
        stock = self.get(BILANS, debut="2026-12-01", fin="2026-12-31")
        conso = self.suivi(D1, D31)["vue_ensemble"]["certification"]
        self.assertEqual((stock["certification_unique"]["mois"], stock["certification_unique"]["sites_certifies"]), ("2026-12", 3))
        self.assertEqual((conso["certifies"], conso["sites"]), (3, 5))
        self.assertEqual(stock["certification_unique"]["bilans"], conso["bilans_terrain"])
        self.assertEqual({y["site_id"] for y in stock["data"] if y["certification_unique"]["certifie"]}, {"SIM_CERT", "SIM_CERT_2", "SIM_MOBILE"})
        self.assertEqual(PC.terrain(D1, D31)["compteurs"]["certifies"], 3)


class T34LivraisonArriveeApresLaCloture(_BaseAudit):
    """Le ticket entre dans ENOC après l'envoi du mois : le mois envoyé ne bouge pas, les litres restent visibles dans le mois ouvert."""

    def test_t34_livraison_de_decembre_arrivee_apres_l_envoi(self):
        demarrage("SIM_01")
        demarrage("SIM_02")
        self.mois()
        with mock.patch.object(CL, "_chaine_finale", side_effect=lambda m: CC.calculer_mois(m, au=D(2027, 1, 5))):
            envoyer("2026-12", self.user, D(2027, 1, 6))
        qs = L.objects.filter(mois="2026-12").order_by("site_id").values_list("livraisons_l", "conso_declaree_l", "stock_fin_l")
        avant = list(qs.all())
        ticket("TARD-DEC", "SIM_01", reel_le=D(2026, 12, 20), reel=400, approuve=400)
        j = self.mois("2027-01", au=D(2027, 1, 20))
        self.assertEqual(list(qs.all()), avant)
        self.assertEqual((j["SIM_01"]["regularisation_livraisons_l"], j["SIM_01"]["livraisons_l"]), (400, 0))
        self.assertEqual(j["SIM_02"]["regularisation_livraisons_l"], 0)
        self.assertLess(abs(j["SIM_01"]["bouclage_l"]), 0.01)

    def test_t34_novembre_livraison_apres_le_releve_de_depart(self):
        # relevé de départ 700 L le 25/11 ; ticket de 400 L daté du 28/11, arrivé après la clôture ; relevé de 200 L au 31/12
        demarrage("SIM_01", ce=D(2026, 11, 25), ck=700, cm=600)
        self.gardien("SIM_01", D31, 200)
        avant, nov = self.mois()["SIM_01"], CC.chiffres_ecran("2026-11")
        ticket("TARD-NOV", "SIM_01", reel_le=D(2026, 11, 28), reel=400, approuve=400)
        x = self.mois()["SIM_01"]
        self.assertEqual(CC.chiffres_ecran("2026-11"), nov)
        self.assertEqual((x["stock_debut_l"], x["stock_fin_l"], x["livraisons_l"]), (600, 200, 0))
        self.assertEqual([(m["ref"], m["jour"], m["litres"]) for m in x["mouvements"]], [("TARD-NOV", "2026-11-28", 400)])
        # 900 L consommés en 36 jours, dont 5 en novembre : 700 + 400 − 125 = 975 L au 30/11 contre 600 L envoyés
        self.assertAlmostEqual(x["stock_recalcule_prec_l"], 700 + 400 - 900 * 5 / 36, places=1)
        self.assertAlmostEqual(x["regularisation_cloture_l"], 600 - 975, places=1)
        self.assertNotAlmostEqual(x["regularisation_cloture_l"], avant["regularisation_cloture_l"], places=0)
        self.assertTrue(x["commentaire_obligatoire"])        # au-delà de 50 L : l'envoi attend une explication
        self.assertLess(abs(x["bouclage_l"]), 0.01)

    def test_t34_novembre_sans_releve_de_fin_ecart_affiche(self):
        # aucun relevé depuis : rien ne ferme la période, donc pas encore de régularisation, mais le ticket et l'écart sont montrés
        demarrage("SIM_01", ce=D(2026, 11, 25), ck=700, cm=600)
        ticket("TARD-NOV", "SIM_01", reel_le=D(2026, 11, 28), reel=400, approuve=400)
        x = self.mois()["SIM_01"]
        self.assertEqual([(m["ref"], m["litres"]) for m in x["mouvements"]], [("TARD-NOV", 400)])
        self.assertEqual((x["demarrage"]["stock_terrain_l"], x["demarrage"]["ecart_chaines_l"]), (1000, 400))
        self.assertEqual(x["stock_debut_l"], 600)

    def test_t34_novembre_livraison_avant_le_releve_de_depart(self):
        # ticket daté du 20/11, relevé de départ du 30/11, clôturé dans ENOC après l'import de la clôture : le stock n'est pas touché, mais
        # 400 L manquent aux livraisons envoyées. Aucune règle ne les passe en régularisation (décision du Fuel Manager attendue) : ils
        # sont signalés dans l'onglet Contrôle de décembre.
        demarrage("SIM_01")
        self.mois()
        nov = CC.chiffres_ecran("2026-11")
        ticket("TARD-NOV", "SIM_01", reel_le=D(2026, 11, 20), reel=400, approuve=400, av=100, ap=500)
        ticket("CONNU-NOV", "SIM_01", reel_le=D(2026, 11, 18), reel=300, approuve=300)      # clôturée avant le gel : déjà dans la clôture
        EQ.objects.filter(enoc_reference="TARD-NOV").update(closed_at=timezone.now() + timedelta(hours=1))
        EQ.objects.filter(enoc_reference="CONNU-NOV").update(closed_at=timezone.make_aware(datetime(2026, 12, 2, 9)))
        x = self.mois()["SIM_01"]
        self.assertEqual(CC.chiffres_ecran("2026-11"), nov)
        with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 5)):
            dec, jan = K.anomalies("2026-12")["lignes"], K.anomalies("2027-01")["lignes"]
        self.assertEqual([(y["ref"], y["quantite_l"], y["compte"]) for y in dec if y["type"] == K.APRES_CLOTURE], [("TARD-NOV", 400, False)])
        self.assertEqual([y for y in jan if y["type"] == K.APRES_CLOTURE], [])        # une seule fois, au premier mois de la chaîne
        self.assertEqual((x["regularisation_livraisons_l"], x["livraisons_l"]), (0, 0))


class A6ConsoDeNovembre(TestCase):
    """Import S5 : colonne K « Conso Finance novembre (FB) », version du fichier du 28/12."""
    FB = [115.5, 0, None, 0]        # une conso nulle reste 0 ; une case vide reste vide

    def importer(self, lignes, entete):
        f, out = fichier(lignes, entete), StringIO()
        try:
            call_command("importer_cloture_s5", f, "--sans-controle-enoc", stdout=out)
        finally:
            os.unlink(f)
        return dict(Dem.objects.values_list("site_id", "conso_finance_l")), out.getvalue()

    def avec_fb(self):
        return self.importer([[*x, fb] for x, fb in zip(LIGNES, self.FB)], [*ENTETE, "Conso Finance novembre (FB) — figée, total 123 054 L"])

    def test_a6_colonne_fb_lue_par_site(self):
        conso, txt = self.avec_fb()
        self.assertEqual(conso, {"DKR_0047": Decimal("115.500"), "BKL_0086": Decimal(0), "THS_0001": None, "BKL_0004": Decimal(0)})
        self.assertIn("(FB) 115,5 L", txt)
        # les autres colonnes ne se décalent pas
        d = Dem.objects.get(site_id="DKR_0047")
        self.assertEqual((d.stock_fige_l, d.livraisons_declarees_l, d.livraisons_mois_l), (Decimal("240.408"), 200, 1800))

    def test_a6_fichier_sans_fb_laisse_vide(self):
        conso, txt = self.importer(LIGNES, ENTETE)
        self.assertEqual(conso, dict.fromkeys(("DKR_0047", "BKL_0086", "THS_0001", "BKL_0004")))
        self.assertNotIn("(FB)", txt)

    def test_a6_ancien_fichier_relance_apres_le_nouveau(self):
        self.avec_fb()
        conso, _ = self.importer(LIGNES, ENTETE)      # la version du 24/12, sans FB, n'efface pas la conso déjà lue
        self.assertEqual((conso["DKR_0047"], conso["BKL_0086"], conso["THS_0001"]), (Decimal("115.500"), Decimal(0), None))

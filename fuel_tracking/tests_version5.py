"""Version 5 du 29/12/2026 (Energy Desk) : C6 à C11. Les sites et les chiffres cités dans le document servent de cas de test ; les autres
données sont fictives."""
from __future__ import annotations

import contextlib
import json
from datetime import timedelta
from io import BytesIO
from unittest import mock

import openpyxl
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils import timezone

from fuel_tracking.models import BilanTerrain, DemarrageChaineStock as Dem, FuelSiteInventory, LigneFinanceSite as L
from fuel_tracking.services import chaine_comptable as CC
from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import cloture_mois as CL
from fuel_tracking.services import donnees_manquantes as DM
from fuel_tracking.services import moteur_unique as MU
from fuel_tracking.services import stock_initial_sources as S

VRAIS = {k: getattr(CC, k) for k in ("theorique_hcph", "theorique_mois", "dernier_jour_recu")}      # avant leur remplacement par les autres tests

from fuel_tracking.tests_audit_2912 import CONSO, PERIODE  # noqa: E402
from fuel_tracking.tests_chaine_comptable import admin, demarrage, envoyer  # noqa: E402
from fuel_tracking.tests_corrections_decembre import ticket  # noqa: E402
from fuel_tracking.tests_corrections_restantes import Base as _Base, D, D1, D31  # noqa: E402
from fuel_tracking.tests_theorique_completee import VraiMoteur  # noqa: E402

AU = D(2026, 12, 29)


class Ecran:
    """Appels de l'API à la date `au`."""
    au = AU

    def get(self, url, **p):
        if not hasattr(self, "api"):
            self.api, _u = admin()
        with mock.patch.object(timezone, "localdate", side_effect=lambda *a, **k: self.au):
            r = self.api.get(url, p)
        self.assertEqual(r.status_code, 200, url)
        return r.json()

    def conso(self, d1=D1, d2=D31, **p):
        return self.get(CONSO, date_debut=d1.isoformat(), date_fin=d2.isoformat(), page=1, page_size=200, **p)

    def lignes(self, d1=D1, d2=D31, **p):
        return {r["site_id"]: r for r in self.conso(d1, d2, **p)["rows"]}


class Base(Ecran, _Base):
    def setUp(self):
        super().setUp()
        cache.clear()


class C6TauxDeProjection(Base):
    def depart(self, s, ce, cm, fb, th=None, **k):
        demarrage(s, ce=ce, ck=cm, cm=cm, posterieur=True, **k)
        Dem.objects.filter(site_id=s).update(conso_finance_l=fb)
        self.rythme[s] = th

    def test_mouran_taux_du_mois_precedent(self):
        self.depart("KDG_2709", D(2026, 12, 2), 258.344, 611.336)
        ticket("LIV", "KDG_2709", reel_le=D(2026, 12, 12), reel=400, approuve=400)
        x = self.mois(au=AU)["KDG_2709"]
        self.assertAlmostEqual(x["taux_projection_l_j"], 611.336 / 30, places=3)
        self.assertEqual(x["taux_projection_source"], "taux du mois précédent (novembre 2026 : 611,3 L sur 30 j)")
        self.assertIn("taux du mois précédent (novembre 2026 : 611,3 L sur 30 j)", x["phrase"])
        self.assertAlmostEqual(x["conso_declaree_l"], 29 * 611.336 / 30, places=1)          # du 02/12 au 31/12
        self.assertTrue(x["libelle_statut"].startswith("ESTIMÉ PROJETÉ"), x["libelle_statut"])
        self.assertIsNone(x["conso_theorique_mois_l"])                                        # un taux repris n'est jamais une théorique

    def test_bondala02(self):
        self.depart("KDG_2748", D(2026, 12, 4), 369.512, 238.436)
        x = self.mois(au=AU)["KDG_2748"]
        self.assertAlmostEqual(x["stock_fin_l"], 369.512 - 27 * 238.436 / 30, places=1)
        self.assertGreater(x["conso_declaree_l"], 200)

    def test_du_stock_et_aucun_taux_non_calculable_meme_sans_livraison(self):
        for s, fb, th in (("NUL", 0, None), ("ABSENT", None, None), ("ZERO", 0, 0), ("PRESQUE", 0, 0.003)):
            self.depart(s, D(2026, 12, 1), 400, fb, th)
        x = self.mois(au=AU)
        for s in ("NUL", "ABSENT", "ZERO", "PRESQUE"):
            self.assertEqual((x[s]["conso_declaree_l"], x[s]["stock_fin_l"], x[s]["statut_stock"]), (None, None, cs.NON_CALCULABLE), s)
        self.assertEqual(x["ZERO"]["libelle_statut"], "NON CALCULABLE — conso non estimable")

    def test_aucun_site_calcule_a_zero_litre_par_jour_et_controle_bloquant(self):
        self.depart("A", D(2026, 12, 1), 400, 300, 0)
        self.depart("B", D(2026, 12, 1), 400, 0, 20)
        self.mois(au=AU)
        r = CC.resume("2026-12")
        self.assertTrue(r["controles"]["conso_nulle"]["ok"])
        self.assertTrue(all(x["taux_projection_l_j"] > cs.TAUX_NUL_L_J for x in r["lignes"] if x["conso_declaree_l"] is not None))
        o = L.objects.get(site_id="A", mois="2026-12")
        o.detail = {**o.detail, "taux_nul": True}
        o.save()
        cache.clear()
        k = CC.resume("2026-12")["controles"]["conso_nulle"]
        self.assertEqual((k["ok"], k["sites"]), (False, ["A"]))

    def test_le_taux_et_sa_source_dans_l_ecran_et_les_exports(self):
        self.depart("KDG_2709", D(2026, 12, 2), 800, 611.336)
        self.base_ge("KDG_2709")
        self.mois(au=AU)
        av = self.lignes()["KDG_2709"]["analyse_variation"]
        self.assertAlmostEqual(av["taux_projection_l_j"], 20.378, places=2)
        self.assertIn("taux du mois précédent", av["taux_projection_source"])
        self.assertIsNone(av["conso_theorique_retenue_l"])
        ws = openpyxl.load_workbook(BytesIO(CL.fichier_mois("2026-12")[1]), data_only=True)["Export Finance par site"]
        tetes = [c.value for c in ws[1]]
        lig = next(r for r in ws.iter_rows(min_row=2, values_only=True) if r[0] == "KDG_2709")
        self.assertAlmostEqual(lig[tetes.index("Taux de projection (L/j)")], 20.378, places=2)
        self.assertIn("taux du mois précédent", lig[tetes.index("Source du taux de projection")])


class C8UneSeuleTheorique(Ecran, VraiMoteur):
    """Heures de marche et CPH lus par le vrai calcul : 20 h par jour, 3 L/h."""
    def setUp(self):
        super().setUp()
        for k, f in VRAIS.items():
            p = mock.patch.object(CC, k, f)
            p.start()
            self.addCleanup(p.stop)
        self.au = AU

    def faits(self, s, n, a, b, h=lambda j: {}):
        """Le redresseur lit 10 kW : 50 % de charge, 3 L/h sur la courbe du GE."""
        super().faits(s, n, a, b, lambda j: None if h(j) is None else {"rect_power_median_kw": 10, "rect_power_points": 288, **h(j)})

    def trois(self, r):
        return (r["estimation_theorique"]["conso_theorique_l"], r["analyse_variation"]["conso_theorique_retenue_l"], r["moteur"]["conso_theorique_l"])

    def test_mois_en_cours_un_seul_chiffre_et_borne_estimee(self):
        self.reel("DBL_0408", D(2026, 11, 1), D(2026, 12, 28))
        self.base_ge("DBL_0408")
        self.mois(au=AU)
        r = self.lignes()["DBL_0408"]
        e, av = r["estimation_theorique"], r["analyse_variation"]
        h, cph = e["tm_retenu_h"], e["cph_l_h"]
        self.assertEqual((h, round(h * cph, 1)), (28 * 20, 1680.0))
        self.assertEqual({round(x, 1) for x in self.trois(r)}, {1680.0})
        self.assertAlmostEqual(av["taux_projection_l_j"], 60, places=2)                          # taux = heures × CPH ÷ jours reçus
        self.assertAlmostEqual(av["conso_declaree_l"], 31 * 60, places=0)
        # borne de fin estimée : aucune variation mesurée, aucun écart, aucun verdict, et pas de « Pas à qualifier »
        self.assertEqual((av["variation_mesuree_l"], av["delta_l"], av["delta_mesure_l"], av["alerte"]), (None, None, None, None))
        self.assertTrue(av["variation_mesuree_motif"].startswith("n.d. — borne estimée"), av["variation_mesuree_motif"])
        self.assertIn("non mesurable", av["alerte_detail"])
        self.assertNotIn("qualifier", av["alerte_detail"])
        x = L.objects.get(site_id="DBL_0408", mois="2026-12").detail["theorique_hcph"]
        self.assertAlmostEqual(x["litres"], 1680, places=1)

    def test_site_hors_du_moteur_jour_par_jour(self):
        """GE non confirmé par l'inventaire Snowflake : aucun jour calculé, mais l'écran sait calculer heures × CPH. Le bilan prend cette
        même théorique. A : relevé conforme ; B : 224 L disparus ; C : contrôleur à 0 h contre l'alarme ; O : encore ouvert ; Z : GE à l'arrêt."""
        cas = {"A": lambda j: {}, "B": lambda j: {}, "C": lambda j: {"dse_runtime_h": 0} if j == D(2026, 12, 15) else {}, "O": lambda j: {},
               "Z": lambda j: {"dse_runtime_h": 0, "dg_on_runtime_h": 0}}
        for s, h in cas.items():
            self.reel(s, D(2026, 11, 1), D(2026, 12, 28), h)
        FuelSiteInventory.objects.update(dg_count=None)
        self.base_ge(*cas)
        self.mois(au=AU)
        litres = {x.site_id: x.detail["theorique_hcph"]["litres"] for x in L.objects.filter(mois="2026-12")}
        self.assertGreater(litres["A"], 0)
        avant = {x.site_id: (x.conso_declaree_l, x.stock_fin_l) for x in L.objects.filter(mois="2026-12", site_id="O")}
        for s, v in (("A", litres["A"]), ("B", litres["B"] + 224), ("C", litres["C"]), ("Z", 0)):
            self.gardien(s, D(2026, 12, 28), round(3000 - v))
        self.mois(au=AU)
        self.assertEqual({s: self.etat(s)[0] for s in cas}, {"A": cs.CERTIFIE, "B": cs.A_QUALIFIER, "C": cs.NON_CALCULABLE, "O": cs.PERIODE_OUVERTE,
                                                             "Z": cs.CERTIFIE})
        self.assertAlmostEqual(self.etat("A")[1], litres["A"], places=1)              # la même théorique que le tableau et la fiche
        self.assertEqual((self.motif("A"), self.motif("C")), (cs.MOTIF_HCPH, f"conso théorique non calculable : {cs.TH_CONTREDIT}"))
        self.assertEqual({x.site_id: (x.conso_declaree_l, x.stock_fin_l) for x in L.objects.filter(mois="2026-12", site_id="O")}, avant)
        self.assertIsNone(L.objects.get(site_id="O", mois="2026-12").detail["theorique"])
        self.assertFalse([y for y in self.de(self.audit(), "O", DM.THEORIQUE) if "non certifiable" in y["consequence"]])

    def test_conso_mesuree_impossible_signalee(self):
        """STL_0633, MBR_0458 : la cuve perd plus que le GE en marche 24 h/24. L'audit le dit ; le verdict et les litres ne changent pas."""
        for s in ("A", "I", "N"):
            self.reel(s, D(2026, 11, 1), D(2026, 12, 28), (lambda j: {"dse_runtime_h": 0, "dg_on_runtime_h": 0}) if s == "N" else (lambda j: {}))
        FuelSiteInventory.objects.update(dg_count=None)
        self.base_ge("A", "I", "N")
        self.mois(au=AU)
        for s, v in (("A", 1100), ("I", 500), ("N", 2400)):      # 28 j x 24 h x 3 L/h = 2 016 L au plus ; 2 500 L disparus pour I
            self.gardien(s, D(2026, 12, 28), v)
        self.mois(au=AU)
        self.assertEqual((self.etat("I")[0], self.etat("N")[0]), (cs.A_QUALIFIER, cs.NON_CALCULABLE))
        self.assertEqual(self.motif("N"), f"conso théorique non calculable : {cs.TH_NON_FIABLE}")
        r = self.audit()
        ls = {x["site_id"]: x for x in r["lignes"] if x["genre"] == "conso mesurée impossible"}
        self.assertEqual({s: x["litres"] for s, x in ls.items()}, {"I": 2500.0})
        self.assertIn("au plus", ls["I"]["detail"])
        self.assertTrue([y for y in self.de(r, "N", DM.THEORIQUE)])      # temps de marche non fiable : jamais oublié par l'audit

    def test_lecture_en_panne_les_verdicts_enregistres_restent(self):
        self.reel("A", D(2026, 11, 1), D(2026, 12, 28))
        FuelSiteInventory.objects.update(dg_count=None)
        self.base_ge("A")
        self.mois(au=AU)
        self.gardien("A", D(2026, 12, 28), round(3000 - L.objects.get(site_id="A").detail["theorique_hcph"]["litres"]))
        self.mois(au=AU)
        self.assertEqual(self.etat()[0], cs.CERTIFIE)
        with mock.patch.object(CC, "hcph_bilans", return_value=CC.Lecture(erreurs=[CC.THEORIQUE_NON_LUE])), self.assertRaises(CC.SourcesNonLues):
            CC.calculer_mois("2026-12", au=AU)
        self.assertEqual(self.etat()[0], cs.CERTIFIE)

    def test_periode_du_02_au_04_decembre(self):
        self.reel("DBL_0408", D(2026, 11, 1), D(2026, 12, 28), ce=D(2026, 11, 30))
        self.base_ge("DBL_0408")
        r = self.lignes(D(2026, 12, 2), D(2026, 12, 4))["DBL_0408"]
        self.assertEqual({round(x, 1) for x in self.trois(r)}, {120.0})                            # 2 jours : 40 h × 3 L/h
        self.assertLessEqual(r["estimation_theorique"]["tm_retenu_h"], 48)
        p = self.get(PERIODE, debut="2026-12-02", fin="2026-12-04")["lignes"][0]
        self.assertEqual((round(p["conso_theorique_l"], 1), p["ecart_l"], p["ecart_libelle"]), (120.0, None, "n.d. — borne estimée"))

    def test_bilan_ferme_la_variation_mesuree_garde_ses_dates(self):
        """DBL_0069 : relevés du 04/12 et du 28/12, 595 L mesurés, puis 3 jours projetés jusqu'au 31/12."""
        self.reel("DBL_0069", D(2026, 11, 1), D(2026, 12, 28), ce=D(2026, 12, 4), posterieur=True)
        self.gardien("DBL_0069", D(2026, 12, 28), 3000 - 1440)
        self.base_ge("DBL_0069")
        self.mois(au=AU)
        av = self.lignes()["DBL_0069"]["analyse_variation"]
        self.assertEqual((av["variation_mesuree_l"], round(av["delta_mesure_l"])), (1440, 0))        # 24 jours × 60
        self.assertIn("entre les relevés du 04/12/2026 et du 28/12/2026", av["variation_mesuree_note"])
        self.assertAlmostEqual(av["conso_declaree_l"], 1440 + 3 * 60, places=0)                    # la conso déclarée va jusqu'au 31/12

    def test_aucune_borne_estimee_n_a_une_variation_mesuree(self):
        for i in range(3):
            self.reel(f"S{i}", D(2026, 11, 1), D(2026, 12, 28))
        self.gardien("S1", D(2026, 12, 28), 1300)
        self.base_ge("S0", "S1", "S2")
        self.mois(au=AU)
        rows = self.lignes()
        self.assertEqual({s for s, r in rows.items() if r["analyse_variation"]["variation_mesuree_l"] is not None}, {"S1"})
        for r in rows.values():
            self.assertEqual(len({round(x, 1) for x in self.trois(r)}), 1)

    def test_c9_zero_heure_lue_alors_que_la_cuve_a_baisse(self):
        self.reel("DBL_0069", D(2026, 11, 1), D(2026, 12, 28), lambda j: {"dg_on_runtime_h": 0, "dse_runtime_h": None}, ce=D(2026, 12, 4), posterieur=True)
        self.gardien("DBL_0069", D(2026, 12, 28), 3000 - 595)
        self.base_ge("DBL_0069")
        self.mois(au=AU)
        r = self.lignes()["DBL_0069"]
        self.assertEqual(self.trois(r), (None, None, None))                                          # jamais 0 L
        self.assertIn("temps de marche non fiable", r["estimation_theorique"]["conso_theorique_motif"])
        self.assertEqual((r["analyse_variation"]["variation_mesuree_l"], r["analyse_variation"]["delta_mesure_l"]), (595, None))
        # 31/12/2026 (KLD_2035, ZIG_1292) : la certification dit la même chose, jamais « À qualifier » contre 0 L
        self.assertEqual((self.etat("DBL_0069")[0], self.motif("DBL_0069")), (cs.NON_CALCULABLE, f"conso théorique non calculable : {cs.TH_NON_FIABLE}"))
        self.assertEqual((r["moteur"]["certification"], r["analyse_variation"]["grande_difference"]), (cs.NON_CALCULABLE, None))
        self.assertTrue(self.de(self.audit(), "DBL_0069", DM.THEORIQUE))

    def test_c9_le_redresseur_n_est_jamais_le_temps_de_marche(self):
        for s, dg in (("BKL_1113", 5), ("SANS_DG", None)):
            self.reel(s, D(2026, 11, 1), D(2026, 12, 28), lambda j, dg=dg: {"dg_on_runtime_h": dg, "dse_runtime_h": None, "rectifier_slots": 288, "rectifier_active_slots": 264})
        self.base_ge("BKL_1113", "SANS_DG")
        self.mois(au=AU)
        e = self.lignes()["BKL_1113"]["estimation_theorique"]
        self.assertEqual((e["tm_retenu_h"], e["tm_rectifier_h"]), (28 * 5, 28 * 22))
        self.assertIn("contrôle seulement", e["tm_rectifier_controle"])

    def test_c9_plafond_de_la_periode(self):
        def index(j):
            return {"dse_runtime_h": None, "dg_on_runtime_h": None, "dg_total_running_h": 1000 + (60.5 if j >= D(2026, 12, 4) else 0)}
        self.reel("DBL_0408", D(2026, 11, 1), D(2026, 12, 28), index, ce=D(2026, 11, 30))
        self.base_ge("DBL_0408")
        e = self.lignes(D(2026, 12, 2), D(2026, 12, 4))["DBL_0408"]["estimation_theorique"]
        self.assertEqual((e["tm_retenu_h"], e["tm_plafonne"]), (48, True))
        self.assertIn("60,5 h lues pour 48 h possibles, du 03/12 0 h au 04/12 24 h", e["tm_alerte_plafond"])

    def test_c9_dernier_index_avant_la_fin(self):
        self.reel("IDX", D(2026, 11, 1), D(2026, 12, 26), lambda j: {"dg_total_running_h": 1000 + 20 * (j - D(2026, 11, 1)).days})
        self.faits("AUTRE", 77, D(2026, 12, 27), D(2026, 12, 28))
        self.base_ge("IDX")
        self.mois(au=AU)
        f = self.lignes()["IDX"]["stock_final_sources"]
        self.assertEqual((f["compteur_fms_h"], f["compteur_fms_date"], f["compteur_fms_report_j"]), (1000 + 20 * 55, "2026-12-26", 5))


def borne(j, litres, src=cs.RELEVE_ENOC, **k):
    return cs.Borne(j, litres, src, **k)


def tk(j, q, av, ap, ref="FUEL-1", **k):
    return cs.Donnee(j, cs.REFUELING, quantite_l=q, niveau_avant_l=av, niveau_apres_l=ap, ref=ref, **k)


class C7BlocsDeStock(SimpleTestCase):
    def vue(self, ce, ck, donnees=(), bilans=(), cap=1000):
        return cs.vue_terrain(2026, 12, bilans, borne(ce, ck, "CLOTURE_NOV"), donnees, cap, AU)

    def test_balou_periode_ouverte(self):
        v = self.vue(D(2026, 11, 19), 106.1)
        self.assertEqual((v["initial"]["date"], v["initial"]["retenue_l"], v["initial"]["source"]), ("2026-11-19", 106.1, "Clôture de novembre (CK)"))
        f = v["final"]
        self.assertEqual((f["date"], f["retenue_l"], f["terrain_l"], f["gardiennage_l"], f["source"]),
                         (None, None, None, None, "PÉRIODE OUVERTE (42 j depuis le dernier relevé)"))
        self.assertIn("aucun relevé valable entre le 16/12", f["motif"])
        self.assertEqual((v["tickets_refuses"]["nb"], v["tickets_refuses"]["libelle"]), (0, "0"))

    def test_bacco_ticket_du_28_non_confirme(self):
        t = tk(D(2026, 12, 28), 100, 105, 205, confirmee=False)
        b = cs.bilan_mesure(borne(D(2026, 12, 4), 200, "CLOTURE_NOV"), cs.borne_de(t, 205), cs.Contexte(), mois=(2026, 12))
        v = self.vue(D(2026, 12, 4), 200, [t], [b])
        self.assertEqual((v["initial"]["date"], v["initial"]["retenue_l"]), ("2026-12-04", 200))
        f = v["final"]
        self.assertEqual((f["date"], f["retenue_l"], f["gardiennage_l"], f["source"], f["mention"]),
                         ("2026-12-28", 205, 205, "Ticket refueling (niveau après)", "livraison non confirmée"))

    def test_marsassoum_ticket_refuse_et_son_motif(self):
        t = tk(D(2026, 12, 17), 300, 100, 210, ref="FUEL-261214-AJ")
        r = self.vue(D(2026, 11, 25), 300, [t])["tickets_refuses"]
        self.assertEqual((r["nb"], r["libelle"], r["motifs"]), (1, "1 : FUEL-261214-AJ (17/12)", "niveau après incohérent (écart −190 L)"))

    def test_un_ticket_refuse_loin_de_la_borne_est_liste_aussi(self):
        bon = cs.Donnee(D(2026, 12, 28), cs.RELEVE_ENOC, stock_l=150)
        b = cs.bilan_mesure(borne(D(2026, 11, 30), 300, "CLOTURE_NOV"), cs.borne_de(bon, 150), cs.Contexte(), mois=(2026, 12))
        v = self.vue(D(2026, 11, 30), 300, [tk(D(2026, 12, 3), 300, 100, 210), tk(D(2026, 11, 29), 300, 100, 210, ref="NOV"), bon], [b])
        self.assertEqual([x["ref"] for x in v["tickets_refuses"]["liste"]], ["FUEL-1"])            # celui de novembre n'est pas du mois
        self.assertEqual((v["final"]["terrain_l"], v["final"]["source"]), (150, "Relevé ENOC"))

    def test_chaque_source_a_sa_quantite_ce_jour_la(self):
        d = [cs.Donnee(D(2026, 12, 30), cs.RELEVE_ENOC, stock_l=150), cs.Donnee(D(2026, 12, 30), cs.GARDIENNAGE, stock_l=170), tk(D(2026, 12, 30), 100, 60, 160)]
        b = cs.bilan_mesure(borne(D(2026, 11, 30), 300, "CLOTURE_NOV"), cs.borne_de(d[0], 150), cs.Contexte(), mois=(2026, 12))
        f = self.vue(D(2026, 11, 30), 300, d, [b])["final"]
        self.assertEqual((f["retenue_l"], f["terrain_l"], f["gardiennage_l"]), (150, 150, 170))

    def test_ticket_sans_niveau_apres(self):
        t = tk(D(2026, 12, 28), 100, 60, None)
        b = cs.bilan_mesure(borne(D(2026, 11, 30), 300, "CLOTURE_NOV"), cs.borne_de(t, 160), cs.Contexte(), mois=(2026, 12))
        self.assertEqual(self.vue(D(2026, 11, 30), 300, [t], [b])["final"]["source"], "Ticket refueling (niveau avant + quantité)")

    def test_dernier_releve_connu_sans_fermer_le_mois(self):
        """§ 3.4 : le relevé du 10/12 est montré à sa date, la date finale reste vide (C7)."""
        bon, refuse = tk(D(2026, 12, 10), 100, 105, 205), tk(D(2026, 12, 20), 300, 100, 210, ref="FUEL-2")
        estime = cs.Donnee(D(2026, 12, 22), cs.RELEVE_ENOC, stock_l=90, estimee=True)
        v = self.vue(D(2026, 11, 19), 106.1, [bon, refuse, estime])
        d = v["dernier"]
        self.assertEqual((d["date"], d["quantite_l"], d["source"], d["ref"], d["ferme_le_mois"]), ("2026-12-10", 205, "Ticket refueling (niveau après)", "FUEL-1", False))
        self.assertEqual(d["remarque"], "trop tôt pour fermer le mois : relevé attendu entre le 16/12/2026 et le 05/01/2027")
        f = v["final"]
        self.assertEqual((f["date"], f["retenue_l"], f["source"]), (None, None, "PÉRIODE OUVERTE (42 j depuis le relevé de départ)"))

    def test_dernier_releve_sans_rien_de_neuf_ou_periode_fermee(self):
        d = self.vue(D(2026, 11, 19), 106.1)["dernier"]
        self.assertEqual((d["date"], d["quantite_l"], d["source"], d["remarque"]), ("2026-11-19", 106.1, "Clôture de novembre (CK)", "relevé de départ : aucun relevé valable depuis"))
        tot, fin = cs.Donnee(D(2026, 12, 8), cs.RELEVE_ENOC, stock_l=250), cs.Donnee(D(2026, 12, 28), cs.RELEVE_ENOC, stock_l=150)
        b = cs.bilan_mesure(borne(D(2026, 11, 30), 300, "CLOTURE_NOV"), cs.borne_de(fin, 150), cs.Contexte(), mois=(2026, 12))
        d = self.vue(D(2026, 11, 30), 300, [tot, fin], [b])["dernier"]
        self.assertEqual((d["date"], d["quantite_l"], d["remarque"], d["ferme_le_mois"]), ("2026-12-28", 150, None, True))


class C7Ecran(Base):
    def test_dernier_releve_et_fuel_sensor_ne_changent_aucun_calcul(self):
        from fuel_tracking.models import FuelSiteDailyFacts as F
        from fuel_tracking.services import stock_initial_sources as SI

        demarrage("SIM_01", ce=D(2026, 11, 25), ck=500, cm=450)
        self.rythme["SIM_01"] = 5
        self.base_ge("SIM_01")
        self.mois(au=AU)
        avant = self.lignes()["SIM_01"]
        for j, v in ((D(2026, 11, 30), 900), (D(2026, 12, 12), 333), (D(2026, 12, 27), 210), (D(2026, 12, 28), None)):
            F.objects.create(country="SENEGAL", data_id=990000 + j.toordinal() % 1000, site_id="SIM_01", date=j, fms_level_l=v)
        r = self.lignes()["SIM_01"]
        self.assertEqual((r["dernier_releve"]["fms_date"], r["dernier_releve"]["fms_l"]), ("2026-12-27", 210.0))
        self.assertEqual((r["stock_final_terrain"]["date"], r["stock_final_terrain"]["retenue_l"]), (None, None))
        self.assertEqual((r["moteur"]["conso_l"], r["moteur"]["statut"], r["estimation_stock"]), (avant["moteur"]["conso_l"], avant["moteur"]["statut"], avant["estimation_stock"]))
        tot = SI.totals([r], enriched=True)
        self.assertEqual((tot["dernier_releve"]["date"]["total"], tot["dernier_releve"]["fms_date"]["total"], tot["stock_final_terrain"]["date"]["total"]), (1, 1, 0))

    def test_ecran_filtres_et_stock_projete_a_part(self):
        demarrage("BKL_0098", ce=D(2026, 11, 19), ck=106.1, cm=100.26)
        demarrage("ZIG_1292", ce=D(2026, 11, 25), ck=800, cm=700)
        self.rythme["BKL_0098"] = 0.5
        ticket("FUEL-261214-AJ", "ZIG_1292", reel_le=D(2026, 12, 17), reel=300, approuve=300, av=100, ap=210)
        self.base_ge("BKL_0098", "ZIG_1292")
        self.mois(au=AU)
        rows = self.lignes()
        r = rows["BKL_0098"]
        self.assertEqual((r["stock_initial_terrain"]["date"], r["stock_initial_terrain"]["retenue_l"]), ("2026-11-19", 106.1))
        self.assertIsNone(r["stock_final_terrain"]["retenue_l"])
        self.assertEqual(r["estimation_stock"]["stock_debut_mois_l"], 100.26)                      # le stock figé et le stock projeté restent là
        self.assertAlmostEqual(r["estimation_stock"]["stock_fin_mois_l"], 100.26 - 31 * .5, places=1)
        self.assertTrue(r["estimation_stock"]["stock_fin_statut"].startswith("ESTIMÉ PROJETÉ"))
        self.assertFalse([s for s, x in rows.items() if x["stock_initial_terrain"]["date"] == "2026-12-01"])
        self.assertEqual(rows["ZIG_1292"]["tickets_refuses"]["motifs"], "niveau après incohérent (écart −190 L)")
        self.assertEqual((r["dernier_releve"]["date"], r["dernier_releve"]["quantite_l"], r["dernier_releve"]["fms_date"]), ("2026-11-19", 106.1, None))
        self.assertEqual(set(self.lignes(filtres_colonnes=json.dumps({"dernier_releve.date": ["2026-11-19"]}))), {"BKL_0098"})
        f = self.lignes(filtres_colonnes=json.dumps({"tickets_refuses.motifs": ["niveau après incohérent (écart −190 L)"]}))
        self.assertEqual(set(f), {"ZIG_1292"})

    def test_periode_d_analyse_et_plusieurs_mois(self):
        demarrage("A", ce=D(2026, 11, 25), ck=2000, cm=1900)
        self.gardien("A", D(2026, 12, 10), 1700)
        self.gardien("A", D31, 1280)
        self.gardien("A", D(2027, 1, 31), 660)
        self.base_ge("A")
        r = self.lignes(D(2026, 12, 1), D(2026, 12, 12))["A"]
        self.assertEqual((r["stock_initial_terrain"]["date"], r["stock_final_terrain"]["date"], r["stock_final_terrain"]["source"]), ("2026-11-25", "2026-12-10", "Gardiennage"))
        self.au = D(2027, 2, 6)
        self.mois(au=self.au)
        envoyer("2026-12", get_user_model().objects.get(username="ad"), D(2027, 1, 20))
        self.mois("2027-01", au=self.au)
        cache.clear()
        r = self.lignes(D1, D(2027, 1, 31))["A"]
        self.assertEqual((r["stock_initial_terrain"]["date"], r["stock_final_terrain"]["date"], r["stock_final_terrain"]["retenue_l"]), ("2026-11-25", "2027-01-31", 660))

    def test_mois_calcule_avant_cette_version(self):
        demarrage("A")
        self.base_ge("A")
        self.mois(au=AU)
        o = L.objects.get(site_id="A", mois="2026-12")
        o.detail = {k: v for k, v in o.detail.items() if k != "terrain"}
        o.save()
        cache.clear()
        b = self.lignes()["A"]["stock_initial_terrain"]
        self.assertIsNone(b["date"])
        self.assertIn("relancer le calcul du mois", b["motif"])


class C10VerdictSurUneConsoMesuree(Base):
    def test_conso_projetee_ou_nulle_sans_verdict(self):
        for s, fb, th, cm in (("BKL_0086", 48.5, 0.06, 400), ("ORG_0581", 193, 0, 400), ("MESURE", 600, 20, 1000)):
            demarrage(s, ck=cm, cm=cm)
            Dem.objects.filter(site_id=s).update(conso_finance_l=fb)
            self.rythme[s] = th
        self.gardien("MESURE", D31, 380)
        self.base_ge("BKL_0086", "ORG_0581", "MESURE")
        self.au = D(2027, 1, 5)
        self.mois()
        with mock.patch("fuel_tracking.services.fuel_targets_calc.targets_for", return_value={
                "fichier": "T", "date_facture": "x", "sites": {s: {"methode": "KPIs par site", "target_mensuel_l": 50.0} for s in ("BKL_0086", "ORG_0581", "MESURE")}}):
            rows = self.lignes()
        for s in ("BKL_0086", "ORG_0581"):
            for bloc in ("analyse_mensuelle", "analyse_target"):
                a = rows[s][bloc]
                self.assertEqual((a["alerte"], a["alerte_nd"]), (None, "conso non mesurée"), (s, bloc))
                self.assertIn("Aucun verdict", a["alerte_detail"])
        self.assertLess(abs(rows["BKL_0086"]["analyse_mensuelle"]["delta_l"]), 50)                # sous le seuil, et pourtant aucun « Conforme »
        m = rows["MESURE"]["analyse_mensuelle"]
        self.assertEqual((m["alerte"], m["alerte_nd"], m["tolerance_l"], m["seuil_code"]), ("Conforme", None, 50, "50_5"))      # 620 L contre 600 L
        self.assertEqual(rows["MESURE"]["analyse_target"]["alerte"], "En écart")
        f = self.lignes(filtres_colonnes=json.dumps({"analyse_mensuelle.alerte": ["n.d. — conso non mesurée"]}))
        self.assertEqual(set(f), {"BKL_0086", "ORG_0581"})

    def test_a_qualifier_garde_un_verdict_non_certifiable_non(self):
        demarrage("AQ", ck=1000, cm=1000)
        demarrage("NC", ck=1000, cm=1000)
        Dem.objects.update(conso_finance_l=600)
        self.gardien("AQ", D31, 100)
        ticket("T", "NC", valide=D(2026, 12, 28), approuve=100, av=300, ap=400, statut="validated")
        self.base_ge("AQ", "NC")
        self.au = D(2027, 1, 5)
        self.mois()
        rows = self.lignes()
        self.assertEqual(rows["AQ"]["moteur"]["certification"], cs.A_QUALIFIER)
        self.assertEqual(rows["AQ"]["analyse_mensuelle"]["alerte"], "En écart")
        self.assertEqual((rows["NC"]["analyse_mensuelle"]["alerte"], rows["NC"]["analyse_mensuelle"]["alerte_nd"]), (None, "conso non mesurée"))


class C11LigneTotal(Base):
    def parc(self):
        for s, cm in (("A", 1000), ("B", 800), ("MOBILE", 500)):
            demarrage(s, ck=cm, cm=cm)
        ticket("CAM", "A", reel_le=D(2026, 12, 5), reel=300, approuve=300)
        ticket("CT", "A", "TOTAL_CARD", reel_le=D(2026, 12, 6), reel=120, approuve=120)
        ticket("CT2", "B", "TOTAL_CARD", reel_le=D(2026, 12, 7), reel=80, approuve=80)
        ticket("CTN", "B", "TOTAL_CARD", reel_le=D(2026, 11, 7), reel=999, approuve=999)              # novembre : hors du mois
        ticket("CAM2", "MOBILE", reel_le=D(2026, 12, 8), reel=150, approuve=150)
        self.base_ge("A", "B")
        self.mois(au=AU)

    def tot(self, lignes, cle):
        t = next(x for x in lignes if x["cle"] == cle)["totaux"]
        g = lambda b, k: t[b][k]["total"]  # noqa: E731
        return g("ravitaillement", "eydon_l"), g("ravitaillement", "carte_total_l"), g("estimation_stock", "stock_debut_mois_l")

    def test_trois_lignes_et_le_parc_boucle_avec_la_finance(self):
        self.parc()
        d = self.conso()
        lt = d["totaux_lignes"]
        self.assertEqual([(x["cle"], x["libelle"]) for x in lt],
                         [("tableau", "Total (2)"), ("hors_tableau", "Sites hors tableau (1)"), ("ensemble", "Ensemble du parc (3)")])
        self.assertEqual(self.tot(lt, "tableau"), (300, 200, 1800))
        self.assertEqual(self.tot(lt, "hors_tableau"), (150, 0, 500))
        self.assertEqual(self.tot(lt, "ensemble"), (450, 200, 2300))
        p = CC.resume("2026-12")["totaux_parc"]
        self.assertEqual((p["livraisons_l"], p["stock_debut_l"]), (650, 2300))
        self.assertEqual(d["totaux"]["ravitaillement"]["eydon_l"]["total"], 300)
        r = {x["site_id"]: x["ravitaillement"] for x in d["rows"]}
        self.assertEqual({s: (r[s]["eydon_l"], r[s]["carte_total_l"]) for s in r}, {"A": (300, 120), "B": (0, 80)})

    def test_le_total_suit_les_filtres(self):
        self.parc()
        d = self.conso(filtres_colonnes=json.dumps({"site_id": ["B"]}))
        self.assertEqual([(x["cle"], x["sites"]) for x in d["totaux_lignes"]], [("tableau", 1)])
        self.assertEqual(self.tot(d["totaux_lignes"], "tableau"), (0, 80, 800))

    def test_periode_d_analyse(self):
        self.parc()
        d = self.conso(D1, D(2026, 12, 6))
        self.assertEqual(self.tot(d["totaux_lignes"], "tableau")[:2], (300, 120))


class Divers(SimpleTestCase):
    def test_refus_en_texte_vide_ou_multiple(self):
        self.assertEqual(cs.refus_en_texte([])["libelle"], "0")
        r = cs.refus_en_texte([{"ref": "A", "jour": "2026-12-03", "motif": "x"}, {"ref": None, "jour": "2026-12-04", "motif": "y"}])
        self.assertEqual((r["libelle"], r["motifs"]), ("2 : A (03/12) ; ticket sans numéro (04/12)", "x ; y"))

    def test_non_mesuree_seulement_pour_un_mois(self):
        self.assertIsNone(MU.non_mesuree({"type": "ANALYSE", "conso_mesuree": False}))
        self.assertIsNone(MU.non_mesuree(None))
        self.assertIn("Aucun verdict", MU.non_mesuree({"type": "MOIS", "motif": "période ouverte"}))

    def test_seuils_par_defaut(self):
        self.assertEqual((S.SEUIL_TARGET_DEFAUT, S.SEUIL_MENSUEL_DEFAUT, S.SEUIL_ALERTE_DEFAUT), ("50_5",) * 3)
        self.assertIn("200_0", S.SEUILS_TARGET)
        self.assertEqual(timedelta(days=cs.FENETRE_AVANT_J).days, 15)


class PointsA(Base):
    """A1, A7, A8, A9 et les filtres de A11."""
    def parc(self):
        demarrage("OK1", ck=800, cm=800)
        demarrage("SOL", ck=0, cm=0, sans_cuve=True)
        demarrage("SOLSTOCK", ck=40, cm=40, sans_cuve=True)
        for s in ("SOL", "SOLSTOCK"):
            ticket(f"T-{s}", s, reel_le=D(2026, 12, 10), reel=130, approuve=130)
        ticket("NC", "OK1", valide=D(2026, 12, 26), approuve=100, statut="validated")
        self.base_ge("OK1", "ABSENT")

    def test_a1_un_seul_perimetre_et_les_sites_hors_chaine_a_part(self):
        self.parc()
        self.mois(au=AU)
        p = self.conso()["vue_ensemble"]
        pe, ce = p["perimetre"], p["certification"]
        r = CC.resume("2026-12")
        self.assertEqual(sum(x["sites"] for x in pe["exclus"]), r["controles"]["non_calculables"]["nb"])
        self.assertEqual((pe["sites"], ce["sites"]), (pe["calcules"] + r["controles"]["non_calculables"]["nb"],) * 2)
        self.assertEqual([x["motif"] for x in pe["hors_chaine"]["motifs"] if "ABSENT" in x["ids"]], ["absent de la clôture de novembre (import S5)"])

    def test_tous_les_motifs_sont_dits_et_leur_somme_est_le_total(self):
        """30/12/2026 : la carte s'arrêtait aux 4 premiers motifs, 5 sites sur 125 restaient sans explication."""
        sites = [f"SIM_{k}" for k in range(6)]
        for s in sites:
            demarrage(s, ck=500, cm=500)
            self.rythme[s] = None                       # ni heures, ni CPH, ni mois précédent : conso n.d.
        self.base_ge(*sites)
        self.mois(au=AU)
        n = iter(range(1000))
        with mock.patch.object(MU, "motif_court", side_effect=lambda m: f"motif {next(n)}"):      # six motifs différents
            p = self.conso()["vue_ensemble"]
        i = next(x for x in p["indicateurs"] if x["cle"] == "conso_variation_l")
        self.assertEqual((i["sites_nd"], len(i["motif_nd"].split(" ; "))), (6, 6))
        e = p["perimetre"]["exclus"]
        self.assertEqual((sum(x["sites"] for x in e), sorted(s for x in e for s in x["ids"])), (6, sites))

    def test_chaque_motif_a_son_titre_et_son_action(self):
        for brut in ("conso négative de 12 L", "livraison sur un site sans GE ni cuve (S5)", "non estimable : 0 L/j alors que le site a reçu 400 L", "GE : 0 L/j alors que la cuve contient 80 L",
                     "non estimable : une source voit le GE tourner", "conso non estimable jusqu'au 31/12", "relevé de départ du 05/12", "stock au 1er non figé", "aucun relevé réel"):
            x = MU.motif_clair(MU.motif_court(brut))
            self.assertTrue(x["a_faire"] and len(x["titre"]) < 60, (brut, x))
        self.assertEqual(MU.motif_clair("motif nouveau"), {"titre": "motif nouveau", "a_faire": None})

    def test_a1_non_confirmees_du_mois_seulement(self):
        self.parc()
        ticket("JANV", "OK1", valide=D(2027, 1, 3), approuve=70, statut="validated")
        self.mois(au=D(2027, 1, 5))
        r = CC.resume("2026-12")["livraisons_non_confirmees"]
        self.assertEqual((r["demandes"], r["livraisons_l"], r["net_l"]), (1, 100, 100))
        self.assertEqual(CC.texte_non_confirmees(r), "1 demande(s) sur 1 site(s) : 100 L de livraisons, 0 L de rajouts, 0 L de retraits, soit 100 L net")

    def test_a1_conso_estimee_une_seule_definition(self):
        self.parc()
        self.gardien("OK1", D(2026, 12, 20), 400)
        self.mois(au=AU)
        r = CC.resume("2026-12")
        e = r["conso_estimee"]
        self.assertAlmostEqual(e["litres"] + e["mesuree_l"] + e["regularisations_l"], r["totaux"]["conso_declaree_l"], places=0)

    def test_a7_un_seul_chiffre_et_sa_ligne_finance(self):
        from fuel_tracking.services import demandes_enoc as DE

        self.parc()
        self.mois(au=AU)
        h = CC.resume("2026-12")["sites_hors_ge"]
        self.assertEqual(h, {"sites": 2, "litres": 260, "avec_stock": 1, "litres_avec_stock": 130})
        d = self.conso()
        k = d["kpis_closing"]["kpis"]["livraisons_sans_cuve_l"]
        self.assertEqual((k["valeur"], k["deja_comptees_l"], k["libelle"]), (260, 130, CC.LIB_HORS_GE))
        m = [x for x in DE.liste("2026-12") if CC.MOTIF_HORS_GE in x["motif"]]
        self.assertEqual(({x["site_id"] for x in m}, sum(x["quantite_l"] for x in m)), ({"SOL", "SOLSTOCK"}, 260))
        wb = openpyxl.load_workbook(BytesIO(CL.fichier_mois("2026-12")[1]), data_only=True)
        fin = {x[0]: x[1] for x in wb["Finance"].iter_rows(values_only=True) if x[0]}
        self.assertEqual(fin[CC.LIB_HORS_GE], 260)
        ws = wb["Export Finance par site"]
        i = [c.value for c in ws[1]].index("Livraisons, sites sans GE ni cuve, hors conso ESCO (L)")
        self.assertEqual(sum(x[i] or 0 for x in ws.iter_rows(min_row=2, values_only=True) if x[0] in ("SOL", "SOLSTOCK", "OK1")), 260)
        b = CC.resume("2026-12")
        self.assertLessEqual(abs(b["bilan"]["check_l"]), 1)                                  # la ligne est à part : le bilan ne bouge pas

    def test_a8_demande_realisee_en_novembre_et_site_non_reconnu(self):
        from fuel_tracking.models import FuelEnocQualifiedMovement as EQ
        from fuel_tracking.services import demandes_enoc as DE

        self.parc()
        t = ticket("FUEL-261205-WX", "OK1", valide=D(2026, 12, 5), reel_le=D(2026, 11, 29), reel=200, approuve=200)
        self.assertEqual(t.actual_operation_at.date(), D(2026, 11, 29))
        ticket("VIEUX", "OK1", valide=D(2026, 11, 20), reel_le=D(2026, 11, 21), reel=50, approuve=50)
        ticket("INC", None, reel_le=D(2026, 12, 3), reel=30, approuve=30)
        EQ.objects.filter(enoc_reference="INC").update(site_id="NDIOGNICK")
        self.mois(au=AU)
        d = {x["ref"]: x for x in DE.liste("2026-12")}
        self.assertEqual((d["FUEL-261205-WX"]["decision"], d["FUEL-261205-WX"]["motif"], d["FUEL-261205-WX"]["compte_l"]), ("Exclue", "exclue, réalisée en novembre", 0))
        self.assertNotIn("VIEUX", d)
        self.assertIn("« NDIOGNICK »", d["INC"]["motif"])

    def test_a8_correspondance_de_nom(self):
        from core.models import Site
        from fuel_tracking.services.stock_registry import SiteResolver

        Site.objects.create(site_id="KLK_2732", name="MAKA_GOUYE_OUOLOF BTS")
        r = SiteResolver()
        self.assertEqual([r.resolve_enoc(x) for x in ("MAKA_GOUYE_OUOLOF", "klk-2732", "NDIOGNICK", None)], ["KLK_2732", "KLK_2732", None, None])
        self.assertIsNone(r.resolve("MAKA_GOUYE_OUOLOF"))                                      # les autres imports ne changent pas

    def test_a8_filtre_avec_mouvements(self):
        self.parc()
        self.mois(au=AU)
        f = lambda x: {y["site_id"] for y in self.get("/api/fuel-tracking/chaine-comptable/", mois="2026-12", lignes="sites", filtre=x)["lignes"]}  # noqa: E731
        self.assertEqual(f("mouvements"), {"OK1", "SOLSTOCK"})                                  # SOL : livré, mais rien de retenu
        self.assertEqual(f("hors_ge"), {"SOL", "SOLSTOCK"})

    def test_a9_coherence_inventaire(self):
        rows = [{"site_id": s, "inventaire": {"statut_facture_ge": st}, "estimation_stock": {"stock_debut_mois_l": q}} for s, st, q in (
            ("GE", "Site facturé sans GE", None), ("STOCK", "Site Hors Scope ESCO", 505), ("BON", "Site facturé sans GE", 0),
            ("AVEC", "Site facturé avec GE", 900), ("VIDE", None, 10))]
        self.base_ge("GE")
        S.coherence_inventaire(rows)
        c = {r["site_id"]: (r["inventaire"]["coherence_inventaire"], r["inventaire"]["coherence_motif"]) for r in rows}
        self.assertEqual({s: v for s, (v, _m) in c.items()}, {"GE": "À vérifier", "STOCK": "À vérifier", "BON": "Cohérent", "AVEC": "Cohérent", "VIDE": None})
        self.assertEqual(c["STOCK"][1], "stock au 1er de 505 L, alors que le statut est « Site Hors Scope ESCO »")
        self.assertEqual(c["VIDE"][1], "statut de facturation absent de la Base GE")

    def test_a11_filtre_par_plage(self):
        for s, cm in (("ZERO", 0), ("PETIT", 80), ("GRAND", 800)):
            demarrage(s, ck=cm, cm=cm)
        self.base_ge("ZERO", "PETIT", "GRAND")
        self.mois(au=AU)
        f = lambda *x: set(self.lignes(filtres_colonnes=json.dumps({"estimation_stock.stock_debut_mois_l": list(x)})))  # noqa: E731
        self.assertEqual((f("plage:0"), f("plage:1-100"), f("plage:>100"), f("plage:<0")), ({"ZERO"}, {"PETIT"}, {"GRAND"}, set()))
        self.assertEqual(f("plage:0", "plage:>100"), {"ZERO", "GRAND"})
        self.assertEqual(f("sauf:0"), {"PETIT", "GRAND"})

    def test_commande_de_verification(self):
        from io import StringIO

        from django.core.management import call_command

        from fuel_tracking.models import FuelSiteDailyFacts as F

        self.parc()
        F.objects.bulk_create([F(country="Senegal", data_id=1, site_id="OK1", date=j, dse_runtime_h=5, dg_on_runtime_h=5)
                               for j in cs.jours(D(2026, 11, 20), AU - timedelta(days=1))])
        self.mois(au=AU)
        out = StringIO()
        with mock.patch.object(timezone, "localdate", side_effect=lambda *a, **k: AU):
            with contextlib.suppress(SystemExit):                                              # KO attendus : novembre n'est pas importé ici
                call_command("verifier_corrections_decembre", stdout=out)
        t = out.getvalue()
        for x in ("C6 v5", "C7 v5", "C8 v5", "C9 v5", "C10 v5", "C11 v5", "A7 v5", "A8 v5", "A9 v5"):
            self.assertIn(x, t)
        self.assertNotIn("[KO  ] C", "\n".join(y for y in t.splitlines() if " v5" in y))
        self.assertNotRegex(t, r"Error|Exception|illisible")
        F.objects.all().delete()
        out = StringIO()
        with mock.patch.object(timezone, "localdate", side_effect=lambda *a, **k: AU):
            with contextlib.suppress(SystemExit):
                call_command("verifier_corrections_decembre", stdout=out)
        self.assertRegex(out.getvalue(), r"\[KO  \] C9 v5  Heures de marche reçues[^\n]*\n +aucune heure de marche en base")

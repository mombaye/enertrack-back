"""Note de l'Energy Desk du 31/12/2026 : tri, moyennes, fin de période et incohérences du tableau « Sites à traiter ». Données fictives."""
from __future__ import annotations

import json
from types import SimpleNamespace as O

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import conso_column_filters as CF
from fuel_tracking.services import lecture_tableau as LT
from fuel_tracking.services import stock_initial_sources as S
from fuel_tracking.tests_chaine_comptable import demarrage
from fuel_tracking.tests_corrections_decembre import ticket
from fuel_tracking.tests_corrections_restantes import D
from fuel_tracking.tests_version5 import CONSO
from fuel_tracking.tests_version6 import AU, Base

FIN = D(2026, 12, 31)


class FinDePeriode(SimpleTestCase):
    def etat(self, dernier=None, fin=None, **k):
        r = LT.fin_de_periode({"dernier_releve": {"date": dernier, "motif": "import S5 absent"}, "stock_final_terrain": {"date": fin}}, FIN, **k)
        return r["etat"], r["niveau"], r["jours"]

    def test_les_cinq_etats_et_leurs_bornes(self):
        self.assertEqual(self.etat("2026-12-28", "2026-12-28"), ("Fermée", "vert", None))
        self.assertEqual(self.etat("2026-12-01"), ("Ouverte, moins de 31 j", "gris", 30))
        self.assertEqual(self.etat("2026-11-30"), ("Ouverte, 31 à 45 j", "ambre", 31))
        self.assertEqual(self.etat("2026-11-16"), ("Ouverte, 31 à 45 j", "ambre", 45))
        self.assertEqual(self.etat("2026-11-15"), ("Ouverte, 46 j et plus", "rouge", 46))
        self.assertEqual(self.etat("2026-11-05")[2], 56)                                            # MBR_0638
        self.assertEqual(self.etat(None), ("Pas de stock de départ", "rouge", None))
        self.assertEqual(LT.fin_de_periode({"boost": {"palier": 1}}, FIN)["niveau"], "hors")

    def test_un_mois_pas_calculable_ou_un_ancien_calcul_ne_dit_rien(self):
        self.assertEqual(self.etat(None, indisponible="mois précédent pas envoyé"), (None, None, None))
        self.assertEqual(self.etat(None, sans_stock=False), (None, None, None))                      # stock connu, relevé pas encore recalculé

    @override_settings(FUEL_URGENCE_AMBRE_J=20, FUEL_URGENCE_ROUGE_J=40)
    def test_les_seuils_se_reglent(self):
        self.assertEqual(self.etat("2026-12-01"), ("Ouverte, 20 à 39 j", "ambre", 30))

    @override_settings(FUEL_URGENCE_AMBRE_J=50, FUEL_URGENCE_ROUGE_J=40)
    def test_des_seuils_a_l_envers_sont_ignores(self):
        self.assertEqual(LT.seuils_jours(), (31, 46))


class Tri(SimpleTestCase):
    def test_vides_a_la_fin_dans_les_deux_sens(self):
        idx = {"A": {"x.v": "10"}, "B": {"x.v": ""}, "C": {"x.v": "-3.5"}, "D": {"x.v": "9"}, "E": {"x.v": "n.d. — borne estimée"}}
        rows = [{"site_id": s} for s in "ABCDE"]
        ordre = lambda desc: "".join(r["site_id"] for r in CF.trier(rows, idx, ("x.v", desc)))  # noqa: E731
        self.assertEqual((ordre(False), ordre(True)), ("CDAEB", "EADCB"))

    def test_parametre(self):
        self.assertEqual(CF.parse_tri("fin_periode.etat:desc"), ("fin_periode.jours", True))
        self.assertEqual(CF.parse_tri("site_id:asc"), ("site_id", False))
        self.assertEqual([CF.parse_tri(x) for x in (None, "", "site_id", "site_id:x", "x.y:asc")], [None] * 5)


class Incoherences(SimpleTestCase):
    """Un bilan juste (200 + 500 − 100 = 600 L), puis un seul chiffre faux à la fois."""
    def ligne(self, av=None, mu=None, mes=None, **x):
        m = {"debut": "2026-11-30", "fin": "2026-12-22", "bilans": 1, "variation_l": 600, "conso_theorique_l": 491, "stock_debut_l": 200, "entrees_l": 500, "pertes_l": 0, "stock_fin_l": 100, **(mes or {})}
        return {"moteur": {"mesure": m, "statut_bilan": cs.A_QUALIFIER, "certification": cs.A_QUALIFIER, "certification_libelle": "À qualifier", "certifie": False,
                           "bilan_terrain": {"debut": m["debut"], "fin": m["fin"], "ecart_l": 109, "seuil_l": 50}, **(mu or {})},
                "analyse_variation": {"variation_mesuree_l": 600, "theorique_mesuree_l": 491, "delta_mesure_l": -109, "dans_seuil": False, **(av or {})},
                "estimation_theorique": {"tm_dg_on_h": 190, "tm_retenu_h": 193.6, "tm_source": "Index Compteur FMS"}, **x}

    def codes(self, *a, **k):
        return LT.incoherences(self.ligne(*a, **k))["codes"]

    def test_un_bilan_juste_n_a_rien(self):
        self.assertIsNone(self.codes())
        self.assertEqual(LT.incoherences({})["nb"], 0)

    def test_chaque_regle(self):
        self.assertEqual(self.codes(mu={"statut_bilan": cs.CERTIFIE, "certifie": True}), "D1")
        self.assertEqual(self.codes(mu={"bilan_terrain": {"debut": "2026-11-30", "fin": "2026-12-22", "ecart_l": 109, "seuil_l": 60}}), "D2")
        self.assertEqual(self.codes(av={"variation_mesuree_l": -600, "delta_mesure_l": None}, mes={"stock_fin_l": 1300}), "D3")
        self.assertEqual(self.codes(mes={"entrees_l": 900}), "V")
        self.assertEqual(self.codes(av={"delta_mesure_l": 22}), "Δ")
        self.assertEqual(self.codes(stock_final_terrain={"date": "2026-12-22", "retenue_l": 140}), "V")
        r = LT.incoherences({**self.ligne(), "estimation_theorique": {"tm_dg_on_h": 0, "tm_retenu_h": 193.6, "tm_source": "Index Compteur FMS"}})
        self.assertEqual((r["codes"], r["liste"][0]["colonnes"]), ("D8", ["estimation_theorique.tm_dg_on_h"]))
        self.assertIn("temps retenu : 193,6 h (Index Compteur FMS)", r["liste"][0]["motif"])

    def test_un_ecart_deja_qualifie_n_est_pas_une_contradiction(self):
        self.assertIsNone(self.codes(mu={"statut_bilan": cs.CERTIFIE_ECART_QUALIFIE, "certifie": True}))


class Base2(Base):
    def test_la_variation_se_lit_entre_les_deux_releves_pas_sur_les_colonnes_du_mois(self):
        """Cas de la note : 200 L livrés après le dernier relevé. La colonne Livraisons les montre, la variation et le DELTA ne les lisent pas."""
        for s in ("AVEC", "SANS"):
            demarrage(s, ck=600, cm=600)
            self.gardien(s, D(2026, 12, 20), 300)
        ticket("APRES", "AVEC", reel_le=D(2026, 12, 28), reel=200, approuve=200)
        demarrage("OUVERT", ck=600, cm=600)
        self.base_ge("AVEC", "SANS", "OUVERT")
        self.mois(au=AU)
        cache.clear()
        x = self.lignes()
        a, b = x["AVEC"]["analyse_variation"], x["SANS"]["analyse_variation"]
        self.assertEqual((x["AVEC"]["ravitaillement"]["eydon_l"], x["SANS"]["ravitaillement"]["eydon_l"]), (200, 0))
        self.assertEqual((a["variation_mesuree_l"], a["delta_mesure_l"]), (b["variation_mesuree_l"], b["delta_mesure_l"]))
        base = a["variation_mesuree_base"]
        self.assertEqual((base["fin"], base["entrees_l"], base["pertes_l"]), ("2026-12-20", 0, 0))
        self.assertAlmostEqual(base["stock_debut_l"] + base["entrees_l"] - base["pertes_l"] - base["stock_fin_l"], a["variation_mesuree_l"], places=2)
        self.assertLess(a["theorique_mesuree_l"], x["AVEC"]["estimation_theorique"]["conso_theorique_l"] or 1e9)      # 20 jours, contre tout le mois
        self.assertAlmostEqual(a["delta_mesure_l"], a["theorique_mesuree_l"] - a["variation_mesuree_l"], places=2)
        self.assertEqual({s: r["incoherences"]["codes"] for s, r in x.items()}, dict.fromkeys(x))
        self.assertEqual({s: r["fin_periode"]["etat"] for s, r in x.items()}, {"AVEC": "Fermée", "SANS": "Fermée", "OUVERT": x["OUVERT"]["fin_periode"]["etat"]})
        self.assertGreater(x["OUVERT"]["fin_periode"]["jours"], 29)

    def test_filtre_tri_et_totaux_sur_tous_les_sites(self):
        for s, l in (("A", 500), ("B", 100), ("C", 300)):
            demarrage(s, ck=600, cm=600)
            self.gardien(s, D(2026, 12, 20), l)
        demarrage("Z", ck=600, cm=600)
        self.base_ge("A", "B", "C", "Z")
        self.mois(au=AU)
        cache.clear()
        col = "stock_final_terrain.retenue_l"
        pages = lambda sens: [r["site_id"] for p in (1, 2) for r in self.get(CONSO, date_debut="2026-12-01", date_fin="2026-12-31", tri_colonne=f"{col}:{sens}", page_size=2, page=p)["rows"]]  # noqa: E731
        self.assertEqual((pages("asc"), pages("desc")), (["B", "C", "A", "Z"], ["A", "C", "B", "Z"]))
        d = self.conso(filtres_colonnes=json.dumps({"fin_periode.etat": ["Fermée"]}), tri_colonne=f"{col}:desc")
        self.assertEqual(([r["site_id"] for r in d["rows"]], d["totaux"]["stock_final_terrain"]["retenue_l"]["total"]), (["A", "C", "B"], 900))
        self.assertEqual({k: d["totaux"]["fin_periode"]["etat"][k] for k in ("total", "sites")}, {"total": 3, "sites": 3})
        self.assertEqual(d["seuils_urgence_j"], {"ambre": 31, "rouge": 46})
        self.assertEqual(self.conso(tri_colonne=f"{col}:asc")["vue_ensemble"]["certification"], self.conso()["vue_ensemble"]["certification"])      # un tri n'est pas un filtre


class Moyennes(SimpleTestCase):
    def test_un_cph_se_moyenne_et_un_volume_s_additionne(self):
        t = S.totals([{"estimation_theorique": {"cph_l_h": 2, "conso_theorique_l": 100}}, {"estimation_theorique": {"cph_l_h": 3, "conso_theorique_l": 50}},
                      {"estimation_theorique": {"cph_l_h": None}}], enriched=True)["estimation_theorique"]
        self.assertEqual(t["cph_l_h"], {"total": None, "sites": 2, "moyenne": 2.5})
        self.assertEqual(t["conso_theorique_l"], {"total": 150, "sites": 2})
        for bloc, champs in S.MOYENNE_FIELDS.items():
            for c in champs:
                self.assertTrue(S.NON_ADDITIF.search(f"{bloc}.{c}"), f"{bloc}.{c} : ni somme, ni moyenne")

    def test_base_vide_quand_les_bilans_ne_se_suivent_pas(self):
        b = lambda d, f, **k: O(debut_jour=d, fin_jour=f, debut_stock_l=100, fin_stock_l=50, entrees_l=0, pertes_qualifiees_l=None, **k)  # noqa: E731
        self.assertEqual(LT.base_variation([b(D(2026, 12, 10), D(2026, 12, 20)), b(D(2026, 12, 1), D(2026, 12, 10))]), {"stock_debut_l": 100, "stock_fin_l": 50, "entrees_l": 0, "pertes_l": 0})
        self.assertEqual(LT.base_variation([b(D(2026, 12, 1), D(2026, 12, 10)), b(D(2026, 12, 12), D(2026, 12, 20))]), {})

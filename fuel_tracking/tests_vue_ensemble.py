"""Vue Analyste « Vue d'ensemble » (refonte Suivis Consommations, 17/12/2026)."""
from datetime import date

from django.core.cache import cache
from django.test import TestCase

from fuel_tracking.services.regle_certification import certifier
from fuel_tracking.services.vue_ensemble import HIST_KEY, vue_ensemble


def row(alerte=None, theo=None, var=None, vole=None, eydon=None, fin=None, tm=None, p=None, boost=False):
    r = {"analyse_variation": {"alerte": alerte, "conso_theorique_retenue_l": theo, "variation_l": var,
                               "certification": certifier(theo, var)},
         "ravitaillement": {"vole_l": vole, "eydon_l": eydon}, "stock_final_sources": {"retenue_l": fin},
         "estimation_theorique": {"tm_retenu_h": tm, "p_retenue_kw": p}}
    if boost:
        r["boost"] = {"sous_palier": "Pure Solar boosté"}
    return r


class VueEnsembleTests(TestCase):
    def setUp(self):
        cache.clear()
        self.rows = [row("Conforme", 100, 98, eydon=200, fin=300, tm=10, p=5),
                     row("En écart", 100, 400, vole=50, fin=100, tm=10, p=5),
                     row("Variation négative", 80, -30, tm=8),
                     row(None, None, 50),                 # sans théorique
                     row(None, 60, None, tm=6, p=4),      # sans variation
                     row(None, None, None, eydon=90, boost=True)]   # site boosté : hors compteurs
        self.synth = {"vol_probable_l": {"valeur": 50.0}, "estimation_stock_fin_l": {"valeur": 1200.0},
                      "stock_initial_l": {"valeur": 1000.0}, "livree_l": {"valeur": 200.0}, "autre_l": {"valeur": 10.0},
                      "stock_final_l": {"valeur": 400.0}, "perdue_l": {"valeur": 50.0}, "conso_releves_l": {"valeur": 700.0},
                      "check_l": {"valeur": 60.0}, "nb_sites": {"valeur": 3432}, "nb_sites_ge": {"valeur": 5}}
        self.analyse = {"total": {"conso_theorique_l": 340.0, "sites_theorique": 4, "variation_l": 518.0, "sites_variation": 4},
                        "meme_perimetre": {"sites": 3, "variation_pct_theorique": 167.4, "delta_l": -188.0}}

    def test_compteurs(self):
        v = vue_ensemble(self.rows, self.synth, self.analyse, date(2026, 11, 1), date(2026, 11, 30))
        c = v["certification"]
        self.assertEqual((c["sites"], c["certifies"], c["pct_certifies"]), (5, 1, 20))
        self.assertEqual(c["non_certifies"], {"total": 2, "ecart": 1, "variation_negative": 1, "garde_fou": 0})
        self.assertEqual(c["regle_version"], "R1-2026-12-17")
        self.assertEqual(c["ancien_statut"]["changent_de_statut"], 0)
        self.assertEqual(c["non_calculables"], {"total": 2, "sans_theorique": 1, "sans_variation": 1})
        self.assertIsNone(c["certifies_manuellement"])
        self.assertEqual(v["sites_boostes"]["sites"], 1)
        ind = {i["cle"]: i for i in v["indicateurs"]}
        self.assertEqual((ind["livraisons_l"]["valeur"], ind["livraisons_l"]["sites"]), (200.0, 1))   # site boosté exclu
        self.assertEqual(ind["vol_probable_l"]["sites"], 1)
        self.assertEqual(ind["mesure_theorique_pct"]["valeur"], 167.4)
        b = {l["cle"]: l["valeur"] for l in v["bilan"]["lignes"]}
        self.assertEqual(b["sorties_l"], 810.0)   # 1000 + 200 + 10 − 400
        self.assertIsNone(b["appoint_initial_l"])
        q = {x["libelle"]: x["sites"] for x in v["qualite"]}
        self.assertEqual((q["Temps de marche disponible"], q["Puissance retenue disponible"], q["Variation de stock calculable"]), (4, 3, 4))
        self.assertEqual([e["etat"] for e in v["cloture"]], ["en_cours", "en_cours", "a_venir", "a_venir"])
        self.assertEqual(v["cloture"][0]["detail"], "2 / 5 sites relevés")

    def test_historique(self):
        cache.set(HIST_KEY + "2026-10", {"conso_theorique_l": 300.0}, None)
        v = vue_ensemble(self.rows, self.synth, self.analyse, date(2026, 11, 1), date(2026, 11, 30), enregistrer=True)
        ind = {i["cle"]: i for i in v["indicateurs"]}
        h = ind["conso_theorique_l"]["historique"]
        self.assertEqual([x["mois"] for x in h], ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"])
        self.assertEqual([x["valeur"] for x in h], [None, None, None, None, 300.0, 340.0])   # mois non calculé : None
        self.assertEqual(ind["conso_theorique_l"]["ecart_mois_precedent"], 40.0)
        self.assertIsNone(ind["conso_variation_l"]["ecart_mois_precedent"])
        self.assertEqual(cache.get(HIST_KEY + "2026-11")["conso_theorique_l"], 340.0)

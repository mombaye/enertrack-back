"""Contrôle CPH, lecture simple (29/12/2026) : groupes, CPH réel, totaux sur les mêmes sites, filtre et tri. Sites et litres fictifs."""
from datetime import date, timedelta
from decimal import Decimal as D
from unittest import mock

from django.test import SimpleTestCase, TestCase

from fuel_tracking import tests as T
from fuel_tracking import views_cph as V
from fuel_tracking.services import cph_controle as CC
from fuel_tracking.services import cph_conso_retenue as R
from fuel_tracking.services import cph_engine as E
from fuel_tracking.tests_chaine_comptable import admin

NOV = (date(2026, 11, 1), date(2026, 11, 30))
DEC = (date(2026, 12, 1), date(2026, 12, 31))


def site(sid, retenue, theo=600, heures=200, unique=None, bornes=NOV, valeurs=None, **k):
    """Ligne du moteur CPH passée par la vraie comparaison à Suivi Conso Fuel."""
    from fuel_tracking.services.regle_certification import certifier

    r = {"site_id": sid, "perimetre": E.PERIMETRE_GE, "conso_theorique_l": D("555"), "cph_days": 30, "runtime_total_h": D("999"), "rapprochement": None,
         "rapprochement_statut": E.R_DONNEES_INCOMPLETES, **k}
    v = {"retenue_l": retenue, "conso_comparee_l": retenue, "theorique_l": theo, "theorique_comparee_l": theo, "ecart_l": None if retenue is None or theo is None else retenue - theo, "heures_h": heures, "heures_comparees_h": heures, "cph_l_h": 3, "enoc": True, "type": "MOIS" if unique else None,
         "mesurable": True if unique else None, "certification_unique": unique, "certification": None if unique else certifier(theo, retenue, jour=bornes[1]), **(valeurs or {})}
    R.appliquer([r], *bornes, valeurs={sid: v})
    return r


class GroupesTests(TestCase):
    def test_chaque_site_dans_un_seul_groupe(self):
        self.assertEqual(CC.groupe(site("A", 900)), CC.SUR)
        self.assertEqual(CC.groupe(site("B", 300)), CC.SOUS)
        self.assertEqual(CC.groupe(site("C", 620)), CC.DANS_SEUIL)
        self.assertEqual(CC.groupe(site("D", None)), CC.NON_CONTROLE)               # conso du stock n.d.
        self.assertEqual(CC.groupe(site("E", 620, theo=None)), CC.NON_CONTROLE)     # théorique incomplète
        self.assertIsNone(CC.groupe(site("F", 620, perimetre=E.PERIMETRE_SANS_GE)))

    def test_decembre_statut_des_bilans_terrain(self):
        nc = {"statut": "NON_CERTIFIE", "libelle": "À qualifier", "motif": "le bilan terrain du 05/11 au 31/12 dépasse son seuil"}
        self.assertEqual(CC.groupe(site("A", 630, unique=nc, bornes=DEC)), CC.BILAN)      # 30 L sur le mois : ni trop, ni trop peu
        self.assertEqual(CC.groupe(site("B", 900, unique=nc, bornes=DEC)), CC.SUR)
        self.assertEqual(CC.groupe(site("C", 900, unique={"statut": "CERTIFIE", "libelle": "Certifié"}, bornes=DEC)), CC.DANS_SEUIL)
        nd = site("D", 630, unique={"statut": "NON_CALCULABLE", "libelle": "Non certifiable", "motif": "livraison non confirmée"}, bornes=DEC)
        self.assertEqual((CC.groupe(nd), CC.cph_reel(nd)[0]), (CC.NON_CONTROLE, None))           # écart affiché, mais aucun verdict

    def test_cph_reel_ou_son_motif_jamais_zero(self):
        self.assertEqual(CC.cph_reel(site("A", 900)), (D("4.5"), None))              # 900 L ÷ 200 h
        self.assertIn("arrêt", CC.cph_reel(site("B", 300, theo=0, heures=0))[1])
        self.assertIn("négative", CC.cph_reel(site("C", -50))[1])
        self.assertIn("conso réelle n.d.", CC.cph_reel(site("D", None))[1])
        nc = site("F", 630, unique={"statut": "NON_CALCULABLE", "libelle": "Non certifiable", "motif": "livraison non confirmée"}, bornes=DEC)
        self.assertIn("livraison non confirmée", CC.cph_reel(nc)[1])                 # pas « non comparé » : l'écart est affiché sur la ligne
        self.assertIn("heures", CC.cph_reel(site("E", 900, heures=None))[1])


class SyntheseTests(TestCase):
    def test_totaux_sur_les_memes_sites(self):
        rows = [site("A", 900), site("B", 300, heures=100), site("C", 620), site("D", None), site("E", 5000, theo=None),
                site("F", 5000, perimetre=E.PERIMETRE_SANS_GE)]
        s = CC.synthese(rows)
        self.assertEqual((s["sites_compares"], s["sites_non_controles"]), (3, 2))
        self.assertEqual((s["conso_stock_l"], s["conso_theorique_l"], s["ecart_l"], s["ecart_pct"]), (1820.0, 1800.0, 20.0, 1.1))
        self.assertEqual((s["heures_h"], s["cph_reel_l_h"], s["cph_theorique_l_h"], s["cph_ecart_pct"]), (500.0, 3.64, 3.6, 1.1))
        self.assertEqual({k: (g["sites"], g["ecart_l"]) for k, g in s["groupes"].items()},
                         {CC.SUR: (1, 300.0), CC.SOUS: (1, -300.0), CC.BILAN: (0, None), CC.DANS_SEUIL: (1, 20.0), CC.NON_CONTROLE: (2, None)})
        self.assertEqual(sum(g["sites"] for g in s["groupes"].values()), 5)

    def test_aucun_site_compare_rien_n_est_a_zero(self):
        s = CC.synthese([site("D", None)])
        self.assertEqual([s[k] for k in ("conso_stock_l", "conso_theorique_l", "ecart_l", "ecart_pct", "heures_h", "cph_reel_l_h", "cph_theorique_l_h")], [None] * 7)
        self.assertEqual(CC.synthese([])["sites_compares"], 0)

    def test_part_controlee_sur_les_memes_sites_et_conso_negative_hors_du_cph(self):
        s = CC.synthese([site("A", 620), site("B", -500), site("C", None)])
        self.assertEqual((s["sites_compares"], s["sites_non_controles"], s["part_controlee_pct"], s["sites_cph"]), (2, 1, 66.7, 1))
        self.assertEqual((s["cph_reel_l_h"], s["cph_theorique_l_h"]), (3.1, 3.0))       # B : livraison manquante ou relevé faux, pas un CPH
        self.assertIsNone(CC.synthese([])["part_controlee_pct"])

    def test_bilan_non_certifie_sans_ecart_mesurable_reste_a_qualifier(self):
        """Suivi Conso dit « Non certifié » : jamais « Sans contrôle », même si l'écart du mois n'est pas mesurable."""
        r = site("A", 620, theo=None, unique={"statut": "NON_CERTIFIE", "libelle": "À qualifier", "motif": "écart hors seuil"}, bornes=DEC)
        self.assertEqual((CC.groupe(r), CC.cph_reel(r)[0]), (CC.BILAN, None))
        s = CC.synthese([r, site("B", 620)])
        self.assertEqual((s["sites_compares"], s["sites_non_controles"], s["part_controlee_pct"], s["groupes"][CC.BILAN]), (1, 0, 100.0, {"sites": 1, "ecart_l": None}))

    def test_jours_pas_encore_recus_meme_fenetre(self):
        """Mois en cours : 180 h reçues, théorique ramenée à toute la période (620 L pour 540 reçus) : le CPH réel suit la même fenêtre."""
        r = site("A", 620, theo=540, heures=180, valeurs={"heures_comparees_h": 180 * 620 / 540, "theorique_comparee_l": 620, "ecart_l": 0})
        self.assertAlmostEqual(float(CC.cph_reel(r)[0]), 3.0, places=3)
        self.assertAlmostEqual(CC.synthese([r])["cph_theorique_l_h"], 3.0, places=3)
        r = site("A", 620, valeurs={"heures_comparees_h": None})                       # couverture des heures inconnue : pas de CPH réel inventé
        self.assertEqual(CC.cph_reel(r), (None, "heures de marche absentes ou incomplètes sur la période comparée"))

    def test_heures_inconnues_hors_du_cph_du_parc(self):
        s = CC.synthese([site("A", 900), site("B", 700, heures=None)])
        self.assertEqual((s["conso_stock_l"], s["cph_reel_l_h"]), (1600.0, 4.5))      # B compte en litres, pas dans le L/h


class PeriodeLibreTests(SimpleTestCase):
    def test_heures_de_la_fenetre_du_releve(self):
        """Relevé du 1er au 2, période du 1er au 3 : les heures du 3 ne comptent pas dans le CPH réel."""
        facts = {T.OCT1 + timedelta(days=i): T.fact(dse_runtime_h=10, tracker_ge_on_slots=10, p_dc_ge_tracker_kw=D("8"), eff_ge_tracker=D("0.8")) for i in range(3)}
        obs = E.Observation(start=T.OCT1, end=T.OCT1 + timedelta(days=1), opening_fuel_l=D("500"), closing_fuel_l=D("440"), fuel_deliveries_l=D("0"),
                            fuel_transfer_in_l=D("0"), fuel_transfer_out_l=D("0"), fuel_theft_l=D("0"), fuel_drain_l=D("0"), observation_status="VALIDÉ")
        r = T.period(T.outdoor(), facts, T.OCT1, T.OCT1 + timedelta(days=2), [obs], E.EngineSettings(enoc_deliveries_connected=True))
        self.assertEqual((r["runtime_total_h"], r["rapprochement"]["heures_h"]), (D("30"), D("20")))
        self.assertEqual(CC.cph_reel(r)[0], D("3"))


class ApiTests(TestCase):
    def setUp(self):
        self.api = admin()[0]

    def lire(self, **p):
        from fuel_tracking.services.regle_certification import certifier

        rows, valeurs = [], {}
        for sid, retenue, h in (("PETIT", 400, 200), ("GROS", 1500, 200), ("MANQUE", 100, 200), ("OK", 610, 200), ("ND_PEU", None, 10), ("ND_BCP", None, 700)):
            facts = {NOV[0] + timedelta(days=i): T.fact(dse_runtime_h=10, tracker_ge_on_slots=10, p_dc_ge_tracker_kw=D("8"), eff_ge_tracker=D("0.8")) for i in range(30)}
            r = T.period(T.outdoor(site_id=sid), facts, *NOV, [], E.EngineSettings())
            rows.append({k: v for k, v in r.items() if k != "daily"} | {"runtime_total_h": D(h)})
            valeurs[sid] = {"retenue_l": retenue, "conso_comparee_l": retenue, "theorique_l": 600, "theorique_comparee_l": 600, "ecart_l": None if retenue is None else retenue - 600, "heures_h": 200, "heures_source": "DG ON", "heures_comparees_h": 200, "cph_l_h": 3, "enoc": True,
                            "stock_initial_l": 500, "stock_final_l": 300, "certification": certifier(600, retenue, jour=NOV[1])}
        with mock.patch.object(V, "compute_period_summary", return_value=rows), mock.patch.object(R, "retenues", return_value=valeurs):
            x = self.api.get("/api/fuel-tracking/cph/", {"start": NOV[0].isoformat(), "end": NOV[1].isoformat(), **p})
        self.assertEqual(x.status_code, 200, x.content)
        return x.json()

    def test_tri_filtre_et_indicateurs(self):
        d = self.lire(tri="priorite")
        self.assertEqual([r["site_id"] for r in d["data"]], ["GROS", "MANQUE", "PETIT", "OK", "ND_BCP", "ND_PEU"])
        c = d["synthesis"]["controle"]
        self.assertEqual((c["sites_compares"], c["groupes"][CC.SUR]["sites"], c["groupes"][CC.SOUS]["ecart_l"]), (4, 1, -700.0))
        self.assertEqual((d["data"][0]["controle"], d["data"][0]["cph_reel_l_h"], d["data"][0]["rapprochement"]["heures_h"]), (CC.SUR, 7.5, 200.0))
        self.assertEqual([d["data"][0]["rapprochement"][k] for k in ("conso_stock_l", "conso_theorique_l", "cph_l_h", "heures_source", "source_comparaison")],
                         [1500.0, 600.0, 3.0, "DG ON", "CONSO_RETENUE"])
        self.assertEqual((d["data"][4]["cph_reel_l_h"], bool(d["data"][4]["cph_reel_motif"])), (None, True))
        self.assertEqual([r["site_id"] for r in self.lire(controle=CC.SOUS)["data"]], ["PETIT", "MANQUE"])      # sans tri : ordre d'avant
        for k, g in c["groupes"].items():
            self.assertEqual(self.lire(controle=k)["pagination"]["total"], g["sites"], k)

    def test_export_une_valeur_par_colonne(self):
        r = {**site("A", 700, unique={"statut": "CERTIFIE", "libelle": "Certifié"}, bornes=DEC, valeurs={"theorique_l": 580, "conso_comparee_l": 610, "theorique_comparee_l": 620, "ecart_l": -10, "regularisation_l": 90})}
        base = T.period(T.outdoor(site_id="A"), {NOV[0]: T.fact(dse_runtime_h=10)}, *NOV, [], E.EngineSettings())
        base.update({k: r[k] for k in ("rapprochement", "rapprochement_statut")})
        lignes = list(V._csv_rows([base], False))
        self.assertTrue(lignes)
        self.assertEqual({len(x) for x in lignes}, {len(V.EXPORT_HEADER)})
        x = dict(zip(V.EXPORT_HEADER, lignes[0]))
        self.assertEqual([float(x[k]) for k in ("conso_stock_l", "conso_theorique_retenue_l", "conso_comparee_l", "conso_theorique_comparee_l", "ecart_l", "regularisation_hors_ecart_l")],
                         [700, 580, 610, 620, -10, 90])

"""Le Contrôle CPH lit Suivi Conso Fuel sur toute période (demande du 29/12/2026 ; avant : mois entier seulement, lot R3 § 3.3)."""
from datetime import date
from decimal import Decimal
from unittest import mock

from django.test import TestCase

from fuel_tracking.services import cph_conso_retenue as R
from fuel_tracking.services import cph_engine as E

NOV = (date(2026, 11, 1), date(2026, 11, 30))


def row(sid, th, cph_days=30):
    return {"site_id": sid, "perimetre": E.PERIMETRE_GE, "conso_theorique_l": None if th is None else Decimal(th), "cph_days": cph_days,
            "rapprochement": {"statut": E.R_DONNEES_INCOMPLETES}, "rapprochement_statut": E.R_DONNEES_INCOMPLETES,
            "statut_rapprochement_calcul": E.SR_STOCK_ABSENT}


def val(retenue, motif=None, theo=600, statut=None, **k):
    """Valeurs d'une ligne de Suivi Conso Fuel, avant décembre 2026 (règle du lot R1)."""
    from fuel_tracking.services.regle_certification import certifier

    v = {"retenue_l": retenue, "motif": motif, "theorique_l": theo, "heures_h": 200, "heures_source": "DG ON", "heures_comparees_h": 200, "cph_l_h": 3,
            "stock_initial_l": 500, "stock_final_l": 300, "livraisons_l": 400, "rajouts_l": 0, "retraits_l": 0, "vols_l": 0, "vidanges_l": 0, "enoc": True,
            "certification": certifier(theo, retenue, jour=NOV[1]), "certification_unique": None, **k}
    return {"conso_comparee_l": retenue, "theorique_comparee_l": theo, "ecart_l": None if retenue is None or theo is None or k.get("mesurable") is False else retenue - theo, **v}


class ConsoRetenueTests(TestCase):
    def test_mois_entier_memes_valeurs_que_suivi_conso(self):
        rows = [row("A", "555"), row("B", "600"), row("C", "600"), row("D", None, 20), row("E", "600")]
        m = R.appliquer(rows, *NOV, valeurs={"A": val(620), "B": val(900), "C": val(None, "stock final retenu n.d."), "D": val(610),
                                             "E": val(610, theo=None, theorique_motif="temps de marche n.d.")})
        self.assertEqual(m["source"], R.SOURCE_RETENUE)
        a, b, c, d, e = rows
        self.assertEqual((a["rapprochement_statut"], a["rapprochement"]["conso_stock_l"], a["rapprochement"]["conso_theorique_l"], a["rapprochement"]["ecart_l"]),
                         (E.R_CERTIFIE, Decimal("620"), Decimal("600"), Decimal("20")))        # théorique de Suivi Conso (600), pas celle de l'abaque (555)
        self.assertEqual((a["rapprochement"]["heures_h"], a["rapprochement"]["cph_l_h"], a["rapprochement"]["heures_source"]), (Decimal("200"), Decimal("3"), "DG ON"))
        self.assertEqual(a["conso_theorique_l"], Decimal("555"))                         # celle de l'abaque reste à côté
        self.assertEqual(a["statut_rapprochement_calcul"], E.SR_CALCULE)
        self.assertEqual(a["rapprochement"]["source_comparaison"], "CONSO_RETENUE")
        self.assertEqual(b["rapprochement_statut"], E.R_NON_CERTIFIE)                   # écart 300 L > max(50 ; 5 %)
        self.assertEqual(c["rapprochement_statut"], E.R_DONNEES_INCOMPLETES)            # une donnée absente reste —
        self.assertIn("stock final retenu n.d.", c["rapprochement"]["motifs"][0])
        self.assertIsNone(c["rapprochement"]["conso_stock_l"])
        self.assertEqual(d["rapprochement_statut"], E.R_CERTIFIE)                       # l'abaque est incomplet, Suivi Conso a la théorique : contrôlé
        self.assertEqual((e["rapprochement_statut"], e["rapprochement"]["ecart_l"], e["rapprochement"]["conso_stock_l"]), (E.R_CPH_NON_CALCULE, None, Decimal("610")))
        self.assertIn("temps de marche n.d.", e["rapprochement"]["motifs"][0])
        from fuel_tracking.views_cph import _blocage_code

        plein = {"data_issue": None, "perimetre": E.PERIMETRE_GE, "runtime_days": 30, "day_status_counts": {}, "cph_status": E.CPH_COMPLET}
        self.assertEqual(_blocage_code({**c, **plein, "curve": None}), "OBSERVATION_INCOMPLETE")       # c'est le stock qui manque, pas la courbe
        self.assertIsNone(_blocage_code({**d, **plein, "curve": None}))                                 # un site qui a un verdict n'est pas bloqué
        self.assertEqual(_blocage_code({**e, **plein, "curve": None}), "CPH_PARTIEL")                   # la cause est celle de Suivi Conso, pas l'abaque
        e["rapprochement"]["heures_h"] = None
        self.assertEqual(_blocage_code({**e, **plein, "curve": object()}), "RUNTIME_ABSENT")

    def test_periode_libre_avant_decembre_aussi_connectee(self):
        rows = [row("A", "600")]
        m = R.appliquer(rows, date(2026, 11, 1), date(2026, 11, 16), valeurs={"A": val(620)})
        self.assertEqual((m["source"], rows[0]["rapprochement_statut"], rows[0]["rapprochement"]["ecart_l"]), (R.SOURCE_RETENUE, E.R_CERTIFIE, Decimal("20")))

    def test_periode_libre_de_decembre_lue_comme_suivi_conso(self):
        """Même lecture que l'écran Suivi Conso : dans ou hors du seuil unique, non certifiable, ou rien quand la fin est estimée."""
        sans_objet = {"statut": "NON_CALCULABLE", "libelle": "Sans objet", "motif": "période d'analyse"}
        an = lambda retenue, **k: val(retenue, certification=None, certification_unique=sans_objet, type="ANALYSE", **{"mesurable": True, **k})  # noqa: E731
        rows = [row(s, None, 0) for s in ("DANS", "HORS", "TICKET", "ESTIME", "BORNE")]
        R.appliquer(rows, date(2026, 12, 1), date(2026, 12, 16), valeurs={
            "DANS": an(620), "HORS": an(900), "TICKET": an(900, non_certifiable="livraison non confirmée"),
            "ESTIME": an(600, mesurable=False, estimee=True, borne_estimee=True, borne_estimee_motif="aucun relevé réel de fin"),
            "BORNE": an(640, mesurable=False, borne_estimee=True, borne_estimee_motif="fin projetée depuis le relevé du 10/12")})
        x = {r["site_id"]: (r["rapprochement_statut"], r["rapprochement"]["ecart_l"]) for r in rows}
        self.assertEqual(x, {"DANS": (E.R_CERTIFIE, 20), "HORS": (E.R_NON_CERTIFIE, 300), "TICKET": (E.R_DONNEES_INCOMPLETES, 300),
                             "ESTIME": (E.R_DONNEES_INCOMPLETES, None), "BORNE": (E.R_DONNEES_INCOMPLETES, None)})
        self.assertEqual((rows[4]["rapprochement"]["conso_stock_l"], rows[4]["rapprochement"]["borne_estimee"]), (640, True))      # montrée comme dans Suivi Conso, dite estimée
        self.assertIn("fin projetée depuis le relevé du 10/12", rows[4]["rapprochement"]["motifs"][0])

    def test_site_absent_ou_booste_dit_pourquoi(self):
        from fuel_tracking.views_cph import _blocage_code

        rows = [row("ABSENT", "600"), row("BOOST", "600")]
        R.appliquer(rows, *NOV, valeurs={"BOOST": val(620, boost=True)})
        self.assertEqual([_blocage_code(r) for r in rows], ["HORS_SUIVI_CONSO"] * 2)
        self.assertIn("absent de Suivi Conso", rows[0]["rapprochement"]["motifs"][0])
        self.assertIn("boosté", rows[1]["rapprochement"]["motifs"][0])

    def test_suivis_conso_indisponible_garde_l_ancien_rapprochement(self):
        rows = [row("A", "600")]
        with mock.patch.object(R, "retenues", side_effect=RuntimeError("Redis")):
            m = R.appliquer(rows, *NOV)
        self.assertEqual((m["source"], rows[0]["rapprochement_statut"]), (R.SOURCE_STOCK_CPH, E.R_DONNEES_INCOMPLETES))
        self.assertIn("indisponible", m["motif"])

    LIGNE = {"site_id": "a", "periode": {"debut": "2026-12-01", "fin": "2026-12-31"}, "analyse_variation": {"conso_theorique_retenue_l": 580, "variation_l": 700, "certification": {"statut": "CERTIFIE", "libelle": "Certifié"}},
             "estimation_theorique": {"tm_retenu_h": 190, "tm_source": "Alarme day_dg_on FMS", "tm_dg_on_jours": 28, "tm_jours_periode": 30, "cph_l_h": 3.05}, "ravitaillement": {"source": "ENOC", "eydon_l": 400, "carte_total_l": None},
             "stock_initial_sources": {"retenue_l": 500, "date": "2026-11-30"}, "stock_final_sources": {"retenue_l": 300, "statut": "RELEVÉ"}, "cph": {"runtime_h": 120, "runtime_source": "DSE", "cph_l_h": 2.8},
             "moteur": {"type": "MOIS", "conso_l": 700, "conso_comparee_l": 610, "theorique_comparee_l": 620, "ecart_l": -10, "mesurable": True, "theorique_detail": {"litres": 580, "jours": 29, "jours_vus": 29}}}

    def _rec(self, v, d=(date(2026, 12, 1), date(2026, 12, 31))):
        rows = [row("A", "600")]
        R.appliquer(rows, *d, valeurs={"A": v})
        return rows[0]["rapprochement"]

    def test_valeurs_affichees_et_valeurs_comparees(self):
        """Ligne enrichie telle que l'écran l'affiche → mêmes litres, mêmes heures, même CPH ; les deux termes de l'écart à part."""
        v = R._valeurs(self.LIGNE, date(2026, 12, 31))
        self.assertEqual((v["retenue_l"], v["theorique_l"], v["heures_h"], v["cph_l_h"], v["livraisons_l"]), (700, 580, 190, 3.05, 400))
        self.assertEqual((v["conso_comparee_l"], v["regularisation_l"], v["theorique_comparee_l"], v["ecart_l"]), (610, 90, 620, -10))
        self.assertEqual((v["jours_vus"], v["jours"]), (29, 31))                              # 2 jours pas encore reçus, dits
        self.assertAlmostEqual(v["heures_comparees_h"], 190 * 31 / 29, places=2)
        x = self._rec(v)
        self.assertEqual((x["conso_stock_l"], x["conso_theorique_l"], x["ecart_l"], x["statut"]), (700, 580, -10, E.R_CERTIFIE))
        libre = R._valeurs({**self.LIGNE, "stock_initial_sources": {"date": "2026-12-03"}, "moteur": {**self.LIGNE["moteur"], "type": "ANALYSE"}}, date(2026, 12, 31))
        self.assertEqual(libre["jours"], 28)                                                   # période libre : ]relevé de départ ; fin]
        v = R._valeurs({**self.LIGNE, "moteur": None}, NOV[1])
        self.assertEqual((v["retenue_l"], v["theorique_l"], v["ecart_l"], v["certification_unique"], v["jours_vus"], v["jours"]), (700, 580, 120, None, 28, 30))

    def test_verdict_garde_quand_la_theorique_affichee_est_nd(self):
        """Suivi Conso garde son statut et son écart (théorique jour par jour) même si heures × CPH est n.d. ; le Contrôle CPH aussi."""
        nd = {**self.LIGNE["analyse_variation"], "conso_theorique_retenue_l": None, "conso_theorique_motif": "courbe absente dans GENSET DB"}
        x = self._rec(R._valeurs({**self.LIGNE, "analyse_variation": nd}, date(2026, 12, 31)))
        self.assertEqual((x["statut"], x["ecart_l"], x["conso_theorique_l"], x["theorique_motif"]), (E.R_CERTIFIE, -10, None, "courbe absente dans GENSET DB"))
        self.assertIn("écart calculé sur 620 L", x["motifs"][0])

    def test_heures_cph_et_livraisons_memes_replis_que_l_ecran(self):
        v = R._valeurs({**self.LIGNE, "estimation_theorique": {}, "ravitaillement": {"source": "ENOC"}}, date(2026, 12, 31))
        self.assertEqual((v["heures_h"], v["heures_source"], v["cph_l_h"], v["heures_comparees_h"]), (120, "DSE", 2.8, None))      # heures d'une autre fenêtre : pas de CPH réel
        self.assertIsNone(v["livraisons_l"])                                                  # aucune livraison calculée : n.d., pas 0

    def test_livraison_non_confirmee_dite_une_seule_fois(self):
        nc = {"statut": "NON_CALCULABLE", "libelle": "Non certifiable", "motif": "Non certifiable"}
        x = self._rec(val(630, certification=None, certification_unique=nc, type="MOIS", non_certifiable="livraison non confirmée"))
        self.assertEqual((x["statut"], x["motifs"]), (E.R_DONNEES_INCOMPLETES, ["Non certifiable : livraison non confirmée"]))
        self.assertEqual(self._rec(val(630, certification=None, certification_unique=nc, type="MOIS"))["motifs"], ["Non certifiable"])

    def test_releves_pas_encore_lus_lances_en_tache_de_fond(self):
        """Avant décembre : un relevé ENOC pas encore lu est demandé, l'écran le dit, et le résultat incomplet n'est pas gardé 10 min."""
        from django.core.cache import cache

        from fuel_tracking.services import stock_initial_sources as S

        cache.clear()
        sep = (date(2026, 9, 1), date(2026, 9, 30))
        lignes = [{"site_id": "A", "stock": {}}]
        with mock.patch("fuel_tracking.views_comparison._cached_build", return_value={"rows": lignes}), mock.patch.object(S, "enriched_copy", side_effect=list), \
                mock.patch.object(S, "row_pairs", return_value={("A", sep[0])}), mock.patch.object(S, "missing_pairs", side_effect=[{("A", sep[0])}, set()]), \
                mock.patch("fuel_tracking.tasks.warm_stock_initial_sources.delay") as lecture, mock.patch.object(R, "ATTENTE_TTL", 0):
            rows = [row("A", "600")]
            self.assertEqual(R.appliquer(rows, *sep)["sources_en_attente"], 1)
            lecture.assert_called_once_with([["A", "2026-09-01"]])
            self.assertEqual(R.appliquer(rows, *sep)["sources_en_attente"], 0)
            self.assertEqual(R.appliquer(rows, *sep)["sources_en_attente"], 0)               # complet : gardé en cache (missing_pairs n'est plus appelé)

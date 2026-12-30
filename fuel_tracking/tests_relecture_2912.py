"""Relecture du 29/12/2026 : un test par défaut trouvé et corrigé dans les corrections du jour. Sites et litres fictifs."""
import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from unittest import mock

import openpyxl
from django.core.cache import cache
from django.utils import timezone

from fuel_tracking import views_cph as VC
from fuel_tracking import views_validation as VV
from fuel_tracking.models import (ClotureCarburantMois, DemarrageChaineStock as Dem, FuelEnocQualifiedMovement as EQ, FuelMovement as MV,
                                  LigneFinanceCloture as LC, LigneFinanceSite as L)
from fuel_tracking.services import bilan_mois as BM
from fuel_tracking.services import certification_terrain as CT
from fuel_tracking.services import chaine_comptable as CC
from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import cloture_mois as CL
from fuel_tracking.services import controle_enoc as K
from fuel_tracking.services import cph_conso_retenue as R
from fuel_tracking.services import cph_engine as E
from fuel_tracking.services import moteur_unique as MU
from fuel_tracking.services import periode_chaines as PC
from fuel_tracking.services import stock_initial_sources as S
from fuel_tracking.services.vue_ensemble import vue_ensemble
from fuel_tracking.tests_audit_2912 import BILAN_MOIS, CONSO, PERIODE, _BaseAudit
from fuel_tracking.tests_chaine_comptable import demarrage, envoyer
from fuel_tracking.tests_corrections_2912 import _au, declaration
from fuel_tracking.tests_corrections_decembre import ticket
from fuel_tracking.tests_corrections_restantes import Base as _Base, D, D1, D31

NOV1, NOV30 = D(2026, 11, 1), D(2026, 11, 30)


class Base(_Base):
    def setUp(self):
        super().setUp()
        cache.clear()

    def regularise(self, site="REGUL"):
        """Relevé 700 L le 25/11, 1 200 L envoyés à la Finance au 30/11, relevé 200 L au 31/12 : 500 L brûlés en 36 jours comme le prévoit
        la théorique. Bilan terrain certifié ; l'écart avec la clôture part en régularisation dans la conso déclarée de décembre."""
        demarrage(site, ce=D(2026, 11, 25), ck=700, cm=1200)
        self.rythme[site] = 500 / 36
        self.gardien(site, D31, 200)


class Regularisation(Base):
    def test_une_regularisation_n_est_ni_un_ecart_ni_une_perte_a_qualifier(self):
        self.regularise()
        self.base_ge("REGUL")
        regul = self.mois()["REGUL"]["regularisation_cloture_l"]
        self.assertAlmostEqual(regul, 1200 - (700 - 500 * 5 / 36), places=1)
        with _au():
            rows, _kp, an, _v = self.ecran(D1, D31)
            v = R.retenues(D1, D31)["REGUL"]
            b = BM.bilan(rows)
        mu = rows[0]["moteur"]
        self.assertTrue(mu["certifie"])
        self.assertAlmostEqual(mu["conso_l"] - mu["conso_comparee_l"], regul, places=1)
        self.assertLess(abs(mu["ecart_l"]), 1)                                              # l'écart du mois, sans la régularisation
        av = S.stock_vs_theoretical(rows[0])
        self.assertLess(abs(av["delta_l"]), 1)
        self.assertEqual(av["alerte"], "Conforme")
        self.assertAlmostEqual(an["meme_perimetre"]["variation_l"], mu["conso_comparee_l"], places=0)      # même base dans la synthèse
        self.assertAlmostEqual(v["conso_comparee_l"], mu["conso_comparee_l"], places=1)                    # et dans Contrôle CPH
        self.assertAlmostEqual(v["retenue_l"], mu["conso_l"], places=1)                                    # qui affiche la même conso que Suivi Conso
        self.assertAlmostEqual(v["regularisation_l"], regul, places=1)
        self.assertAlmostEqual(v["ecart_l"], mu["ecart_l"], places=1)
        cert = next(g for g in an["groupes"] if g["cle"] == "certifies")
        for g in (cert, an["meme_perimetre"]):                                                             # la ligne se relit : elle donne sa régularisation
            self.assertAlmostEqual(g["regularisation_l"], regul, places=0)
        self.assertAlmostEqual(cert["conso_theorique_l"] - (cert["variation_l"] - cert["regularisation_l"]), cert["delta_l"], places=0)
        self.assertEqual((b["tickets"]["total"], b["check"]["boucle"]), (0, True))
        self.assertAlmostEqual(b["totaux"]["regularisations_l"], regul, places=0)
        self.assertLess(abs(b["totaux"]["ecart_non_explique_l"]), 1)

    def test_theorique_absente_le_motif_est_le_bon(self):
        demarrage("SANSTH", ck=1000, cm=1000)
        self.rythme["SANSTH"] = None
        self.gardien("SANSTH", D31, 600)
        self.mois()
        with _au():
            x = MU.calcul(D1, D31)["sites"]["SANSTH"]
        self.assertEqual((x["conso_l"], x["ecart_l"], x["mesurable"]), (400, None, False))
        self.assertIn("conso théorique absente", x["motif"])
        self.assertNotIn("période ouverte", x["motif"])


class BaseApi(_BaseAudit):
    def setUp(self):
        super().setUp()
        cache.clear()


class PlusieursMois(BaseApi):
    """Décembre et janvier ensemble, décembre envoyé : une régularisation de janvier sur décembre reste dans l'écart (décembre est dans la
    période) ; seule celle qui concerne novembre en sort. Théorique : 20 L/j, 620 L par mois."""
    J31 = D(2027, 1, 31)

    def envoi(self):
        with mock.patch.object(CL, "_chaine_finale", side_effect=lambda m: CC.calculer_mois(m, au=D(2027, 1, 5))):
            envoyer("2026-12", self.user, D(2027, 1, 6))

    def lu(self, site, debut=D1):
        with _au(D(2027, 2, 5)):
            return MU.calcul(debut, self.J31)["sites"][site]

    def test_vol_de_decembre_valide_apres_l_envoi(self):
        demarrage("V", ck=2000, cm=2000)
        x = declaration("PER-9", "V", 200, D(2026, 12, 20))
        self.gardien("V", D31, 2000 - 620 - 200)
        self.mois()
        self.envoi()
        x.status = "VALIDATED"
        x.save()
        self.gardien("V", self.J31, 2000 - 1240 - 200)
        self.mois("2027-01", au=D(2027, 2, 5))
        m = self.lu("V")
        self.assertEqual((m["conso_l"], m["conso_theorique_l"]), (1240, 1240))
        self.assertAlmostEqual(m["ecart_l"], 0, places=1)                                    # avant : 200 L « à vérifier : vol »
        self.assertAlmostEqual(self.lu("V", D(2027, 1, 1))["ecart_l"], 0, places=1)          # un seul mois : inchangé

    def test_perte_reelle_repartie_sur_les_deux_mois(self):
        demarrage("S", ck=1000, cm=1000)
        ticket("LIV", "S", reel_le=D(2027, 1, 10), reel=400, approuve=400)
        self.mois()
        self.envoi()
        self.gardien("S", self.J31, 60)
        self.mois("2027-01", au=D(2027, 2, 5))
        self.assertAlmostEqual(self.lu("S")["ecart_l"], 100, places=1)                       # avant : 50 L, « Conforme »

    def test_livraison_de_decembre_saisie_en_retard(self):
        demarrage("L", ck=2000, cm=2000)
        self.gardien("L", D31, 1380)
        self.mois()
        self.envoi()
        ticket("LIV", "L", reel_le=D(2026, 12, 20), reel=300, approuve=300)
        self.gardien("L", self.J31, 2000 + 300 - 1240 - 300)
        self.mois("2027-01", au=D(2027, 2, 5))
        self.assertAlmostEqual(self.lu("L")["ecart_l"], 300, places=1)

    def test_ce_qui_concerne_novembre_reste_hors_de_l_ecart(self):
        demarrage("R", ce=D(2026, 11, 25), ck=1500, cm=1900)                                 # 1 400 L réels au 30/11, 1 900 L envoyés
        self.gardien("R", D31, 780)
        self.mois()
        self.envoi()
        self.gardien("R", self.J31, 160)
        self.mois("2027-01", au=D(2027, 2, 5))
        m = self.lu("R")
        self.assertAlmostEqual(m["conso_l"] - m["conso_comparee_l"], 500, places=0)
        self.assertAlmostEqual(m["ecart_l"], 0, places=0)

    def test_part_de_novembre_inconnue_n_d_et_son_motif(self):
        demarrage("T", ce=D(2026, 11, 25), ck=1500, cm=1900)                                 # aucun relevé avant janvier : une seule régularisation
        self.mois()
        self.envoi()
        self.gardien("T", self.J31, 160)
        self.mois("2027-01", au=D(2027, 2, 5))
        m = self.lu("T")
        self.assertEqual((m["mesurable"], m["ecart_l"]), (False, None))
        self.assertIn("antérieure au 01/12/2026 inconnue", m["motif"])

    def boucle(self, site):
        """Bilan de stock de décembre-janvier : le contrôle doit tomber à zéro."""
        row = {"site_id": site}
        with _au(D(2027, 2, 5)):
            MU.appliquer([row], D1, self.J31)
            row["analyse_variation"] = S.stock_vs_theoretical(row)
        b = BM.bilan([row])
        self.assertEqual((b["check"]["valeur_l"], b["check"]["boucle"]), (0, True))
        return row["moteur"], b

    def test_mouvements_du_debut_de_janvier_comptes_une_fois(self):
        # la ligne de décembre lit jusqu'au 05/01 : le même rajout et le même vol sont aussi dans celle de janvier
        demarrage("P", ck=2000, cm=2000)
        ticket("RAJ", "P", fam="PONCTION", reel_le=D(2027, 1, 3), reel=100, approuve=100)
        declaration("PER-1", "P", 150, D(2027, 1, 3), statut="VALIDATED")
        self.gardien("P", D31, 1380)
        self.mois()
        self.envoi()
        self.gardien("P", self.J31, 2000 - 1240 + 100 - 150)
        self.mois("2027-01", au=D(2027, 2, 5))
        with _au(D(2027, 2, 5)):
            seul = MU.calcul(D(2027, 1, 1), self.J31)["sites"]["P"]
        deux = self.lu("P")
        for k in ("rajouts_l", "retraits_l", "vols_l", "pertes_l"):
            self.assertEqual(deux[k], seul[k], k)
        self.assertEqual(deux["vols_l"], 150)
        self.boucle("P")

    def test_vol_regularise_compte_une_fois(self):
        demarrage("V", ck=2000, cm=2000)
        x = declaration("PER-9", "V", 200, D(2026, 12, 20))
        self.gardien("V", D31, 1180)
        self.mois()
        self.envoi()
        x.status = "VALIDATED"
        x.save()
        self.gardien("V", self.J31, 560)
        self.mois("2027-01", au=D(2027, 2, 5))
        m = self.lu("V")
        self.assertEqual((m["vols_l"], m["pertes_regularisees_l"]), (0, 200))
        self.assertEqual(self.boucle("V")[1]["totaux"]["pertes_qualifiees_l"], 200)

    def test_bilan_a_cheval_sur_novembre_corrige_apres_l_envoi_n_d(self):
        # relevé 2 000 L le 05/11, 1 500 L au 30/11 ; livraison de 500 L du 20/12 saisie après l'envoi : l'écart réel est 0
        demarrage("C", ce=D(2026, 11, 5), ck=2000, cm=1500)
        self.gardien("C", D31, 2000 - 56 * 20 + 500)
        self.mois()
        self.envoi()
        ticket("LIV", "C", reel_le=D(2026, 12, 20), reel=500, approuve=500)
        self.gardien("C", self.J31, 2000 - 87 * 20 + 500)
        self.mois("2027-01", au=D(2027, 2, 5))
        m = self.lu("C")
        self.assertEqual((m["mesurable"], m["ecart_l"]), (False, None))                      # avant : 223 L d'écart inventés
        self.assertIn("à lire mois par mois", m["motif"])
        self.assertAlmostEqual(self.lu("C", D(2027, 1, 1))["ecart_l"], 0, places=0)          # janvier seul reste mesuré

    def test_dernier_mois_estime_rien_n_est_mesure(self):
        demarrage("O", ck=2000, cm=2000)
        self.gardien("O", D31, 2000 - 620 - 300)                                             # décembre : 300 L de trop
        self.mois()
        self.envoi()
        self.mois("2027-01", au=D(2027, 2, 20))
        with _au(D(2027, 2, 20)):
            m = MU.calcul(D1, self.J31)["sites"]["O"]
        self.assertEqual((m["conso_estimee"], m["mesurable"], m["ecart_l"]), (True, False, None))
        self.assertIn("écart non mesurable", m["motif"])
        self.assertEqual(m["certification"], cs.A_QUALIFIER)                                 # décembre reste à qualifier

    def test_totaux_de_plusieurs_mois_nommes_et_motives(self):
        demarrage("P", ck=2000, cm=2000)
        self.gardien("P", D31, 1380)
        declaration("PER-2", "P", 70, D(2027, 1, 12))
        self.mois()
        self.envoi()
        self.gardien("P", self.J31, 760)
        self.mois("2027-01", au=D(2027, 2, 5))
        kp = CC.aligner_lignes_finance({"estimation_conso_mois_l": {"valeur": 1, "libelle": "x"}, "savings_l": {}}, D1, self.J31)
        self.assertEqual(kp["estimation_conso_mois_l"]["libelle"], "Conso déclarée, décembre 2026 → janvier 2027")
        self.assertEqual((kp["estimation_conso_mois_l"]["valeur"], kp["ecart_theorique_l"]["valeur"]), (1240, 0))
        self.assertEqual(kp["estimation_conso_prec_l"]["motif_nd"], "comparaison donnée pour un seul mois")
        v = kp["vol_probable_l"]
        self.assertTrue(v["valeur"] == 70 or v.get("motif_nd"), v)                           # un chiffre ou sa raison, jamais « n.d. » seul


class Chevauchement(BaseApi):
    """Du 1er novembre au 31 décembre : novembre est avant la chaîne, la période est une analyse sur TOUS les écrans."""

    def test_meme_type_partout(self):
        demarrage("SIM_01", ck=1500, cm=1500)
        self.gardien("SIM_01", D31, 880)
        self.base_ge("SIM_01")
        self.mois()
        self.assertEqual(PC.type_periode(NOV1, D31), (PC.ANALYSE, []))
        self.assertEqual(PC.type_periode(D(2026, 9, 1), D(2026, 10, 31))[0], PC.MOIS_MULTIPLES)              # avant la chaîne : inchangé
        self.assertEqual(MU.calcul(NOV1, D31)["type"], PC.ANALYSE)
        p = self.get(PERIODE, debut="2026-11-01", fin="2026-12-31")
        self.assertEqual((p["type"], p.get("terrain")), (PC.ANALYSE, None))
        c = self.get(CONSO, date_debut="2026-11-01", date_fin="2026-12-31", page=1, page_size=50)
        k = c["kpis_closing"]["kpis"]["estimation_conso_mois_l"]
        self.assertEqual((k["chaine"], k["valeur"]), ("analyse", c["vue_ensemble"]["indicateurs"][1]["valeur"]))
        self.assertTrue(VC._periode_analyse(NOV1, D31))
        self.assertFalse(VC._periode_analyse(D1, D(2027, 1, 31)))                                            # Contrôle CPH branché sur Suivi Conso (29/12/2026) : mois pleins, mêmes statuts que lui
        self.assertFalse(VC._periode_analyse(D1, D31))
        self.assertFalse(VC._periode_analyse(NOV1, NOV30))

    def test_vols_a_instruire_d_une_periode_libre(self):
        demarrage("VALIDE", ck=1000, cm=1000)
        demarrage("DECLARE", ck=1000, cm=1000)
        declaration("PER-1", "VALIDE", 200, D(2026, 12, 5), statut="VALIDATED")
        declaration("PER-2", "DECLARE", 90, D(2026, 12, 6))
        declaration("PER-3", "DECLARE", 40, D(2026, 12, 20))                                                 # hors de la période
        kp = CC.aligner_lignes_finance({"vol_probable_l": {"valeur": 200}}, D1, D(2026, 12, 15))
        self.assertEqual((kp["vol_probable_l"]["valeur"], kp["vol_probable_l"]["libelle"]), (90, "Vols et vidanges déclarés, à instruire"))
        self.assertEqual(CC.vols_a_instruire("2026-12")["litres"], 130)

    def test_conso_negative_dite_dans_la_qualite_des_donnees(self):
        demarrage("NEG", ck=500, cm=500)
        self.gardien("NEG", D31, 1200)
        self.base_ge("NEG")
        self.mois()
        c = self.get(CONSO, date_debut="2026-12-01", date_fin="2026-12-31", page=1, page_size=50)
        q = next(x for x in c["vue_ensemble"]["qualite"] if x.get("drill") == "negatives")
        self.assertEqual(q["sites"], 1)
        self.assertIn("conso négative", c["rows"][0]["analyse_variation"]["certification"]["motif"])          # avant : « écart hors seuil »


class PasEncoreCertifie(Base):
    def test_dans_le_seuil_mais_a_valider_le_vrai_motif(self):
        from fuel_tracking.models import BilanTerrain

        demarrage("X", ck=1000, cm=1000)
        self.gardien("X", D31, 370)                                                          # 10 L d'écart, seuil 50 L
        self.base_ge("X")
        self.mois()
        vrai = CT.statuts_par_site("2026-12")
        for statut, mot in ((cs.A_VALIDER_RESERVE, "avec réserve"), (CT.NON_CERTIFIE, "contesté"), (CT.A_RECERTIFIER, "recertifier")):
            with self.subTest(statut), mock.patch.object(CT, "statuts_par_site", return_value={"X": {**vrai["X"], "statut": statut, "statut_bilan": statut, "certifie": False, "bilan": None}}):
                cache.clear()
                with _au():
                    r = self.ecran(D1, D31)[0][0]
                    b = BM.bilan([r])
                self.assertIn(mot, r["analyse_variation"]["certification"]["motif"])
                self.assertNotIn("Rien à faire", r["analyse_variation"]["alerte_detail"])
                self.assertEqual(b["tickets"]["total"], 0)                                   # la liste ne montre que des écarts au-delà du seuil
        self.assertEqual(BilanTerrain.objects.filter(site_id="X").count() > 0, True)


class BilanPlusLongQueLeMois(Base):
    def test_a_qualifier_n_est_jamais_dit_conforme(self):
        # départ le 05/11, relevé le 31/12 : 80 L de trop sur 56 jours (seuil 56 L), dont 44 L en décembre (seuil 50 L)
        demarrage("S", ce=D(2026, 11, 5), ck=2000, cm=1500)
        self.gardien("S", D31, 2000 - 56 * 20 - 80)
        self.base_ge("S")
        self.mois()
        with _au():
            rows, _kp, _an, _v = self.ecran(D1, D31)
            v = R.retenues(D1, D31)["S"]
            b = BM.bilan(rows)
        r = rows[0]
        self.assertEqual(r["moteur"]["certification"], cs.A_QUALIFIER)
        self.assertLess(abs(r["moteur"]["ecart_l"]), 50)
        av = r["analyse_variation"]
        self.assertEqual(av["alerte"], "En écart")
        self.assertNotIn("Rien à faire", av["alerte_detail"])
        for x in (av["certification"]["motif"], v["certification_unique"]["motif"]):
            self.assertIn("le bilan terrain du 05/11 au 31/12 dépasse son seuil (80 L > 56 L)", x)
        self.assertIn("du 05/11 au 31/12 : écart de 80 L, seuil 56 L", av["alerte_detail"])       # D1 (30/12) : le verdict lit le même écart que la certification
        self.assertEqual((av["grande_difference"], round(av["delta_mesure_l"]), round(av["tolerance_l"])), ("Oui", -80, 56))
        x = b["tickets"]["lignes"][0]
        self.assertEqual((x["site_id"], round(x["bilan_terrain"]["ecart_l"]), round(x["bilan_terrain"]["seuil_l"])), ("S", 80, 56))

    def test_ecart_deja_qualifie_rien_a_faire(self):
        demarrage("Q", ck=1000, cm=1000)
        self.gardien("Q", D31, 100)
        self.base_ge("Q")
        self.mois()
        from fuel_tracking.models import BilanTerrain

        BilanTerrain.objects.filter(site_id="Q").update(statut=cs.CERTIFIE_ECART_QUALIFIE)
        with _au():
            r = self.ecran(D1, D31)[0][0]
        self.assertEqual((r["analyse_variation"]["certification"]["statut"], round(r["moteur"]["ecart_l"])), ("CERTIFIE", 280))
        self.assertIn("Rien à qualifier", r["analyse_variation"]["alerte_detail"])
        self.assertNotIn("vol", r["analyse_variation"]["alerte_detail"])


class PeriodeDAnalyse(_BaseAudit):
    D15 = D(2026, 12, 15)

    def test_le_mot_certifie_n_apparait_nulle_part(self):
        demarrage("SIM_A", ce=D(2026, 11, 20), ck=900, cm=700)
        demarrage("SIM_MUET", ce=D(2026, 11, 20), ck=500, cm=500)
        self.rythme["SIM_MUET"] = None                                 # conso non estimable : c'est son motif qui parlait de « certifié »
        self.gardien("SIM_A", self.D15, 300)
        self.base_ge("SIM_A", "SIM_MUET")
        p = self.get(PERIODE, debut="2026-12-01", fin="2026-12-15")
        self.assertEqual({x["site_id"]: x["statut"] for x in p["lignes"]}["SIM_MUET"], cs.NON_CALCULABLE)
        c = self.get(CONSO, date_debut="2026-12-01", date_fin="2026-12-15", page=1, page_size=50)
        with _au(D(2026, 12, 20)):
            wb = openpyxl.load_workbook(BytesIO(CL.fichier_periode(D1, self.D15)[1]))
        textes = [json.dumps(p, ensure_ascii=False), json.dumps(c["vue_ensemble"]["perimetre"], ensure_ascii=False),
                  *(str(v) for ws in wb for r in ws.iter_rows(values_only=True) for v in r if v is not None),
                  *(str(r["moteur"].get(k)) for r in c["rows"] if r.get("moteur") for k in ("motif", "statut", "certification_libelle"))]
        for t in textes:
            for m in re.finditer(r"certifiée?s?\b", t, re.I):
                self.fail(t[max(0, m.start() - 60):m.end() + 40])

    def test_cuve_vide_la_conso_n_est_pas_dite_egale_a_la_theorique(self):
        demarrage("VIDE", ck=100, cm=100)
        self.mois(au=D(2026, 12, 29))
        with _au(D(2026, 12, 29)):
            m = MU.calcul(D1, D(2026, 12, 20))["sites"]["VIDE"]
        self.assertTrue(m["cuve_vide"])
        self.assertIn("limitée au stock disponible", m["motif"])
        self.assertNotIn("= théorique", m["motif"])

    def test_cuve_vide_au_debut_seulement_conso_egale_a_la_theorique(self):
        demarrage("DEBUT", ck=100, cm=100)
        ticket("LIV", "DEBUT", reel_le=D(2026, 12, 11), reel=500, approuve=500)
        self.mois(au=D(2026, 12, 29))
        with _au(D(2026, 12, 29)):
            m = MU.calcul(D(2026, 12, 10), D(2026, 12, 20))["sites"]["DEBUT"]
        self.assertAlmostEqual(m["conso_l"], m["conso_theorique_l"], places=1)
        self.assertNotIn("limitée au stock", m["motif"])

    def test_un_stock_absent_n_a_pas_de_confiance(self):
        demarrage("SIM_MUET", ce=D(2026, 11, 20), ck=500, cm=500)
        self.rythme["SIM_MUET"] = None
        x = PC.analyse(D1, self.D15, au=D(2026, 12, 20))["lignes"][0]
        for b in ("debut", "fin"):
            self.assertEqual((x[b]["stock_l"], x[b]["confiance"]), (None, None), b)

    def test_bilan_de_stock_un_ecart_par_site_hors_seuil(self):
        demarrage("DEDANS", ck=1000, cm=1000)
        demarrage("DEHORS", ck=1000, cm=1000)
        self.gardien("DEDANS", self.D15, 690)          # 310 L pour 15 × 20 = 300 L
        self.gardien("DEHORS", self.D15, 300)          # 700 L pour 300 L
        b = self.get(BILAN_MOIS, date_debut="2026-12-01", date_fin="2026-12-15")
        self.assertTrue(b["analyse"])
        self.assertEqual([(x["site_id"], x["seuil_l"]) for x in b["tickets"]["lignes"]], [("DEHORS", 50)])

    def test_panne_du_calcul_sa_vraie_cause(self):
        demarrage("A")
        rows = [{"site_id": "A"}]
        with mock.patch.object(MU, "calcul", side_effect=RuntimeError("x")), self.assertLogs("fuel_tracking.services.moteur_unique", "ERROR"):
            MU.appliquer(rows, D1, D31)
        a = MU.analyse_mensuelle(rows[0], {})
        self.assertIn("indisponible (RuntimeError)", a["delta_motif"])
        self.assertNotIn("mois entier", a["delta_motif"])


class VueDEnsemble(Base):
    def nov(self, sites=None):
        rows = [{"site_id": "SIM_01", "analyse_variation": {"variation_l": 140000, "conso_theorique_retenue_l": 130000},
                 "ravitaillement": {"eydon_l": 180000, "vole_l": 999}}]
        kp = CC.aligner_lignes_finance({"estimation_stock_fin_l": {"valeur": 111}, "vol_probable_l": {"valeur": 999}}, NOV1, NOV30, sites)
        v = vue_ensemble(rows, kp, {"total": {"conso_theorique_l": 130000, "variation_l": 140000}, "meme_perimetre": {}}, NOV1, NOV30,
                         enregistrer=sites is None)
        return {i["cle"]: i for i in v["indicateurs"]}

    def test_novembre_filtre_le_stock_fige_vient_de_la_cloture(self):
        demarrage("SIM_01", ck=500, cm=500)
        demarrage("SIM_02", ck=700, cm=700)
        LC.objects.create(mois="2026-11", cle="vol_probable_l", libelle="x", valeur_l=31584)
        self.assertEqual((self.nov({"SIM_01"})["stock_fin_l"]["valeur"], self.nov({"SIM_01"})["stock_fin_l"]["origine"]), (500, "cloture"))
        self.assertEqual((self.nov()["vol_probable_l"]["valeur"], self.nov()["vol_probable_l"]["origine"]), (31584, "cloture"))

    def test_barres_de_novembre_chacune_avec_son_origine(self):
        from fuel_tracking.services import vue_ensemble as VE

        LC.objects.create(mois="2026-11", cle="estimation_conso_mois_l", valeur_l=208200)
        LC.objects.create(mois="2026-11", cle="estimation_livraison_l", valeur_l=180000)
        demarrage("SIM_01")
        clos = VE._cloture_excel()
        test = {"conso_theorique_l": 201000.0, "conso_variation_l": 199000.0, "livraisons_l": 171000.0}
        cache.set(VE.HIST_KEY + "2026-11", test, 3600)
        orig = lambda h: {k: (h[k][-1 if m == "2026-11" else -2]["valeur"], h[k][-1 if m == "2026-11" else -2].get("origine")) for k in test}  # noqa: E731
        m = "2026-12"                                                                        # décembre : barres de novembre = clôture, sauf la théorique
        self.assertEqual(orig(VE._historique(m, {}, False, *clos[:2])),
                         {"conso_theorique_l": (201000, "calcul_test"), "conso_variation_l": (208200, None), "livraisons_l": (180000, None)})
        m = "2026-11"                                                                        # novembre filtré : les trois sont le recalcul
        self.assertEqual({o for _v, o in orig(VE._historique(m, test, False, *clos[:2])).values()}, {"calcul_test"})

    def test_novembre_sans_en_tete_le_vol_calcule_n_est_pas_la_cloture(self):
        demarrage("SIM_01", ck=500, cm=500)
        self.assertNotEqual(self.nov()["vol_probable_l"].get("origine"), "cloture")

    def test_somme_partielle_pas_de_comparaison_avec_novembre(self):
        demarrage("A", ck=5000, cm=5000)
        demarrage("B", ck=5000, cm=5000)
        LC.objects.create(mois="2026-11", cle="estimation_conso_mois_l", libelle="x", valeur_l=6000)
        for rythme_b, attendu in ((None, False), (50, True)):
            cache.clear()
            self.rythme.update(A=100, B=rythme_b)
            self.mois()
            with _au():
                _r, kp, _a, v = self.ecran(D1, D31)
            i = {x["cle"]: x for x in v["indicateurs"]}["conso_variation_l"]
            self.assertEqual(i["ecart_mois_precedent"] is not None, attendu, rythme_b)
            self.assertEqual((kp.get("savings_l") or {}).get("valeur") is not None, attendu, rythme_b)     # même règle que l'économie


class MoisEnvoye(Base):
    def test_vol_avec_un_filtre_n_d_et_son_motif(self):
        demarrage("SIM_01")
        demarrage("SIM_02")
        declaration("VOL-1", "SIM_01", 300, D(2026, 12, 10))
        self.mois()
        L.objects.update(fige=True)
        ClotureCarburantMois.objects.create(mois="2026-12", chiffres={"vol_probable_l": {"valeur": 300}})
        MV.objects.update(status="VALIDATED")
        self.assertEqual(CC.chiffres_ecran("2026-12")["vol_a_instruire_l"], 300)
        f = CC.chiffres_ecran("2026-12", {"SIM_01"})
        self.assertEqual((f["vol_a_instruire_l"], f["vol_motif"]), (None, CC.MOTIF_VOL_ENVOYE))


class BilanDeStock(_BaseAudit):
    def test_un_site_booste_avec_stock_compte_une_seule_fois(self):
        """Les lignes du tableau (dont le site boosté, sans stock) et celles de la chaîne de stock : l'API n'en garde qu'une par site."""
        cache.clear()
        demarrage("BOO", ck=300, cm=300)
        self.mois()
        full = [{"site_id": s, "boost": {"sous_palier": "x"}, "analyse_variation": {"variation_l": None, "variation_motif": "boost"}} for s in ("BOO", "SANS_STOCK")]
        with mock.patch("fuel_tracking.views_comparison._cached_build", return_value={"rows": full}), mock.patch.object(S, "enriched_copy", side_effect=list):
            b = self.get(BILAN_MOIS, date_debut="2026-12-01", date_fin="2026-12-31")
        self.assertEqual((b["perimetre"]["sites"], b["perimetre"]["dans_bilan"]), (2, 1))
        self.assertEqual(b["totaux"]["stock_debut_l"], 300)


class CompteurUnique(BaseApi):
    def _row(self, th):
        return {"site_id": "A", "perimetre": E.PERIMETRE_GE, "conso_theorique_l": Decimal(th), "cph_days": 31, "blocked_days": {}, "statut_cph": "CPH_COMPLET"}

    def _val(self, retenue, statut, libelle, motif=None, theo=620):
        return {"A": {"retenue_l": retenue, "conso_comparee_l": retenue, "theorique_l": theo, "theorique_comparee_l": theo, "ecart_l": retenue - theo, "type": "MOIS", "stock_initial_l": 1000, "stock_final_l": 380, "enoc": True,
                      "certification_unique": {"statut": statut, "libelle": libelle, "motif": motif}}}

    def test_mois_non_calcule_pas_de_compteur_jamais_zero(self):
        demarrage("SIM_01")
        self.assertIsNone(CT.compteur_du_mois(D1, D31))

    def test_controle_cph_theorique_nulle_et_non_certifiable(self):
        rows = [self._row("0")]
        R.appliquer(rows, D1, D31, valeurs=self._val(0, "CERTIFIE", "Certifié", theo=0))
        self.assertIsNone(rows[0]["rapprochement"]["ecart_pct"])
        self.assertIn("écart % non calculable", rows[0]["rapprochement"]["motifs"][0])
        rows = [self._row("620")]
        R.appliquer(rows, D1, D31, valeurs=self._val(630, "NON_CALCULABLE", "Non certifiable", "borne ou livraison estimée"))
        self.assertEqual((rows[0]["statut_rapprochement_calcul"], rows[0]["rapprochement_statut"]), (E.SR_CALCULE, E.R_DONNEES_INCOMPLETES))
        self.assertIn("NON_CERTIFIABLE", {v for d in vars(VC).values() if isinstance(d, dict) for v in d if isinstance(v, str)})

    def test_controle_cph_periode_libre_dite_analyse(self):
        from fuel_tracking.tests_chaine_comptable import admin

        demarrage("SIM_01")                                             # la chaîne démarre après novembre
        c = self.client_api
        for a, b, attendu in (("2026-12-01", "2026-12-15", True), ("2026-12-01", "2026-12-31", False), ("2026-10-01", "2026-10-15", False)):
            with _au():
                s = c.get("/api/fuel-tracking/cph/", {"start": a, "end": b}).json()["synthesis"]
            self.assertEqual(bool(s["analyse"]), attendu, a + b)

    def test_controle_cph_filtre_compte_les_memes_sites_que_le_tableau(self):
        for s in ("A", "B", "C"):
            demarrage(s, ck=1000, cm=1000)
            self.gardien(s, D31, 380)
        self.mois()
        from fuel_tracking import tests as T

        ligne = lambda s: T.period(T.outdoor(site_id=s), {}, D1, D31, [], E.EngineSettings())  # noqa: E731
        faux = lambda a, b, country=None, zone=None, **k: [ligne(s) for s in (("A",) if zone else ("A", "B", "C"))]  # noqa: E731
        with mock.patch.object(VC, "compute_period_summary", side_effect=faux), _au():
            lu = lambda **q: self.client_api.get("/api/fuel-tracking/cph/", {"start": "2026-12-01", "end": "2026-12-31", **q}).json()["synthesis"]["certification_unique"]  # noqa: E731,E501
            self.assertEqual((lu()["sites_certifies"], lu(zone="NORD")["sites_certifies"]), (3, 1))

    def test_export_cph_jamais_certifie_sur_une_periode_d_analyse(self):
        from fuel_tracking import tests as T

        demarrage("SIM_01")
        facts = {D1 + timedelta(days=i): T.fact(dse_runtime_h=10, tracker_ge_on_slots=10, p_dc_ge_tracker_kw=T.D("8"), eff_ge_tracker=T.D("0.8"),
                                                 measured_conso_l=T.D("34")) for i in range(15)}
        fin = D(2026, 12, 15)
        obs = E.Observation(start=D1, end=fin, opening_fuel_l=T.D("1000"), fuel_deliveries_l=T.D("0"), fuel_transfer_in_l=T.D("0"), fuel_transfer_out_l=T.D("0"),
                            fuel_theft_l=T.D("0"), fuel_drain_l=T.D("0"), closing_fuel_l=T.D("490"), observation_status="Validé", import_file="x")
        r = T.period(T.outdoor(), facts, D1, fin, [obs], E.EngineSettings(enoc_deliveries_connected=True))
        self.assertIn("CERTIFIE", (r["rapprochement_statut"], r["comparaison"]["statut"]))
        with mock.patch.object(VC, "compute_period", return_value=[r]), _au():
            x = self.client_api.get("/api/fuel-tracking/cph/export/controle/", {"start": "2026-12-01", "end": "2026-12-15"})
        txt = (b"".join(x.streaming_content) if x.streaming else x.content).decode("utf-8-sig")
        self.assertNotIn(";CERTIFIE;", txt)
        self.assertIn("ECART_DANS_SEUIL", txt)
        self.assertIn(";CERTIFIE;", ";".join(str(c) for li in VC._csv_rows([r], False) for c in li))           # mois entier : inchangé

    def test_validation_conso_statut_du_site_celui_des_bilans(self):
        demarrage("OK", ck=1000, cm=1000)
        demarrage("ECART", ck=1000, cm=1000)
        demarrage("OUVERT", ck=1000, cm=1000)
        self.gardien("OK", D31, 380)
        self.gardien("ECART", D31, 100)
        self.mois()
        ancien = {"statut": "CERTIFIE", "drapeaux": ["x"]}
        x = {s: VV._certification_site(D1, s, ancien) for s in ("OK", "ECART", "OUVERT", "INCONNU")}
        self.assertEqual({s: y["statut"] for s, y in x.items()}, {"OK": "CERTIFIE", "ECART": "NON_CERTIFIE", "OUVERT": "NON_CALCULABLE", "INCONNU": "NON_CALCULABLE"})
        self.assertIn("aucun bilan terrain", x["INCONNU"]["motif"])
        self.assertEqual(x["ECART"]["drapeaux"], ["x"])
        self.assertIs(VV._certification_site(NOV1, "OK", ancien), ancien)                    # avant décembre : inchangé


class TicketsEsco(Base):
    def test_les_tickets_carburant_suivent_la_certification_unique(self):
        from esco.services import tickets_mvp1 as T

        lignes = lambda: [{"site_id": s, "site_name": s, "perimetre": E.PERIMETRE_GE, "conso_theorique_l": Decimal(620), "cph_days": 31,  # noqa: E731
                           "rapprochement_statut": E.R_NON_CERTIFIE, "rapprochement": {"ecart_l": 500}} for s in ("OK", "ECART", "OUVERT")]
        demarrage("OK", ck=1000, cm=1000)
        demarrage("ECART", ck=1000, cm=1000)
        demarrage("OUVERT", ck=1000, cm=1000)
        self.gardien("OK", D31, 380)
        self.gardien("ECART", D31, 100)
        self.base_ge("OK", "ECART", "OUVERT")
        self.mois()
        from fuel_tracking.services import cph_service

        vrai = cph_service.compute_period_summary                                            # Suivi Conso l'appelle aussi, avec ses filtres
        with _au(), mock.patch.object(cph_service, "compute_period_summary", side_effect=lambda a, b, **k: vrai(a, b, **k) if k else lignes()):
            dec = T.anomalies_fuel_non_certifie(D(2027, 1, 5))
            nov = T.anomalies_fuel_non_certifie(D(2026, 12, 5))
            with mock.patch.object(R, "appliquer", return_value={"source": "AUTRE"}), self.assertRaises(T.SourceIndisponible):
                T.anomalies_fuel_non_certifie(D(2027, 1, 5))                                 # illisible : pas de ticket inventé ni de ticket fermé
            # vraie panne du calcul des stocks (le tableau, lui, affiche « n.d. ») et mois pas encore calculé : aucun ticket fermé
            for n in ("anomalies_non_parvenues", "anomalies_penalites", "anomalies_optimisation", "anomalies_rupture"):
                v = mock.patch.object(T, n, side_effect=T.SourceIndisponible("hors du test"))
                v.start()
                self.addCleanup(v.stop)
            from esco.models import Ticket

            ouverts = lambda: list(Ticket.objects.filter(cle_source="ECART:2026-12").values_list("statut", flat=True))  # noqa: E731
            T.generer_tickets_mvp1(D(2027, 1, 5))
            avant = ouverts()
            self.assertEqual(len(avant), 1)
            with mock.patch.object(MU, "calcul", side_effect=RuntimeError("source illisible")), self.assertLogs("esco.services.tickets_mvp1", "ERROR"):
                self.assertIn("ignoree", T.generer_tickets_mvp1(D(2027, 1, 5))["fuel_non_certifie"])
            self.assertEqual(ouverts(), avant)
            with _au(D(2027, 2, 2)):                                                         # décembre pas envoyé : janvier non calculable
                self.assertIn("ignoree", T.generer_tickets_mvp1(D(2027, 2, 2))["fuel_non_certifie"])
            self.assertEqual(ouverts(), avant)
        self.assertEqual(sorted(dec), ["ECART:2026-12"])
        self.assertAlmostEqual(dec["ECART:2026-12"]["donnees"]["ecart_l"], 280, places=0)
        self.assertEqual(sorted(nov), ["ECART:2026-11", "OK:2026-11", "OUVERT:2026-11"])     # avant décembre : règle inchangée


class LivraisonApresLeGel(Base):
    def test_cloturee_entre_le_gel_et_l_import(self):
        demarrage("SIM_01")
        Dem.objects.update(importe_le=timezone.make_aware(datetime(2026, 12, 28, 9)), livraisons_mois_l=400)
        gel = CC.gel_de("2026-11")
        for ref, clos in (("AVANT", gel - timedelta(days=1)), ("ENTRE", date(2026, 12, 15)), ("APRES", date(2026, 12, 29))):
            ticket(ref, "SIM_01", reel_le=D(2026, 11, 20), reel=400, approuve=400, av=100, ap=500)
            EQ.objects.filter(enoc_reference=ref).update(closed_at=timezone.make_aware(datetime(clos.year, clos.month, clos.day, 9)))
        self.mois()
        with _au():
            x = {y["ref"]: y for y in K.anomalies("2026-12")["lignes"] if y["type"] == K.APRES_CLOTURE}
        self.assertEqual(set(x), {"ENTRE", "APRES"})
        self.assertIn("À vérifier", x["ENTRE"]["motif"])                                     # l'Excel peut déjà l'avoir comptée
        self.assertIn("400", x["ENTRE"]["motif"])


class EnocInjoignable(Base):
    def test_la_panne_est_dite_dans_le_controle(self):
        demarrage("SIM_01")
        self.mois()
        with _au():
            self.assertEqual([a for a in K.anomalies("2026-12")["avertissements"] if "gardien" in a and "non lus" in a], [])
            for panne in ({"return_value": ({}, "ENOC injoignable")}, {"side_effect": RuntimeError("x")}):
                with mock.patch.object(S, "_guard_readings", **panne):
                    self.assertEqual(len([a for a in K.anomalies("2026-12")["avertissements"] if "relevés de gardien non lus" in a]), 1)

    def test_un_releve_de_gardien_saisi_l_apres_midi_est_vu_par_le_calcul_de_la_nuit(self):
        enoc = {}
        cache.set_many({S._pkey(S.PREFIX_GUARD, "SIM_01", D(2026, 12, 29 - i)): {} for i in range(10)}, 3600)       # lus le matin : rien
        enoc[("SIM_01", D(2026, 12, 29))] = {"litres": 350.0, "compteur": None}                                    # saisi l'après-midi
        lus = []

        def lire(pairs):
            lus.append(pairs)
            return {k: v for k, v in enoc.items() if k in pairs}, None

        with mock.patch.object(S, "_fetch_guard", side_effect=lire):
            self.assertIsNone(S.relire_gardiens_vides({"SIM_01"}, D(2026, 12, 30)))
            self.assertEqual({d for _s, d in lus[0]}, {D(2026, 12, 24 + i) for i in range(6)})                       # 7 derniers jours, déjà lus vides
            self.assertEqual(S._cached(S.PREFIX_GUARD, {("SIM_01", D(2026, 12, 29))})[0][("SIM_01", D(2026, 12, 29))]["litres"], 350)
            S.relire_gardiens_vides({"SIM_01"}, D(2026, 12, 30))
        self.assertNotIn(("SIM_01", D(2026, 12, 29)), lus[1])                                                       # trouvé : plus relu
        with mock.patch.object(S, "_fetch_guard", return_value=({}, "ENOC injoignable")):
            self.assertEqual(S.relire_gardiens_vides({"SIM_01"}, D(2026, 12, 30)), "ENOC injoignable")
        self.assertEqual(S._cached(S.PREFIX_GUARD, {("SIM_01", D(2026, 12, 29))})[0][("SIM_01", D(2026, 12, 29))]["litres"], 350)

    def test_panne_d_enoc_en_cache_relue_au_calcul_suivant(self):
        # avant : la paire marquée « ENOC injoignable » restait 10 minutes, le calcul relancé ne voyait pas le relevé de 350 L
        paire = ("SIM_01", D(2026, 12, 29))
        with mock.patch.object(S, "_fetch_guard", return_value=({}, "ENOC injoignable")):
            self.assertEqual(S._points(S.PREFIX_GUARD, S._fetch_guard, {paire})[1], "ENOC injoignable")
        with mock.patch.object(S, "_fetch_guard", side_effect=lambda lot: ({paire: {"valeur_l": 350}} if paire in lot else {}, None)):
            self.assertIsNone(S.relire_gardiens_vides({"SIM_01"}, D(2026, 12, 30)))
            vals, err, _ = S._points(S.PREFIX_GUARD, S._fetch_guard, {paire, ("SIM_01", D(2026, 12, 28))})
        self.assertEqual((vals[paire], err), ({"valeur_l": 350}, None))

    def test_une_decision_sur_un_site_ne_relit_pas_enoc(self):
        demarrage("SIM_01")
        with mock.patch.object(S, "relire_gardiens_vides", return_value=None) as m, _au():
            CC.calculer_mois("2026-12", {"SIM_01"}, au=D(2027, 1, 5))
        m.assert_not_called()

    def test_le_calcul_enregistre_relit_un_essai_a_blanc_non(self):
        demarrage("SIM_01")
        with mock.patch.object(S, "relire_gardiens_vides", return_value=None) as m:
            self.mois(persister=False)
            self.assertEqual(m.call_count, 0)
            self.mois()
            self.assertEqual(m.call_count, 1)
        with mock.patch.object(S, "relire_gardiens_vides", side_effect=RuntimeError("x")), self.assertLogs("fuel_tracking.services.chaine_comptable", "WARNING"):
            with self.assertRaises(CC.SourcesNonLues):                                                              # ENOC muet : les lignes sont gardées
                self.mois()
        self.assertTrue(L.objects.filter(mois="2026-12", site_id="SIM_01").exists())


class TousLesSitesBloquants(Base):
    def test_la_liste_complete_est_disponible(self):
        for i in range(60):
            demarrage(f"N{i:02d}", ck=300, cm=300)
            self.gardien(f"N{i:02d}", D31, 1080)
        self.mois()
        a, b = CC.resume("2026-12")["controles"]["negatifs"], CC.resume("2026-12", limite=None)["controles"]["negatifs"]
        self.assertEqual((a["nb"], len(a["sites"]), b["nb"], len(b["sites"])), (60, 50, 60, 60))

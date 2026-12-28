"""Tests d'acceptation de l'addendum v1.2.1 (23/12/2026) sur le moteur pur des deux chaînes de stock :
T1–T13, T19, T23, T24, T25–T30 (§ 11, § 14.4, § 15.6) et matrice C1–C12, C1a–C5b (§ 14)."""
from datetime import date

from django.test import SimpleTestCase

from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services.chaines_stock import Borne, Contexte, Donnee, Mouvement, Transition

D = date
VINGT = lambda _d: 20.0  # noqa: E731 — conso théorique 20 L/j


def ctx(*mvts, th=VINGT, **kw):
    return Contexte(mouvements=list(mvts), th=th, capacite_l=kw.pop("capacite_l", 1000.0), **kw)


def liv(j, l=400.0, **kw):
    return Mouvement(j, l, cs.LIVRAISON, **kw)


def vol(j, l, qualifie_le):
    return Mouvement(j, l, cs.VOL, qualifie_le=qualifie_le)


def rel(j, l, src=cs.RELEVE_ENOC):
    return Donnee(j, src, stock_l=l)


def ticket(j, q, apres=None, avant=None):
    return Donnee(j, cs.REFUELING, quantite_l=q, niveau_avant_l=avant, niveau_apres_l=apres)


GEL_DEC, GEL_JAN, GEL_FEV = D(2027, 1, 5), D(2027, 2, 5), D(2027, 3, 5)
DEC = [(2026, 12, GEL_DEC)]
DEC_JAN = DEC + [(2027, 1, GEL_JAN)]


class Approx:
    def near(self, a, b, tol=0.1):
        self.assertIsNotNone(a)
        self.assertAlmostEqual(a, b, delta=tol)


# =====================================================================================================================
# § 11 — site SIM-01 : cuve 1 000 L, th = 20 L/j, SF_c(30/11) = 540, borne 640 L le 25/11
# =====================================================================================================================
class Sim01Tests(Approx, SimpleTestCase):
    def setUp(self):
        self.depart = Borne(D(2026, 11, 25), 640.0, cs.RELEVE_ENOC)
        self.ctx = ctx(liv(D(2026, 12, 5)), liv(D(2027, 1, 2)), liv(D(2027, 1, 15), 500.0))
        self.g18 = rel(D(2026, 12, 18), 570.0, cs.GARDIENNAGE)
        self.t02 = ticket(D(2027, 1, 2), 400.0, apres=640.0)
        self.g30 = rel(D(2027, 1, 30), 520.0, cs.GARDIENNAGE)

    def test_t1_t2_t3_ticket_synchronise(self):
        dec = cs.cloturer(self.depart, 540.0, [self.g18, self.t02, self.g30], self.ctx, DEC)[0]
        b = dec["bilans"][0]
        # T1 : bilan 25/11 → 02/01 = 640 + 400 + 400 − 640 = 800 ; théorique 760 ; écart 40 → certifié
        self.assertEqual((b.debut.jour, b.fin.jour), (D(2026, 11, 25), D(2027, 1, 2)))
        self.near(b.variation_retenue_l, 800)
        self.near(b.theo_l, 760)
        self.assertEqual(b.statut, cs.CERTIFIE)
        # T2 : prorata 5/38, 31/38, 2/38
        self.near(b.part_conso(D(2026, 11, 25), D(2026, 11, 30), self.ctx), 105.3)
        self.near(b.part_conso(D(2026, 11, 30), D(2026, 12, 31), self.ctx), 652.6)
        self.near(b.part_conso(D(2026, 12, 31), D(2027, 1, 31), self.ctx), 42.1)
        # T3 : SF_c(31/12) 282,1 relevé reporté +2 j haute ; régularisation novembre 5,3 ; déclaré 657,9
        self.near(dec["stock_fin_l"], 282.1)
        self.assertEqual(dec["libelle_statut"], "RELEVÉ REPORTÉ (+2 j)")
        self.assertEqual(dec["confiance"], "HAUTE")
        self.near(dec["regularisation_cloture_l"], 5.3)
        self.near(dec["conso_courante_l"], 652.6)
        self.near(dec["conso_declaree_l"], 657.9)
        self.near(dec["bouclage_l"], 0, 0.01)

    def test_t4_a_t8_ticket_non_synchronise_puis_janvier(self):
        def connues(gel):  # le ticket du 02/01 n'est synchronisé qu'après le gel de décembre
            return [d for d in (self.g18, self.g30) if d.jour <= gel] + ([self.t02] if gel >= GEL_JAN else [])
        dec, jan = cs.cloturer(self.depart, 540.0, [], self.ctx, DEC_JAN, donnees_au=connues)
        # T4
        b = dec["bilans"][0]
        self.assertEqual(b.fin.jour, D(2026, 12, 18))
        self.near(b.variation_retenue_l, 470)
        self.near(b.theo_l, 460)
        self.assertEqual(b.statut, cs.CERTIFIE)
        self.near(dec["stock_fin_l"], 310)
        self.assertEqual(dec["libelle_statut"], "ESTIMÉ PROJETÉ (−13 j)")
        self.assertEqual(dec["confiance"], "FAIBLE")
        self.near(dec["conso_declaree_l"], 630)
        # T5 : bilan 18/12 → 30/01 = 950 ; théorique 860 ; écart 90 → à qualifier ; le ticket n'est qu'un contrôle
        b2 = jan["bilans"][1]
        self.assertEqual((b2.debut.jour, b2.fin.jour), (D(2026, 12, 18), D(2027, 1, 30)))
        self.assertEqual(jan["bilans"][0].fin.jour, D(2026, 12, 18))  # bornes de décembre inchangées
        self.near(b2.variation_retenue_l, 950)
        self.near(b2.theo_l, 860)
        self.assertEqual(b2.statut, cs.A_QUALIFIER)
        # T6 : régularisation de décembre 27,2 passée en janvier
        self.near(jan["stock_recalcule_prec_l"], 282.8)
        self.near(jan["regularisation_cloture_l"], 27.2)
        self.assertIn("écart non qualifié réparti au prorata", jan["motif_regularisation"])
        # T7 : stock au 01/01 = 310 figé ; SF_c(31/01) = 500 ; déclaré 710 = 682,8 + 27,2
        self.near(jan["stock_debut_l"], 310)
        self.near(jan["livraisons_l"], 900)
        self.near(jan["stock_fin_l"], 500)
        self.assertEqual(jan["libelle_statut"], "ESTIMÉ PROJETÉ (−1 j)")
        self.assertEqual(jan["confiance"], "HAUTE")
        self.near(jan["conso_courante_l"], 682.8)
        self.near(jan["conso_declaree_l"], 710)
        # T8 : cumul 630 + 710 = 1 340 = 540 + 400 + 900 − 500
        c = cs.controles([dec, jan], 540.0)
        self.assertTrue(c["ok"], c["erreurs"])
        self.near(c["cumul_declare_l"], 1340)

    def test_t13_jamais_taux_fois_jours(self):
        """La conso déclarée est toujours le bilan R3, même quand un taux × 31 j donnerait autre chose."""
        dec = cs.cloturer(self.depart, 540.0, [self.g18], self.ctx, DEC)[0]
        self.near(dec["conso_declaree_l"], 540 + 400 - dec["stock_fin_l"])
        self.assertNotAlmostEqual(dec["conso_declaree_l"], 20 * 31, delta=1)


class TicketsEtBornesTests(Approx, SimpleTestCase):
    def test_t9_ticket_sans_niveau_avant_egal_quantite_refuse(self):
        v, motif = cs.valeur_borne(ticket(D(2027, 1, 2), 400.0, apres=400.0), 1000.0)
        self.assertIsNone(v)
        self.assertIn("niveau avant vide", motif)

    def test_ticket_niveau_avant_vide_jamais_lu_comme_zero(self):
        self.assertEqual(cs.valeur_borne(ticket(D(2027, 1, 2), 400.0), 1000.0)[0], None)
        self.assertEqual(cs.valeur_borne(ticket(D(2027, 1, 2), 400.0, avant=240.0), 1000.0)[0], 640.0)
        self.assertEqual(cs.valeur_borne(ticket(D(2027, 1, 2), 400.0, apres=700.0, avant=290.0), 1000.0)[0], 700.0)

    def test_t10_valeurs_hors_bornes_physiques(self):
        for x in (-300.0, 5263.0):
            v, motif = cs.valeur_borne(rel(D(2026, 12, 31), x), 1000.0)
            self.assertIsNone(v, x)
        fin, refus = cs.choisir_fin([rel(D(2026, 12, 31), 5263.0)], D(2026, 11, 30), D(2026, 12, 31), 1000.0)
        self.assertIsNone(fin)
        self.assertIn("capacité", refus[0]["motif"])

    def test_choix_fin_egalite_apres_j_et_ordre_des_sources(self):
        j = D(2026, 12, 31)
        fin, _ = cs.choisir_fin([rel(D(2026, 12, 29), 300.0), rel(D(2027, 1, 2), 280.0)], D(2026, 11, 30), j, 1000.0)
        self.assertEqual(fin.jour, D(2027, 1, 2))
        meme_jour = [ticket(D(2027, 1, 1), 400.0, apres=700.0), rel(D(2027, 1, 1), 650.0, cs.GARDIENNAGE),
                     rel(D(2027, 1, 1), 660.0)]
        fin, _ = cs.choisir_fin(meme_jour, D(2026, 11, 30), j, 1000.0)
        self.assertEqual(fin.source, cs.RELEVE_ENOC)
        # hors fenêtre J − 15 : ignorée
        fin, _ = cs.choisir_fin([rel(D(2026, 12, 10), 500.0)], D(2026, 11, 30), j, 1000.0)
        self.assertIsNone(fin)

    def test_t23_ecart_80_a_qualifier_puis_certifie_ecart_qualifie(self):
        debut, fin = Borne(D(2026, 11, 30), 600.0, cs.RELEVE_ENOC), Borne(D(2026, 12, 31), 300.0, cs.RELEVE_ENOC)
        c = ctx(liv(D(2026, 12, 10)), vol(D(2026, 12, 20), 80.0, D(2027, 1, 3)))
        avant = cs.bilan_mesure(debut, fin, c, au=D(2027, 1, 2))
        self.near(avant.verdict["ecart_l"], 80)
        self.assertEqual(avant.statut, cs.A_QUALIFIER)
        apres = cs.bilan_mesure(debut, fin, c, au=D(2027, 1, 3))
        self.assertEqual(apres.statut, cs.CERTIFIE_ECART_QUALIFIE)
        self.near(apres.pertes_l, 80)

    def test_t24_borne_projetee_jamais_certifiable(self):
        """Sans relevé de fin, aucun verdict : la période est ouverte, l'estimation est « non certifiable »."""
        dec = cs.cloturer(Borne(D(2026, 11, 30), 600.0, cs.RELEVE_ENOC), 600.0, [], ctx(liv(D(2026, 12, 10))), DEC)[0]
        b = dec["bilans"][0]
        self.assertEqual(b.statut, cs.PERIODE_OUVERTE)
        self.assertFalse(b.certifie)
        self.assertFalse(dec["certification"]["certifiable"])


# =====================================================================================================================
# § 14 — matrice C1–C12 (cuve 1 000 L, 20 L/j, borne 600 L le 30/11, SF_c(30/11) = 600, livraison 400 L le 10/12)
# =====================================================================================================================
DEP = Borne(D(2026, 11, 30), 600.0, cs.RELEVE_ENOC)


class MatriceTests(Approx, SimpleTestCase):
    def dec(self, donnees, *mvts, depart=DEP, sf=600.0, **kw):
        c = ctx(liv(D(2026, 12, 10)), *mvts)
        return cs.cloturer(depart, sf, donnees, c, DEC, **kw)[0]

    def check(self, x, variation, theo, statut, stock_fin, libelle, declaree, courante=620.0, regul=0.0, pertes=0.0):
        b = x["bilans"][0]
        if variation is None:
            self.assertEqual(b.statut, cs.PERIODE_OUVERTE)
        else:
            self.near(b.variation_retenue_l, variation)
            self.near(b.theo_l, theo)
            self.assertEqual(b.statut, statut)
        self.near(x["stock_fin_l"], stock_fin)
        self.assertEqual(x["libelle_statut"], libelle)
        self.near(x["conso_courante_l"], courante)
        self.near(x["regularisation_cloture_l"], regul)
        self.near(x["pertes_l"], pertes)
        self.near(x["conso_declaree_l"], declaree)
        self.near(x["bouclage_l"], 0, 0.01)

    def test_c1_releve_au_dernier_jour(self):
        self.check(self.dec([rel(D(2026, 12, 31), 380.0)]), 620, 620, cs.CERTIFIE, 380, "RELEVÉ", 620)

    def test_c2_releve_le_03_01(self):
        x = self.dec([rel(D(2027, 1, 3), 320.0)])
        self.check(x, 680, 680, cs.CERTIFIE, 380, "RELEVÉ REPORTÉ (+3 j)", 620)
        self.assertEqual(x["confiance"], "HAUTE")

    def test_c3_dernier_releve_le_20_12(self):
        x = self.dec([rel(D(2026, 12, 20), 600.0, cs.GARDIENNAGE)])
        self.check(x, 400, 400, cs.CERTIFIE, 380, "ESTIMÉ PROJETÉ (−11 j)", 620)
        self.assertEqual(x["confiance"], "FAIBLE")

    def test_c4_t19_aucune_donnee_periode_ouverte(self):
        x = self.dec([])
        self.check(x, None, None, None, 380, "ESTIMÉ PROJETÉ depuis la clôture (−31 j)", 620)
        self.assertEqual(x["confiance"], "TRES_FAIBLE")
        v = x["certification"]
        self.assertEqual(v["libelle"], "PÉRIODE OUVERTE (31 j)")
        self.near(v["stock_estime_l"], 380)
        self.near(v["conso_estimee_l"], 620)
        self.assertEqual(v["phrase"], x["phrase"])   # une seule estimation, la même que l'export Finance
        self.assertFalse(v["certifiable"])
        # T19 suite : relevé du 08/01 à 240 L → bilan 30/11 → 08/01 (variation 760, théorique 780, écart −20, certifié)
        dec, jan = cs.cloturer(DEP, 600.0, [rel(D(2027, 1, 8), 240.0)], ctx(liv(D(2026, 12, 10))), DEC_JAN)
        self.assertEqual(dec["bilans"][0].statut, cs.PERIODE_OUVERTE)
        b = jan["bilans"][0]
        self.assertEqual((b.debut.jour, b.fin.jour), (D(2026, 11, 30), D(2027, 1, 8)))
        self.near(b.variation_retenue_l, 760)
        self.near(b.theo_l, 780)
        self.near(b.verdict["ecart_l"], -20)
        self.assertEqual(b.statut, cs.CERTIFIE)

    def test_c5_vol_qualifie_avant_la_cloture(self):
        x = self.dec([rel(D(2026, 12, 31), 250.0)], vol(D(2026, 12, 22), 130.0, D(2026, 12, 23)))
        self.near(x["bilans"][0].variation_brute_l, 750)
        self.check(x, 620, 620, cs.CERTIFIE_ECART_QUALIFIE, 250, "RELEVÉ", 620, pertes=130)

    def test_c6_ecart_non_explique(self):
        x = self.dec([rel(D(2026, 12, 31), 250.0)])
        self.check(x, 750, 620, cs.A_QUALIFIER, 250, "RELEVÉ", 750, courante=750)

    def test_c7_ticket_du_02_01_niveau_apres(self):
        x = self.dec([ticket(D(2027, 1, 2), 400.0, apres=740.0)], liv(D(2027, 1, 2)))
        self.check(x, 660, 660, cs.CERTIFIE, 380, "RELEVÉ REPORTÉ (+2 j)", 620)
        self.near(x["livraisons_l"], 400)   # les 400 L du 02/01 vont en janvier
        # janvier part de 740 L le 02/01, sans recompter les 400 L
        c = ctx(liv(D(2026, 12, 10)), liv(D(2027, 1, 2)))
        _, jan = cs.cloturer(DEP, 600.0, [ticket(D(2027, 1, 2), 400.0, apres=740.0), rel(D(2027, 1, 31), 160.0)], c, DEC_JAN)
        b = jan["bilans"][1]
        self.assertEqual((b.debut.jour, b.debut.stock_l), (D(2027, 1, 2), 740.0))
        self.near(b.entrees_l, 0)
        self.near(jan["livraisons_l"], 400)

    def test_c8_ticket_refuse_repli_sur_gardiennage(self):
        x = self.dec([ticket(D(2027, 1, 2), 400.0, apres=400.0), rel(D(2026, 12, 20), 600.0, cs.GARDIENNAGE)],
                     liv(D(2027, 1, 2)))
        self.check(x, 400, 400, cs.CERTIFIE, 380, "ESTIMÉ PROJETÉ (−11 j)", 620)
        self.assertEqual(len(x["bilans"][0].refus), 1)

    def test_c9_releve_hors_capacite_periode_ouverte(self):
        x = self.dec([rel(D(2026, 12, 31), 5263.0)])
        self.check(x, None, None, None, 380, "ESTIMÉ PROJETÉ depuis la clôture (−31 j)", 620)
        self.assertIn("capacité", x["bilans"][0].refus[0]["motif"])

    def test_c10_site_sans_cuve(self):
        c = Contexte(mouvements=[liv(D(2026, 12, 15), 200.0)], th=VINGT, sans_cuve=True)
        x = cs.cloturer(DEP, 0.0, [], c, DEC)[0]
        self.assertEqual(x["bilans"], [])
        self.assertEqual(x["statut_stock"], cs.PAS_DE_BILAN)
        self.assertEqual((x["conso_declaree_l"], x["pertes_sites_solaires_l"]), (0.0, 200.0))

    def test_c11_t12_t29_vol_qualifie_apres_la_cloture(self):
        c = ctx(liv(D(2026, 12, 10)), liv(D(2027, 1, 15), 500.0), vol(D(2026, 12, 28), 100.0, D(2027, 1, 10)))
        dec, jan = cs.cloturer(DEP, 600.0, [rel(D(2026, 12, 31), 280.0), rel(D(2027, 1, 31), 160.0)], c, DEC_JAN)
        self.assertEqual(dec["bilans"][0].statut, cs.A_QUALIFIER)
        self.near(dec["conso_declaree_l"], 720)
        self.near(dec["pertes_l"], 0)
        # janvier : décembre certifié après qualification ; reclassement −100, pertes régularisées +100
        self.assertEqual(jan["bilans"][0].statut, cs.CERTIFIE_ECART_QUALIFIE)
        self.assertEqual(jan["bilans"][1].statut, cs.CERTIFIE)
        self.near(jan["stock_debut_l"], 280)
        self.near(jan["pertes_regularisees_l"], 100)
        self.near(jan["reclassement_l"], -100)
        self.near(jan["regularisation_cloture_l"], 0)
        self.near(jan["conso_courante_l"], 620)
        self.near(jan["conso_declaree_l"], 520)
        self.near(jan["stock_fin_l"], 160)
        self.assertTrue(jan["commentaire_obligatoire"])
        self.assertTrue(cs.controles([dec, jan], 600.0)["ok"])

    def test_c12_t30_transition_releve_du_04_12(self):
        tr = Transition(ce=D(2026, 12, 4), ck_l=300.0, cm_l=300.0)
        depart = Borne(tr.ce, tr.ck_l, "CLOTURE_NOV")
        c = ctx(liv(D(2026, 12, 4), 200.0, declaree_mois_precedent=True), liv(D(2026, 12, 10)), liv(D(2027, 1, 15), 500.0))
        dec, jan = cs.cloturer(depart, tr.cm_l, [rel(D(2026, 12, 31), 160.0), rel(D(2027, 1, 31), 40.0)], c, DEC_JAN,
                               transition=tr)
        b = dec["bilans"][0]
        self.assertEqual(b.debut.jour, D(2026, 12, 4))
        self.near(b.entrees_l, 400)          # les 200 L du 04/12 sont avant le début
        self.near(b.variation_retenue_l, 540)
        self.near(b.theo_l, 540)
        self.assertEqual(b.statut, cs.CERTIFIE)
        self.near(dec["livraisons_l"], 400)  # pas recomptés pour la Finance
        self.near(dec["stock_fin_l"], 160)
        self.near(dec["conso_courante_l"], 620)
        self.near(dec["regularisation_cloture_l"], -80)
        self.near(dec["conso_declaree_l"], 540)
        self.near(jan["stock_debut_l"], 160)
        self.near(jan["conso_declaree_l"], 620)
        self.near(jan["regularisation_cloture_l"], 0)
        self.assertEqual(jan["bilans"][1].statut, cs.CERTIFIE)


# =====================================================================================================================
# § 14.3 — variantes selon la date du relevé initial (régime normal)
# =====================================================================================================================
class VariantesTests(Approx, SimpleTestCase):
    A = Borne(D(2026, 11, 25), 640.0, cs.RELEVE_ENOC)   # variante a, SF_c(30/11) figé 540

    def var_a(self, donnees, *mvts, th=VINGT):
        return cs.cloturer(self.A, 540.0, donnees, ctx(liv(D(2026, 12, 10)), *mvts, th=th), DEC)[0]

    def var_b(self, donnees, *mvts, fin_nov=540.0, livraison_nov=None):
        """Variante b : bilan de novembre 10/11 (1 000 L) → 03/12 ; SF_c(30/11) figé = 600 (report à la clôture
        de novembre). Décembre se calcule avec ce bilan dans l'historique."""
        m = [liv(D(2026, 12, 10)), *mvts] + ([livraison_nov] if livraison_nov else [])
        c = ctx(*m)
        nov_debut = Borne(D(2026, 11, 10), 1000.0, cs.RELEVE_ENOC)
        donnees = [rel(D(2026, 12, 3), fin_nov), *donnees]
        hist = cs.chaine_terrain(nov_debut, donnees, c, [(2026, 11)], au=D(2026, 12, 5))
        bilans = cs.chaine_terrain(nov_debut, donnees, c, [(2026, 12)], au=GEL_DEC, historique=hist)
        return cs.ligne_finance(2026, 12, 600.0, bilans, c, GEL_DEC), bilans

    def test_c1a(self):
        x = self.var_a([rel(D(2026, 12, 31), 320.0)])
        b = x["bilans"][0]
        self.near(b.variation_retenue_l, 720)
        self.assertEqual(b.statut, cs.CERTIFIE)
        self.near(x["stock_recalcule_prec_l"], 540)
        self.near(x["regularisation_cloture_l"], 0)
        self.near(x["conso_declaree_l"], 620)

    def test_c1b(self):
        x, bilans = self.var_b([rel(D(2026, 12, 31), 380.0)])
        self.assertEqual(bilans[1].debut.jour, D(2026, 12, 3))
        self.near(bilans[1].variation_retenue_l, 560)
        self.near(x["regularisation_cloture_l"], 0)
        self.near(x["conso_declaree_l"], 620)

    def test_c1c_sous_estimation_de_novembre_en_regularisation(self):
        x = self.var_a([rel(D(2026, 12, 31), 284.0)])
        b = x["bilans"][0]
        self.near(b.variation_retenue_l, 756)
        self.assertEqual(b.statut, cs.CERTIFIE)
        self.near(x["conso_courante_l"], 651)
        self.near(x["regularisation_cloture_l"], 5)
        self.near(x["conso_declaree_l"], 656)

    def test_c1d_livraison_avant_le_releve_initial(self):
        x, bilans = self.var_b([rel(D(2026, 12, 31), 580.0)], fin_nov=740.0, livraison_nov=liv(D(2026, 12, 2), 200.0))
        self.near(bilans[0].variation_retenue_l, 460)     # les 200 L du 02/12 sont dans le bilan de novembre
        self.near(bilans[1].entrees_l, 400)
        self.near(x["livraisons_l"], 600)                 # pour la Finance, au mois de leur date
        self.near(x["stock_fin_l"], 580)
        self.near(x["conso_declaree_l"], 620)
        self.near(x["regularisation_cloture_l"], 0)

    def test_c2a_c2b(self):
        x = self.var_a([rel(D(2027, 1, 3), 260.0)])
        self.near(x["bilans"][0].variation_retenue_l, 780)
        self.near(x["stock_fin_l"], 320)
        self.near(x["conso_declaree_l"], 620)
        x, _ = self.var_b([rel(D(2027, 1, 3), 320.0)])
        self.near(x["stock_fin_l"], 380)
        self.near(x["conso_declaree_l"], 620)

    def test_c3a_c3b(self):
        x = self.var_a([rel(D(2026, 12, 20), 540.0, cs.GARDIENNAGE)])
        self.near(x["bilans"][0].variation_retenue_l, 500)
        self.near(x["stock_fin_l"], 320)
        self.near(x["conso_declaree_l"], 620)
        x, b = self.var_b([rel(D(2026, 12, 20), 600.0, cs.GARDIENNAGE)])
        self.near(b[1].variation_retenue_l, 340)
        self.near(x["stock_fin_l"], 380)
        self.near(x["conso_declaree_l"], 620)

    def test_c5a_c5b(self):
        v = vol(D(2026, 12, 22), 130.0, D(2026, 12, 23))
        x = self.var_a([rel(D(2026, 12, 31), 190.0)], v)
        self.near(x["bilans"][0].variation_brute_l, 850)
        self.near(x["bilans"][0].variation_retenue_l, 720)
        self.assertEqual(x["bilans"][0].statut, cs.CERTIFIE_ECART_QUALIFIE)
        self.near(x["conso_declaree_l"], 620)
        x, b = self.var_b([rel(D(2026, 12, 31), 250.0)], v)
        self.near(b[1].variation_retenue_l, 560)
        self.near(x["pertes_l"], 130)
        self.near(x["conso_declaree_l"], 620)


# =====================================================================================================================
# § 14.4 — deux clôtures successives (T25–T30) : SF_c(30/11) = 600 = relevé du 30/11 ; 400 L le 10/12, 500 L le 15/01
# =====================================================================================================================
class DeuxMoisTests(Approx, SimpleTestCase):
    def deux(self, donnees, *mvts, th=VINGT, clotures=DEC_JAN):
        c = ctx(liv(D(2026, 12, 10)), liv(D(2027, 1, 15), 500.0), *mvts, th=th)
        out = cs.cloturer(DEP, 600.0, donnees, c, clotures)
        self.assertTrue(cs.controles(out, 600.0)["ok"], cs.controles(out, 600.0)["erreurs"])
        return out

    def test_t25_releves_proches_de_j(self):
        dec, jan = self.deux([rel(D(2027, 1, 2), 307.0), rel(D(2027, 1, 31), 198.0)])
        self.near(dec["bilans"][0].variation_retenue_l, 693)
        self.assertEqual(dec["bilans"][0].statut, cs.CERTIFIE)
        self.near(dec["stock_fin_l"], 349)
        self.near(dec["conso_declaree_l"], 651)
        self.near(jan["bilans"][1].variation_retenue_l, 609)
        self.assertEqual(jan["bilans"][1].statut, cs.CERTIFIE)
        self.near(jan["stock_fin_l"], 198)
        self.near(jan["regularisation_cloture_l"], 0)
        self.near(jan["conso_declaree_l"], 651)

    def test_t26_ecart_non_qualifie_impute_en_partie_a_decembre(self):
        dec, jan = self.deux([rel(D(2026, 12, 18), 640.0, cs.GARDIENNAGE), rel(D(2027, 1, 30), 130.0, cs.GARDIENNAGE)])
        self.near(dec["stock_fin_l"], 380)
        self.assertEqual(dec["libelle_statut"], "ESTIMÉ PROJETÉ (−13 j)")
        self.near(dec["conso_declaree_l"], 620)
        self.near(jan["bilans"][1].variation_retenue_l, 1010)
        self.assertEqual(jan["bilans"][1].statut, cs.A_QUALIFIER)
        self.near(jan["stock_fin_l"], 110)
        self.assertEqual(jan["confiance"], "HAUTE")
        self.near(jan["stock_recalcule_prec_l"], 334.7)
        self.near(jan["regularisation_cloture_l"], 45.3)
        self.near(jan["conso_courante_l"], 724.7)
        self.near(jan["conso_declaree_l"], 770)
        self.assertIn("écart non qualifié réparti au prorata", jan["motif_regularisation"])

    def test_t27_vol_qualifie_avant_le_gel(self):
        dec, jan = self.deux([rel(D(2026, 12, 18), 640.0, cs.GARDIENNAGE), rel(D(2027, 1, 30), 130.0, cs.GARDIENNAGE)],
                             vol(D(2027, 1, 20), 150.0, D(2027, 1, 25)))
        b = jan["bilans"][1]
        self.near(b.variation_retenue_l, 860)
        self.assertEqual(b.statut, cs.CERTIFIE_ECART_QUALIFIE)
        self.near(jan["pertes_l"], 150)
        self.near(jan["regularisation_cloture_l"], 0)
        self.near(jan["conso_declaree_l"], 620)

    def test_t28_aucun_releve_pendant_deux_mois(self):
        dec, jan = self.deux([rel(D(2027, 2, 3), 330.0)], th=VINGT)
        self.assertEqual(dec["bilans"][0].statut, cs.PERIODE_OUVERTE)
        self.near(dec["stock_fin_l"], 380)
        self.assertEqual(dec["confiance"], "TRES_FAIBLE")
        self.near(dec["conso_declaree_l"], 620)
        b = jan["bilans"][0]
        self.assertEqual((b.debut.jour, b.fin.jour), (D(2026, 11, 30), D(2027, 2, 3)))
        self.near(b.variation_retenue_l, 1170)
        self.near(b.theo_l, 1300)
        self.assertEqual(b.statut, cs.A_QUALIFIER)
        self.near(jan["stock_fin_l"], 384)
        self.assertEqual(jan["libelle_statut"], "RELEVÉ REPORTÉ (+3 j)")
        self.near(jan["stock_recalcule_prec_l"], 442)
        self.near(jan["regularisation_cloture_l"], -62)
        self.near(jan["conso_courante_l"], 558)
        self.near(jan["conso_declaree_l"], 496)
        self.near(dec["conso_declaree_l"] + jan["conso_declaree_l"], 62 * 18)
        # alerte de période ouverte au-delà de 45 jours : le 14/01
        self.assertEqual(dec["certification"]["date_alerte"], "2027-01-14")


class CascadeTests(Approx, SimpleTestCase):
    def test_methode_2_cph_du_mois_puis_3_taux_puis_4(self):
        t, j = D(2026, 12, 20), D(2026, 12, 31)
        c = Contexte(th=None, cph_mois={(2026, 12): 620.0})
        self.assertEqual(cs.conso_estimee(t, j, c)["methode"], 2)
        self.near(cs.conso_estimee(t, j, c)["litres"], 220)
        c = Contexte(th=None)
        b = cs.bilan_mesure(Borne(D(2026, 11, 20), 900.0, cs.RELEVE_ENOC), Borne(t, 300.0, cs.RELEVE_ENOC),
                            Contexte(th=VINGT, capacite_l=1000.0))
        self.assertEqual(b.statut, cs.CERTIFIE)
        e = cs.conso_estimee(t, j, c, [b])
        self.assertEqual(e["methode"], 3)
        self.near(e["litres"], 11 * 20)
        self.assertEqual(cs.confiance(11, 3), "FAIBLE")
        self.assertEqual(cs.conso_estimee(t, j, c, [])["methode"], 4)
        sf = cs.stock_dernier_jour(j, [cs.bilan_mesure(Borne(t, 300.0, cs.RELEVE_ENOC), None, c)], c)
        self.assertEqual(sf["statut"], cs.NON_CALCULABLE)
        self.assertIsNone(sf["valeur_l"])

    def test_bornes_physiques_alerte_sans_correction(self):
        c = ctx()
        b = cs.bilan_mesure(Borne(D(2026, 11, 30), 100.0, cs.RELEVE_ENOC), None, c)
        sf = cs.stock_dernier_jour(D(2026, 12, 31), [b], c)
        self.near(sf["valeur_l"], 0)                      # C2 (28/12/2026) : une cuve ne descend pas sous 0
        self.near(sf["brut_l"], 100 - 620)
        self.assertEqual(cs.libelle_statut(sf), "ESTIMÉ — cuve vide probable")
        self.assertTrue(any("relevé à faire" in a for a in sf["alertes"]))
        # au-dessus de la capacité : alerte, jamais de correction
        plein = ctx(liv(D(2026, 12, 5), 3000.0))
        haut = cs.stock_dernier_jour(D(2026, 12, 31), [cs.bilan_mesure(Borne(D(2026, 11, 30), 100.0, cs.RELEVE_ENOC), None, plein)], plein)
        self.near(haut["valeur_l"], 100 + 3000 - 620)
        self.assertTrue(any("bornes physiques" in a for a in haut["alertes"]))

    def test_confiance_paliers(self):
        self.assertEqual([cs.confiance(n) for n in (0, 3, 4, 7, 8, 15, 16)],
                         ["HAUTE", "HAUTE", "MOYENNE", "MOYENNE", "FAIBLE", "FAIBLE", "TRES_FAIBLE"])

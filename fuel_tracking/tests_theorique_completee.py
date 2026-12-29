"""Addendum v1.2.1, § 2 (th(d)) et § 6 : un jour sans heures de marche ou sans CPH est complété, au lieu d'empêcher la certification du
bilan. Constat du 29/12/2026 en production : 534 sites sur 784 avaient au moins un jour manquant. Seul un jour qui manque vraiment est
complété, avec les seules données du bilan ; un jour pas encore reçu ou dont les sources se contredisent laisse le bilan n.d."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils import timezone

from core.models import Site
from fuel_tracking.models import (BilanTerrain, CphCurve, CphInventoryMapping, FuelConsommationMonthly, FuelSiteDailyFacts as F,
                                  FuelSiteInventory, LigneFinanceSite as L)
from fuel_tracking.services import certification_terrain as CT
from fuel_tracking.services import chaine_comptable as CC
from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import cloture_mois as CL
from fuel_tracking.services import donnees_manquantes as DM
from fuel_tracking.services import ge_info as G
from fuel_tracking.services import stock_initial_sources as S
from fuel_tracking.tests_audit_donnees_fuel import VRAI_TH, Base
from fuel_tracking.tests_chaine_comptable import admin, demarrage, envoyer
from fuel_tracking.tests_corrections_decembre import ticket
from fuel_tracking.tests_corrections_restantes import D

J0, J = D(2026, 11, 30), D(2026, 12, 31)
LIVRE = [cs.Mouvement(D(2026, 12, 10), 400, cs.LIVRAISON)]


def dec(*js):
    return {D(2026, 12, j) for j in js}


def ctx(trous=(), rythme=20.0, mouvements=(), marche=None, valeurs=None, attendus=(), douteux=()):
    """`rythme` L/j avec 10 h de marche par jour connu ; `marche` : {jour sans litres: heures de marche}."""
    th = CC.JoursTh({j: rythme for j in cs.jours(D(2026, 10, 31), D(2027, 1, 31)) if j not in trous})
    th.update(valeurs or {})
    th.heures = {**{j: 10.0 for j, v in th.items() if v}, **(marche or {})}
    th.douteux = set(douteux)
    return cs.Contexte(mouvements=list(mouvements), th=th, capacite_l=4000, attendus=frozenset(attendus))


def bilan(c, debut=J0, fin=J, s0=1000, s1=380, au=None, **k):
    return cs.bilan_mesure(cs.Borne(debut, s0, cs.RELEVE_ENOC), cs.Borne(fin, s1, cs.RELEVE_ENOC), c, au, **k)


class BilanMesure(SimpleTestCase):
    def nd(self, b, cause):
        self.assertEqual((b.theo_l, b.statut, b.verdict["motif"]), (None, cs.NON_CALCULABLE, f"conso théorique non calculable : {cause}"))

    def test_jours_sans_heures_completes_par_la_moyenne_du_bilan(self):
        b = bilan(ctx(dec(4, 5)))
        self.assertAlmostEqual(b.theo_l, 620)
        self.assertEqual((b.statut, b.verdict["motif"]), (
            cs.CERTIFIE, "conso théorique : 2 jour(s) sans heures ou sans CPH, complété(s) d'après les jours connus du bilan"))

    def test_aucun_jour_manquant_rien_ne_change(self):
        b = bilan(ctx())
        self.assertAlmostEqual(b.theo_l, 620)
        self.assertEqual((b.statut, b.verdict.get("motif")), (cs.CERTIFIE, None))

    def test_un_ecart_hors_seuil_reste_a_qualifier(self):
        b = bilan(ctx(dec(4)), s1=200)
        self.assertEqual((b.statut, round(b.verdict["ecart_l"])), (cs.A_QUALIFIER, 180))

    def test_un_jour_de_marche_sans_litres_prend_ses_propres_heures(self):
        """2 L/h les jours connus : 20 h ce jour-là = 40 L, et non la moyenne (20 L)."""
        b = bilan(ctx(dec(15), marche={D(2026, 12, 15): 20.0}), s1=170)
        self.assertAlmostEqual(b.theo_l, 640)
        self.assertEqual((b.statut, round(b.verdict["ecart_l"])), (cs.A_QUALIFIER, 190))

    def test_marche_sans_jours_de_reference(self):
        """GE à l'arrêt 26 jours (0 L connus), en marche 5 jours sans litres : la moyenne des arrêts donnerait 0 L et certifierait à tort."""
        run = {j: 20.0 for j in dec(10, 11, 12, 13, 14)}
        self.nd(bilan(ctx(set(run), 0.0, marche=run)), cs.TH_SANS_CPH)
        run = {D(2026, 12, j): 20.0 for j in range(3, 32)}                 # 2 jours connus pour 29 à calculer : référence trop courte
        self.nd(bilan(ctx(set(run), marche=run)), cs.TH_SANS_CPH)

    def test_sources_contradictoires_rien_n_est_devine(self):
        self.nd(bilan(ctx(dec(4, 5), douteux=dec(5))), cs.TH_DOUTE)
        c = ctx(dec(4))
        c.th.vues = {D(2026, 12, 4): 12.0}                                  # site hors inventaire des GE : marche vue, pas de CPH
        self.nd(bilan(c), cs.TH_SANS_CPH)
        c = ctx(dec(4))
        c.th.contredits = dec(20)                                           # jour calculé mais contredit : le bilan ne se complète pas
        self.nd(bilan(c), cs.TH_CONTREDIT)
        c = ctx()
        c.th.contredits = dec(20)                                           # aucun jour manquant : rien ne change
        self.assertEqual(bilan(c).statut, cs.CERTIFIE)

    def test_un_compteur_discontinu_encadre_la_moyenne(self):
        """2 L/h, 10 h par jour en moyenne ; ce jour-là : 3 h au plus, 15 h au moins, ou de 5 à 20 h."""
        for bornes, attendu in (((0.0, 3.0), 606), ((15.0, 20.0), 630), ((5.0, 20.0), 620)):
            c = ctx(dec(4))
            c.th.bornes = {D(2026, 12, 4): bornes}
            self.assertAlmostEqual(bilan(c).theo_l, attendu)
        c = ctx(dec(4), 0.0)
        c.th.bornes = {D(2026, 12, 4): (5.0, 20.0)}                         # GE toujours à l'arrêt sauf ce jour-là : aucun CPH
        self.nd(bilan(c), cs.TH_SANS_CPH)

    def test_moins_de_la_moitie_des_jours_connus(self):
        self.nd(bilan(ctx(dec(*range(11, 32)), 60.0)), cs.TH_PEU)           # 10 jours connus à 60 L : la moyenne donnerait 1 860 L

    def test_zero_litre_sur_un_site_ravitaille_n_est_pas_une_conso_nulle(self):
        self.nd(bilan(ctx(dec(4), 0.0, LIVRE), s0=500, s1=900), cs.TH_ZERO)
        arret = bilan(ctx(dec(4), 0.0), s0=500, s1=500)                     # GE à l'arrêt, sans livraison : 0 L attendu, 0 L mesuré
        self.assertEqual((arret.theo_l, arret.statut), (0.0, cs.CERTIFIE))
        janvier = {D(2027, 1, j) for j in (1, 2, 3)}                        # décembre entier à 0 L, seuls les jours de janvier manquent
        self.nd(bilan(ctx(janvier, 0.0, LIVRE), fin=D(2027, 1, 3), s0=500, s1=860), cs.TH_ZERO)

    def test_zero_litre_en_decembre_quelques_litres_dans_l_autre_mois(self):
        """Décembre : 16 jours à 0 L et 15 sans heures, site ravitaillé. Les litres de novembre ou de janvier ne cachent pas le manque, et la
        conso ne part pas tout entière dans l'autre mois : part au nombre de jours, comme avant."""
        for debut, fin in ((D(2026, 11, 25), J), (J0, D(2027, 1, 3))):
            c = ctx(dec(*range(17, 32)), mouvements=LIVRE, valeurs={D(2026, 12, j): 0.0 for j in range(1, 17)})
            b = bilan(c, debut, fin, 600, 500)
            self.nd(b, cs.TH_ZERO)
            self.assertAlmostEqual(b.part_conso(J0, J, c), 500 * 31 / (fin - debut).days)

    def test_part_du_mois_avec_les_heures_des_jours_completes(self):
        """Relevé du 02/01, 1er et 2 janvier en marche sans litres : la part de décembre (stock au 31/12) suit les heures, pas un total."""
        jours = {D(2027, 1, 1): 10.0, D(2027, 1, 2): 10.0}
        c = ctx(set(jours), marche=jours)
        b = bilan(c, fin=D(2027, 1, 2), s1=340)
        self.assertAlmostEqual(b.part_conso(J0, J, c), 620)
        self.assertAlmostEqual(b.part_conso(J0, J, c) + b.part_conso(J, D(2027, 1, 2), c), 660)

    def test_les_jours_suivants_ne_changent_pas_un_bilan_passe(self):
        trous = {D(2027, 1, 1), D(2027, 1, 2)}
        gel, apres = ctx(trous), ctx(trous, valeurs={D(2027, 1, j): 60.0 for j in range(3, 32)})
        a, b = (bilan(c, fin=D(2027, 1, 2), s0=4000, s1=3340) for c in (gel, apres))
        self.assertEqual((a.statut, a.theo_l), (cs.CERTIFIE, 660))
        self.assertEqual((b.statut, b.theo_l, b.part_conso(J0, J, apres)), (a.statut, a.theo_l, a.part_conso(J0, J, gel)))

    def test_mois_envoye_la_theorique_enregistree_reste(self):
        self.assertEqual(bilan(ctx(dec(*range(1, 32))), fige=True, theo_fige=600.0).statut, cs.CERTIFIE)
        self.assertAlmostEqual(bilan(ctx(), fige=True, theo_fige=600.0).theo_l, 620)      # tous les jours connus : chiffre recalculé, comme avant
        self.nd(bilan(ctx(dec(4)), fige=True), cs.TH_ENVOYE)                # envoyé sans théorique : jamais complété ensuite

    def test_une_borne_estimee_reste_non_certifiable(self):
        b = cs.bilan_mesure(cs.Borne(J0, 1000, cs.RELEVE_ENOC, estimee=True), cs.Borne(J, 380, cs.RELEVE_ENOC), ctx(dec(4)))
        self.assertEqual(b.statut, cs.NON_CERTIFIABLE)
        self.assertNotIn("jours connus", b.verdict["motif"])

    def test_un_jour_pas_encore_recu_n_est_pas_complete(self):
        self.nd(bilan(ctx(dec(31)), au=J), cs.TH_ATTENTE)
        self.assertEqual(bilan(ctx(dec(31)), au=D(2027, 1, 1)).statut, cs.CERTIFIE)
        self.nd(bilan(ctx(dec(20), attendus=dec(20)), au=D(2027, 1, 5)), cs.TH_ATTENTE)       # trou de réception au milieu du mois
        self.assertEqual(bilan(ctx(dec(20), attendus=dec(21)), au=D(2027, 1, 5)).statut, cs.CERTIFIE)


class SansJourParJour(SimpleTestCase):
    """C8 (version 5) : un site sans calcul jour par jour est contrôlé avec heures retenues × CPH, la théorique de l'écran."""
    P = (J0, J)

    def c(self, x=None, mouvements=(), **k):
        c = ctx(dec(*range(1, 32)), mouvements=mouvements, **k)
        c.hcph = {self.P: x} if x else {}
        return c

    def nd(self, b, cause):
        self.assertEqual((b.theo_l, b.statut, b.verdict["motif"]), (None, cs.NON_CALCULABLE, f"conso théorique non calculable : {cause}"))

    def test_verdict_avec_heures_x_cph(self):
        for s1, st, ecart in ((380, cs.CERTIFIE, 0), (200, cs.A_QUALIFIER, 180)):
            b = bilan(self.c(cs.HeuresCph(620.0)), s1=s1)
            self.assertEqual((b.theo_l, b.statut, b.verdict["ecart_l"], b.verdict["motif"]), (620, st, ecart, cs.MOTIF_HCPH))

    def test_la_demande_est_notee_tant_que_la_valeur_n_est_pas_lue(self):
        c = self.c()
        self.nd(bilan(c), cs.TH_PEU)
        self.assertEqual(c.demandes, {self.P})
        c = ctx(dec(4))                                      # calcul jour par jour possible : rien n'est demandé, le verdict ne change pas
        c.hcph = {self.P: cs.HeuresCph(9999.0)}
        self.assertEqual((bilan(c).theo_l, c.demandes), (620, set()))

    def test_sans_valeur_la_cause_reste(self):
        self.nd(bilan(self.c(cs.HeuresCph(None))), cs.TH_PEU)
        self.nd(bilan(self.c(cs.HeuresCph(None, cs.TH_SANS_CPH))), cs.TH_SANS_CPH)

    def test_zero_litre_ne_certifie_pas_une_cuve_qui_se_vide(self):
        self.nd(bilan(self.c(cs.HeuresCph(0.0), LIVRE), s1=1400), cs.TH_ZERO)
        self.nd(bilan(self.c(cs.HeuresCph(0.0)), s1=380), cs.TH_NON_FIABLE)
        self.assertEqual(bilan(self.c(cs.HeuresCph(0.0)), s1=980).statut, cs.CERTIFIE)       # GE à l'arrêt, cuve stable
        self.nd(bilan(self.c(cs.HeuresCph(0.1, heures=0.1)), s1=380), cs.TH_NON_FIABLE)      # DBL_0069 : 0,1 h lue, 595 L disparus
        self.assertEqual(bilan(self.c(cs.HeuresCph(0.1, heures=0.1)), s1=980).statut, cs.CERTIFIE)
        self.assertEqual(bilan(self.c(cs.HeuresCph(3.0, heures=1.0)), s1=380).statut, cs.A_QUALIFIER)     # GE en marche : écart à qualifier

    def test_contradiction_doute_et_attente_restent_nd(self):
        x = cs.HeuresCph(620.0)
        c = self.c(x)
        c.th.contredits = dec(3)
        self.nd(bilan(c), cs.TH_CONTREDIT)
        self.nd(bilan(self.c(x, douteux=dec(3))), cs.TH_DOUTE)
        self.nd(bilan(self.c(x, attendus=dec(31))), cs.TH_ATTENTE)

    def test_part_du_mois_au_nombre_de_jours(self):
        """Quelques jours connus à 0 L ne faussent pas le partage entre deux mois : 660 L sur 33 jours."""
        fin = D(2027, 1, 2)
        c = ctx(dec(*range(1, 32)), valeurs={D(2027, 1, 1): 0.0, D(2027, 1, 2): 0.0})
        c.hcph = {(J0, fin): cs.HeuresCph(660.0)}
        b = bilan(c, fin=fin, s1=340)
        self.assertEqual((b.statut, round(b.part_conso(J0, J, c), 6), round(b.part_conso(J, fin, c), 6)), (cs.CERTIFIE, 620, 40))

    def test_mois_envoye_le_verdict_ne_bouge_plus(self):
        self.nd(bilan(self.c(cs.HeuresCph(620.0)), fige=True), cs.TH_ENVOYE)
        self.assertAlmostEqual(bilan(self.c(cs.HeuresCph(700.0)), fige=True, theo_fige=600.0).theo_l, 600)

    def test_etat_pour_l_audit(self):
        ouvert = lambda c: [cs.bilan_mesure(cs.Borne(J0, 1000, cs.RELEVE_ENOC), None, c)]  # noqa: E731
        self.assertEqual(cs.etat_theorique(ouvert(self.c()), self.c(), J0, J)["cause"], cs.TH_PEU)
        c = self.c(cs.HeuresCph(620.0))
        self.assertIsNone(cs.etat_theorique(ouvert(c), c, J0, J))

    def test_valeur_de_l_ecran(self):
        d = dict(litres=310.0, heures=100.0, jours=31, jours_vus=31, reserve=None, arret_confirme=False)
        v = lambda th=None, **k: tuple(CC._hcph_bilan({**d, **k}, J0, J, th))[:2]  # noqa: E731
        self.assertEqual(v(), (310.0, ""))
        self.assertEqual(v(jours_vus=20), (310 / 20 * 31, ""))                   # jours sans heures : au taux des jours vus
        self.assertEqual(v(jours_vus=15), (None, cs.TH_PEU))
        self.assertEqual(v(reserve="heures à confirmer"), (None, cs.TH_DOUTE))
        self.assertEqual(v(litres=None), (None, cs.TH_SANS_CPH))
        self.assertEqual(v(litres=None, heures=None), (None, ""))
        self.assertEqual(CC._hcph_bilan(None, J0, J, None), cs.HeuresCph(None))
        self.assertEqual(CC._hcph_bilan(d, J0, J, None).heures, 100.0)
        th = CC.JoursTh()
        self.assertEqual(v(th, litres=0.0, heures=0.0), (0.0, ""))
        th.vues = {D(2026, 12, 3): 5.0}
        self.assertEqual(v(th, litres=0.0, heures=0.0), (None, cs.TH_CONTREDIT))


class Mois(Base):
    def setUp(self):
        super().setUp()
        cache.clear()

    def bt(self, s):
        return BilanTerrain.objects.get(site_id=s)

    def test_le_mois_se_certifie_et_boucle(self):
        for s in ("PLEIN", "TROU"):
            self.site(s, ck=1000, cm=1000)
            self.gardien(s, D(2026, 12, 28), 440)
        self.base_ge("PLEIN", "TROU")
        self.trous["TROU"] = dec(5, 6)
        self.mois(au=self.au)
        self.assertEqual((self.bt("PLEIN").statut, self.bt("TROU").statut), (cs.CERTIFIE, cs.CERTIFIE))
        self.assertAlmostEqual(float(self.bt("TROU").conso_theorique_l), 560, places=1)
        self.assertIn("complété(s) d'après les jours connus", self.bt("TROU").motif)
        x = {y.site_id: y for y in L.objects.filter(mois="2026-12")}
        self.assertEqual(x["PLEIN"].conso_declaree_l, x["TROU"].conso_declaree_l)         # la conso déclarée ne dépend pas du jour manquant
        self.assertEqual({float(y.bouclage_l) for y in x.values()}, {0.0})
        self.assertEqual(CC.resume("2026-12")["certification"]["sites_certifies"], 2)

    def test_une_decision_tient_quand_le_mois_avance(self):
        self.site("A", ck=1000, cm=1000)
        self.gardien("A", D(2026, 12, 20), 400)                             # 600 L mesurés, 400 L attendus
        self.trous["A"] = dec(5, 6)
        self.base_ge("A")
        self.mois(au=D(2026, 12, 21))
        CT.decider(self.bt("A").pk, "QUALIFIER", "relevé faux", admin()[1], nature="ERREUR_RELEVE")
        self.assertEqual(CT.statut_effectif(self.bt("A")), cs.CERTIFIE_ECART_QUALIFIE)
        vrai = CC._th.side_effect
        CC._th.side_effect = lambda s, a, b: {k: {**v, **{D(2026, 12, 21) + timedelta(days=i): 90.0 for i in range(8)}} for k, v in vrai(s, a, b).items()}
        self.mois(au=D(2026, 12, 29))
        self.assertEqual(CT.statut_effectif(self.bt("A")), cs.CERTIFIE_ECART_QUALIFIE)

    def test_l_audit_dit_la_meme_chose_que_le_calcul(self):
        """Relevé reçu (R_) ou période ouverte (O_) : ce que le calcul complète ou refuse est repris tel quel, avec sa cause."""
        cas = {"BON": dec(5, 6), "RIEN": dec(*range(1, 21))}
        for p in ("R_", "O_"):
            for s, trous in cas.items():
                self.site(p + s, ck=1000, cm=1000)
                self.trous[p + s] = trous
        for s in cas:
            self.gardien("R_" + s, D(2026, 12, 28), 440)
        self.base_ge(*(p + s for p in ("R_", "O_") for s in cas))
        self.mois(au=self.au)
        self.assertEqual({s: self.bt("R_" + s).statut for s in cas}, {"BON": cs.CERTIFIE, "RIEN": cs.NON_CALCULABLE})
        cache.clear()
        with mock.patch.object(S, "request_fact_days") as synchro:
            r = self.audit()
        synchro.assert_not_called()
        for p in ("R_", "O_"):
            vus = {s: [(y["priorite"], y["consequence"].rsplit(" : ", 1)[-1]) for y in self.de(r, p + s, DM.THEORIQUE)] for s in cas}
            self.assertEqual(vus, {"BON": [(4, "conso théorique moins précise, la certification n'est plus bloquée")], "RIEN": [(3, cs.TH_PEU)]}, p)
        self.assertIn(f"pourquoi : {cs.TH_PEU} : 2 site(s)", self.section(r, DM.THEORIQUE)["resume"])
        self.assertFalse([x for x in r["avertissements"] if "version précédente" in x])

    def test_mois_calcule_avant_ce_correctif(self):
        self.site("A", ck=1000, cm=1000)
        self.trous["A"] = dec(5, 6)
        self.base_ge("A")
        self.mois(au=self.au)
        self.assertFalse([x for x in self.audit()["avertissements"] if "version précédente" in x])
        x = L.objects.get(site_id="A")
        L.objects.filter(pk=x.pk).update(detail={k: v for k, v in x.detail.items() if k != "theorique"})
        self.assertTrue([x for x in self.audit()["avertissements"] if "version précédente" in x])

    def test_l_ecran_dit_pourquoi_un_site_releve_n_est_pas_certifie(self):
        """Relevé de fin reçu mais pas de théorique : le motif du bilan, et non « période ouverte »."""
        from fuel_tracking.services import moteur_unique as MU

        self.site("A", ck=1000, cm=1000)
        self.gardien("A", D(2026, 12, 31), 440)
        self.trous["A"] = dec(*range(1, 21))
        self.base_ge("A")
        self.mois(au=D(2027, 1, 5))
        v = MU.calcul(D(2026, 12, 1), D(2026, 12, 31), D(2027, 1, 5))["sites"]["A"]
        self.assertEqual(v["motif"], f"conso théorique non calculable : {cs.TH_PEU}")


class VraiMoteur(Base):
    """Heures et CPH lus par le vrai moteur jour par jour : GE de 20 kW, 20 h par jour, 60 L par jour."""
    def setUp(self):
        super().setUp()
        cache.clear()
        self.n = 0
        c = CphCurve.objects.create(curve_id="C", manufacturer="M", model="J33", model_key="j33", prp_kva=Decimal(25), prp_kw=Decimal(20), power_factor=Decimal("0.8"),
                                    conso_50_l_h=3, conso_75_l_h=4, conso_100_l_h=5, coef_a=0, coef_b=4, coef_c=1)
        CphInventoryMapping.objects.create(inventory_label="J33", inventory_label_normalized="j33", inventory_kva=Decimal(25), candidate_curve_ids=["C"],
                                           abaque_status="X", match_status="VALIDE_MANUELLEMENT", validated_curve=c)
        ge = {"type_ge": "J33", "prp_kva": [25.0], "prp_kw": [20.0], "courbes_cph": [(0.0, 4.0, 1.0)]}
        for p in (mock.patch.object(G, "sites_info", side_effect=lambda ids, c=None: {str(s).upper(): dict(ge) for s in ids}), mock.patch.object(CC, "_th", VRAI_TH)):
            p.start()
            self.addCleanup(p.stop)

    def reel(self, s, a, b, h=lambda j: {}, **k):
        """`h(jour)` : valeurs qui changent ce jour-là (None : rien reçu) ; par défaut, contrôleur et alarme à 20 h."""
        self.n += 1
        demarrage(s, ck=3000, cm=3000, **k)
        Site.objects.create(site_id=s, name=s, site_type="OUTDOOR")
        FuelSiteInventory.objects.create(country="Senegal", data_id=self.n, site_id=s, site_name=s, dg_count=1, synced_at=timezone.now())
        FuelConsommationMonthly.objects.create(site_id=s, month_year="2026-12", year=2026, month=12, type_ge_fichier="J33", pge_kva_fichier=Decimal(25))
        self.faits(s, self.n, a, b, h)

    def faits(self, s, n, a, b, h=lambda j: {}):
        base = dict(p_dc_ge_tracker_kw=Decimal("9.5"), eff_ge_tracker=Decimal("0.95"), tracker_ge_on_slots=100, dse_runtime_h=20, dg_on_runtime_h=20)
        F.objects.bulk_create([F(country="Senegal", data_id=n, site_id=s, date=j, **{**base, **h(j)})
                               for j in cs.jours(a - timedelta(days=1), b) if h(j) is not None])

    def motif(self, s="A"):
        return BilanTerrain.objects.filter(site_id=s).order_by("debut_jour").first().motif

    def etat(self, s="A"):
        b = BilanTerrain.objects.filter(site_id=s).order_by("debut_jour").first()
        return b.statut, None if b.conso_theorique_l is None else float(b.conso_theorique_l)

    def test_un_ecart_n_est_jamais_cache_par_un_jour_manquant(self):
        """224 L disparus. A : rien reçu le 15/12 ; B : aucun jour manquant ; C : puissance absente le 15/12 ; D_ : compteur à 0 h le 15/12
        alors que l'alarme voit 20 h ; E : D_, et le compteur terrain confirme la marche."""
        j15 = D(2026, 12, 15)
        cas = {"A": lambda j: None if j == j15 else {}, "B": lambda j: {}, "C": lambda j: {"dse_runtime_h": 20},
               "D_": lambda j: {"dse_runtime_h": 0} if j == j15 else {},
               "E": lambda j: {"dse_runtime_h": 0, "tracker_runtime_h": 18, "tracker_covered_min": 1440} if j == j15 else {}}
        for s, h in cas.items():
            self.reel(s, D(2026, 11, 1), D(2026, 12, 28), h)
            self.gardien(s, D(2026, 12, 28), 3000 - 1904)
        self.base_ge(*cas)
        self.mois(au=self.au)
        self.assertEqual({s: self.etat(s) for s in cas}, {**dict.fromkeys("ABC", (cs.A_QUALIFIER, 1680.0)), "D_": (cs.NON_CALCULABLE, None),
                                                          "E": (cs.A_QUALIFIER, 1674.0)})
        self.assertIn(cs.TH_CONTREDIT, self.motif("D_"))

    def test_alarme_bloquee_ou_source_ecartee(self):
        """GE à l'arrêt : l'alarme bloquée à 24 h (compteurs à 0 h), ou le 0 h d'une source présente moins de la moitié du temps, ne sont pas
        remplacés par une conso de marche qui cacherait un manque."""
        def bloquee(j):
            return {"dse_runtime_h": 0, "dg_on_runtime_h": 24, "tracker_runtime_h": 0, "tracker_covered_min": 1440} if j >= D(2026, 12, 19) else {}

        def ecartee(j):
            return {"dse_runtime_h": 0, "dg_on_runtime_h": None} if j >= D(2026, 12, 18) else {"dse_runtime_h": None}
        self.reel("A", D(2026, 11, 1), D(2026, 12, 28), bloquee)
        self.reel("B", D(2026, 11, 1), D(2026, 12, 28), ecartee)
        self.base_ge("A", "B")
        self.gardien("A", D(2026, 12, 28), 3000 - 1780)                     # 700 L disparus
        self.gardien("B", D(2026, 12, 28), 3000 - 1670)                     # 650 L disparus
        self.mois(au=self.au)
        for s in "AB":
            self.assertNotIn(self.etat(s)[0], (cs.CERTIFIE, cs.CERTIFIE_ECART_QUALIFIE), s)

    def test_alarme_bloquee_puis_controleur_muet(self):
        """GE à l'arrêt du 5 au 12/12 (contrôleur à 0 h, alarme bloquée à 24 h), contrôleur muet ensuite : sur le bilan seul il est écarté et
        l'alarme donnerait 72 L par jour. La contradiction n'est jamais levée. B : le compteur terrain complet lit aussi 0 h ; C : un jour
        manquant ailleurs dans le bilan ne se complète pas non plus."""
        def h(j, **plus):
            if D(2026, 12, 5) <= j <= D(2026, 12, 12):
                return {"dse_runtime_h": 0, "dg_on_runtime_h": 24, **plus}
            return {"dse_runtime_h": None} if j > D(2026, 12, 12) else {}
        self.reel("A", D(2026, 10, 15), D(2026, 12, 28), h)
        self.reel("B", D(2026, 10, 15), D(2026, 12, 28), lambda j: h(j, tracker_runtime_h=0, tracker_covered_min=1440))
        self.reel("C", D(2026, 12, 1), D(2026, 12, 28), lambda j: None if j == D(2026, 12, 20) else h(j))
        for i in range(6):
            self.reel(f"VIEUX{i}", D(2026, 10, 15), D(2026, 12, 28), ce=D(2026, 10, 31))
        self.base_ge("A", "B", "C")
        for s in "ABC":
            self.gardien(s, D(2026, 12, 28), 3000 - 1770)                   # 570 L disparus
        self.mois(au=self.au)
        for s in "ABC":
            self.assertEqual((self.etat(s), self.motif(s)), ((cs.NON_CALCULABLE, None), f"conso théorique non calculable : {cs.TH_CONTREDIT}"), s)

    def test_compteur_terrain_discontinu_encadre_le_jour_complete(self):
        """Compteur terrain seul. A : 0 h lu sur 1 200 min du 17 au 28/12, au plus 4 h par jour et non 20 : les 650 L disparus se voient.
        B : 5 h lues sur 300 min, la moyenne (20 h) est possible. C : 22 h lues sur 1 290 min, au moins 22 h. E : valeur impossible."""
        def h(t, cov):
            seul = {"dse_runtime_h": None, "dg_on_runtime_h": None}
            return lambda j: {**seul, "tracker_runtime_h": 20, "tracker_covered_min": 1440} if j < D(2026, 12, 17) else {
                **seul, "tracker_runtime_h": t, "tracker_covered_min": cov}
        for s, (t, cov, conso) in {"A": (0, 1200, 960 + 650), "B": (5, 300, 1680), "C": (22, 1290, 1680 + 72), "E": (30, 1440, 1680)}.items():
            self.reel(s, D(2026, 11, 1), D(2026, 12, 28), h(t, cov))
            self.gardien(s, D(2026, 12, 28), 3000 - conso)
        for i in range(16):
            self.reel(f"PARC{i}", D(2026, 11, 1), D(2026, 12, 28))
        self.base_ge(*"ABCE")
        self.mois(au=self.au)
        self.assertEqual({s: self.etat(s) for s in "ABCE"}, {"A": (cs.A_QUALIFIER, 960.0 + 12 * 12), "B": (cs.CERTIFIE, 1680.0),
                                                            "C": (cs.CERTIFIE, 960.0 + 12 * 66), "E": (cs.NON_CALCULABLE, None)})
        self.assertIn(cs.TH_DOUTE, self.motif("E"))

    def test_rapport_des_ge_en_retard_mais_compteurs_recus(self):
        """Le rapport des GE s'arrête au 20/12, les compteurs terrain arrivent jusqu'au 28/12 : le site sans compteur attend."""
        for i in range(9):
            self.reel(f"T{i}", D(2026, 11, 1), D(2026, 12, 28), lambda j: {"tracker_runtime_h": 20, "tracker_covered_min": 1440,
                                                                          **({} if j <= D(2026, 12, 20) else {"dse_runtime_h": None, "dg_on_runtime_h": None})})
        self.reel("A", D(2026, 11, 1), D(2026, 12, 20))
        self.base_ge("A")
        self.gardien("A", D(2026, 12, 28), 3000 - 1680)
        self.mois(au=self.au)
        self.assertEqual((self.etat(), self.motif()), ((cs.NON_CALCULABLE, None), f"conso théorique non calculable : {cs.TH_ATTENTE}"))

    def envoi(self):
        self.mois(au=D(2027, 1, 5))
        with mock.patch.object(CL, "_chaine_finale", side_effect=lambda m: CC.calculer_mois(m, au=D(2027, 1, 5))):
            envoyer("2026-12", admin()[1], D(2027, 1, 6))

    def test_mois_envoye_sans_theorique_le_verdict_ne_bouge_plus(self):
        """10 et 11/12 jamais reçus pour le quart du parc : bilan envoyé non calculable. Au-delà de 35 jours, ces jours ne sont plus attendus,
        mais le mois est envoyé : même verdict, pas de régularisation."""
        for i in range(8):
            trou = i < 3
            self.reel(f"S{i}", D(2026, 11, 1), D(2027, 2, 4), lambda j, trou=trou: None if trou and D(2026, 12, 10) <= j <= D(2026, 12, 11)
                      else {"dse_runtime_h": 0, "dg_on_runtime_h": 0} if D(2027, 1, 1) <= j <= D(2027, 1, 3) else {})
        self.base_ge(*(f"S{i}" for i in range(8)))
        self.gardien("S0", D(2027, 1, 3), 3000 - 1860)
        self.envoi()
        vus = set()
        for au in (D(2027, 1, 14), D(2027, 1, 16), D(2027, 2, 5)):
            cache.clear()
            CC.calculer_mois("2027-01", au=au)
            vus.add((*self.etat("S0"), float(L.objects.get(site_id="S0", mois="2027-01").regularisation_cloture_l)))
        self.assertEqual(vus, {(cs.NON_CALCULABLE, None, 0.0)})
        self.assertEqual(self.motif("S0"), f"conso théorique non calculable : {cs.TH_ENVOYE}")

    def test_periode_ouverte_a_l_envoi_puis_fermee_en_janvier(self):
        """Fermée par un relevé du 12/01, elle n'est pas « envoyée » : les heures arrivées ensuite comptent, un meilleur relevé de fin de mois
        la prolonge, deux calculs de suite donnent la même chose et un relevé refusé n'est listé qu'une fois."""
        self.reel("A", D(2026, 11, 20), D(2027, 1, 10))
        for i in range(6):
            self.reel(f"S{i}", D(2026, 11, 20), D(2027, 1, 31))
        self.base_ge("A")
        self.envoi()
        self.assertEqual(self.etat(), (cs.PERIODE_OUVERTE, None))
        ticket("L1", "A", reel_le=D(2027, 1, 8), reel=100, approuve=100, av=None, ap=None)
        self.gardien("A", D(2027, 1, 12), 3000 + 100 - 43 * 60)

        def janvier(au):
            vus = []
            for _ in range(2):
                cache.clear()
                CC.calculer_mois("2027-01", au=au)
                b = BilanTerrain.objects.filter(site_id="A").order_by("debut_jour").first()
                vus.append((b.fin_jour, *self.etat(), b.motif, len(b.donnees_refusees)))
            self.assertEqual(*vus)
            return vus[0]
        F.objects.filter(date__in=(D(2027, 1, 11), D(2027, 1, 12))).exclude(site_id="A").delete()      # deux jours pas encore reçus
        self.assertEqual(janvier(D(2027, 1, 13)), (D(2027, 1, 12), cs.NON_CALCULABLE, None, f"conso théorique non calculable : {cs.TH_ATTENTE}", 1))
        for i in range(7):
            self.faits("A" if i == 0 else f"S{i - 1}", i + 1, D(2027, 1, 11), D(2027, 1, 12))
        self.assertEqual(janvier(D(2027, 1, 20))[:4], (D(2027, 1, 12), cs.CERTIFIE, 43 * 60.0, ""))
        self.faits("A", 1, D(2027, 1, 13), D(2027, 1, 31))
        ticket("L2", "A", reel_le=D(2027, 1, 15), reel=2000, approuve=2000, av=None, ap=None)
        self.gardien("A", D(2027, 1, 31), 3000 + 2100 - 62 * 60)
        self.assertEqual(janvier(D(2027, 2, 1))[:3], (D(2027, 1, 31), cs.CERTIFIE, 62 * 60.0))
        self.assertEqual(BilanTerrain.objects.filter(site_id="A").count(), 1)

    def test_janvier_se_calcule_apres_un_releve_refuse_en_decembre(self):
        """La date d'un relevé refusé est un texte en base : le calcul du mois suivant s'arrêtait pour tout le parc."""
        self.reel("A", D(2026, 11, 20), D(2027, 1, 20))
        self.base_ge("A")
        ticket("L1", "A", reel_le=D(2026, 12, 30), reel=100, approuve=100, av=None, ap=None)
        self.gardien("A", D(2026, 12, 29), 3000 - 1740)
        self.envoi()
        refus = BilanTerrain.objects.get(site_id="A", bornes_figees=True).donnees_refusees
        self.assertEqual([x["jour"] for x in refus], ["2026-12-30"])
        CC.calculer_mois("2027-01", au=D(2027, 1, 20))
        self.assertTrue(L.objects.filter(site_id="A", mois="2027-01").exists())
        self.assertEqual(BilanTerrain.objects.get(site_id="A", bornes_figees=True).donnees_refusees, refus)

    def test_heures_relues_sur_la_periode_du_bilan(self):
        """Le capteur de A émet depuis le 20/11, celui de B depuis le 01/12 ; un autre site part du 01/09. Sur 4 mois, leurs heures sont
        présentes moins de la moitié du temps et le moteur CPH les écarte : elles sont relues sur la période de leur bilan. Même résultat pour
        un site recalculé seul et pour le parc entier."""
        self.reel("A", D(2026, 11, 20), D(2026, 12, 28))
        self.reel("B", D(2026, 12, 1), D(2026, 12, 28))
        self.reel("VIEUX", D(2026, 9, 1), D(2026, 12, 28), ce=D(2026, 9, 1))
        self.base_ge("A", "B", "VIEUX")
        for s in "AB":
            self.gardien(s, D(2026, 12, 28), 3000 - 1680)
        vus = {s: [] for s in "AB"}
        for sites in (None, {"A"}, {"B"}, None):
            CC.calculer_mois("2026-12", sites, au=self.au)
            for s in "AB":
                x = L.objects.get(site_id=s)
                vus[s].append((*self.etat(s), self.motif(s), x.detail["theorique"], float(x.conso_declaree_l or 0)))
        for s in "AB":
            self.assertEqual(vus[s][0][:4], (cs.CERTIFIE, 1680.0, "", None), s)
            self.assertEqual(len(set(map(str, vus[s]))), 1, vus[s])

    def test_un_jour_deja_calcule_ne_change_pas(self):
        """Puissance absente en décembre : la lecture du parc prend la médiane depuis novembre (60 L/j) et reste la référence."""
        self.reel("A", D(2026, 11, 1), D(2026, 12, 28), lambda j: {} if j < D(2026, 12, 1) else {"p_dc_ge_tracker_kw": None, "eff_ge_tracker": None})
        self.reel("VIEUX", D(2026, 11, 1), D(2026, 12, 28), ce=D(2026, 11, 1))
        self.base_ge("A", "VIEUX")
        self.gardien("A", D(2026, 12, 28), 3000 - 1904)
        self.mois(au=self.au)
        self.assertEqual(self.etat(), (cs.A_QUALIFIER, 1680.0))

    def test_mois_envoye_puis_capteur_muet(self):
        self.reel("A", D(2026, 11, 20), D(2026, 12, 31))
        self.reel("B", D(2026, 11, 20), D(2027, 2, 4))
        self.base_ge("A", "B")
        self.gardien("A", D(2026, 12, 31), 3000 - 1860)
        self.mois(au=D(2027, 1, 5))
        with mock.patch.object(CL, "_chaine_finale", side_effect=lambda m: CC.calculer_mois(m, au=D(2027, 1, 5))):
            envoyer("2026-12", admin()[1], D(2027, 1, 6))
        for au in (D(2027, 1, 20), D(2027, 2, 5)):
            cache.clear()
            CC.calculer_mois("2027-01", au=au)
            self.assertEqual(self.etat(), (cs.CERTIFIE, 1860.0), au)

    def test_mois_envoye_les_heures_de_janvier_ne_changent_rien(self):
        """Bilan du 30/11 au 03/01 envoyé, puis compteur muet : l'alarme (20 h) ne remplace pas les 8 h déjà comptées."""
        self.reel("A", D(2026, 11, 20), D(2027, 1, 31), lambda j: {"dse_runtime_h": 8 if j < D(2027, 1, 6) else None})
        self.base_ge("A")
        self.gardien("A", D(2027, 1, 3), 3000 - 816)
        self.mois(au=D(2027, 1, 5))
        with mock.patch.object(CL, "_chaine_finale", side_effect=lambda m: CC.calculer_mois(m, au=D(2027, 1, 5))):
            envoyer("2026-12", admin()[1], D(2027, 1, 6))
        avant = self.etat()
        self.assertEqual(avant, (cs.CERTIFIE, 816.0))
        CC.calculer_mois("2027-01", au=D(2027, 1, 31))
        self.assertEqual((self.etat(), float(L.objects.get(site_id="A", mois="2027-01").regularisation_cloture_l)), (avant, 0.0))

    def test_snowflake_en_retard_le_verdict_attend(self):
        """Parc reçu jusqu'au 20/12 (1), sauf un site qui émet encore (2), ou trou du 19 au 25/12 (3) : rien n'est deviné."""
        for s in ("A", "B", "C"):
            self.reel(s, D(2026, 11, 20), D(2026, 12, 20))
        self.reel("SEUL", D(2026, 11, 20), D(2026, 12, 28))
        self.base_ge("A", "B", "C", "SEUL")
        self.gardien("A", D(2026, 12, 28), 3000 - 1680)
        self.assertEqual(CC.jours_attendus(self.au), (D(2026, 12, 20), frozenset(D(2026, 12, j) for j in range(21, 29))))
        self.mois(au=self.au)
        self.assertEqual((self.etat(), self.motif()), ((cs.NON_CALCULABLE, None), f"conso théorique non calculable : {cs.TH_ATTENTE}"))
        r = self.audit()
        self.assertEqual([(y["priorite"], y["genre"]) for y in self.de(r, "A", DM.RELEVES)], [(4, "heures des derniers jours attendues")])
        for i, s in enumerate(("A", "B", "C"), 1):
            self.faits(s, i, D(2026, 12, 26), D(2026, 12, 28), lambda j: {"dse_runtime_h": 10, "dg_on_runtime_h": 10})
        self.mois(au=self.au)
        self.assertEqual(self.etat(), (cs.NON_CALCULABLE, None))
        for i, s in enumerate(("A", "B", "C"), 1):
            self.faits(s, i, D(2026, 12, 21), D(2026, 12, 25), lambda j: {"dse_runtime_h": 10, "dg_on_runtime_h": 10})
        self.mois(au=self.au)
        self.assertEqual(self.etat(), (cs.A_QUALIFIER, 1440.0))

    def test_sites_sortis_du_suivi_ne_bloquent_pas_decembre(self):
        """Production, 29/12/2026 : des sites synchronisés jusqu'au 25/11, puis plus suivis, faisaient passer tout décembre pour « pas reçu » ;
        un bilan fermé avec un jour sans heures restait alors en attente au lieu d'être complété."""
        for s in "ABCDEF":
            self.reel(s, D(2026, 11, 1), D(2026, 12, 28), lambda j, s=s: None if (s, j) == ("A", D(2026, 12, 10)) else {})
        for i in range(9):          # jamais dans la chaîne ni dans la Base GE
            self.faits(f"HORS{i}", 100 + i, D(2026, 11, 1), D(2026, 11, 25))
        self.base_ge(*"ABCDEF")
        self.gardien("A", D(2026, 12, 28), 3000 - 1680)
        self.assertEqual(CC.jours_attendus(self.au)[0], D(2026, 12, 28))
        self.mois(au=self.au)
        self.assertEqual(self.etat(), (cs.CERTIFIE, 1680.0))
        r = self.audit()
        self.assertEqual((r["synthese"]["heures_au"], [x for x in r["avertissements"] if "Heures de marche" in x]), ("2026-12-28", []))

    def test_baisse_durable_du_nombre_de_sites_recus(self):
        """3 sites suivis sur 10 n'émettent plus depuis le 26/11 : les 7 autres sont reçus, décembre n'est pas « en attente »."""
        for i in range(10):
            self.reel(f"S{i}", D(2026, 11, 1), D(2026, 11, 25) if i < 3 else D(2026, 12, 28))
        self.base_ge(*(f"S{i}" for i in range(10)))
        self.assertEqual(CC.jours_attendus(self.au), (D(2026, 12, 28), frozenset()))

    def test_long_retard_de_snowflake_quelques_sites_ne_font_pas_le_parc(self):
        """Parc reçu jusqu'au 05/12, 2 sites sur 10 encore reçus pendant 23 jours : toujours en attente, et l'audit le dit."""
        for i in range(10):
            self.reel(f"S{i}", D(2026, 11, 1), D(2026, 12, 28) if i < 2 else D(2026, 12, 5))
        self.base_ge(*(f"S{i}" for i in range(10)))
        self.assertEqual(CC.jours_attendus(self.au)[0], D(2026, 12, 5))
        self.mois(au=self.au)
        r = self.audit()
        self.assertTrue(any("aucun jour reçu au complet depuis le 05/12/2026, soit 23 jours" in x for x in r["avertissements"]), r["avertissements"])

    def test_compteur_terrain_discontinu_n_est_pas_une_journee_recue(self):
        self.reel("A", D(2026, 11, 20), D(2026, 12, 28),
                  lambda j: {} if j <= D(2026, 12, 20) else {"dse_runtime_h": None, "dg_on_runtime_h": None, "tracker_runtime_h": 5, "tracker_covered_min": 300})
        self.assertEqual(CC.jours_attendus(self.au)[0], D(2026, 12, 20))
        self.assertEqual(CC.jours_attendus(D(2027, 3, 1)), (None, frozenset()))        # aucune heure récente en base : rien à attendre

    def test_moteur_cph_en_panne_rien_n_est_complete(self):
        from fuel_tracking.services import cph_service

        self.reel("A", D(2026, 11, 1), D(2026, 12, 28))
        self.base_ge("A")
        self.gardien("A", D(2026, 12, 28), 3000 - 1680)
        with mock.patch.object(cph_service, "compute_period", side_effect=RuntimeError("panne")):
            self.mois(au=self.au)
        self.assertEqual(self.etat(), (cs.NON_CALCULABLE, None))

"""Version 6 du 30/12/2026 (Energy Desk) : D1 à D11. Les sites et les chiffres cités dans le document servent de cas de test ; les autres
données sont fictives."""
from __future__ import annotations

import json
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from fuel_tracking.models import (BilanTerrain, FuelEnocQualifiedMovement as EQ, FuelImportRow, FuelSiteInventory, FuelStockBalance, LigneFinanceSite as L,
                                  RegleCertification as Regle)
from fuel_tracking.services import certification_terrain as CT
from fuel_tracking.services import chaine_comptable as CC
from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import cloture_mois as CL
from fuel_tracking.services import controle_quotidien as CQ
from fuel_tracking.services import demandes_enoc as DE
from fuel_tracking.services import moteur_unique as MU
from fuel_tracking.services import reprise_tickets as RT
from fuel_tracking.services import stock_initial_sources as S
from fuel_tracking.services.period_utils import day_bounds
from fuel_tracking.tests_chaine_comptable import demarrage
from fuel_tracking.tests_corrections_decembre import dt, ticket
from fuel_tracking.tests_corrections_restantes import D
from fuel_tracking.tests_version5 import Base as _Base, C8UneSeuleTheorique as _C8

HIER, AU, M = D(2026, 12, 29), D(2026, 12, 30), "2026-12"


class Base(_Base):
    au = AU

    def liste(self):
        return {x["ref"]: x for x in DE.liste(M, au=AU)}

    def ligne(self, s):
        return CC._ligne_db(L.objects.get(mois=M, site_id=s))


class GeMobilesHorsEsco(Base):
    """Réponse du Fuel Manager du 31/12/2026 : la conso d'un Pure Solar boosté est sur la ligne GE mobiles, jamais dans la conso ESCO."""
    def parc(self, *solaires):
        demarrage("KLD_2742", ck=0, cm=0, sans_cuve=True)
        ticket("LIV", "KLD_2742", reel_le=D(2026, 12, 12), reel=40, approuve=40)
        demarrage("NDM_1069", ce=D(2026, 12, 4), ck=200, cm=200, posterieur=True, sans_cuve=True)      # 230 L du 02/12 : déjà dans la clôture
        ticket("NOV", "NDM_1069", reel_le=D(2026, 12, 2), reel=230, approuve=230)
        demarrage("GG", ck=300, cm=300, sans_cuve=True)
        demarrage("AVEC", ck=600, cm=600)
        self.rythme.update(NDM_1069=5, GG=5, AVEC=5)
        self.base_ge("KLD_2742", "NDM_1069", "GG", "AVEC", *solaires)
        inv = lambda st, d: {"nom": "X", "declare_ge": False, "inventaire": {"statut_facture_ge": st, "details_typologie_facturee_standard": d, "on_grid": "Off grid"}}  # noqa: E731
        FuelImportRow.objects.filter(site_id_resolved__in=("KLD_2742", "NDM_1069", *solaires)).update(raw_payload=inv("Site facturé sans GE", "Pure Solar "))
        FuelImportRow.objects.filter(site_id_resolved="GG").update(raw_payload=inv("Site facturé sans GE", "Good Grid - Solar"))
        self.mois(au=AU)
        cache.clear()

    def test_le_stock_de_cloture_d_un_pure_solar_ne_part_pas_en_conso_esco(self):
        self.parc()
        n, r = self.ligne("NDM_1069"), CC.resume(M)
        self.assertEqual((n["conso_declaree_l"], n["statut_stock"], n["hors_ge"], n["stock_debut_l"]), (None, cs.NON_CALCULABLE, True, 200))
        self.assertIn("Pure Solar sans GE ni cuve : carburant de GE mobile, hors conso ESCO ; stock de 200 L", n["phrase"])
        self.assertNotIn("livraison sur un site", n["phrase"])
        self.assertEqual(r["totaux"]["conso_declaree_l"], self.ligne("AVEC")["conso_declaree_l"] + self.ligne("GG")["conso_declaree_l"])
        self.assertGreater(self.ligne("GG")["conso_declaree_l"], 0)                                 # pas Pure Solar : règle inchangée
        self.assertEqual((r["non_calculables"]["sites"], r["non_calculables"]["stock_debut_l"]), (1, 200))      # les 200 L restent visibles, à part
        self.assertEqual(r["sites_hors_ge"], {"sites": 1, "litres": 40, "avec_stock": 0, "litres_avec_stock": 0})      # KLD_2742 seul a été livré
        self.assertFalse(r["bloquant"])

    def test_l_ecran_la_met_sur_la_ligne_ge_mobiles(self):
        self.parc()
        d = self.conso()
        x, k = {r["site_id"]: r for r in d["rows"]}, d["kpis_closing"]["kpis"]
        self.assertEqual((x["KLD_2742"]["boost"]["conso"]["conso_boost_l"], x["KLD_2742"]["boost"]["sous_palier"]), (40, "Pure Solar boosté"))
        self.assertEqual(k["ge_mobiles_l"]["valeur"], sum(r["boost"]["conso"]["conso_boost_l"] for r in d["rows"] if r.get("boost")))
        esco = k["estimation_conso_mois_l"]      # total n.d. tant qu'un site est non calculable (P1-11), somme partielle sans NDM_1069
        self.assertEqual((esco["valeur"], esco["partiel_l"], esco["sites_nd"]), (None, CC.resume(M)["totaux"]["conso_declaree_l"], 1))
        self.assertEqual(MU.action({"type": "MOIS", "hors_ge": True, "motif": self.ligne("NDM_1069")["phrase"]}, D(2026, 12, 1), D(2026, 12, 31)), MU.AUCUNE_ACTION)

    def bilan_ancien(self, s, debut, fin):
        """Ancien bilan de stock du mois, encore en base : ses relevés ne sont pas au 1er et au dernier jour du mois."""
        a, b = day_bounds(D(2026, 12, 1), D(2026, 12, 31))
        FuelStockBalance.objects.create(site_id=s, observation_start=a, observation_end=b, statut_bilan="PRET_A_CERTIFIER", stock_initial_l=200, stock_final_l=200,
                                        date_stock_initial=dt(debut), date_stock_final=dt(fin))

    def test_tout_le_carburant_du_mois_est_sur_la_ligne_ge_mobiles(self):
        """Prod du 31/12/2026 : NDM_1069 avait reçu 430 L et montrait 0 L ; STL_2749 comptait en trop 200 L livrés avant le 1er décembre."""
        ticket("DEC", "NDM_1069", reel_le=D(2026, 12, 15), reel=200, approuve=200)
        ticket("AVANT", "KLD_2742", reel_le=D(2026, 11, 28), reel=200, approuve=200)
        ticket("VEILLE", "SANS_BILAN", reel_le=D(2026, 11, 30), reel=70, approuve=70)          # la veille du 1er : novembre
        ticket("DERNIER", "SANS_BILAN", reel_le=D(2026, 12, 31), reel=25, approuve=25)         # le dernier jour : décembre
        self.bilan_ancien("NDM_1069", D(2026, 11, 30), D(2026, 12, 1))
        self.bilan_ancien("KLD_2742", D(2026, 11, 25), D(2026, 12, 30))
        self.parc("SANS_BILAN")
        x = {r["site_id"]: r for r in self.conso()["rows"]}
        for s, litres in (("NDM_1069", 430), ("KLD_2742", 40), ("SANS_BILAN", 25)):
            with self.subTest(s):
                self.assertEqual((x[s]["boost"]["recu_l"], x[s]["boost"]["conso"]["conso_boost_l"], x[s]["analyse_variation"]["conso_boost_l"]), (litres,) * 3)
                self.assertEqual([x[s]["ravitaillement"][k] for k in ("debut", "fin", "source")], ["2026-12-01", "2026-12-31", "ENOC"])
                self.assertEqual((x[s]["boost"]["tickets_non_comptes"], x[s]["analyse_variation"]["variation_l"]), ([], None))

    def test_les_ponctions_suivent_la_regle_des_autres_sites(self):
        """Ajout compté même sans site d'origine reconnu ; retrait déduit de son propre site ; ticket validé trop ancien cité avec son motif."""
        ticket("AJ", "PS_AJ", "PONCTION", reel_le=D(2026, 12, 10), reel=230, approuve=230, typ="PONCTION")
        ticket("AJ2", "PS_AJ", "PONCTION", valide=D(2026, 12, 28), approuve=20, statut="validated", typ="PONCTION")
        ticket("RT", "PS_AJ", "PONCTION", reel_le=D(2026, 12, 20), reel=50, approuve=50, typ="PONCTION_RETRAIT")
        ticket("VIEUX", "PS_AJ", valide=D(2026, 12, 3), approuve=100, statut="validated")
        ticket("CT", "PS_AJ", "TOTAL_CARD", reel_le=D(2026, 12, 11), reel=60, approuve=60)
        ticket("SEUL", "PS_RT", "PONCTION", reel_le=D(2026, 12, 20), reel=80, approuve=80, typ="PONCTION_RETRAIT")
        ticket("ZERO", "PS_AJ", "PONCTION", reel_le=D(2026, 12, 22), reel=0, approuve=30, typ="PONCTION")
        EQ.objects.filter(pk=ticket("NOVE", "PS_AJ", "PONCTION", valide=D(2026, 12, 2), reel_le=D(2026, 11, 29), reel=40, approuve=40, typ="PONCTION").pk).update(raw_status="validated")
        self.parc("PS_AJ", "PS_RT")
        x = {r["site_id"]: r for r in self.conso()["rows"]}
        rv, b = x["PS_AJ"]["ravitaillement"], x["PS_AJ"]["boost"]
        self.assertEqual([rv[k] for k in ("eydon_l", "carte_total_l", "ajout_l", "retrait_l")], [0, 60, 250, 50])
        self.assertEqual((b["conso"]["conso_boost_l"], b["recu_l"]), (260, 480))
        self.assertEqual([(t["ref"], t["litres"]) for t in b["tickets_non_comptes"]], [("VIEUX", 100), ("ZERO", 30), ("NOVE", 40)])
        self.assertEqual([t["motif"] for t in b["tickets_non_comptes"]][1:], ["0 L réalisé dans ENOC (quantité approuvée affichée)", "réalisé le 29/11/2026, hors de la période"])
        self.assertLessEqual({t for t in b["tickets"]}, {"AJ", "AJ2", "RT", "CT", "VIEUX", "ZERO", "NOVE"})
        self.assertRegex(x["PS_AJ"]["analyse_variation"]["alerte_detail"], r"Non compté : VIEUX, 100 L, validé depuis \d+ jours sans clôture")
        self.assertNotIn("PS_RT", x)              # a seulement donné du carburant : pas un site boosté

    def test_novembre_garde_son_calcul(self):
        from fuel_tracking.services import sites_boostes as SB

        ticket("SEUL", "PS_RT", "PONCTION", reel_le=D(2026, 11, 20), reel=80, approuve=80, typ="PONCTION_RETRAIT")
        self.parc("PS_RT")
        self.assertEqual(SB.carburant_recu(D(2026, 11, 1), D(2026, 11, 30))["PS_RT"]["recu_l"], 80)
        self.assertNotIn("PS_RT", SB.carburant_recu(D(2026, 12, 1), D(2026, 12, 31)))
        with mock.patch.object(MU, "carburant_boost") as f:
            self.assertFalse(MU.appliquer([{"site_id": "PS_RT", "boost": {}}], D(2026, 11, 1), D(2026, 11, 30)))
        f.assert_not_called()

    def test_une_periode_libre_suit_la_meme_regle(self):
        from fuel_tracking.services import periode_chaines as PC

        self.parc()
        with mock.patch.object(timezone, "localdate", return_value=AU):
            x = {s["site_id"]: s for s in PC.analyse(D(2026, 12, 5), D(2026, 12, 20))["lignes"]}
        self.assertIn("GE mobile", x["NDM_1069"]["motif"])
        self.assertIsNone(x["NDM_1069"].get("conso_l"))

    def test_la_commande_de_controle_donne_les_chiffres(self):
        from io import StringIO

        from django.core.management import call_command

        self.parc()
        avant, s = list(L.objects.order_by("site_id").values_list("site_id", "calcule_le", "conso_declaree_l")), StringIO()
        with mock.patch.object(timezone, "localdate", side_effect=lambda *a, **k: AU), self.assertRaises(SystemExit):      # D9 : aucun ticket du 30/12 ici
            call_command("verifier_version6", stdout=s)
        t = s.getvalue()
        self.assertEqual([x[:12] for x in t.splitlines() if x.startswith("[KO")], ["[KO  ] D9   "], t)
        self.assertIn("KLD_2742 : conso ESCO 0.0 L, GE mobiles 40.0 L", t)
        self.assertRegex(t, r"pas Pure Solar : à trancher\)\n +GG : [\d.]+ L, stock de clôture 300.0 L")
        self.assertIn("déjà comptés dans la clôture précédente : 230.0 L sur 1 site(s)", t)
        self.assertRegex(t, r"\[OK  \] FM1  Chaque ticket reçu dans le mois par un site boosté est compté[^\n]+\n +2 sites, 270\.0 L")
        self.assertIn("Seuil de certification du mois : max(50 L ; 5 %)", t)
        self.assertEqual(list(L.objects.order_by("site_id").values_list("site_id", "calcule_le", "conso_declaree_l")), avant)

    def test_le_controle_signale_un_ticket_perdu(self):
        """Le contrôle disait OK alors que NDM_1069 avait 0 L sur la ligne GE mobiles : il ne regardait que la conso ESCO."""
        from io import StringIO

        from django.core.management import call_command

        self.parc()
        s, vrai = StringIO(), MU.carburant_boost
        perdu = lambda sites, *a: {k: {**v, "mouvements": [] if k == "NDM_1069" else v["mouvements"]} for k, v in vrai(sites, *a).items()}  # noqa: E731
        with mock.patch.object(timezone, "localdate", side_effect=lambda *a, **k: AU), mock.patch.object(MU, "carburant_boost", side_effect=perdu), self.assertRaises(SystemExit):
            call_command("verifier_version6", stdout=s)
        self.assertRegex(s.getvalue(), r"\[KO  \] FM1  Les 7 sites cités")
        self.assertRegex(s.getvalue(), r"\[KO  \] FM1  Chaque ticket reçu dans le mois[^\n]+\n +NDM_1069 : NOV ni compté ni expliqué[^\n]*\n +NDM_1069, NOV : statut done, TRUCK, validé le 2026-12-02, réalisé le 2026-12-02")

    def test_base_ge_absente_rien_n_est_suppose(self):
        demarrage("NDM_1069", ck=200, cm=200, sans_cuve=True)
        self.rythme["NDM_1069"] = 5
        self.mois(au=AU)
        self.assertGreater(self.ligne("NDM_1069")["conso_declaree_l"], 0)      # aucun fichier ne dit « Pure Solar »


class D9Tickets(Base):
    def depart(self, *sites, **k):
        for s in sites:
            demarrage(s, ck=600, cm=600, **k)

    def test_ticket_arrive_apres_le_calcul_repris_et_periode_fermee(self):
        self.depart("BKL_1173", "DBL_1755", "AUTRE")
        self.gardien("DBL_1755", D(2026, 12, 20), 300)
        self.mois(au=HIER)
        avant = L.objects.get(mois=M, site_id="AUTRE").calcule_le
        self.assertEqual(self.ligne("BKL_1173")["certification"]["statut"], cs.PERIODE_OUVERTE)
        self.assertEqual(self.ligne("DBL_1755")["terrain"]["final"]["date"], "2026-12-20")
        ticket("FUEL-261229-SG", "BKL_1173", reel_le=AU, reel=200, approuve=200, av=80, ap=280)
        ticket("FUEL-261229-QM", "DBL_1755", reel_le=AU, reel=50, approuve=50, av=52, ap=102)
        x = self.liste()
        self.assertRegex(x["FUEL-261229-SG"]["motif"], r"^arrivé après le calcul du \d\d/\d\d \d\d:\d\d, repris au prochain calcul$")
        self.assertIn("oui (280 L)", x["FUEL-261229-SG"]["borne"])
        self.assertEqual(sorted(RT.sites_a_reprendre(M, AU)), ["BKL_1173", "DBL_1755"])
        r = RT.reprendre(M, AU)
        self.assertEqual((r["statut"], r["sites"]), ("ok", ["BKL_1173", "DBL_1755"]))
        fin = lambda s: tuple(self.ligne(s)["terrain"]["final"][k] for k in ("date", "retenue_l"))  # noqa: E731
        self.assertEqual((fin("BKL_1173"), fin("DBL_1755")), (("2026-12-30", 280), ("2026-12-30", 102)))
        self.assertIsNone(self.ligne("BKL_1173")["certification"]["statut"])                      # plus de période ouverte
        self.assertEqual(self.liste()["FUEL-261229-SG"]["decision"], "Retenue")
        self.assertEqual(L.objects.get(mois=M, site_id="AUTRE").calcule_le, avant)                 # les autres sites ne sont pas touchés
        self.assertEqual(RT.reprendre(M, AU)["statut"], "a_jour")

    @override_settings(FUEL_ENOC_VALIDEES_DOUBLON_JOURS=5)
    def test_un_doublon_nomme_la_livraison_cloturee(self):
        self.depart("A")
        ticket("FUEL-1", "A", reel_le=D(2026, 12, 20), reel=200, approuve=200)
        ticket("FUEL-2", "A", valide=D(2026, 12, 22), approuve=200, statut="validated")
        ticket("FUEL-3", "A", valide=D(2026, 12, 28), approuve=150, statut="validated")
        x = self.mois(au=HIER)["A"]
        self.assertEqual(x["livraisons_l"], 350)
        li = self.liste()
        self.assertEqual(li["FUEL-2"]["motif"], "doublon de FUEL-1 (livraison clôturée du 20/12)")
        self.assertEqual((li["FUEL-3"]["decision"], li["FUEL-3"]["motif"]), ("Retenue", "quantité approuvée, livraison non confirmée"))
        self.assertEqual(RT.sites_a_reprendre(M, AU), {})                                         # un doublon n'est pas repris sans fin

    def test_un_seul_motif_par_ticket(self):
        self.depart("A", "B")
        demarrage("VIDE", ck=0, cm=0, sans_cuve=True)
        self.mois(au=HIER)
        ticket("F1", "A", reel_le=AU, reel=100, approuve=100, ap=300)
        ticket("F2", "VIDE", reel_le=AU, reel=100, approuve=100)
        L.objects.filter(site_id="B").update(fige=True)
        ticket("F3", "B", reel_le=AU, reel=100, approuve=100)
        li = self.liste()
        self.assertEqual(li["F2"]["motif"], "site sans cuve : hors bilan")
        self.assertEqual(li["F3"]["motif"], "arrivé après l'envoi du mois à la Finance : régularisé le mois suivant")
        with override_settings(FUEL_ENOC_VALIDEES_COMPTEES=False):
            ticket("F4", "A", valide=AU, approuve=100, statut="validated")
            self.assertEqual(self.liste()["F4"]["motif"], "validée, pas clôturée dans ENOC : non comptée")
        for x in self.liste().values():
            self.assertNotIn(" ou demande arrivée", x["motif"])

    def test_reprise_pendant_un_calcul_ou_source_muette_puis_nouvel_essai(self):
        self.depart("A")
        self.mois(au=HIER)
        ticket("F1", "A", reel_le=AU, reel=100, approuve=100, ap=300)
        with CC.seul_sur_la_chaine():
            self.assertEqual(RT.reprendre(M, AU)["statut"], "calcul_en_cours")
        with mock.patch.object(CC, "calculer_mois", side_effect=CC.SourcesNonLues(["ENOC"])):
            self.assertEqual(RT.reprendre(M, AU)["statut"], "indisponible")
        self.assertEqual(RT.reprendre(M, AU)["statut"], "ok")

    def test_un_ticket_jamais_compte_n_est_repris_qu_une_fois(self):
        self.depart("A")
        self.mois(au=HIER)
        ticket("F1", "A", reel_le=AU, reel=100, approuve=100, ap=300)
        with mock.patch.object(CC, "calculer_mois") as c:
            self.assertEqual([RT.reprendre(M, AU)["statut"] for _ in range(3)], ["ok", "a_jour", "a_jour"])
        self.assertEqual(c.call_count, 1)

    def test_une_reprise_ne_cache_pas_un_calcul_de_nuit_manquant(self):
        self.depart("A", "B")
        self.mois(au=HIER)
        L.objects.update(calcule_le=dt(D(2026, 12, 27)))
        ticket("F1", "A", reel_le=AU, reel=100, approuve=100, ap=300)
        RT.reprendre(M, AU)
        self.assertTrue(L.objects.get(site_id="A").detail["partiel"])
        self.assertEqual(CQ.etat_calcul(M, dt(AU))["statut"], CQ.EN_RETARD)
        self.mois(au=AU)
        self.assertFalse(L.objects.filter(detail__partiel=True).exists())


class D10UneSeuleDate(Base):
    def test_zig_1292_meme_date_et_plus_de_non_confirmee(self):
        demarrage("ZIG_1292", ck=600, cm=600)
        ticket("FUEL-261228-IP", "ZIG_1292", valide=D(2026, 12, 28), approuve=165, av=165, statut="validated")
        self.mois(au=HIER)
        final = lambda: self.ligne("ZIG_1292")["terrain"]["final"]  # noqa: E731
        self.assertEqual((final()["date"], final()["retenue_l"], final()["mention"]), ("2026-12-28", 330, "livraison non confirmée"))
        EQ.objects.filter(enoc_reference="FUEL-261228-IP").update(raw_status="done", actual_operation_at=dt(AU), accounting_at=dt(AU), actual_quantity_l=165,
                                                                  integrated_quantity_l=165, integration_status="INTEGRE", tank_level_after_l=330)
        x = self.liste()["FUEL-261228-IP"]
        self.assertEqual((x["jour"], x["decision"]), ("2026-12-30", "Retenue"))
        self.assertRegex(x["motif"], r"modifiée dans ENOC après le calcul du .* \(comptée au 28/12, livraison non confirmée\), reprise au prochain calcul")
        self.assertEqual(RT.reprendre(M, AU)["sites"], ["ZIG_1292"])
        self.assertEqual((final()["date"], final()["retenue_l"], final()["mention"]), ("2026-12-30", 330, None))
        x = self.liste()["FUEL-261228-IP"]
        self.assertEqual((x["jour"], x["motif"]), ("2026-12-30", "quantité réalisée, à sa date"))
        self.assertFalse(self.ligne("ZIG_1292")["livraison_non_confirmee"])

    def test_ponction_cloturee_sans_quantite(self):
        """Clôturée dans ENOC : jamais « non confirmée » ; sans quantité réalisée, le bilan reste non certifiable et le motif le dit."""
        demarrage("A", ck=600, cm=600)
        ticket("P1", "A", "PONCTION", reel_le=D(2026, 12, 10), approuve=100, statut="done", typ="AJOUT")
        self.gardien("A", D(2026, 12, 28), 140)
        x = self.mois(au=AU)["A"]
        self.assertEqual([m["statut"] for m in x["mouvements"]], ["clôturée sans quantité réalisée"])
        self.assertEqual((x["livraison_non_confirmee"], CC.resume(M)["livraisons_non_confirmees"]["demandes"]), (False, 0))
        b = BilanTerrain.objects.get(site_id="A", fin_jour__isnull=False)
        self.assertEqual((b.statut, b.motif), (cs.NON_CERTIFIABLE, "clôturée sans quantité réalisée"))
        self.assertNotIn("non confirmée", self.liste()["P1"]["motif"])


class Ecarts(Base):
    """31 jours à 20 L : 620 L attendus. `mesurer` pose un relevé le 29/12 (29 jours, 580 L attendus) qui donne l'écart voulu."""
    def mesurer(self, **ecarts):
        for s, d in ecarts.items():
            demarrage(s, ck=2000, cm=2000)
            self.gardien(s, HIER, 2000 - 580 + d)       # d > 0 : consommé moins que prévu
        self.base_ge(*ecarts)
        self.mois(au=AU)
        cache.clear()
        return self.lignes()

    def verdict(self, r):
        av = r["analyse_variation"]
        return av["grande_difference"], av["alerte"], bool(r["moteur"]["certifie"])


class D1UneSeuleRegle(Ecarts):
    def test_le_verdict_l_alerte_et_la_certification_disent_la_meme_chose(self):
        x = self.mesurer(TMB_0578=6.9, STL_0982=-79, TMB_0115=-88, ZIG_0215=-69, NDM_1778=-87, DBL_2123=54, JUSTE=50)
        self.assertEqual({s: self.verdict(r) for s, r in x.items()}, {
            **dict.fromkeys(("TMB_0578", "JUSTE"), ("Non", "Conforme", True)),
            **dict.fromkeys(("STL_0982", "TMB_0115", "ZIG_0215", "NDM_1778", "DBL_2123"), ("Oui", "En écart", False))})
        self.assertEqual(round(x["TMB_0578"]["analyse_variation"]["delta_mesure_l"], 1), 6.9)

    def test_le_filtre_et_le_compteur_de_la_colonne_suivent(self):
        self.mesurer(A=6.9, B=-79, C=54)
        oui = lambda k, **p: set(self.lignes(filtres_colonnes=json.dumps({f"analyse_variation.{k}": ["Oui"]}), **p))  # noqa: E731
        self.assertEqual(oui("grande_difference"), {"B", "C"})
        tot = self.conso()["totaux"]["analyse_variation"]["grande_difference"]
        self.assertEqual((tot["total"], tot["sites"]), (2, 3))
        self.assertEqual(oui("certifiable_avec_seuil", seuil="100_0"), {"A", "B", "C"})


class D2BaseDuSeuil(Ecarts):
    def test_cinq_pour_cent_de_la_theorique_affichee(self):
        self.rythme = {"DBL_1530": 1111.0 / 29, "KDG_1008": 1392.5 / 29, "KLK_2446": 1517.0 / 29, "PETIT": 20.0}
        for s in self.rythme:
            demarrage(s, ck=3000, cm=3000)
            self.gardien(s, HIER, 3000 - self.rythme[s] * 29)
        self.base_ge(*self.rythme)
        self.mois(au=AU)
        cache.clear()
        for s, r in self.lignes().items():
            av = r["analyse_variation"]
            self.assertAlmostEqual(av["tolerance_l"], max(50, 0.05 * av["theorique_mesuree_l"]), places=1, msg=s)
            self.assertAlmostEqual(av["seuil_certification_l"], av["tolerance_l"], places=1, msg=s)
            self.assertAlmostEqual(av["tolerance_base_l"], av["theorique_mesuree_l"], places=1, msg=s)
        av = self.lignes()["DBL_1530"]["analyse_variation"]
        self.assertIn("max(50 L ; 5 % × 1 111,0 L)", av["tolerance_formule"].replace("\u202f", " ").replace("\xa0", " "))


class D3D4MemesCompteurs(Ecarts):
    def tout(self):
        self.x = self.mesurer(CERT=10, QUALIF=-90, STL_1682=0)
        L.objects.all().delete()
        self.gardien("STL_1682", HIER, 2000 + 1456)                                  # la cuve finit plus haut : −1 456 L
        demarrage("OUVERT", ck=2000, cm=2000)
        self.mois(au=AU)
        cache.clear()
        return self.conso()

    def test_stl_1682_compte_aux_trois_endroits(self):
        d = self.tout()
        f, v = d["facettes"], d["vue_ensemble"]
        ligne = next(r for r in d["rows"] if r["site_id"] == "STL_1682")
        self.assertEqual(ligne["moteur"]["certification"], CT.VARIATION_NEGATIVE)
        self.assertEqual(ligne["analyse_variation"]["alerte"], "Variation négative")
        cer = CC.resume(M)["certification"]["statuts"]
        self.assertEqual((f["statuts_compte"][CT.VARIATION_NEGATIVE], cer[CT.VARIATION_NEGATIVE], v["certification"]["non_certifies"]["variation_negative"]), (1, 1, 1))
        self.assertEqual({r["site_id"] for r in self.conso(statut_bilan=CT.VARIATION_NEGATIVE)["rows"]}, {"STL_1682"})

    def test_filtre_direction_et_export_identiques(self):
        f = self.tout()["facettes"]
        r = CC.resume(M)
        sites = sum(1 for x in r["lignes"] if x["statut_stock"] != cs.PAS_DE_BILAN)
        export = {li[0].removeprefix("Certification : "): int(li[2].split()[0]) for li in CL._lignes_certification(r["certification"], sites)[1:]}
        libs = f["statuts_libelles"]
        self.assertEqual(export, {libs[c]: n for c, n in f["statuts_compte"].items()})
        self.assertEqual(sum(export.values()), sites)
        self.assertEqual(export[CT.LIBELLES[cs.CERTIFIE]], 1)
        self.assertEqual(CL._lignes_certification(r["certification"], sites)[0][2], f"1 site(s) certifié(s) sur {sites}")

    def test_deux_notions_deux_libelles(self):
        self.assertNotEqual(CT.LIBELLES[cs.NON_CALCULABLE], MU.AUTRES_STATUTS[MU.CONSO_ND])
        self.assertEqual(len(set(MU.libelles_statuts().values())), len(MU.libelles_statuts()))


class D5RajoutsRetraits(Base):
    def test_tout_le_parc_et_la_part_hors_bilan(self):
        demarrage("A", ck=1000, cm=1000)
        demarrage("NC", ck=1000, cm=1000)
        self.rythme["NC"] = None
        ticket("P1", "A", "PONCTION", reel_le=D(2026, 12, 9), reel=100, approuve=100, typ="Ponction ajout")
        ticket("P2", "NC", "PONCTION", reel_le=D(2026, 12, 9), reel=-190, approuve=-190, typ="Ponction retrait")
        self.mois(au=AU)
        r = CC.resume(M)
        ch: dict = {}
        CL._chiffres_chaine(ch, r)
        tout, part = ch["rajouts_retraits_l"]["valeur"], ch["rajouts_a_part_l"]["valeur"]
        self.assertEqual(round(tout, 1), round(r["totaux_parc"]["rajouts_retraits_l"], 1))
        self.assertAlmostEqual(tout - part, r["totaux"]["rajouts_retraits_l"], places=1)
        self.assertAlmostEqual(tout, sum(x["rajouts_retraits_l"] or 0 for x in r["lignes"] if x["statut_stock"] != cs.PAS_DE_BILAN), places=1)


class _Heures(_C8):
    """Heures de marche et CPH lus par le vrai calcul (aides de la version 5, sans rejouer ses tests)."""


for _k in [k for k in dir(_C8) if k.startswith("test_")]:
    setattr(_Heures, _k, None)
del _C8


class D6RedresseurSurSecteur(_Heures):
    """day_dg_on absent, redresseur 22 h par jour : heures reprises hors secteur seulement."""
    def test_site_avec_secteur_temps_et_theorique_n_d(self):
        sites = ("HORS", "SECTEUR", "SF_SECTEUR")
        for s in sites:
            self.reel(s, D(2026, 11, 1), D(2026, 12, 28), lambda j: {"dg_on_runtime_h": None, "dse_runtime_h": None, "rectifier_slots": 288, "rectifier_active_slots": 264})
        FuelSiteInventory.objects.update(grid_supply="off-grid")
        FuelSiteInventory.objects.filter(site_id="SF_SECTEUR").update(grid_supply="on-grid")
        self.base_ge(*sites)
        FuelImportRow.objects.filter(site_id_resolved="SECTEUR").update(raw_payload={"type_ge": "X", "declare_ge": True, "inventaire": {"on_grid": "On grid"}})
        self.mois(au=AU)
        x = {s: r["estimation_theorique"] for s, r in self.lignes().items()}
        self.assertEqual((x["HORS"]["tm_retenu_h"], x["HORS"]["tm_source"]), (28 * 22, "temps redresseur (repli, site sans secteur)"))
        for s in ("SECTEUR", "SF_SECTEUR"):
            self.assertEqual((x[s]["tm_retenu_h"], x[s]["conso_theorique_l"], x[s]["tm_rectifier_h"]), (None, None, 28 * 22), s)
            self.assertIn("site avec secteur", x[s]["tm_rectifier_ecart_motif"], s)


class D11Simulation(Ecarts):
    def test_un_autre_seuil_simule_sans_toucher_la_certification(self):
        self.mesurer(OK=10, E79=-79, E120=-120)
        ref = self.lignes()
        d = self.conso(seuil="100_0")
        x = {r["site_id"]: r for r in d["rows"]}
        self.assertEqual({s: r["analyse_variation"]["certifiable_avec_seuil"] for s, r in x.items()}, {"OK": "Oui", "E79": "Oui", "E120": "Non"})
        self.assertEqual({s: r["moteur"]["certification"] for s, r in x.items()}, {s: r["moteur"]["certification"] for s, r in ref.items()})
        self.assertEqual({s: r["analyse_variation"]["seuil_certification_l"] for s, r in x.items()}, dict.fromkeys(x, 50))
        self.assertEqual(sum(r["moteur"]["certifie"] for r in x.values()), 1)
        for k in ("seuil_alerte", "seuil_alerte_target", "seuil_alerte_mensuel"):
            self.assertEqual(d[k]["simulation"], "Simulation d'alerte : ne change pas la certification (règle du process : max(50 L ; 5 %))")
        nov = self.conso(D(2026, 11, 1), D(2026, 11, 30))
        self.assertNotIn("simulation", nov["seuil_alerte"])

    def test_la_regle_du_process_est_datee_et_vaut_pour_tout_le_mois(self):
        regle = lambda v, du, **k: Regle.objects.create(version=v, en_vigueur_du=du, auteur="Test", **k)  # noqa: E731
        regle("EN_COURS_DE_MOIS", D(2026, 12, 10), seuil_fixe_l=500)                                    # vaudra à partir de janvier
        self.assertFalse(self.mesurer(E79=-79)["E79"]["moteur"]["certifie"])
        regle("ADDITIF", D(2026, 12, 1), seuil_fixe_l=50, seuil_pct=10, seuil_additif=True)
        L.objects.all().delete()
        self.mois(au=AU)
        cache.clear()
        r = self.lignes()["E79"]
        self.assertTrue(r["moteur"]["certifie"])                                                           # 50 + 10 % × 580 = 108 L
        self.assertAlmostEqual(r["analyse_variation"]["seuil_certification_l"], 108, places=1)
        self.assertEqual(self.ligne("E79")["regle"]["version"], "ADDITIF")

    def test_activation_pour_janvier_datee_et_signee(self):
        """Réponse du Fuel Manager du 31/12/2026 : décembre reste à max(50 L ; 5 %), « 50 L + 10 % » à partir de janvier."""
        from django.contrib.auth import get_user_model

        from fuel_tracking.services import regle_certification as RC
        from fuel_tracking.services.sources_fuel import regles_en_vigueur

        self.assertIsNone(RC.suivante(D(2026, 12, 31)))
        self.client.force_login(get_user_model().objects.create_superuser(username="saisie", email="s@example.com", password="x"))
        url = "/admin/fuel_tracking/reglecertification/add/"
        saisie = {"version": "R2-2027-01", "seuil_fixe_l": 50, "seuil_pct": 10, "seuil_additif": "on", "garde_fou_actif": "on", "garde_fou_theo_max_l": 100, "ratio_min": 0.5,
                  "ratio_max": 1.5, "seuil_m1_l": 200, "seuil_target_l": 200, "en_vigueur_du": "2027-01-01", "auteur": "Fuel Manager"}
        for manque in ("auteur", "en_vigueur_du"):                                     # la date et la personne sont obligatoires
            self.assertEqual(self.client.post(url, {**saisie, manque: ""}).status_code, 200)
        self.assertFalse(Regle.objects.filter(version="R2-2027-01").exists())
        t = self.client.post(url, saisie, follow=True).content.decode()
        self.assertIn("Règle 50 L + 10 %, décidée par Fuel Manager : appliquée aux mois à partir du 01/01/2027. Le mois d&#x27;avant garde max(50 L ; 5 %)", t)
        self.assertEqual(Regle.objects.get(version="R2-2027-01").created_by, "saisie")
        self.assertEqual((RC.formule_seuil(RC.regle_du_mois(2026, 12)), RC.formule_seuil(RC.regle_du_mois(2027, 1))), ("max(50 L ; 5 %)", "50 L + 10 %"))
        self.assertEqual(RC.suivante(D(2026, 12, 31)), {"version": "R2-2027-01", "du": "2027-01-01", "formule": "50 L + 10 %", "auteur": "Fuel Manager"})
        self.assertFalse(self.mesurer(E79=-79)["E79"]["moteur"]["certifie"])               # décembre : 79 L d'écart, toujours hors seuil
        with mock.patch.object(timezone, "localdate", return_value=D(2026, 12, 31)):
            r = regles_en_vigueur()
        self.assertEqual((r["seuil_formule"], r["regle_suivante"]["du"]), ("max(50 L ; 5 %)", "2027-01-01"))
        self.assertIn("Steve", r["regle_auteur"])

    def test_l_option_additive_est_prete_mais_pas_activee(self):
        self.mesurer(E79=-79)
        self.assertIn("50p10", {o["code"] for o in self.conso()["seuil_alerte"]["options"]})
        self.assertEqual(self.conso()["seuil_alerte"]["code"], S.SEUIL_ALERTE_DEFAUT)
        r = {x["site_id"]: x for x in self.conso(seuil="50p10")["rows"]}["E79"]
        self.assertEqual((r["analyse_variation"]["certifiable_avec_seuil"], bool(r["moteur"]["certifie"])), ("Oui", False))


class VerdictSansConsoDeclaree(Ecarts):
    """31/12/2026, NDM_1778 : bilan fermé entre deux relevés réels, mais conso du mois non calculable. Le verdict restait n.d."""
    def test_le_verdict_suit_l_ecart_mesure(self):
        self.mesurer(NDM_1778=-87, TMB_0578=6.9)
        avant = {x.site_id: (x.conso_declaree_l, x.detail) for x in L.objects.filter(mois=M)}
        for champ in ("conso_declaree_l", "conso_theorique_mois_l"):
            with self.subTest(champ):
                for s, (conso, detail) in avant.items():
                    L.objects.filter(mois=M, site_id=s).update(**({"conso_declaree_l": None, "detail": detail} if champ == "conso_declaree_l" else
                                                                  {"conso_declaree_l": conso, "detail": {**detail, champ: None}}))
                cache.clear()
                x = self.lignes()
                av = x["NDM_1778"]["analyse_variation"]
                self.assertEqual((av["grande_difference"], av["alerte"], av["dans_seuil"], av["certifiable_avec_seuil"]), ("Oui", "En écart", False, "Non"))
                self.assertEqual(x["NDM_1778"]["moteur"]["certification"], cs.A_QUALIFIER)
                self.assertIn("écart de 87 L, seuil 50 L", av["alerte_detail"])
                self.assertEqual((x["TMB_0578"]["analyse_variation"]["grande_difference"], x["TMB_0578"]["analyse_variation"]["alerte"]), ("Non", "Conforme"))

    def test_une_periode_ouverte_reste_sans_verdict(self):
        demarrage("OUVERT", ck=600, cm=600)
        self.base_ge("OUVERT")
        self.mois(au=AU)
        cache.clear()
        self.assertIsNone(self.lignes()["OUVERT"]["analyse_variation"]["grande_difference"])


class CommandeDeControle(Ecarts):
    def test_elle_lit_l_ecran_et_ne_modifie_rien(self):
        from io import StringIO

        from django.core.management import call_command

        demarrage("BKL_1173", ck=600, cm=600)
        ticket("FUEL-261229-SG", "BKL_1173", reel_le=HIER, reel=200, approuve=200, av=80, ap=280)
        ticket("P1", "BKL_1173", "PONCTION", reel_le=D(2026, 12, 9), reel=100, approuve=100, typ="Ponction ajout")
        self.mesurer(TMB_0578=6.9, STL_0982=-79)
        avant = list(L.objects.order_by("site_id").values_list("site_id", "calcule_le", "conso_declaree_l"))
        s = StringIO()
        with mock.patch.object(timezone, "localdate", side_effect=lambda *a, **k: AU):
            call_command("verifier_version6", stdout=s)
        t = s.getvalue()
        self.assertNotIn("[KO", t, t)
        self.assertEqual({r for r in ("D1", "D2", "D3", "D4", "D5", "D6", "D8", "D9", "D11", "FM1", "FM2") if f"] {r} " not in t}, set(), t)
        self.assertIn("Tickets du 30/12 repris : 1 sur 7", t)
        self.assertIn("TMB_0578 : écart 6.9 L", t)
        self.assertEqual(list(L.objects.order_by("site_id").values_list("site_id", "calcule_le", "conso_declaree_l")), avant)

    def test_un_niveau_refuse_est_explique_et_n_est_pas_un_ko(self):
        from io import StringIO

        from django.core.management import call_command

        demarrage("THS_1575", ck=600, cm=600)
        demarrage("AUTRE", ck=600, cm=600)
        ticket("FUEL-261229-CV", "THS_1575", reel_le=HIER, reel=200, approuve=200, av=80, ap=400)
        self.base_ge("THS_1575", "AUTRE")
        self.mois(au=AU)
        cache.clear()
        s = StringIO()
        with mock.patch.object(timezone, "localdate", side_effect=lambda *a, **k: AU):
            call_command("verifier_version6", stdout=s)
        t = s.getvalue()
        self.assertNotIn("[KO", t, t)
        self.assertIn("THS_1575 (FUEL-261229-CV) : non : niveau après incohérent", t)

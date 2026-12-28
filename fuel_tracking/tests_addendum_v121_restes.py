"""Remarques restantes de l'addendum v1.2.1 : Qualifier l'écart (T23), journal estimation − relevé (§ 6), relances J−3 / J+5 /
45 jours (§ 3.4), toute période (§ 5, T15–T18), compteur unique sur Bilan de stock (T21), commande de vérification."""
from datetime import date
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings

from fuel_tracking.models import BilanTerrain, JournalEstimationReleve as J, LigneFinanceSite as L
from fuel_tracking.services import certification_terrain as CT
from fuel_tracking.services import chaine_comptable as CC
from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import periode_chaines as PC
from fuel_tracking.services import relances_periodes_ouvertes as R
from fuel_tracking.tests_chaine_comptable import Sources, admin, demarrage, envoyer, liv, rel

D = date


@override_settings(FUEL_FINANCE_DESTINATAIRES=[], EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class QualifierTests(TestCase):
    def test_t23_vol_qualifie_80_l(self):
        # 30/11 600 L → 31/12 : théorique 31 × 20 = 620 ; relevé 0 L → variation 700, écart 80 > 50 : à qualifier
        demarrage(ce=D(2026, 11, 30), ck=600, cm=600)
        src = Sources({"SIM_01": [rel(D(2026, 12, 31), 300)]}, {"SIM_01": [liv(D(2026, 12, 10))]})
        with src:
            CC.calculer_mois("2026-12", au=D(2027, 1, 5))
        b = BilanTerrain.objects.get(site_id="SIM_01")
        self.assertEqual((b.statut, float(b.ecart_l)), (cs.A_QUALIFIER, 80))
        self.assertNotIn("CERTIFIER", CT.actions(b))
        self.assertIn("QUALIFIER", CT.actions(b))
        c, u = admin()
        with self.assertRaises(CT.DecisionRefusee):
            CT.decider(b.pk, "CERTIFIER", "x", u)
        with self.assertRaisesMessage(CT.DecisionRefusee, "Nature"):
            CT.decider(b.pk, "QUALIFIER", "vol constaté", u)
        with src, mock.patch.object(CC, "mois_ouvert", return_value="2026-12"), \
                mock.patch("django.utils.timezone.localdate", return_value=D(2027, 1, 5)):
            r = c.post(f"/api/fuel-tracking/bilans-terrain/{b.pk}/decision/",
                       {"action": "QUALIFIER", "motif": "vol constaté par le gardien", "nature": "VOL", "litres": 80}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["statut"], r.json()["certifie"]), (cs.CERTIFIE_ECART_QUALIFIE, True))
        x = L.objects.get(mois="2026-12", site_id="SIM_01")
        self.assertEqual((float(x.pertes_l), float(x.conso_declaree_l)), (80, 620))   # les 80 L vont en pertes
        self.assertEqual(CT.compteurs("2026-12")["sites_certifies"], 1)

    def test_erreur_de_releve_sans_perte(self):
        demarrage()
        with Sources({"SIM_01": [rel(D(2026, 12, 31), 300)]}, {"SIM_01": [liv(D(2026, 12, 10))]}):
            CC.calculer_mois("2026-12", au=D(2027, 1, 5))
        b = BilanTerrain.objects.get(site_id="SIM_01")
        _, u = admin()
        out = CT.decider(b.pk, "QUALIFIER", "jauge mal lue", u, nature="ERREUR_RELEVE")
        self.assertEqual(out["statut"], cs.CERTIFIE_ECART_QUALIFIE)
        self.assertEqual(out["qualification"]["libelle"], "Erreur de relevé")
        self.assertEqual(float(L.objects.get(mois="2026-12").pertes_l), 0)


@override_settings(FUEL_FINANCE_DESTINATAIRES=[], EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class JournalTests(TestCase):
    def test_t19_ecart_estimation_releve_enregistre(self):
        # C4 : 600 L au 30/11, aucun relevé en décembre → projeté ; relevé du 08/01 à 240 L → écart enregistré en janvier
        demarrage(ce=D(2026, 11, 30), ck=600, cm=600)
        mv = {"SIM_01": [liv(D(2026, 12, 10))]}
        _, u = admin()
        with Sources({}, mv):
            r = CC.calculer_mois("2026-12", au=D(2027, 1, 5))
            x = r["lignes"][0]
            self.assertEqual((x["stock_fin_l"], x["certification"]["statut"], x["certification"]["conso_estimee_l"]), (380, cs.PERIODE_OUVERTE, 620))
            envoyer("2026-12", u, D(2027, 1, 6))
        with Sources({"SIM_01": [rel(D(2027, 1, 8), 240)]}, mv):
            CC.calculer_mois("2027-01", au=D(2027, 2, 5))
        j = J.objects.get(site_id="SIM_01", mois="2026-12")
        # bilan 30/11 → 08/01 : variation 760 L ; part de décembre (R5) 760 × 620 / 780 → SF*(31/12) = 395,9 L
        self.assertEqual((float(j.estimation_l), round(float(j.recalcule_l), 1), round(float(j.ecart_l), 1), j.releve_jour),
                         (380, 395.9, -15.9, D(2027, 1, 8)))
        # novembre aussi : CM (estimation de la clôture Excel) face au relevé CK du 30/11 → écart 0
        self.assertEqual(float(J.objects.get(mois="2026-11").ecart_l), 0)
        self.assertEqual(CC.journal_estimations()["lignes"], 2)


@override_settings(FUEL_FINANCE_DESTINATAIRES=[], FUEL_RELANCE_DESTINATAIRES=["fm@ex.sn"],
                   EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class RelancesTests(TestCase):
    def test_j_moins_3_j_plus_5_et_45_jours(self):
        demarrage("SIM_01")
        demarrage("SIM_02")
        src = Sources({"SIM_01": [rel(D(2026, 12, 20), 500)]}, {})
        with src, mock.patch.object(R, "_refuelings_planifies", return_value=set()):
            lg = R.liste_j_moins_3("2026-12", au=D(2026, 12, 28))
        self.assertEqual([x["site_id"] for x in lg], ["SIM_02"])           # SIM_01 a un relevé depuis J−15
        self.assertIsNone(lg[0]["dernier_releve"])                          # n.d., jamais inventé
        with src:
            CC.calculer_mois("2026-12", au=D(2027, 1, 5))
        res = R.liste_residuelle("2026-12")
        self.assertEqual([x["site_id"] for x in res], ["SIM_02"])
        # alerte 45 jours : une seule fois
        with src, mock.patch.object(R, "_refuelings_planifies", return_value=set()):
            out = R.tache_du_jour(au=D(2027, 1, 20))
        self.assertEqual(out["45j"]["statut"], "envoye")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIsNotNone(BilanTerrain.objects.get(site_id="SIM_02").alerte_45j_le)
        with src, mock.patch.object(R, "_refuelings_planifies", return_value=set()):
            self.assertNotIn("45j", R.tache_du_jour(au=D(2027, 1, 21)))
        self.assertTrue(R.excel("j+5", "2026-12", res).startswith(b"PK"))
        c, _ = admin()
        r = c.get("/api/fuel-tracking/chaine-comptable/relances/?mois=2026-12&etape=j%2B5")
        self.assertEqual((r.status_code, r.json()["sites"]), (200, 1))


@override_settings(FUEL_FINANCE_DESTINATAIRES=[], EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class PeriodeTests(TestCase):
    def test_types_t17_t18(self):
        self.assertEqual(PC.type_periode(D(2026, 11, 15), D(2026, 12, 31))[0], PC.ANALYSE)
        self.assertEqual(PC.type_periode(D(2026, 12, 1), D(2027, 1, 31)), (PC.MOIS_MULTIPLES, ["2026-12", "2027-01"]))
        self.assertEqual(PC.type_periode(D(2026, 12, 1), D(2026, 12, 31)), (PC.MOIS, ["2026-12"]))

    def test_t15_t16_analyse(self):
        # SIM_01 : borne 25/11 640 L ; gardiennage 18/12 570 L ; th 20 L/j → début 520 (CERTIFIÉ REPORTÉ 6 j), fin 530
        demarrage("SIM_01", ce=D(2026, 11, 25), ck=640, cm=540)
        demarrage("SIM_02", ce=D(2026, 12, 4), ck=300, cm=300, posterieur=True)
        with Sources({"SIM_01": [rel(D(2026, 12, 18), 570, cs.GARDIENNAGE)]}, {}):
            a = PC.analyse(D(2026, 12, 1), D(2026, 12, 20), au=D(2026, 12, 24))
        x = {l["site_id"]: l for l in a["lignes"]}
        self.assertEqual((x["SIM_01"]["debut"]["stock_l"], x["SIM_01"]["debut"]["libelle"], x["SIM_01"]["fin"]["stock_l"]),
                         (520, "CERTIFIÉ REPORTÉ (6 j)", 530))
        self.assertFalse(x["SIM_01"]["certifiable"] or x["SIM_01"]["exporte"])
        # C2 (28/12/2026) : 520 → 530 sans entrée = −10 L ; conso n.d. avec son motif, le stock relevé reste affiché
        self.assertEqual((x["SIM_01"]["conso_l"], x["SIM_01"]["conso_negative_l"]), (None, -10))
        self.assertIn("conso négative", x["SIM_01"]["motif"])
        # P1-12 (28/12/2026) : relevé de départ après D1 → le bilan part de ce relevé, à sa date ; P1-14 : fin estimée = rien de mesuré
        self.assertEqual((x["SIM_02"]["debut"]["jour"], x["SIM_02"]["debut"]["stock_l"], x["SIM_02"]["conso_estimee"], x["SIM_02"]["ecart_l"]),
                         ("2026-12-04", 300, True, None))
        self.assertEqual((a["compteurs"]["analyses"], a["compteurs"]["non_calculables"]), (1, 1))

    def test_t17_agregation_sans_recalcul(self):
        demarrage(ce=D(2026, 11, 25), ck=640, cm=540)
        g18, t02 = rel(D(2026, 12, 18), 570, cs.GARDIENNAGE), cs.Donnee(D(2027, 1, 2), cs.REFUELING, quantite_l=400, niveau_apres_l=640)
        mv = {"SIM_01": [liv(D(2026, 12, 5)), liv(D(2027, 1, 2)), liv(D(2027, 1, 15), 500)]}
        c, u = admin()
        with Sources({"SIM_01": [g18]}, mv):
            CC.calculer_mois("2026-12", au=D(2027, 1, 5))
            envoyer("2026-12", u, D(2027, 1, 6))
        with Sources({"SIM_01": [g18, t02, rel(D(2027, 1, 30), 520, cs.GARDIENNAGE)]}, mv):
            CC.calculer_mois("2027-01", au=D(2027, 2, 5))
        p = PC.periode(D(2026, 12, 1), D(2027, 1, 31))
        t = p["comptable"]["totaux"]
        self.assertEqual((t["stock_debut_l"], t["livraisons_l"], t["conso_declaree_l"], t["stock_fin_l"]), (540, 1300, 1340, 500))
        self.assertEqual(p["comptable"]["provisoires"], ["2027-01"])
        self.assertEqual(p["terrain"]["compteurs"]["certifies"] + p["terrain"]["compteurs"]["a_qualifier"], 2)
        kp = CC.aligner_lignes_finance({"estimation_conso_mois_l": {"valeur": 1}}, D(2026, 12, 1), D(2027, 1, 31))
        self.assertEqual((kp["estimation_conso_mois_l"]["valeur"], kp["estimation_conso_mois_l"]["chaine"]), (1340, "comptable"))
        self.assertIn("PROVISOIRE", kp["estimation_conso_mois_l"]["detail"]["source"])
        r = c.get("/api/fuel-tracking/chaine-comptable/periode/?debut=2026-12-01&fin=2027-01-31")
        self.assertEqual((r.status_code, r.json()["type"]), (200, PC.MOIS_MULTIPLES))


@override_settings(FUEL_FINANCE_DESTINATAIRES=[], FUEL_RELANCE_DESTINATAIRES=["fm@ex.sn"],
                   EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class CompteurUniqueEtVerificationTests(TestCase):
    def test_t21_statuts_par_site_et_commande(self):
        demarrage("SIM_01")
        demarrage("SIM_02", ck=2000, cm=2000)
        with Sources({"SIM_01": [rel(D(2026, 12, 31), 380)], "SIM_02": [rel(D(2026, 12, 31), 1000)]},
                     {"SIM_01": [liv(D(2026, 12, 10))]}):
            CC.calculer_mois("2026-12", au=D(2027, 1, 5))
        st = CT.statuts_par_site("2026-12")
        self.assertEqual((st["SIM_01"]["statut"], st["SIM_02"]["statut"]), (cs.CERTIFIE, cs.A_QUALIFIER))
        k = CT.compteurs("2026-12")
        self.assertEqual((k["sites"], k["sites_certifies"]), (2, 1))
        out = StringIO()
        with self.assertRaises(SystemExit) as e:   # T20 attend 215 457 L : KO sur ces données de test
            call_command("verifier_addendum_v121", "--mois", "2026-12", "--sans-enoc", stdout=out)
        self.assertEqual(e.exception.code, 1)
        txt = out.getvalue()
        for ref in ("T22", "T23", "T24", "T21 E6", "E3", "E7 § 12-4", "§ 3.4", "§ 6", "T17", "T18"):
            self.assertIn(ref, txt)
        self.assertIn("[OK  ] T22", txt)
        self.assertIn("[OK  ] T21 E6", txt)
        out = StringIO()
        call_command("verifier_addendum_v121", "--mois", "2026-12", "--sans-enoc", "--stock-novembre", "2600", stdout=out)
        self.assertIn("0 KO", out.getvalue())

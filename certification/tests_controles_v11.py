"""Dossier Améliorations v1.1 — contrôles C01, C03, C04, C08, C15, C16, C22 et C27 (CE-20, 21, 24, 27, 30)."""
from datetime import date
from decimal import Decimal as D

from billing.models import ContractSiteLink
from certification.models import CertificationResult
from certification.tests_cahier_v4 import Base, Efms

S = CertificationResult.Status
SPECIAL = dict(type_de_tarif="PGP", nb_jour_facturation=30, ancien_index_k1=D("0"), nouvel_index_k1=D("830"),
               ancien_index_k2=D("0"), nouvel_index_k2=D("170"), puissance_souscrite=D("17"),
               puissance_max_relevee=D("10"), valeur_cosinus_phi=D("0.9"), montant_hors_tva=D("300000"))


def ctrl(r, code):
    return next(c for c in r.controles if c["code"] == code)


class ControlesV11Tests(Base):
    def test_facture_conforme(self):
        ContractSiteLink.objects.create(numero_compte_contrat="C1", site=self.site, puissance_contractuelle=D("17"))
        r = self.certify(self.invoice(**SPECIAL))
        self.assertEqual({c["code"]: c["resultat"] for c in r.controles}, {
            "C01": "OK", "C03": "OK", "C04": "OK", "C08": "NON_EVALUABLE", "C15": "OK", "C16": "OK",
            "C22": "OK", "C27": "OK"})
        self.assertEqual(r.status, S.CERTIFIED_FMS)

    def test_c01_numero_en_double(self):
        self.invoice(n="F1", contrat="C9", **SPECIAL)
        r = self.certify(self.invoice(n="F1", contrat="C1", date_debut_periode=date(2026, 10, 2),
                                      date_fin_periode=date(2026, 10, 31), **SPECIAL))
        self.assertEqual(ctrl(r, "C01")["resultat"], "KO")

    def test_c03_champs_vides_et_absent_jamais_ok(self):
        r = self.certify(self.invoice(type_de_tarif="PGP"))
        c = ctrl(r, "C03")
        self.assertEqual(c["resultat"], "KO")
        self.assertIn("Pmax", c["manquants"])
        self.assertEqual(ctrl(r, "C15")["resultat"], "NON_EVALUABLE")
        self.assertEqual(ctrl(r, "C22")["resultat"], "NON_EVALUABLE")

    def test_c04_duree_hors_bornes_m06(self):
        r = self.certify(self.invoice(**{**SPECIAL, "date_debut_periode": date(2026, 9, 1),
                                         "date_fin_periode": date(2026, 11, 30)}))
        self.assertEqual((ctrl(r, "C04")["resultat"], ctrl(r, "C04")["jours"]), ("KO", 91))

    def test_c08_trou_de_47_jours_chiffre(self):
        self.invoice(n="F0", date_debut_periode=date(2026, 6, 18), date_fin_periode=date(2026, 7, 16), **SPECIAL)
        r = self.certify(self.invoice(**SPECIAL))          # début 02/09 : trou du 17/07 au 01/09 = 47 jours
        c = ctrl(r, "C08")
        self.assertEqual((c["resultat"], c["jours"]), ("KO", 47))
        self.assertEqual(c["montant_estime_ht"], 470000.0)  # 300 000 × 47 / 30
        self.assertIn("C08", r.observations)

    def test_c15_impossible_bloque_la_certification_m13(self):
        r = self.certify(self.invoice(conso="9000", **{**SPECIAL, "puissance_max_relevee": D("10")}),
                         Efms(D("9000"), D("9000")))   # 10 kW × 24 × 30 = 7 200 kWh < 9 000
        self.assertEqual((ctrl(r, "C15")["resultat"], ctrl(r, "C16")["resultat"]), ("KO", "KO"))
        self.assertEqual(r.status, S.NEEDS_REVIEW)

    def test_c16_facteur_de_charge_trop_faible(self):
        r = self.certify(self.invoice(conso="300", **SPECIAL), Efms(D("300"), D("300")))   # 300 / 7 200 = 4,2 %
        self.assertEqual(ctrl(r, "C16")["resultat"], "KO")
        self.assertEqual(r.status, S.CERTIFIED_FMS)        # signal seulement

    def test_c22_ps_differente_du_contrat_m02(self):
        ContractSiteLink.objects.create(numero_compte_contrat="C1", site=self.site, puissance_contractuelle=D("12"))
        r = self.certify(self.invoice(**SPECIAL))
        self.assertEqual(ctrl(r, "C22")["resultat"], "KO")

    def test_c27_sous_mesure_puis_persistante(self):
        r1 = self.certify(self.invoice(n="F0", date_debut_periode=date(2026, 8, 3), date_fin_periode=date(2026, 9, 1),
                                       **SPECIAL), Efms(D("800"), D("800")))
        self.assertEqual(ctrl(r1, "C27")["indicateur"], "METER_UNDER")      # 1 − 800 / 1 000 = +20 %
        r2 = self.certify(self.invoice(**SPECIAL), Efms(D("820"), D("820")))
        self.assertEqual(ctrl(r2, "C27")["indicateur"], "METER_UNDER_PERSISTENT")

    def test_c27_sans_mesure_grid_non_evaluable(self):
        vide = Efms()
        vide.grid = {"periode": None, "30j": None, "last_month_date": None}   # préchargé, sans donnée
        r = self.certify(self.invoice(**SPECIAL), vide)
        self.assertEqual(ctrl(r, "C27")["resultat"], "NON_EVALUABLE")


class SyntheseControlesTests(Base):
    def test_synthese_campagne(self):
        from certification.services.controles_synthese import synthese_controles
        ContractSiteLink.objects.create(numero_compte_contrat="C1", site=self.site, puissance_contractuelle=D("17"))
        self.certify(self.invoice(**SPECIAL))
        self.certify(self.invoice(n="F2", contrat="C2", type_de_tarif="PGP",
                                  date_debut_periode=date(2026, 10, 2), date_fin_periode=date(2026, 10, 31)))
        self.result(self.invoice(n="F3", contrat="C3", date_debut_periode=date(2026, 10, 3),
                                 date_fin_periode=date(2026, 10, 30)))  # jamais certifiée : sans contrôles
        s = synthese_controles(self.cert)
        self.assertEqual((s["nb_resultats"], s["nb_controles"], s["nb_non_controles"]), (3, 2, 1))
        self.assertEqual(s["nb_avec_anomalie"], 1)
        c03 = next(l for l in s["par_code"] if l["code"] == "C03")
        self.assertEqual((c03["ok"], c03["ko"]), (1, 1))
        self.assertTrue(all(a["numero_facture"] == "F2" for a in s["anomalies"]))
        self.assertFalse(s["anomalies_tronquees"])

    def test_endpoint(self):
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient
        client = APIClient()
        client.force_authenticate(get_user_model().objects.create_user(username="u", password="x"))
        resp = client.get(f"/api/certification/batches/{self.cert.id}/controles/")
        self.assertEqual(resp.status_code, 200, resp.content[:200])
        self.assertEqual(resp.json()["nb_resultats"], 0)

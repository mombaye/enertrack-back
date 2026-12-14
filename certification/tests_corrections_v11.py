"""Corrections du dossier Améliorations v1.1 appliquées le 14/12/2026 :
CE-03 (égalité de bornes), CE-12 (pertes transformateur retirées avant le recoupement FMS),
CE-17 (chaînage de tous les index, jamais décroissants), CE-29 (taux de couverture), HA-02 (assiettes)."""
from datetime import date
from decimal import Decimal

from django.test import SimpleTestCase

from billing import senelec_engine as eng
from billing.models import SonatelInvoice
from certification.models import CertificationResult
from certification.services.controles_synthese import synthese_controles
from certification.tasks import _conso_facturee_hors_pertes

from .tests_cahier_v4 import Base, Efms

S = CertificationResult.Status
PAID = SonatelInvoice.PaymentStatus.PAID


class CE03BornesTests(Base):
    def test_borne_egale_pas_doublon(self):
        # Fin de la précédente = début de celle-ci (relève du jour de bascule) : pas un chevauchement.
        self.invoice("F0", batch=self.old_batch(), payment_status=PAID,
                     date_debut_periode=date(2026, 8, 2), date_fin_periode=date(2026, 9, 2))
        self.assertEqual(self.certify(self.invoice()).status, S.CERTIFIED_FMS)

    def test_doublon_exact_detecte(self):
        self.invoice("F0", batch=self.old_batch(), payment_status=PAID)
        self.assertEqual(self.certify(self.invoice()).status, S.PERIODE_DEJA_FACTUREE)

    def test_chevauchement_de_18_jours_detecte(self):
        # Mutation M10 : 02/09–01/10 contre 15/09–14/10.
        self.invoice("F0", batch=self.old_batch(), payment_status=PAID,
                     date_debut_periode=date(2026, 9, 15), date_fin_periode=date(2026, 10, 14))
        self.assertEqual(self.certify(self.invoice()).status, S.PERIODE_DEJA_FACTUREE)


class CE17IndexTests(Base):
    def test_index_reactif_et_h1_chaines(self):
        self.invoice("F0", batch=self.old_batch(), date_debut_periode=date(2026, 8, 2),
                     date_fin_periode=date(2026, 9, 1), nouvel_index_reactif=Decimal("700"),
                     nouvel_index_h1=Decimal("9000"))
        r = self.certify(self.invoice(ancien_index_reactif=Decimal("650"), nouvel_index_reactif=Decimal("800"),
                                      ancien_index_h1=Decimal("9000"), nouvel_index_h1=Decimal("9720")))
        self.assertTrue(r.flag_index_incoherent)
        self.assertIn("Incohérence index réactif", r.observations)
        self.assertNotIn("index H1", r.observations)
        self.assertEqual(r.status, S.CERTIFIED_FMS)   # observation, jamais bloquant seul

    def test_index_decroissant(self):
        # Mutation M08 : nouvel index K1 873 939 → 860 000 < ancien 861 243.
        r = self.certify(self.invoice(ancien_index_k1=Decimal("861243"), nouvel_index_k1=Decimal("860000")))
        self.assertTrue(r.flag_index_incoherent)
        self.assertIn("Index K1 décroissant", r.observations)


class CE12PertesTests(Base):
    def _result(self, **kw):
        inv = self.invoice(conso=kw.pop("conso", "10638"), **kw)
        return self.result(inv, conso_facturee_periode=inv.conso_facturee, nb_jours_facturation=30,
                           conso_facturee_30j=inv.conso_facturee)

    def test_majoration_incluse_retiree(self):
        # 10 000 kWh relevés + 638 kWh de majoration = 10 638 facturés : le FMS se compare à 10 000.
        r = self._result(ancien_index_k1=Decimal("0"), nouvel_index_k1=Decimal("8300"),
                         ancien_index_k2=Decimal("0"), nouvel_index_k2=Decimal("1700"),
                         majoration_k1=Decimal("530"), majoration_k2=Decimal("108"))
        self.assertEqual(_conso_facturee_hors_pertes(r), (Decimal("10000"), Decimal("10000")))

    def test_majoration_non_prouvee_conso_inchangee(self):
        # La conso facturée ne contient pas la majoration : rien n'est retiré.
        r = self._result(conso="10000", ancien_index_k1=Decimal("0"), nouvel_index_k1=Decimal("8300"),
                         ancien_index_k2=Decimal("0"), nouvel_index_k2=Decimal("1700"),
                         majoration_k1=Decimal("530"), majoration_k2=Decimal("108"))
        self.assertEqual(_conso_facturee_hors_pertes(r)[0], Decimal("10000"))

    def test_sans_majoration_inchangee(self):
        r = self._result(conso="1000")
        self.assertEqual(_conso_facturee_hors_pertes(r)[0], Decimal("1000"))

    def test_ecart_fms_ajuste_certifie(self):
        # FMS = 10 000 : brut 6 % d'écart (hors 5 %), ajusté 0 % → certifié.
        inv = self.invoice(conso="10638", ancien_index_k1=Decimal("0"), nouvel_index_k1=Decimal("8300"),
                           ancien_index_k2=Decimal("0"), nouvel_index_k2=Decimal("1700"),
                           majoration_k1=Decimal("530"), majoration_k2=Decimal("108"))
        r = self.certify(inv, Efms(Decimal("10000"), Decimal("10000")))
        self.assertEqual(r.ratio_fms_periode, Decimal("1"))
        self.assertEqual(r.status, S.CERTIFIED_FMS)


class CE29CouvertureTests(Base):
    def test_taux_couverture_et_conformite(self):
        inv = self.invoice()
        self.result(inv, controles=[{"code": "C15", "resultat": "OK"}, {"code": "C16", "resultat": "KO"},
                                    {"code": "C22", "resultat": "NON_EVALUABLE"},
                                    {"code": "C27", "resultat": "NON_EVALUABLE"}])
        s = synthese_controles(self.cert)
        self.assertEqual(s["taux_couverture"], 0.5)
        self.assertEqual(s["taux_conformite"], 0.5)
        c22 = next(l for l in s["par_code"] if l["code"] == "C22")
        self.assertEqual(c22["taux_couverture"], 0.0)
        self.assertIsNone(c22["taux_conformite"])   # rien d'évaluable : non calculable, pas 0


class HA02AssietteTests(SimpleTestCase):
    def test_cosphi_et_tco_incluent_la_penalite(self):
        t = eng.TarifValeurs(k1=Decimal("140.74"), k2=Decimal("232.23"), k3=None, prime_fixe=Decimal("2868"))
        q = eng.Quantites(police="PGP", nb_jours=30, conso_k1=Decimal("1000"), conso_k2=Decimal("200"),
                          ps=Decimal("10"), pmax=Decimal("15"), cosphi=Decimal("0.72"))
        r = eng.calculer_htva(q, t, eng.DEFAULT_PARAMS)
        self.assertTrue(r.ok, r.erreur)
        self.assertGreater(r.penalite, 0)
        self.assertEqual(r.montant_nrj, r.montant_k1 + r.montant_k2 + r.prime_fixe + r.penalite)
        self.assertNotEqual(r.montant_cosphi, 0)
        self.assertEqual(r.montant_tco, Decimal(str(eng.DEFAULT_PARAMS["TCO_TAUX"])) * (r.montant_nrj + r.montant_cosphi))

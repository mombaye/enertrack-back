"""Dossier Améliorations v1.1 — CE-09 (écart de mesure borné des deux côtés) et CE-19 (seuil paramétrable)."""
from datetime import date
from decimal import Decimal

from billing.models import GridParameter
from certification.models import CertificationResult
from certification.tests_cahier_v4 import Base, Efms

S = CertificationResult.Status


class EcartMesureBorneTests(Base):
    def test_plus_30_et_moins_30_donnent_analyses(self):
        for fms in ("1300", "700"):
            r = self.certify(self.invoice(n=f"F{fms}", contrat=f"C{fms}"), Efms(Decimal(fms), Decimal(fms)))
            self.assertEqual(r.status, S.NEEDS_REVIEW, fms)
            self.assertFalse(r.flag_mesure_alert, fms)

    def test_dans_la_tolerance_certifie_des_deux_cotes(self):
        for fms in ("1040", "960"):
            r = self.certify(self.invoice(n=f"F{fms}", contrat=f"C{fms}"), Efms(Decimal(fms), Decimal(fms)))
            self.assertEqual(r.status, S.CERTIFIED_FMS, fms)

    def test_au_dela_de_50_pct_mesure_a_verifier(self):
        for fms in ("1600", "400"):
            r = self.certify(self.invoice(n=f"F{fms}", contrat=f"C{fms}"), Efms(Decimal(fms), Decimal(fms)))
            self.assertEqual(r.status, S.MESURE_A_VERIFIER, fms)
            self.assertTrue(r.flag_mesure_alert, fms)

    def test_seuil_certif_parametrable(self):
        GridParameter.objects.create(cle="SEUIL_CERTIF_MESURE", valeur="0.10", date_debut=date(2026, 1, 1))
        r = self.certify(self.invoice(), Efms(Decimal("1080"), Decimal("1080")))
        self.assertEqual(r.status, S.CERTIFIED_FMS)


class SeuilDerniereFactureTests(Base):
    def test_seuil_lu_dans_les_parametres(self):
        from certification.services.suivi import site_monitoring
        self.assertEqual(site_monitoring(self.cert)["seuil_jours_derniere_facture"], 60)
        GridParameter.objects.create(cle="JOURS_DERNIERE_FACTURE_ANCIENNE", valeur=45, date_debut=date(2026, 1, 1))
        self.assertEqual(site_monitoring(self.cert)["seuil_jours_derniere_facture"], 45)

"""Cahier des charges Certification GRID v4 : étapes 4-5-9-10, workflow Approuver / Rejeter, filtres, monitoring
des sites, indicateurs et export."""
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from billing.models import ContractSiteLink, ImportBatch, SonatelInvoice
from certification.models import CertificationBatch, CertificationResult, CertificationStatusHistory
from certification.tasks import _certify_result
from core.models import Site

S = CertificationResult.Status
SEPT = dict(date_debut_periode=date(2026, 9, 2), date_fin_periode=date(2026, 10, 1))


class Efms:
    """Valeurs Grid préchargées pour la période (pas de Snowflake)."""

    def __init__(self, grid_p=None, grid_30=None):
        self.grid = None if grid_p is None and grid_30 is None else {"periode": grid_p, "30j": grid_30,
                                                                      "last_month_date": None}

    def get_prefetched_entries(self, *a):
        return self.grid, {"periode": None, "30j": None}


def montant(coherent=True, var="1.2"):
    return mock.patch("certification.tasks.check_montant_coherence",
                      return_value=(Decimal("1000"), Decimal(var), coherent, None))


class Base(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="DKR_0500", name="Site 500")
        self.batch = ImportBatch.objects.create(source_filename="octobre.xlsx")
        self.cert = CertificationBatch.objects.create(import_batch=self.batch, echeance_year=2026, echeance_month=11,
                                                      status=CertificationBatch.Status.RUNNING)

    def invoice(self, n="F1", contrat="C1", batch=None, conso="1000", **kw):
        kw = {**SEPT, **kw}
        return SonatelInvoice.objects.create(batch=batch or self.batch, numero_compte_contrat=contrat,
                                             numero_facture=n, site=self.site, conso_facturee=Decimal(conso), **kw)

    def result(self, inv, status=S.PENDING_CERTIFICATION, **kw):
        return CertificationResult.objects.create(cert_batch=self.cert, invoice=inv, site=self.site, status=status, **kw)

    def certify(self, inv, efms=None, coherent=True):
        r = self.result(inv)
        with montant(coherent):
            _certify_result(CertificationResult.objects.select_related("invoice", "site").get(pk=r.pk),
                            efms or Efms(Decimal("1000"), Decimal("1000")))
        r.refresh_from_db()
        return r

    def old_batch(self, days=40):
        b = ImportBatch.objects.create(source_filename="septembre.xlsx")
        ImportBatch.objects.filter(pk=b.pk).update(imported_at=timezone.now() - timedelta(days=days))
        b.refresh_from_db()
        return b


class Etape9Tests(Base):
    def test_certifie_fms(self):
        r = self.certify(self.invoice())
        self.assertEqual(r.status, S.CERTIFIED_FMS)
        self.assertIsNotNone(r.date_statut)
        self.assertIsNotNone(r.date_cloture)
        h = CertificationStatusHistory.objects.get(result=r)
        self.assertEqual((h.from_status, h.to_status, h.source), (S.PENDING_CERTIFICATION, S.CERTIFIED_FMS, "AUTO"))

    def test_alerte_mesure_prioritaire_sur_le_seuil(self):
        # FMS = 2 × facturée : ratio 2,0 > 0,95 (certifiable) mais > 150 % → Mesure à vérifier, prioritaire.
        r = self.certify(self.invoice(), Efms(Decimal("2000"), Decimal("2000")))
        self.assertTrue(r.flag_mesure_alert)
        self.assertEqual(r.status, S.MESURE_A_VERIFIER)
        self.assertIsNone(r.certified_by_rule)

    def test_analyses_fms_si_mesure_hors_seuil(self):
        r = self.certify(self.invoice(), Efms(Decimal("800"), Decimal("800")))
        self.assertEqual(r.status, S.NEEDS_REVIEW)
        self.assertEqual(r.get_status_display(), "Analyses FMS à faire")

    def test_analyses_senelec_sans_mesure_fms(self):
        efms = Efms()
        efms.get_conso_periode = lambda *a: (None, "none")
        efms.get_conso_last_complete_month = lambda *a: (None, None)
        efms.get_conso_acm = lambda *a: (None, None)
        r = self.certify(self.invoice(), efms)
        self.assertFalse(r.fms_available)
        self.assertEqual(r.status, S.ANALYSES_SENELEC)


class Etape10Tests(Base):
    def test_certifie_mais_montant_incoherent(self):
        r = self.certify(self.invoice(), coherent=False)
        self.assertEqual(r.status, S.MONTANT_NON_COHERENT)
        self.assertIsNone(r.date_cloture)

    def test_montant_non_verifiable_reste_certifie(self):
        r = self.certify(self.invoice(), coherent=None)
        self.assertEqual(r.status, S.CERTIFIED_FMS)


class Etape4DoublonTests(Base):
    def test_periode_deja_facturee_payee(self):
        self.invoice("F0", batch=self.old_batch(), payment_status=SonatelInvoice.PaymentStatus.PAID,
                     date_debut_periode=date(2026, 9, 15), date_fin_periode=date(2026, 10, 14))
        r = self.certify(self.invoice())
        self.assertEqual(r.status, S.PERIODE_DEJA_FACTUREE)
        self.assertEqual(r.doublon_facture, "F0")
        self.assertIn("déjà facturée", r.observations)
        self.assertFalse(r.fms_available)   # traitement arrêté : pas de collecte FMS

    def test_periode_impayee(self):
        self.invoice("F0", batch=self.old_batch(), payment_status=SonatelInvoice.PaymentStatus.UNPAID)
        self.assertEqual(self.certify(self.invoice()).status, S.PERIODE_IMPAYEE)

    def test_periodes_successives_pas_doublon(self):
        # Constaté dans le fichier d'octobre : début = fin précédente + 1 jour.
        self.invoice("F0", batch=self.old_batch(), payment_status=SonatelInvoice.PaymentStatus.PAID,
                     date_debut_periode=date(2026, 8, 2), date_fin_periode=date(2026, 9, 1))
        self.assertEqual(self.certify(self.invoice()).status, S.CERTIFIED_FMS)

    def test_facture_annulee_ou_autre_contrat_ignoree(self):
        old = self.old_batch()
        self.invoice("F0", batch=old, payment_status=SonatelInvoice.PaymentStatus.CANCELLED)
        self.invoice("F9", contrat="C9", batch=old, payment_status=SonatelInvoice.PaymentStatus.PAID)
        self.assertEqual(self.certify(self.invoice()).status, S.CERTIFIED_FMS)

    def test_import_posterieur_ne_rend_pas_doublon(self):
        later = ImportBatch.objects.create(source_filename="decembre.xlsx")
        ImportBatch.objects.filter(pk=later.pk).update(imported_at=timezone.now() + timedelta(days=30))
        self.invoice("F5", batch=later, payment_status=SonatelInvoice.PaymentStatus.PAID)
        self.assertEqual(self.certify(self.invoice()).status, S.CERTIFIED_FMS)


class Etape5IndexTests(Base):
    def test_incoherence_index_observation_non_bloquante(self):
        self.invoice("F0", batch=self.old_batch(), date_debut_periode=date(2026, 8, 2), date_fin_periode=date(2026, 9, 1),
                     nouvel_index_k1=Decimal("19321"), nouvel_index_k2=Decimal("4984"))
        r = self.certify(self.invoice(ancien_index_k1=Decimal("19000"), nouvel_index_k1=Decimal("26835"),
                                      ancien_index_k2=Decimal("4984"), nouvel_index_k2=Decimal("6779")))
        self.assertTrue(r.flag_index_incoherent)
        self.assertIn("Incohérence index K1", r.observations)
        self.assertNotIn("K2", r.observations)
        self.assertEqual(r.status, S.CERTIFIED_FMS)

    def test_index_continus_et_facture_estimee(self):
        self.invoice("F0", batch=self.old_batch(), date_debut_periode=date(2026, 8, 2), date_fin_periode=date(2026, 9, 1),
                     nouvel_index_k1=Decimal("500"))
        r = self.certify(self.invoice(ancien_index_k1=Decimal("500"), nouvel_index_k1=Decimal("500")))
        self.assertFalse(r.flag_index_incoherent)
        self.assertTrue(r.flag_facture_estimee)
        self.assertIn("estimée", r.observations)


class ApiBase(Base):
    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_user(username="val", password="x")
        self.client = APIClient()
        self.client.force_authenticate(self.user)


class DecisionTests(ApiBase):
    def decide(self, r, d, comment=None):
        return self.client.post(f"/api/certification/results/{r.id}/decision/", {"decision": d, "comment": comment},
                                format="json")

    def test_transitions(self):
        cases = [(S.MESURE_A_VERIFIER, "APPROVE", S.CERTIFIED_FMS), (S.NEEDS_REVIEW, "APPROVE", S.CERTIFIED_FMS),
                 (S.ANALYSES_SENELEC, "APPROVE", S.CERTIFIED_SENELEC),
                 (S.MONTANT_NON_COHERENT, "APPROVE", S.CERTIFIED_WITH_GAP), (S.NEEDS_REVIEW, "REJECT", S.REJECTED)]
        for i, (before, d, after) in enumerate(cases):
            r = self.result(self.invoice(f"D{i}", contrat=f"CD{i}"), status=before)
            resp = self.decide(r, d, "vérifié sur la facture papier")
            self.assertEqual(resp.status_code, 200, resp.content)
            self.assertEqual(resp.json()["status"], after)
            r.refresh_from_db()
            self.assertEqual(r.status_avant_decision, before)
            self.assertEqual(r.decision_validation, "APPROVED" if d == "APPROVE" else "REJECTED")
            self.assertEqual(r.decision_by, self.user)
            self.assertIsNotNone(r.date_decision)
            self.assertIsNotNone(r.date_cloture)
            h = r.history.get()
            self.assertEqual((h.from_status, h.to_status, h.source), (before, after, "DECISION"))
        self.cert.refresh_from_db()
        self.assertEqual((self.cert.certified_fms, self.cert.certified_senelec, self.cert.certified_with_gap,
                          self.cert.rejected), (2, 1, 1, 1))

    def test_irreversible_et_statuts_non_decidables(self):
        r = self.result(self.invoice(), status=S.NEEDS_REVIEW)
        self.assertEqual(self.decide(r, "APPROVE").status_code, 200)
        self.assertEqual(self.decide(r, "REJECT").status_code, 409)
        r2 = self.result(self.invoice("F2", contrat="C2"), status=S.CERTIFIED_FMS)
        self.assertEqual(self.decide(r2, "REJECT").status_code, 409)
        self.assertEqual(self.decide(r2, "PEUT-ETRE").status_code, 409)

    def test_historique(self):
        r = self.result(self.invoice(), status=S.MESURE_A_VERIFIER)
        self.decide(r, "REJECT", "index faux")
        data = self.client.get(f"/api/certification/results/{r.id}/history/").json()
        self.assertEqual(data[-1]["to_status"], S.REJECTED)
        self.assertEqual(data[-1]["changed_by"], "val")
        self.assertEqual(data[-1]["comment"], "index faux")


class FiltresTests(ApiBase):
    def setUp(self):
        super().setUp()
        rows = [("A", S.CERTIFIED_FMS, None, "2.0", False), ("B", S.NEEDS_REVIEW, None, "12.0", False),
                ("C", S.MESURE_A_VERIFIER, None, "-30.0", True), ("D", S.PERIODE_IMPAYEE, None, None, False),
                ("E", S.REJECTED, "REJECTED", "8.0", False)]
        for n, st, dec, var, flag in rows:
            self.result(self.invoice(n, contrat=f"C{n}"), status=st, decision_validation=dec,
                        variation_montant_pct=Decimal(var) if var else None, flag_mesure_alert=flag)

    def ids(self, **p):
        data = self.client.get("/api/certification/results/", {"cert_batch": self.cert.id, **p}).json()
        return sorted(r["numero_facture"] for r in data["results"])

    def test_filtres(self):
        self.assertEqual(self.ids(category="ANOMALIE"), ["B"])
        self.assertEqual(self.ids(category="REJET"), ["D", "E"])
        self.assertEqual(self.ids(status="CERTIFIED_FMS,MESURE_A_VERIFIER"), ["A", "C"])
        self.assertEqual(self.ids(decision="PENDING"), ["B", "C"])
        self.assertEqual(self.ids(decision="REJECTED"), ["E"])
        self.assertEqual(self.ids(variation_min=10), ["B", "C"])   # |variation|, facture sans montant exclue
        self.assertEqual(self.ids(flag_mesure_alert="true"), ["C"])
        self.assertEqual(self.ids(site_q="site 5"), ["A", "B", "C", "D", "E"])
        self.assertEqual(self.ids(site_q="KLK"), [])


class MonitoringTests(ApiBase):
    def test_sites_sans_facture_et_derniere_facture(self):
        other = Site.objects.create(site_id="THS_0600", name="Sans facture")
        Site.objects.create(site_id="ZIG_0700", name="Hors référentiel")   # aucun contrat : non monitoré
        ContractSiteLink.objects.create(numero_compte_contrat="C1", site=self.site)
        ContractSiteLink.objects.create(numero_compte_contrat="C6", site=other)
        SonatelInvoice.objects.create(batch=self.old_batch(200), numero_compte_contrat="C6", numero_facture="OLD",
                                      site=other, date_debut_periode=date(2026, 7, 1), date_fin_periode=date(2026, 7, 31))
        self.result(self.invoice(), status=S.CERTIFIED_FMS)
        d = self.client.get(f"/api/certification/batches/{self.cert.id}/sites/").json()
        self.assertEqual((d["nb_sites_monitores"], d["nb_sites_avec_facture"], d["nb_sites_sans_facture"]), (2, 1, 1))
        row = d["sites"][0]
        self.assertEqual(row["site_id"], "THS_0600")
        self.assertFalse(row["has_facture_echeance"])
        self.assertEqual(row["last_invoice_date"], "2026-07-31")
        self.assertEqual(row["jours_depuis_derniere"], (date(2026, 11, 1) - date(2026, 7, 31)).days)
        self.assertTrue(row["alerte_derniere_ancienne"])
        only = self.client.get(f"/api/certification/batches/{self.cert.id}/sites/", {"only_missing": "1"}).json()
        self.assertEqual([s["site_id"] for s in only["sites"]], ["THS_0600"])


class KpiExportTests(ApiBase):
    def test_kpis(self):
        for n, st in [("A", S.CERTIFIED_FMS), ("B", S.CERTIFIED_FMS), ("C", S.NEEDS_REVIEW), ("D", S.UNKNOWN_CONTRACT)]:
            self.result(self.invoice(n, contrat=f"C{n}"), status=st)
        k = self.client.get(f"/api/certification/batches/{self.cert.id}/kpis/").json()
        self.assertEqual(k["taux_certification_auto"], 50.0)
        self.assertEqual(k["taux_anomalie"], 25.0)
        self.assertEqual(k["taux_rejet_auto"], 25.0)
        self.assertIsNone(k["delai_validation_j"])      # aucune décision : absent, pas 0
        self.assertIsNone(k["ecart_montant_moyen_pct"])

    def test_export_nommage_et_colonnes(self):
        self.result(self.invoice(), status=S.MESURE_A_VERIFIER, flag_mesure_alert=True, ratio_fms_periode=Decimal("2"))
        resp = self.client.get("/api/certification/results/export/",
                               {"cert_batch": self.cert.id, "status": "MESURE_A_VERIFIER", "fmt": "csv"})
        self.assertEqual(resp.status_code, 200)
        self.assertRegex(resp["Content-Disposition"],
                         r'CERTIFICATION_GRID_11_2026_MESURE_A_VERIFIER_\d{8}_\d{6}\.csv')
        lines = resp.content.decode("utf-8-sig").splitlines()
        head = lines[0].split(";")
        for col in ("ratio_fms", "ratio_histo", "flag_mesure_alert", "last_invoice_date", "statut_courant"):
            self.assertIn(col, head)
        row = dict(zip(head, lines[1].split(";")))
        self.assertEqual((row["facture_id"], row["flag_mesure_alert"], row["statut_courant"]),
                         ("F1", "OUI", "Mesure à vérifier"))
        self.assertEqual(row["last_invoice_date"], "2026-10-01")
        x = self.client.get("/api/certification/results/export/", {"cert_batch": self.cert.id})
        self.assertRegex(x["Content-Disposition"], r"CERTIFICATION_GRID_11_2026_TOUS_\d{8}_\d{6}\.xlsx")
        self.assertTrue(x.content.startswith(b"PK"))


class RelanceContratInconnuTests(Base):
    def test_contrat_corrige_relance(self):
        from certification.tasks import resume_certification_batch

        inv = SonatelInvoice.objects.create(batch=self.batch, numero_compte_contrat="C77", numero_facture="F77", **SEPT)
        r = CertificationResult.objects.create(cert_batch=self.cert, invoice=inv, status=S.UNKNOWN_CONTRACT)
        CertificationBatch.objects.filter(pk=self.cert.pk).update(status=CertificationBatch.Status.FAILED)
        from pilotage_grid.models import PgSite

        # Référentiel corrigé dans Pilotage Grid (sans signal de rattachement automatique) : la reprise le prend.
        PgSite.objects.create(site_key="DKR_0500", contrat=77, region="DAKAR", tarif="DGP", tension="BT", porteur="AKTIVCO")
        SonatelInvoice.objects.filter(pk=inv.pk).update(numero_compte_contrat="77")
        with mock.patch("certification.tasks._prefetch_and_dispatch") as disp:
            out = resume_certification_batch(self.cert.id)
        self.assertEqual(out["resumed"], 1)
        self.assertEqual(disp.call_args[0][1], [r.id])
        r.refresh_from_db()
        self.assertEqual((r.status, r.site_id), (S.PENDING_CERTIFICATION, self.site.id))
        self.assertEqual(r.history.get().source, "RELANCE")


class CorrectionAutoReferentielTests(Base):
    def test_lien_contrat_cree_historise_la_relance(self):
        inv = SonatelInvoice.objects.create(batch=self.batch, numero_compte_contrat="C88", numero_facture="F88", **SEPT)
        r = CertificationResult.objects.create(cert_batch=self.cert, invoice=inv, status=S.UNKNOWN_CONTRACT)
        with self.captureOnCommitCallbacks(execute=False):
            ContractSiteLink.objects.create(numero_compte_contrat="C88", site=self.site)
        r.refresh_from_db()
        self.assertEqual(r.status, S.PENDING_CERTIFICATION)
        h = r.history.get()
        self.assertEqual((h.from_status, h.source), (S.UNKNOWN_CONTRACT, "RELANCE"))

"""14/12/2026 — audit GRID : authentification, imports bloqués, progression, paramètres invalides, contenu incohérent."""
import base64
import io
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

import pandas as pd
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from billing import tasks as BT
from billing.models import ContractSiteLink, ImportBatch, ImportIssue, TariffRate
from core.models import Site

TS = ImportBatch.TaskStatus


class AuditGridTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(username="u", email="u@x.sn", password="x", role="admin")
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        self.anon = APIClient()

    # 1 — invoices : plus d'accès anonyme
    def test_invoices_exige_une_connexion(self):
        for url in ("/api/invoices/", "/api/invoices/import-status/abc/"):
            self.assertIn(self.anon.get(url).status_code, (401, 403), url)
        for url in ("/api/invoices/import/", "/api/invoices/import_async/"):
            self.assertIn(self.anon.post(url, {}).status_code, (401, 403), url)

    # 2 — santé eFMS : aucun identifiant de connexion
    def test_sante_efms_sans_identifiants(self):
        with mock.patch("certification.views.EfmsService") as E:
            E.return_value.check_connection.return_value = True
            E.return_value.sf.account = "compte-secret"
            r = self.api.get("/api/certification/efms-health/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(set(r.json()), {"efms_reachable", "checked_at"})
        self.assertNotIn("compte-secret", r.content.decode())

    # 3 — watchdog des imports
    def test_watchdog_import_bloque(self):
        vieux = ImportBatch.objects.create(source_filename="a.xlsx", task_status=TS.RUNNING)
        ImportBatch.objects.filter(pk=vieux.pk).update(task_updated_at=timezone.now() - timedelta(hours=3))
        vivant = ImportBatch.objects.create(source_filename="b.xlsx", task_status=TS.RUNNING)
        ImportBatch.objects.filter(pk=vivant.pk).update(task_updated_at=timezone.now() - timedelta(hours=3))
        cache.set(BT.progress_key(vivant.pk), {"task_updated_at": timezone.now().isoformat()})   # progression récente
        fini = ImportBatch.objects.create(source_filename="c.xlsx", task_status=TS.SUCCESS)
        out = BT.watchdog_stalled_imports()
        self.assertEqual(out["echoues"], [vieux.pk])
        vieux.refresh_from_db()
        self.assertEqual(vieux.task_status, TS.FAILURE)
        self.assertIn("réimportez", vieux.task_message)
        for b, st in ((vivant, TS.RUNNING), (fini, TS.SUCCESS)):
            b.refresh_from_db()
            self.assertEqual(b.task_status, st)

    # 4 — progression visible avant le commit
    def test_progression_lue_dans_le_cache(self):
        b = ImportBatch.objects.create(source_filename="a.xlsx", task_status=TS.RUNNING, task_progress=5)
        cache.set(BT.progress_key(b.pk), {"task_progress": 47, "task_message": "Traitement… 470/1000",
                                          "task_meta": {"rows_processed": 470}, "task_updated_at": timezone.now().isoformat()})
        d = self.api.get(f"/api/sonatel-billing/batches/{b.pk}/task-status/").json()
        self.assertEqual((d["task_progress"], d["task_meta"]["rows_processed"]), (47, 470))
        ImportBatch.objects.filter(pk=b.pk).update(task_status=TS.SUCCESS, task_progress=100)
        d = self.api.get(f"/api/sonatel-billing/batches/{b.pk}/task-status/").json()
        self.assertEqual(d["task_progress"], 100)                   # terminé : la base fait foi

    # 5 — import asynchrone de l'ancien écran
    def test_import_factures_lignes_incompletes_ignorees(self):
        from invoices.models import Facture
        from invoices.tasks import import_factures_task

        Site.objects.create(site_id="DKR_0001", name="S1")
        df = pd.DataFrame([
            {"SITE": "S1", "FACTURE": "F1", "N° POLICE": "P1", "N°COMPTE CONTRAT": "C1", "DATE FACTURE": "2026-11-01", "MONTANT HT": 1000},
            {"SITE": "S1", "FACTURE": "F2", "N° POLICE": "P2", "N°COMPTE CONTRAT": "C2", "DATE FACTURE": None, "MONTANT HT": 1000},
            {"SITE": "Inconnu", "FACTURE": "F3", "N° POLICE": "P3", "N°COMPTE CONTRAT": "C3", "DATE FACTURE": "2026-11-01", "MONTANT HT": 1000},
        ])
        buf = io.BytesIO()
        df.to_excel(buf, index=False)
        out = import_factures_task(base64.b64encode(buf.getvalue()).decode("ascii"))
        self.assertEqual(out["skipped"], 2)
        self.assertEqual(list(Facture.objects.values_list("facture_number", flat=True)), ["F1"])
        out = import_factures_task(base64.b64encode(buf.getvalue()).decode("ascii"))   # 2e passage : mise à jour
        self.assertIn("1 modifiées", out["message"])
        buf2 = io.BytesIO()
        pd.DataFrame([{"SITE": "Inconnu", "FACTURE": "F9", "DATE FACTURE": None, "MONTANT HT": None}]).to_excel(buf2, index=False)
        self.assertEqual(import_factures_task(base64.b64encode(buf2.getvalue()).decode("ascii"))["skipped"], 1)

    # 6 — relance de certification
    def test_relance_certification_pendant_attente_refusee_et_launched_at(self):
        from certification.models import CertificationBatch

        from billing.models import SonatelInvoice

        ib = ImportBatch.objects.create(source_filename="a.xlsx", task_status=TS.SUCCESS)
        SonatelInvoice.objects.create(batch=ib, numero_compte_contrat="C1", numero_facture="F1",
                                      date_debut_periode=date(2026, 10, 1), date_fin_periode=date(2026, 10, 31))
        cb = CertificationBatch.objects.create(import_batch=ib, echeance_year=2026, echeance_month=11,
                                               status=CertificationBatch.Status.PENDING)
        body = {"import_batch_id": ib.pk, "echeance_year": 2026, "echeance_month": 11}
        with mock.patch("enertrack_backend.task_dispatch.enqueue") as enq:
            r = self.api.post("/api/certification/batches/launch/", body, format="json")
            self.assertEqual(r.status_code, 409, r.content)
            enq.assert_not_called()
            ancien = timezone.now() - timedelta(hours=3)
            CertificationBatch.objects.filter(pk=cb.pk).update(launched_at=ancien)
            enq.return_value.id = "t"
            r = self.api.post("/api/certification/batches/launch/", body, format="json")
        self.assertNotEqual(r.status_code, 409, r.content)
        cb.refresh_from_db()
        self.assertGreater(cb.launched_at, ancien + timedelta(hours=2))

    # 8 — tarif incomplet → 422
    def test_calcul_tarif_incomplet_422(self):
        site = Site.objects.create(site_id="DKR_0002", name="S2", billing_typology="PGP")
        ContractSiteLink.objects.create(numero_compte_contrat="123456", site=site)
        TariffRate.objects.create(category="PGP", energie_k1=Decimal("140"), energie_k2=None, prime_fixe=Decimal("10"),
                                  date_debut=date(2000, 1, 1), date_fin=date(9999, 12, 31))
        r = self.api.post("/api/sonatel-billing/compute/",
                          {"contract": "123456", "date": "2026-11-15", "k1": "100", "k2": "50"}, format="json")
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(r.json()["champs_manquants"], ["energie_k2"])

    # 9 — pilotage : contenu incohérent → DatasetError (400)
    def test_pilotage_contenu_incoherent(self):
        from pilotage_grid.services import store as S

        with mock.patch("pilotage_grid.services.tables.rebuild_sites", side_effect=IndexError("list index out of range")):
            with self.assertRaises(S.DatasetError):
                S._sync_tables("sites")

    # 10 — liste des jeux sans charger le JSON
    def test_liste_des_jeux(self):
        r = self.api.get("/api/pilotage-grid/datasets/")
        self.assertEqual(r.status_code, 200, r.content)

    # 12 — issues paginées sur demande, avec compteurs
    def test_issues_paginees(self):
        b = ImportBatch.objects.create(source_filename="a.xlsx", task_status=TS.SUCCESS)
        for i in range(5):
            ImportIssue.objects.create(batch=b, row_number=i + 2, severity="WARN" if i else "ERROR", message="x")
        d = self.api.get(f"/api/sonatel-billing/batches/{b.pk}/issues/?page=1&page_size=2").json()
        self.assertEqual((d["count"], len(d["results"])), (5, 2))
        self.assertEqual(d["counts"], {"ERROR": 1, "WARN": 4, "INFO": 0})
        self.assertEqual(len(self.api.get(f"/api/sonatel-billing/batches/{b.pk}/issues/").json()), 5)   # inchangé

    # 13 — traçabilité de l'import
    def test_import_trace_l_utilisateur(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        with mock.patch("billing.views._enqueue_or_fail", return_value=(mock.Mock(id="t"), None)), \
                mock.patch("django.core.files.storage.default_storage.save"):
            r = self.api.post("/api/sonatel-billing/batches/import/",
                              {"file": SimpleUploadedFile("f.xlsx", b"x"), "echeance": "2026-11-01"}, format="multipart")
        self.assertEqual(r.status_code, 202, r.content)
        self.assertEqual(ImportBatch.objects.get(pk=r.json()["batch"]["id"]).imported_by, self.user)

    # 14 — paramètres invalides → 400
    def test_parametres_invalides_400(self):
        for url in ("/api/sonatel-billing/contract-months/?year=abc", "/api/sonatel-billing/monthly/?month=x",
                    "/api/certification/batches/?year=abc", "/api/estimation/batches/?year=abc",
                    "/api/estimation/results/?month=x", "/api/certification/results/?date_from=12/2026",
                    "/api/certification/results/?cert_batch=abc"):
            self.assertEqual(self.api.get(url).status_code, 400, url)

    def test_comparaison_estimation_sans_site_comparable(self):
        from estimation.models import EstimationBatch

        EstimationBatch.objects.create(year=2026, month=11, status="DONE")
        r = self.api.get("/api/estimation/compare/?year=2026&month=11")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIsNone(r.json()["score"]["match_pct"])

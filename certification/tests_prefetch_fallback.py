"""Calcul d'une facture : pas de requête Snowflake de repli quand le préchargement a déjà répondu pour sa période."""
from datetime import date
from decimal import Decimal
from unittest import mock

from django.test import TestCase

from billing.models import ImportBatch, SonatelInvoice
from certification.models import CertificationBatch, CertificationResult
from certification.tasks import certify_single_invoice
from core.models import Site

EMPTY_GRID = {"periode": None, "30j": None, "last_month_date": None}
EMPTY_ACM = {"periode": None, "30j": None}


class FakeEfms:
    """Préchargement simulé ; chaque requête de repli est comptée."""

    entries = (None, None)

    def __init__(self, cert_batch=None):
        self.calls = []
        FakeEfms.last = self

    def get_prefetched_entries(self, *a):
        return FakeEfms.entries

    def get_conso_periode(self, *a):
        self.calls.append("grid_periode")
        return None, "none"

    def get_conso_last_complete_month(self, *a):
        self.calls.append("grid_last_month")
        return None, None

    def get_conso_acm(self, *a):
        self.calls.append("acm")
        return None, None


class PrefetchFallbackTests(TestCase):
    def setUp(self):
        site = Site.objects.create(site_id="DKR_0101", name="S")
        batch = ImportBatch.objects.create(source_filename="octobre.xlsx")
        inv = SonatelInvoice.objects.create(
            batch=batch, numero_compte_contrat="C1", numero_facture="F1", site=site,
            date_debut_periode=date(2026, 9, 1), date_fin_periode=date(2026, 9, 30), conso_facturee=Decimal("900"),
        )
        cert = CertificationBatch.objects.create(import_batch=batch, status=CertificationBatch.Status.RUNNING)
        self.result = CertificationResult.objects.create(
            cert_batch=cert, invoice=inv, site=site, status=CertificationResult.Status.PENDING_CERTIFICATION)

    def _run(self, entries):
        FakeEfms.entries = entries
        with mock.patch("certification.tasks.EfmsService", FakeEfms):
            certify_single_invoice(self.result.id)
        self.result.refresh_from_db()
        return FakeEfms.last.calls

    def test_prefetched_but_empty_does_not_requery(self):
        calls = self._run((EMPTY_GRID, EMPTY_ACM))
        self.assertEqual(calls, [])
        self.assertFalse(self.result.fms_available)
        self.assertNotEqual(self.result.status, CertificationResult.Status.PENDING_CERTIFICATION)

    def test_missing_from_cache_still_falls_back(self):
        calls = self._run((None, None))
        self.assertEqual(calls, ["grid_periode", "grid_last_month", "acm"])

    def test_prefetched_values_are_used(self):
        calls = self._run(({"periode": Decimal("880"), "30j": Decimal("880"), "last_month_date": None},
                           {"periode": Decimal("870"), "30j": Decimal("870")}))
        self.assertEqual(calls, [])
        self.assertEqual(self.result.conso_fms_periode, Decimal("880"))
        self.assertEqual(self.result.estim_conso_acm_periode, Decimal("870"))


class ResumeCampaignTests(TestCase):
    """Reprise d'une campagne arrêtée : rien n'est supprimé, seules les factures en attente sont relancées."""

    def setUp(self):
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient

        self.client = APIClient()
        self.client.force_authenticate(get_user_model().objects.create_user(username="r", password="x"))
        site = Site.objects.create(site_id="DKR_0202", name="S")
        batch = ImportBatch.objects.create(source_filename="octobre.xlsx")
        self.cert = CertificationBatch.objects.create(import_batch=batch, status=CertificationBatch.Status.FAILED)
        S = CertificationResult.Status
        self.ids = {}
        for n, st, s in [("F1", S.CERTIFIED_FMS, site), ("F2", S.PENDING_CERTIFICATION, site),
                         ("F3", S.PENDING_CERTIFICATION, site), ("F4", S.UNKNOWN_CONTRACT, None)]:
            inv = SonatelInvoice.objects.create(batch=batch, numero_compte_contrat=f"C{n}", numero_facture=n, site=s,
                                                date_debut_periode=date(2026, 9, 1), date_fin_periode=date(2026, 9, 30))
            self.ids[n] = CertificationResult.objects.create(cert_batch=self.cert, invoice=inv, site=s, status=st).id

    def _resume(self):
        with mock.patch("enertrack_backend.task_dispatch.consumed_queues", return_value={"celery", "interactive"}), \
             mock.patch("certification.tasks.resume_certification_batch.apply_async") as aa:
            aa.return_value = mock.Mock(id="t1")
            return self.client.post(f"/api/certification/batches/{self.cert.id}/resume/"), aa

    def test_endpoint_queues_resume_and_keeps_everything(self):
        resp, aa = self._resume()
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.json()["pending"], 2)
        aa.assert_called_once()
        self.assertEqual(CertificationResult.objects.filter(cert_batch=self.cert).count(), 4)

    def test_refused_while_really_running(self):
        CertificationBatch.objects.filter(pk=self.cert.id).update(status=CertificationBatch.Status.RUNNING)
        resp, aa = self._resume()
        self.assertEqual(resp.status_code, 409)
        aa.assert_not_called()

    def test_task_dispatches_only_pending(self):
        from certification.tasks import resume_certification_batch

        with mock.patch("certification.tasks._prefetch_and_dispatch") as disp:
            out = resume_certification_batch(self.cert.id)
        self.assertEqual(out["resumed"], 2)
        self.assertEqual(sorted(disp.call_args[0][1]), sorted([self.ids["F2"], self.ids["F3"]]))
        self.cert.refresh_from_db()
        self.assertEqual(self.cert.status, CertificationBatch.Status.RUNNING)
        self.assertEqual(self.cert.certified_fms, 1)
        self.assertEqual(self.cert.unknown_contract, 1)
        self.assertEqual(CertificationResult.objects.filter(cert_batch=self.cert).count(), 4)

    def test_nothing_pending_marks_done(self):
        from certification.tasks import resume_certification_batch

        CertificationResult.objects.filter(cert_batch=self.cert, status=CertificationResult.Status.PENDING_CERTIFICATION) \
            .update(status=CertificationResult.Status.FMS_UNAVAILABLE)
        with mock.patch("certification.tasks._prefetch_and_dispatch") as disp:
            resume_certification_batch(self.cert.id)
        disp.assert_not_called()
        self.cert.refresh_from_db()
        self.assertEqual(self.cert.status, CertificationBatch.Status.DONE)
        self.assertEqual(self.cert.fms_unavailable, 2)


class LaunchSequentialTests(TestCase):
    """Lancement d'une campagne : préchargement puis calcul de TOUTES les factures dans la même tâche (02/12/2026 :
    1 808 factures restées à 26 / 1 808 derrière les synchros de la file « celery »). La campagne se termine toujours."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.site = Site.objects.create(site_id="DKR_0303", name="S")
        self.batch = ImportBatch.objects.create(source_filename="octobre.xlsx")
        for n in range(3):
            SonatelInvoice.objects.create(batch=self.batch, numero_compte_contrat=f"C{n}", numero_facture=f"F{n}", site=self.site,
                                          date_debut_periode=date(2026, 9, 1), date_fin_periode=date(2026, 9, 30),
                                          conso_facturee=Decimal("900"))
        SonatelInvoice.objects.create(batch=self.batch, numero_compte_contrat="INCONNU", numero_facture="FX",
                                      date_debut_periode=date(2026, 9, 1), date_fin_periode=date(2026, 9, 30))
        self.cert = CertificationBatch.objects.create(import_batch=self.batch)

    def _service(self, fail_prefetch=False):
        from certification.services.efms import EfmsConnectionError
        from certification.services.snowflake_efms import SnowflakeEfmsService as Real

        class Svc(Real):
            calls = []

            def __init__(self, cert_batch=None):
                self.cert_batch = cert_batch

            def prefetch_pairs(self, groups):
                if fail_prefetch:
                    raise EfmsConnectionError("Snowflake injoignable")
                entry = {self._cache_entry_key(s, d1, d2): {"periode": Decimal("900"), "30j": Decimal("900"),
                                                            "last_month_date": None}
                         for sites, d1, d2 in groups for s in sites}
                return {}, entry

            def get_conso_periode(self, *a):
                Svc.calls.append("repli")
                return None, "none"

        return Svc

    def _launch(self, svc, boom=None):
        from certification.tasks import _certify_result, launch_certification_batch

        def certify(result, efms):
            if boom and result.invoice.numero_facture == boom:
                raise RuntimeError("erreur sur une facture")
            return _certify_result(result, efms)

        with mock.patch("certification.tasks.EfmsService", svc), mock.patch("certification.tasks._certify_result", certify), \
                mock.patch("certification.tasks.check_montant_coherence", return_value=(None, None, None, None)):
            try:
                launch_certification_batch(self.cert.id)
            except Exception:
                pass
        self.cert.refresh_from_db()
        return {r.invoice.numero_facture: r.status for r in CertificationResult.objects.filter(cert_batch=self.cert)
                .select_related("invoice")}

    def test_toutes_les_factures_calculees_et_campagne_terminee(self):
        svc = self._service()
        st = self._launch(svc)
        P = CertificationResult.Status.PENDING_CERTIFICATION
        self.assertEqual(st["FX"], CertificationResult.Status.UNKNOWN_CONTRACT)
        self.assertTrue(all(st[f] != P for f in ("F0", "F1", "F2")))
        self.assertEqual(self.cert.status, CertificationBatch.Status.DONE)
        self.assertIsNotNone(self.cert.finished_at)
        self.assertEqual(self.cert.total, 4)
        self.assertEqual(svc.calls, [])                       # valeurs préchargées : aucune requête de repli

    def test_facture_en_erreur_reste_en_attente_sans_bloquer_les_autres(self):
        st = self._launch(self._service(), boom="F1")
        self.assertEqual(st["F1"], CertificationResult.Status.PENDING_CERTIFICATION)
        self.assertNotEqual(st["F0"], CertificationResult.Status.PENDING_CERTIFICATION)
        self.assertNotEqual(st["F2"], CertificationResult.Status.PENDING_CERTIFICATION)
        self.assertEqual(self.cert.status, CertificationBatch.Status.DONE)   # « Reprendre le calcul » proposera F1

    def test_snowflake_injoignable_campagne_en_echec_reprise_possible(self):
        st = self._launch(self._service(fail_prefetch=True))
        self.assertEqual(self.cert.status, CertificationBatch.Status.FAILED)
        self.assertEqual(sorted(s for f, s in st.items() if f != "FX"), [CertificationResult.Status.PENDING_CERTIFICATION] * 3)


class ChunkedCampaignTests(LaunchSequentialTests):
    """Calcul par lots (02/12/2026) : un lot en échec reste en attente sans bloquer les autres ; la phase est exposée."""

    def _svc(self, fail_on: set):
        from certification.services.efms import EfmsQueryError
        from certification.services.snowflake_efms import SnowflakeEfmsService as Real

        class Svc(Real):
            calls = []

            def __init__(self, cert_batch=None):
                self.cert_batch = cert_batch

            def prefetch_pairs(self, groups):
                Svc.calls.append(len(groups))
                if len(Svc.calls) in fail_on:
                    raise EfmsQueryError("Statement reached its statement or warehouse timeout")
                return {}, {self._cache_entry_key(s, d1, d2): {"periode": Decimal("900"), "30j": Decimal("900"),
                                                               "last_month_date": None}
                            for sites, d1, d2 in groups for s in sites}

        return Svc

    def test_lot_en_echec_laisse_en_attente_les_autres_calcules(self):
        from certification.tasks import get_progress

        svc = self._svc({2})
        with mock.patch("certification.tasks.CERT_CHUNK_SIZE", 1):
            st = self._launch(svc)
        P = CertificationResult.Status.PENDING_CERTIFICATION
        self.assertEqual(svc.calls, [1, 1, 1])                  # un lot par facture, le 3e lot a bien été traité
        self.assertEqual(st["F1"], P)
        self.assertNotEqual(st["F0"], P)
        self.assertNotEqual(st["F2"], P)
        self.assertEqual(self.cert.status, CertificationBatch.Status.FAILED)   # reprise proposée pour F1
        prog = get_progress(self.cert.id)
        self.assertEqual(prog["phase"], "failed")
        self.assertEqual(prog["pending"], 1)

    def test_echecs_consecutifs_arretent_sans_rafale_de_requetes(self):
        svc = self._svc({1, 2, 3})
        with mock.patch("certification.tasks.CERT_CHUNK_SIZE", 1):
            st = self._launch(svc)
        self.assertEqual(len(svc.calls), 2)                     # arrêt après 2 lots en échec consécutifs
        self.assertEqual(sorted(s for f, s in st.items() if f != "FX"),
                         [CertificationResult.Status.PENDING_CERTIFICATION] * 3)
        self.assertEqual(self.cert.status, CertificationBatch.Status.FAILED)

    def test_progression_terminee_effacee_et_statut_expose(self):
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient

        from certification.tasks import _set_progress, get_progress

        self._launch(self._svc(set()))
        self.assertEqual(self.cert.status, CertificationBatch.Status.DONE)
        self.assertIsNone(get_progress(self.cert.id))
        _set_progress(self.cert.id, phase="prefetch", chunk=2, chunks=8, size=250)
        c = APIClient()
        c.force_authenticate(get_user_model().objects.create_user(username="p", password="x"))
        body = c.get(f"/api/certification/batches/{self.cert.id}/status/").json()
        self.assertEqual(body["progress"]["phase"], "prefetch")
        self.assertEqual(body["progress"]["chunk"], 2)


class StatementTimeoutTests(TestCase):
    def test_delai_maximal_par_requete_pose_en_session(self):
        from certification.services.snowflake_efms import SnowflakeEfmsService

        executed = []

        class Cur:
            def execute(self, sql, params=None):
                executed.append(sql.strip())

            def fetchall(self):
                return []

        class Conn:
            def cursor(self):
                return Cur()

            def close(self):
                pass

        svc = SnowflakeEfmsService.__new__(SnowflakeEfmsService)
        svc.sf = mock.Mock(database="DB", schema="GOLD", _connect=lambda: Conn())
        acm, grid = svc.prefetch_pairs([(["DKR_0001"], date(2026, 9, 1), date(2026, 9, 30))])
        self.assertTrue(executed[0].startswith("ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = 300"))
        # attente en file de l'entrepôt bornée elle aussi (campagne figée au lot 1 le 03/12/2026)
        self.assertTrue(executed[1].startswith("ALTER SESSION SET STATEMENT_QUEUED_TIMEOUT_IN_SECONDS = 300"))
        lm = [x for x in executed if "QUALIFY ROW_NUMBER()" in x]
        self.assertTrue(lm and "g.DATE >= %s" in lm[0])                 # « dernier mois complet » borné dans le temps
        self.assertFalse(any(x.split()[0].upper() in {"INSERT", "UPDATE", "DELETE", "DROP", "CREATE"} for x in executed))
        self.assertIn(svc._cache_entry_key("DKR_0001", date(2026, 9, 1), date(2026, 9, 30)), grid)


class WatchdogStalledTests(TestCase):
    """Campagne « RUNNING » orpheline (tâche perdue au redémarrage d'un worker, cas du 02/12/2026 : 26 / 1 808) :
    détectée sans battement de cœur depuis 45 min et reprise automatiquement, une seule fois par fenêtre."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.batch = CertificationBatch.objects.create(import_batch=ImportBatch.objects.create(source_filename="oct.xlsx"),
                                                       status=CertificationBatch.Status.RUNNING)

    def _age(self, minutes):
        from datetime import timedelta

        from django.utils import timezone

        CertificationBatch.objects.filter(pk=self.batch.pk).update(launched_at=timezone.now() - timedelta(minutes=minutes))

    def test_detection_et_reprise(self):
        from datetime import timedelta

        from django.utils import timezone

        from certification import tasks as T

        self._age(10)
        self.assertEqual(T.stalled_batches(), [])                                      # lancée il y a 10 min : on attend
        self._age(180)
        T._set_progress(self.batch.id, phase="compute")
        self.assertEqual(T.stalled_batches(), [])                                      # battement de cœur récent : vivante
        from django.core.cache import cache

        cache.set(T._progress_key(self.batch.id), {"phase": "prefetch", "since": (timezone.now() - timedelta(hours=2)).isoformat()})
        self.assertEqual([b.id for b in T.stalled_batches()], [self.batch.id])        # 2 h sans activité : orpheline
        cache.delete(T._progress_key(self.batch.id))
        self.assertEqual([b.id for b in T.stalled_batches()], [self.batch.id])        # cache vide (tâche perdue) : orpheline
        with mock.patch.object(T.resume_certification_batch, "delay") as d:
            self.assertEqual(T.watchdog_stalled_batches(), {"relancees": [self.batch.id]})
            self.assertEqual(T.watchdog_stalled_batches(), {"relancees": []})          # une seule relance par fenêtre
        d.assert_called_once_with(self.batch.id)

    def test_campagne_terminee_ignoree(self):
        from certification import tasks as T

        self._age(500)
        CertificationBatch.objects.filter(pk=self.batch.pk).update(status=CertificationBatch.Status.DONE)
        self.assertEqual(T.stalled_batches(), [])


class SubprocessRunTests(TestCase):
    """Calcul dans un processus Python neuf (campagne #72 du 03/12/2026 : processus fork du worker mort pendant la connexion
    Snowflake) : un arrêt brutal du sous-processus passe la campagne en « Échec » avec l'erreur, jamais « RUNNING » muette."""

    def setUp(self):
        self.batch = CertificationBatch.objects.create(import_batch=ImportBatch.objects.create(source_filename="nov.xlsx"),
                                                       status=CertificationBatch.Status.RUNNING)

    def test_arret_brutal_devient_echec_avec_erreur(self):
        from certification import tasks as T

        fake = mock.Mock(returncode=-11, stderr="Segmentation fault (core dumped)", stdout="")
        with mock.patch.object(T, "_use_subprocess", return_value=True), mock.patch("subprocess.run", return_value=fake) as run:
            out = T.resume_certification_batch(self.batch.id)
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[-4:], ["certification_calculer", str(self.batch.id), "--action", "reprendre"])
        self.assertEqual((out["status"], out["returncode"]), ("FAILED", -11))
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.status, CertificationBatch.Status.FAILED)
        self.assertIn("Segmentation fault", (T.get_progress(self.batch.id) or {}).get("error", ""))

    def test_sous_processus_ok(self):
        from certification import tasks as T

        with mock.patch.object(T, "_use_subprocess", return_value=True), \
                mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stderr="", stdout="")) as run:
            self.assertEqual(T.launch_certification_batch(self.batch.id)["status"], "OK")
        self.assertEqual(run.call_args[0][0][-2:], ["--action", "lancer"])

    def test_sous_processus_ok_cause_d_echec_visible_dans_les_journaux(self):
        from certification import tasks as T

        sortie = "[Snowflake-eFMS prefetch] campagne lot 1/1 en échec : Connexion Snowflake échouée\nCampagne : FAILED"
        with mock.patch.object(T, "_use_subprocess", return_value=True), \
                mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stderr=sortie, stdout="")), \
                self.assertLogs("certification.tasks", level="INFO") as logs:
            T.launch_certification_batch(self.batch.id)
        self.assertTrue(any("Connexion Snowflake échouée" in l for l in logs.output))

    def test_jamais_pendant_les_tests(self):
        from certification import tasks as T

        self.assertFalse(T._use_subprocess())

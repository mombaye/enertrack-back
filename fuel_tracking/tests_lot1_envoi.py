"""Envoi à la Finance (audit du 29/12/2026, défauts 1 et 2) : une source muette ne fige plus un stock faux, un mail qui n'est pas parti le dit."""
from datetime import date, timedelta
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from fuel_tracking.models import (ClotureCarburantMois as C, FuelDailyFactsSyncRun as RunFaits, FuelEnocSyncRun as RunEnoc,
                                  LigneFinanceSite as L, StockComptableFige as Fig)
from fuel_tracking.services import chaine_comptable as CC
from fuel_tracking.services import cloture_mois as CL
from fuel_tracking.services import enoc_mongo_service as M
from fuel_tracking.services import stock_initial_sources as S
from fuel_tracking.tests_chaine_comptable import VINGT, admin, demarrage, envoyer
from fuel_tracking.tests_cloture_mois import client

D = date
D31, J5, J6 = D(2026, 12, 31), D(2027, 1, 5), D(2027, 1, 6)
MOIS = "2026-12"
RENVOI = "/api/fuel-tracking/cloture/renvoyer-mail/"


class _Enoc:
    """Copie minimale de la base ENOC : seule la lecture des relevés de gardien est utilisée."""

    def __init__(self, docs):
        self.docs = docs
        self.fuel_level_readings = self

    def __getitem__(self, _nom):
        return self

    def find(self, crit):
        return [d for d in self.docs if d["site_id"] in crit["site_id"]["$in"]]

    def close(self):
        pass


def releve(site, jour, litres):
    return {"site_id": site, "date_releve": jour.isoformat(), "tanks": [{"level_liters": litres, "level_cm": 40}]}


@override_settings(ENOC_MONGO_HOST="enoc.test", FUEL_FINANCE_DESTINATAIRES=["finance@ex.sn"],
                   EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class _Base(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.docs, self.panne = [releve("SIM_01", D31, 300)], False
        for p in (mock.patch.object(M, "_connect", side_effect=self._connect),
                  mock.patch.object(CC, "_th", side_effect=lambda s, a, b: {k: VINGT for k in s}),
                  mock.patch.object(CC, "_capacites", side_effect=lambda s: {k: 1000.0 for k in s})):
            p.start()
            self.addCleanup(p.stop)
        self.api, self.user = admin()
        demarrage("SIM_01")

    def _connect(self):
        if self.panne:
            raise M.EnocMongoConnectionError("ENOC coupé")
        return _Enoc(self.docs)

    def couper_enoc(self):
        cache.clear()              # redéploiement ou 24 h passées : plus aucun relevé en mémoire
        self.panne = True

    def lignes(self):
        return list(L.objects.filter(mois=MOIS).order_by("site_id").values("site_id", "stock_fin_l", "conso_declaree_l", "calcule_le", "fige"))

    def autorise(self, jour=J6):
        with mock.patch.object(timezone, "localdate", return_value=jour):
            return CL.envoi_autorise(MOIS)


class EnocMuet(_Base):
    def test_envoi_refuse_puis_accepte_au_retour_d_enoc(self):
        self.assertEqual(CC.calculer_mois(MOIS, au=J5)["lignes"][0]["stock_fin_l"], 300)
        self.assertEqual(self.autorise(), (True, []))
        avant = self.lignes()
        self.couper_enoc()
        with self.assertRaises(CL.ClotureRefusee) as e:
            envoyer(MOIS, self.user, J6)
        self.assertEqual((e.exception.status, str(e.exception)),
                         (409, "Relevés de gardien ENOC non lus : réessayer dans quelques minutes. Rien n'a été envoyé."))
        self.assertEqual(self.lignes(), avant)
        self.assertFalse(C.objects.exists() or Fig.objects.filter(mois=MOIS).exists() or mail.outbox)
        ok, motifs = self.autorise()
        self.assertEqual((ok, len(motifs)), (False, 1))
        self.assertIn("Relevés de gardien ENOC non lus au dernier calcul", motifs[0])
        self.panne = False         # tout de suite après : les paires marquées en panne (10 min de cache) sont relues
        self.assertTrue(envoyer(MOIS, self.user, J6)["gele"])
        self.assertEqual(float(Fig.objects.get(mois=MOIS).stock_fin_l), 300)
        self.assertEqual(CC.dernieres_sources_non_lues(MOIS), [])

    def test_nuit_et_bouton_gardent_les_lignes_et_le_disent(self):
        from fuel_tracking.tasks import chaine_comptable_quotidienne

        CC.calculer_mois(MOIS, au=J5)
        avant = self.lignes()
        self.couper_enoc()
        with mock.patch.object(timezone, "localdate", return_value=J6):
            r = chaine_comptable_quotidienne.apply().get()
            b = self.api.post("/api/fuel-tracking/chaine-comptable/recalculer/", {"mois": MOIS}, format="json")
        self.assertEqual((r["statut"], b.status_code), ("indisponible", 409))
        for texte in (r["motif"], b.json()["detail"]):
            self.assertIn("Relevés de gardien ENOC non lus : le calcul précédent est gardé", texte)
        self.assertEqual(self.lignes(), avant)
        self.assertEqual(CC.resume(MOIS)["sources_non_lues"], [CC.GARDIENS_NON_LUS])

    def test_premier_calcul_du_mois_enregistre_avec_son_motif(self):
        self.couper_enoc()
        r = CC.calculer_mois(MOIS, au=J5)
        self.assertEqual((r["sites"], r["sources_non_lues"], L.objects.filter(mois=MOIS).count()), (1, [CC.GARDIENS_NON_LUS], 1))
        self.assertFalse(self.autorise()[0])
        self.panne = False
        with self.assertRaises(CC.SourcesNonLues):                             # panne gardée 10 min en mémoire : un site seul ne lève pas
            CC.calculer_mois(MOIS, {"SIM_01"}, au=J5)                          # le blocage du parc
        self.assertFalse(self.autorise()[0])
        self.assertEqual(CC.calculer_mois(MOIS, au=J5)["sources_non_lues"], [])
        self.assertEqual(self.autorise(), (True, []))

    def test_site_seul_garde_sa_bonne_ligne_quand_enoc_est_muet(self):
        CC.calculer_mois(MOIS, au=J5)
        avant = self.lignes()
        self.couper_enoc()
        with self.assertRaises(CC.SourcesNonLues):
            CC.calculer_mois(MOIS, {"SIM_01"}, au=J5)
        self.assertEqual(self.lignes(), avant)
        self.assertTrue(CC.dernieres_sources_non_lues(MOIS))

    def test_un_site_deja_calcule_n_empeche_pas_le_premier_calcul_du_parc(self):
        demarrage("SIM_02")
        CC.calculer_mois(MOIS, {"SIM_01"}, au=J5)
        self.couper_enoc()
        r = CC.calculer_mois(MOIS, au=J5)
        self.assertEqual([x["site_id"] for x in self.lignes()], ["SIM_01", "SIM_02"])
        self.assertTrue(r["sources_non_lues"])

    def test_premier_calcul_fait_par_l_envoi_refuse_aussi(self):
        self.couper_enoc()
        with self.assertRaisesMessage(CL.ClotureRefusee, "Rien n'a été envoyé"):
            envoyer(MOIS, self.user, J6)
        self.assertFalse(C.objects.exists())

    def test_un_seul_lot_en_erreur_compte(self):
        demarrage("SIM_02")
        CC.calculer_mois(MOIS, au=J5)
        cache.clear()
        vrai = S._fetch_guard

        def lire(paires):
            return ({}, "ENOC : relevés de gardien non lus (erreur de lecture).") if ("SIM_02", D(2026, 12, 3)) in paires else vrai(paires)

        with mock.patch.object(S, "FETCH_CHUNK", 5), mock.patch.object(S, "_fetch_guard", side_effect=lire), self.assertRaises(CC.SourcesNonLues):
            CC.calculer_mois(MOIS, au=J5)

    def test_enoc_coupe_une_seule_tentative(self):
        self.couper_enoc()         # 8 s d'attente par tentative : le refus doit arriver avant la fin de la requête
        with mock.patch.object(S, "FETCH_CHUNK", 5):
            vals, err = S._guard_readings({("SIM_01", D31 - timedelta(days=i)) for i in range(30)})
        self.assertEqual((len(vals), err, M._connect.call_count), (30, S.ENOC_INJOIGNABLE, 1))

    def test_enoc_repond_sans_releve_ce_n_est_pas_une_panne(self):
        self.docs = []
        for _ in range(2):         # lu, puis repris de la mémoire
            self.assertEqual(CC.calculer_mois(MOIS, au=J5)["sources_non_lues"], [])
        self.assertTrue(self.autorise()[0])

    @override_settings(ENOC_MONGO_HOST="")
    def test_adresse_enoc_non_reglee_dite_sans_bloquer(self):
        self.couper_enoc()
        for _ in range(2):
            r = CC.calculer_mois(MOIS, au=J5)
        self.assertIn("adresse non réglée", r["sources_non_lues"][0])
        self.assertEqual(self.autorise(), (True, []))
        RunEnoc.objects.create(status="FAILED")                               # en production, la synchro échoue aussi : l'envoi est bloqué
        self.assertFalse(self.autorise()[0])

    def test_calcul_theorique_en_erreur(self):
        CC.calculer_mois(MOIS, au=J5)
        avant = self.lignes()
        with mock.patch.object(CC, "_th", side_effect=lambda s, a, b: CC.Lecture(erreurs=[CC.THEORIQUE_NON_LUE])), self.assertRaises(CC.SourcesNonLues):
            CC.calculer_mois(MOIS, au=J5)
        self.assertEqual(self.lignes(), avant)
        self.assertIn(CC.THEORIQUE_NON_LUE, self.autorise()[1][0])


class LectureTheorique(TestCase):
    def test_moteur_cph_en_panne_porte_son_motif(self):
        with mock.patch("fuel_tracking.services.cph_service.compute_period", side_effect=RuntimeError("x")):
            self.assertEqual(CC._th({"SIM_01"}, D(2026, 12, 1), D31).erreurs, {CC.THEORIQUE_NON_LUE})


class SynchrosEnRetard(_Base):
    def setUp(self):
        super().setUp()
        CC.calculer_mois(MOIS, au=J5)

    def passage(self, modele, statut, age_min, **k):
        t = timezone.now() - timedelta(minutes=age_min)
        return modele.objects.create(status=statut, started_at=t, finished_at=t, **k)

    def test_synchro_enoc_en_retard(self):
        self.passage(RunEnoc, "SUCCESS", 5)
        self.assertEqual(self.autorise(), (True, []))
        RunEnoc.objects.all().delete()
        self.passage(RunEnoc, "SUCCESS", 300)
        ok, motifs = self.autorise()
        self.assertFalse(ok)
        self.assertIn("Mouvements ENOC : synchro en retard", motifs[0])
        with self.assertRaises(CL.ClotureRefusee) as e:                        # recontrôlé par l'envoi lui-même
            envoyer(MOIS, self.user, J6)
        self.assertEqual(e.exception.status, 409)
        self.assertIn("Rien n'a été envoyé", str(e.exception))
        self.assertFalse(C.objects.exists())

    def test_heures_snowflake_en_echec(self):
        jours = {"date_from": D31, "date_to": D31}
        self.passage(RunFaits, "SUCCESS", 30, **jours)
        self.passage(RunFaits, "FAILED", 5, **jours)
        ok, motifs = self.autorise()
        self.assertFalse(ok)
        self.assertIn("Faits journaliers GE (Snowflake) : dernière synchro en échec", motifs[0])
        RunFaits.objects.create(status="RUNNING", started_at=timezone.now(), **jours)      # la suivante démarre : l'échec reste dit
        self.assertFalse(self.autorise()[0])


class DeuxEnvois(_Base):
    """Deux personnes en même temps, ou un clic sur « Renvoyer » pendant que le mail part."""

    def setUp(self):
        super().setUp()
        CC.calculer_mois(MOIS, au=J5)

    def test_renvoyer_pendant_le_premier_envoi_est_refuse(self):
        vus = []

        def lent(_message, **_k):
            c = C.objects.get(mois=MOIS)
            vus.append((c.mail_statut, c.mail_detail, self.api.post(RENVOI, {"mois": MOIS}, format="json").status_code))
            return 1

        with mock.patch("django.core.mail.EmailMessage.send", autospec=True, side_effect=lent):
            envoyer(MOIS, self.user, J6)
        self.assertEqual([(v[0], v[2]) for v in vus], [("ECHEC", 409)])        # un seul mail ; jamais « envoyé » avant la fin
        self.assertIn("pas encore confirmé", vus[0][1])
        self.assertEqual(C.objects.get(mois=MOIS).mail_statut, "ENVOYE")

    def test_second_envoi_simultane_refuse_clairement(self):
        cache.add(f"fuel:cloture:mail:{MOIS}", 1, 60)
        with self.assertRaises(CL.ClotureRefusee) as e:
            envoyer(MOIS, self.user, J6)
        self.assertIn("déjà en cours", str(e.exception))
        self.assertFalse(C.objects.exists())

    def test_envoi_interrompu_ne_dit_jamais_envoye(self):
        with mock.patch("django.core.mail.EmailMessage.send", side_effect=SystemExit), self.assertRaises(SystemExit):
            envoyer(MOIS, self.user, J6)
        c = C.objects.get(mois=MOIS)
        self.assertEqual(c.mail_statut, "ECHEC")
        self.assertEqual(self.api.post(RENVOI, {"mois": MOIS}, format="json").json()["envoi"]["mail_statut"], "ENVOYE")


class MailFinance(_Base):
    def setUp(self):
        super().setUp()
        CC.calculer_mois(MOIS, au=J5)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend")
    def test_serveur_mail_non_regle(self):
        e = envoyer(MOIS, self.user, J6)["envoi"]
        self.assertEqual((e["mail_statut"], e["nb_destinataires"]), ("ECHEC", 1))
        self.assertIn("Serveur mail non réglé", e["mail_detail"])

    def test_excel_impossible_rien_n_est_gele(self):
        with mock.patch.object(CL, "_octets", side_effect=RuntimeError("disque plein")), self.assertRaises(CL.ClotureRefusee) as e:
            envoyer(MOIS, self.user, J6)
        self.assertIn("rien n'a été figé ni envoyé", str(e.exception))
        self.assertFalse(C.objects.exists() or Fig.objects.filter(mois=MOIS).exists() or L.objects.filter(fige=True).exists() or mail.outbox)
        self.assertTrue(envoyer(MOIS, self.user, J6)["gele"])                  # l'envoi reste possible ensuite

    def test_renvoi_apres_un_echec(self):
        with mock.patch("django.core.mail.EmailMessage.send", side_effect=OSError("serveur coupé")):
            self.assertEqual(envoyer(MOIS, self.user, J6)["envoi"]["mail_statut"], "ECHEC")
        figes = lambda: (C.objects.values("chiffres", "sites", "envoye_le", "envoye_par").get(), self.lignes(),  # noqa: E731
                         list(Fig.objects.order_by("pk").values()))
        avant = figes()
        autre, _ = client(username="an", email="an@ex.sn", role="analyst")
        self.assertEqual(autre.post(RENVOI, {"mois": MOIS}, format="json").status_code, 403)
        self.assertEqual(len(mail.outbox), 0)
        with mock.patch.object(CC, "calculer_mois", side_effect=AssertionError("aucun recalcul")):
            r = self.api.post(RENVOI, {"mois": MOIS}, format="json")
        self.assertEqual((r.status_code, r.json()["envoi"]["mail_statut"], len(mail.outbox)), (200, "ENVOYE", 1), r.content)
        self.assertIn("Renvoyé le", r.json()["envoi"]["mail_detail"])
        self.assertTrue(mail.outbox[0].attachments[0][0].endswith(".xlsx"))
        self.assertEqual(figes(), avant)
        self.assertEqual(self.api.post(RENVOI, {"mois": MOIS}, format="json").status_code, 409)      # déjà parti : pas de doublon
        self.assertEqual(len(mail.outbox), 1)

    def test_renvoi_refuse_sur_un_mois_non_envoye_ou_cloture_dans_l_excel(self):
        C.objects.create(mois="2026-11", chiffres={})
        for mois in (MOIS, "2026-11"):
            self.assertEqual(self.api.post(RENVOI, {"mois": mois}, format="json").status_code, 409)
        self.assertEqual(self.api.post(RENVOI, {"mois": "12/2026"}, format="json").status_code, 400)

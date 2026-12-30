"""Lot 2 de l'audit du 29/12/2026 : contrôle quotidien, alertes par mail (une par problème, puis une quand il est réglé), reprise d'un
calcul en échec et bloc « État du Fuel ». Sites et adresses fictifs."""
from datetime import date, datetime, timedelta, timezone as tz
from io import StringIO
from unittest import mock

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from core.sync_freshness import A_JOUR, EN_RETARD
from fuel_tracking import tasks
from fuel_tracking.models import ClotureCarburantMois, FuelValidationAudit as Journal, LigneFinanceSite as L
from fuel_tracking.services import chaine_comptable as CC
from fuel_tracking.services import controle_quotidien as CQ
from fuel_tracking.services import donnees_manquantes as DM
from fuel_tracking.tests_chaine_comptable import admin, demarrage
from fuel_tracking.tests_corrections_restantes import Base as _Base, D

LOCMEM = "django.core.mail.backends.locmem.EmailBackend"
AU = D(2026, 12, 30)


def fraicheur(*retards):
    s = [{"cle": c, "libelle": lib, "planification": "toutes les 5 min", "etat": EN_RETARD if c in retards else A_JOUR, "dernier_succes": timezone.now(), "age_minutes": 1,
          "age_max_minutes": 60, "derniere_execution": None} for c, lib in (("fuel_enoc", "Mouvements ENOC"), ("fuel_daily_facts", "Faits journaliers GE"), ("financial_conso", "GRID"))]
    return {"sources": s, "tout_a_jour": not retards, "nb_en_alerte": len(retards), "genere_le": timezone.now()}


class PlanificationTests(SimpleTestCase):
    def test_heures_du_service_et_de_la_planification(self):
        """Le retard d'un calcul se juge sur l'heure prévue : elle ne doit pas changer d'un seul côté."""
        for cle, h in (("fuel-chaine-comptable-quotidienne", CQ.HEURE_CALCUL), ("fuel-controle-quotidien", CQ.HEURE_CONTROLE)):
            s = settings.CELERY_BEAT_SCHEDULE[cle]["schedule"]
            self.assertEqual((s.hour, s.minute), ({h.hour}, {h.minute}), cle)
        self.assertIn(settings.CELERY_BEAT_SCHEDULE["fuel-controle-quotidien"]["task"], tasks.controle_quotidien.name)
        # trois reprises d'une heure sont finies avant le contrôle du matin
        fin = datetime.combine(AU, CQ.HEURE_CALCUL) + tasks.REPRISES_ERREUR * timedelta(seconds=tasks.REPRISE_S)
        self.assertLess(fin, datetime.combine(AU, CQ.HEURE_CONTROLE))


@override_settings(EMAIL_BACKEND=LOCMEM, FUEL_ALERTES_IT_DESTINATAIRES=["it@ex.sn"], FUEL_RELANCE_DESTINATAIRES=[], FUEL_FINANCE_DESTINATAIRES=["fin@ex.sn"],
                   FUEL_ALERTES_MAIL_ACTIF=True)
class SuiviTests(TestCase):
    """Un problème simulé suivi jour après jour : quand le mail part, et ce qui est gardé."""

    def setUp(self):
        cache.clear()
        U = get_user_model()
        U.objects.create_user(username="fm", email="fm@ex.sn", password="x", role_fuel="FUEL_MANAGER")
        U.objects.create_user(username="ed", email="ed@ex.sn", password="x", role_fuel="ENERGY_DESK_LOCAL")
        U.objects.create_user(username="ancien", email="ancien@ex.sn", password="x", role_fuel="FUEL_MANAGER", is_active=False)
        self.trouves, self.panne, self.mois = [], None, "2026-12"

    def passage(self, jour, enregistrer=True):
        def f(p):
            if self.panne:
                raise self.panne
            for cle, g in self.trouves:
                p.signaler(cle, g, f"Titre {cle}", "2 site(s)", "Corriger", 2, ("SIM_01", "SIM_02"))
        mail.outbox.clear()
        with mock.patch.object(CQ, "CONTROLES", (("essai", "Essai", f),)), mock.patch.object(CC, "mois_ouvert", return_value=self.mois), \
                mock.patch.object(CQ, "_relancer_calcul", return_value=None):
            return CQ.executer(au=D(2026, 12, jour), enregistrer=enregistrer)

    def test_un_seul_mail_par_probleme_puis_un_quand_il_est_regle(self):
        self.trouves = [("negatifs", CQ.FUEL_MANAGER), ("fichier", CQ.FUEL_MANAGER), ("synchro", CQ.IT)]
        r = self.passage(29)
        self.assertEqual({m.to[0]: m.subject for m in mail.outbox}, {"fm@ex.sn": "[EnerTrack] Fuel : 2 point(s) à traiter", "it@ex.sn": "[EnerTrack] Fuel : 1 point(s) à traiter"})
        self.assertIn("Sites : SIM_01, SIM_02", mail.outbox[0].body)
        self.assertIn("/modules/suivi-carburant/configuration", mail.outbox[0].body)
        self.assertEqual({x["signale_le"] for x in r["problemes"]}, {"2026-12-29"})
        r = self.passage(30)
        self.assertEqual((len(mail.outbox), len(r["problemes"]), {x["depuis"] for x in r["problemes"]}), (0, 3, {"2026-12-29"}))       # rien de nouveau : pas de mail
        self.trouves = self.trouves[1:]
        r = self.passage(31)
        self.assertEqual([(m.to, m.subject) for m in mail.outbox], [(["fm@ex.sn"], "[EnerTrack] Fuel : 1 réglé(s)")])
        self.assertIn("1 autre(s) point(s) déjà signalé(s) restent ouverts", mail.outbox[0].body)
        self.assertEqual([(x["cle"], x["dit"]) for x in r["regles"]], [("2026-12:negatifs", True)])
        with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 1)):
            self.assertEqual((self.passage(31)["regles"], len(mail.outbox)), ([], 0))                     # « réglé » dit une seule fois

    def test_mail_non_parti_reessaye_le_lendemain(self):
        self.trouves = [("negatifs", CQ.FUEL_MANAGER)]
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend"):
            r = self.passage(29)
        self.assertEqual((r["mails"][CQ.FUEL_MANAGER]["statut"], r["problemes"][0]["signale_le"]), (CQ.NON_PRET, None))
        with mock.patch("django.core.mail.EmailMessage.send", side_effect=OSError("fm@ex.sn refusé par smtp.secret")):
            r = self.passage(30)
        self.assertEqual(r["mails"][CQ.FUEL_MANAGER]["statut"], CQ.MAIL_ECHEC)
        self.assertNotIn("smtp.secret", str(r))                                                          # jamais le message technique
        r = self.passage(31)
        self.assertEqual((len(mail.outbox), r["problemes"][0]["signale_le"], r["problemes"][0]["depuis"]), (1, "2026-12-31", "2026-12-29"))

    def test_regle_non_dit_puis_revenu_reste_le_meme_probleme(self):
        self.trouves = [("negatifs", CQ.FUEL_MANAGER)]
        self.passage(28)
        self.trouves = []
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend"):
            self.assertFalse(self.passage(29)["regles"][0]["dit"])
        self.trouves = [("negatifs", CQ.FUEL_MANAGER)]
        r = self.passage(30)
        self.assertEqual((len(mail.outbox), r["problemes"][0]["depuis"], r["regles"]), (0, "2026-12-28", []))
        self.trouves = []
        self.passage(31)
        self.assertEqual(len(mail.outbox), 1)

    def test_controle_en_panne_ne_regle_rien_et_previent_l_it(self):
        self.trouves = [("negatifs", CQ.FUEL_MANAGER)]
        self.passage(29)
        self.panne = OSError("mot de passe refusé")
        r = self.passage(30)
        x = {y["cle"]: y for y in r["problemes"]}
        self.assertTrue(x["2026-12:negatifs"]["non_verifie"])
        self.assertEqual((x["2026-12:controle:essai"]["groupe"], x["2026-12:controle:essai"]["detail"]), (CQ.IT, "lecture impossible (OSError)"))
        self.assertEqual([m.to for m in mail.outbox], [["it@ex.sn"]])
        self.assertNotIn("mot de passe", str(r) + mail.outbox[0].body)
        self.panne = SoftTimeLimitExceeded()
        self.assertIn("temps maximal dépassé", str(self.passage(31)["problemes"]))

    def test_mois_envoye_ferme_ses_problemes(self):
        self.trouves = [("negatifs", CQ.FUEL_MANAGER)]
        self.passage(29)
        self.trouves, self.mois, self.panne = [], "2027-01", OSError()                                    # même si le contrôle est en panne ce jour-là
        r = self.passage(30)
        self.assertEqual([x["fin"] for x in r["regles"]], ["mois envoyé à la Finance"])
        self.assertIn("mois envoyé à la Finance", next(m for m in mail.outbox if m.to == ["fm@ex.sn"]).body)

    def test_sans_destinataire_arret_et_essai_a_blanc(self):
        self.trouves = [("negatifs", CQ.FUEL_MANAGER), ("synchro", CQ.IT)]
        with override_settings(FUEL_ALERTES_IT_DESTINATAIRES=[]):
            r = self.passage(29, enregistrer=False)
        self.assertEqual((r["mails"][CQ.IT]["statut"], r["mails"][CQ.FUEL_MANAGER]["statut"]), (CQ.SANS_DESTINATAIRE, CQ.SIMULE))
        with override_settings(FUEL_ALERTES_MAIL_ACTIF=False):
            self.assertEqual(self.passage(29, enregistrer=False)["mails"][CQ.IT]["statut"], CQ.DESACTIVE)
        self.assertEqual((len(mail.outbox), Journal.objects.count()), (0, 0))
        self.assertEqual(CQ.destinataires(CQ.FUEL_MANAGER), ["fm@ex.sn"])                                 # le compte désactivé ne reçoit rien


class CalculTests(TestCase):
    """Le calcul de la nuit : fait, en échec, incomplet, oublié."""

    def setUp(self):
        cache.clear()
        self.matin = datetime(2026, 12, 30, 7, 43, tzinfo=tz.utc)

    def ligne(self, quand):
        x = L.objects.create(site_id="SIM_01", mois="2026-12")
        L.objects.filter(pk=x.pk).update(calcule_le=quand)

    def noter(self, statut, quand, **k):
        CQ.noter_calcul({"mois": "2026-12", "statut": statut, "motif": "m"}, quand, **k)
        Journal.objects.filter(pk=Journal.objects.order_by("-pk").first().pk).update(ts=quand)

    def statut(self):
        return CQ.etat_calcul("2026-12", self.matin)

    def test_statuts(self):
        self.assertEqual((self.statut()["statut"], CQ.etat_calcul(None)["statut"]), (CQ.JAMAIS, CQ.SANS_DEMARRAGE))
        self.ligne(self.matin - timedelta(hours=14))                  # recalcul à la main la veille à 17 h 43 : pas de calcul cette nuit
        x = self.statut()
        self.assertEqual((x["statut"], x["jamais_lance"]), (CQ.EN_RETARD, True))
        self.assertEqual(CQ.etat_calcul("2026-12", self.matin.replace(hour=5, minute=0))["statut"], CQ.OK)       # à 5 h, celui de la nuit peut encore tourner
        self.noter("erreur", self.matin - timedelta(hours=1))
        x = self.statut()
        self.assertEqual((x["statut"], x["motif"]), (CQ.ECHEC, "m"))
        self.noter("sources_non_lues", self.matin - timedelta(minutes=30), reprise_dans_s=3600)
        self.assertEqual(self.statut()["statut"], CQ.INCOMPLET)
        self.assertIsNotNone(self.statut()["reprise_le"])
        L.objects.update(calcule_le=self.matin - timedelta(minutes=5))        # recalculé à la main depuis : l'échec est effacé
        self.assertEqual(self.statut()["statut"], CQ.OK)
        cache.set(tasks.VERROU_CHAINE, "x", 60)
        self.assertEqual(self.statut()["statut"], CQ.EN_COURS)

    def test_essai_en_cours_ne_regle_pas_un_echec(self):
        cache.set(tasks.VERROU_CHAINE, "x", 60)
        def passage():
            p = CQ._Passage("2026-12", AU)
            p.famille = "calcul"
            CQ._calcul(p)
            return [x["detail"] for x in p.problemes], p.non_lues
        self.assertEqual(passage(), ([], {"calcul"}))                                                     # en cours : ni en panne, ni réglé
        self.noter("erreur", self.matin - timedelta(minutes=20))
        self.assertEqual(passage(), (["m ; nouvel essai en cours"], set()))

    def test_mois_precedent_envoye_depuis_la_nuit(self):
        u = admin()[1]
        c = ClotureCarburantMois.objects.create(mois="2026-11", envoye_par=u, chiffres={})
        ClotureCarburantMois.objects.filter(pk=c.pk).update(envoye_le=self.matin - timedelta(minutes=10))
        self.assertEqual(self.statut()["statut"], CQ.ATTENDU)

    def test_calcul_oublie_relance_une_fois_calcul_en_echec_non(self):
        with mock.patch.object(tasks.chaine_comptable_quotidienne, "apply_async") as lance:
            self.assertEqual(CQ._relancer_calcul({"statut": CQ.EN_RETARD, "jamais_lance": True}), "relancé automatiquement")
            for c in ({"statut": CQ.EN_RETARD, "jamais_lance": False}, {"statut": CQ.ECHEC, "jamais_lance": False}, {"statut": CQ.OK, "jamais_lance": False}):
                self.assertIsNone(CQ._relancer_calcul(c))
            lance.assert_called_once_with()
            lance.side_effect = OSError("redis://secret")
            self.assertEqual(CQ._relancer_calcul({"statut": CQ.JAMAIS, "jamais_lance": True}), "relance automatique impossible")

    def test_calcul_en_echec_repris_trois_fois_et_trace(self):
        def lancer(reprise):
            with mock.patch.object(CC, "mois_ouvert", return_value="2026-12"), mock.patch.object(CC, "calculer_mois", side_effect=ValueError("détail interne")), \
                    mock.patch.object(tasks.chaine_comptable_quotidienne, "apply_async") as suite:
                return tasks.chaine_comptable_quotidienne.apply(kwargs={"reprise": reprise}).get(), suite
        r, suite = lancer(0)
        self.assertEqual((r["statut"], r["reprise_dans_s"]), ("erreur", 3600))
        suite.assert_called_once_with(kwargs={"reprise": 1}, countdown=3600)
        _r, suite = lancer(tasks.REPRISES_ERREUR)
        suite.assert_not_called()
        traces = list(Journal.objects.filter(action=CQ.ACTION_CALCUL).order_by("ts").values_list("apres", flat=True))
        self.assertEqual([(t["statut"], t["reprise"], t["reprise_le"] is not None) for t in traces], [("erreur", 0, True), ("erreur", 3, False)])
        self.assertNotIn("détail interne", str(traces))


@override_settings(EMAIL_BACKEND=LOCMEM, FUEL_ALERTES_IT_DESTINATAIRES=["it@ex.sn"], FUEL_RELANCE_DESTINATAIRES=["terrain@ex.sn"], FUEL_FINANCE_DESTINATAIRES=[])
class PassageReelTests(_Base):
    """Le contrôle complet sur un parc fictif : mêmes chiffres que la chaîne comptable, aucun calcul modifié."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.client_api, self.user = admin()
        demarrage("SIM_01", ce=D(2026, 11, 25), ck=500, cm=450)
        demarrage("SIM_NC", ce=D(2026, 11, 25), ck=500, cm=450)
        self.rythme.update(SIM_01=5, SIM_NC=None)
        self.base_ge("SIM_01", "SIM_NC")
        p = mock.patch("core.sync_freshness.sync_freshness", side_effect=lambda now=None: fraicheur("fuel_enoc"))
        p.start()
        self.addCleanup(p.stop)

    def executer(self, **k):
        with mock.patch.object(CQ, "_regles"), mock.patch.object(CQ, "CONTROLES", tuple(c for c in CQ.CONTROLES if c[0] != "regles")), \
                mock.patch.object(tasks.chaine_comptable_quotidienne, "apply_async"):
            return CQ.executer(au=AU, **k)

    def test_sites_deja_dans_les_releves_a_faire(self):
        """Les points « heures de marche » donnent la cause : ils disent qu'ils reprennent les mêmes sites."""
        self.mois(au=AU)

        def ligne(site, theme, genre):
            return {"site_id": site, "theme": theme, "genre": genre, "priorite": 2, "detail": "", "consequence": "conso n.d.", "ou": "ENOC", "qui": DM.ED_LOCAL}
        ls = [*(ligne(s, DM.RELEVES, "relevé absent, conso non calculable") for s in ("A", "B")), *(ligne(s, DM.THEORIQUE, "site ravitaillé mais 0 L") for s in ("A", "B")),
              *(ligne(s, DM.THEORIQUE, "aucune heure de marche") for s in ("A", "C"))]

        def genre(g, n):
            return {"genre": g, "priorite": 2, "sites": n, "litres": None, "exemples": []}
        faux = {"avertissements": [], "lignes": ls, "sections": [
            {"cle": DM.RELEVES, "titre": "", "nd": None, "genres": [genre("relevé absent, conso non calculable", 2)]},
            {"cle": DM.THEORIQUE, "titre": "", "nd": None, "genres": [genre("site ravitaillé mais 0 L", 2), genre("aucune heure de marche", 2)]}]}
        with mock.patch.object(DM, "collecter", return_value=faux):
            x = {y["titre"]: y["detail"] for y in self.executer(enregistrer=False)["problemes"]}
        self.assertEqual(x["Relevé absent, conso non calculable"], "2 site(s) ; conso n.d.")
        self.assertEqual(x["Site ravitaillé mais 0 L"], "2 site(s) ; déjà comptés dans les relevés à faire ; conso n.d.")
        self.assertEqual(x["Aucune heure de marche"], "2 site(s) ; dont 1 déjà comptés dans les relevés à faire ; conso n.d.")

    def test_passage_complet_et_ecran(self):
        self.mois(au=AU)
        avant = list(L.objects.order_by("site_id").values("site_id", "conso_declaree_l", "stock_fin_l", "calcule_le"))
        negatifs = {**CC.resume("2026-12")["controles"], "negatifs": {"ok": False, "nb": 1, "sites": ["SIM_01"]}}
        vrai = CC.resume

        def resume(mois, *a, **k):
            return {**vrai(mois, *a, **k), "controles": negatifs}
        with mock.patch.object(CC, "resume", side_effect=resume):
            r = self.executer()
        x = {y["cle"]: y for y in r["problemes"]}
        self.assertEqual((x["synchro:fuel_enoc"]["groupe"], x["mail:finance"]["groupe"]), (CQ.IT, CQ.IT))
        self.assertNotIn("synchro:financial_conso", x)                                                    # le GRID a ses propres alertes
        self.assertEqual((x["2026-12:cloture:negatifs"]["groupe"], x["2026-12:cloture:negatifs"]["sites"]), (CQ.FUEL_MANAGER, ["SIM_01"]))
        donnees = [y for y in r["problemes"] if y["famille"].startswith("donnees/")]
        self.assertTrue(donnees, x.keys())
        self.assertFalse([y for y in donnees if "conso estimée non certifiée" in y["titre"]])             # relevé absent : relances J−3 et J+5
        self.assertEqual(r["non_verifies"], ["donnees/theorique"])                                        # aucune heure de marche dans cette base
        self.assertEqual(x["2026-12:controle:donnees/theorique"]["groupe"], CQ.IT)
        terrain = [m for m in mail.outbox if m.to == ["terrain@ex.sn"]]
        self.assertTrue(any(m.attachments and m.attachments[0][0] == "enertrack_donnees_manquantes_2026-12.xlsx" for m in terrain))
        self.assertEqual(avant, list(L.objects.order_by("site_id").values("site_id", "conso_declaree_l", "stock_fin_l", "calcule_le")))
        self.assertNotIn("@ex.sn", str(Journal.objects.get(action=CQ.ACTION_CONTROLE).apres))             # aucune adresse dans la trace
        e = self.client_api.get("/api/fuel-tracking/etat/")
        self.assertEqual(e.status_code, 200)
        d = e.json()
        self.assertEqual((d["mois"], d["mois_libelle"], len(d["controle"]["problemes"])), ("2026-12", "décembre 2026", len(r["problemes"])))
        self.assertEqual([(s["cle"], s["a_jour"]) for s in d["sources"]], [("fuel_enoc", False), ("fuel_daily_facts", True)])
        self.assertEqual((d["envoi"]["autorise"], d["envoi"]["possible_le"]), (False, "2027-01-06"))
        self.assertNotIn("à partir du", str(d["envoi"]["blocages"]))                                      # la date n'est pas un point à régler
        self.assertEqual({g["code"]: g["destinataires"] for g in d["mail"]["groupes"]}, {"IT": 1, "ENERGY_DESK": 1, "FUEL_MANAGER": 1})
        self.assertNotIn("@ex.sn", e.content.decode())
        self.assertEqual(self.client_api.get("/api/fuel-tracking/validation/audit/").json()["audit"], [])   # la liste des décisions reste lisible

    def test_fichier_de_gardiennage_attendu_a_partir_de_j_moins_3(self):
        """En début de mois, un fichier du mois pas encore reçu est normal."""
        self.mois(au=AU)
        titres = {}
        for jour in (D(2026, 12, 12), AU):
            p = CQ._Passage("2026-12", jour)
            p.famille = "donnees"
            sec = {"cle": DM.FICHIERS, "titre": "Fichiers", "nd": None, "genres": [{"genre": "Fichier de gardiennage SCSS du mois", "priorite": 3, "sites": 0, "litres": 0, "exemples": []}]}
            ligne = {"theme": DM.FICHIERS, "genre": "Fichier de gardiennage SCSS du mois", "qui": DM.FM, "ou": "page Configuration", "detail": None, "consequence": "aucun relevé"}
            with mock.patch.object(DM, "collecter", return_value={"sections": [sec], "lignes": [ligne], "avertissements": []}):
                CQ._donnees(p)
            titres[jour.day] = [(x["titre"], x["groupe"], x["detail"]) for x in p.problemes]
        self.assertEqual(titres, {12: [], 30: [("Fichier de gardiennage SCSS du mois", CQ.FUEL_MANAGER, "aucun relevé")]})

    def test_mois_jamais_calcule_pas_de_second_calcul(self):
        with mock.patch.object(DM, "collecter") as audit:
            r = self.executer()
        audit.assert_not_called()
        x = {y["cle"]: y for y in r["problemes"]}
        self.assertEqual((x["2026-12:calcul"]["titre"], r["relance_calcul"]), ("Le mois n'a jamais été calculé", "relancé automatiquement"))
        self.assertIn("donnees", r["non_verifies"])
        self.assertFalse(L.objects.exists())

    def test_theme_illisible_garde_ses_problemes(self):
        self.mois(au=AU)
        n = {y["cle"] for y in self.executer()["problemes"] if y["famille"].startswith("donnees/")}
        self.assertTrue(n)
        with mock.patch.object(DM._Audit, "theorique", side_effect=OSError("x")), mock.patch.object(DM._Audit, "releves", side_effect=OSError("x")), \
                mock.patch.object(DM._Audit, "_non_certifies"):
            r = self.executer()
        x = {y["cle"]: y for y in r["problemes"]}
        self.assertTrue(n <= set(x))
        self.assertIn("2026-12:controle:donnees/theorique", x)

    def test_commande_essai_a_blanc_puis_envoi(self):
        self.mois(au=AU)
        with mock.patch.object(CQ, "_regles"), mock.patch.object(CQ, "CONTROLES", CQ.CONTROLES[:4]):
            out = StringIO()
            call_command("controle_quotidien_fuel", stdout=out)
            self.assertIn("essai à blanc", out.getvalue())
            self.assertIn("Synchronisation en retard : Mouvements ENOC", out.getvalue())
            self.assertEqual((len(mail.outbox), Journal.objects.filter(action=CQ.ACTION_CONTROLE).count()), (0, 0))
            out = StringIO()
            with mock.patch.object(tasks.chaine_comptable_quotidienne, "apply_async"):
                call_command("controle_quotidien_fuel", "--envoyer", stdout=out)
            self.assertIn("IT : ", out.getvalue())
            self.assertIn("mail envoyé", out.getvalue())
            self.assertEqual(Journal.objects.filter(action=CQ.ACTION_CONTROLE).count(), 1)
            cache.set("fuel_tracking:lock:controle_quotidien", "x", 60)
            out = StringIO()
            call_command("controle_quotidien_fuel", "--envoyer", stdout=out)
            self.assertIn("déjà en cours", out.getvalue())


class ReglesTests(TestCase):
    """Contrôles de la clôture de décembre repris chaque matin, sans répéter ceux qui ont déjà leur responsable."""

    def controler(self, mois="2026-12"):
        from fuel_tracking.management.commands import verifier_corrections_decembre as V

        def handle(c, **o):
            c.n = {"OK": 0, "KO": 0, "INFO": 0}
            c.dire(True, "P1-2 ", "bon")
            c.dire(None, "P1-6 ", "info")
            c.dire(False, "C2", "Aucun stock négatif", "4 site(s)")
            c.dire(False, "C8 v5", "Une seule conso théorique par site", "3 écart(s)")
            c.dire(False, "—", "Contrôle interrompu (finance)", "OSError: hôte secret")
            raise SystemExit(1)
        p = CQ._Passage(mois, AU)
        p.famille = "regles"
        with mock.patch.object(V.Command, "handle", handle), mock.patch.object(CQ._Passage, "a_des_lignes", return_value=True):
            CQ._regles(p)
        return p

    def test_ko_signales_a_l_it(self):
        x = self.controler().problemes
        self.assertEqual([(y["titre"], y["groupe"]) for y in x], [("Contrôle de la clôture en échec : Une seule conso théorique par site", CQ.IT),
                                                                  ("Contrôle de la clôture en échec : Contrôle interrompu (finance)", CQ.IT)])
        self.assertNotIn("secret", str(x))
        self.assertEqual(self.controler("2027-01").problemes, [])                                         # valeurs de référence de décembre seulement

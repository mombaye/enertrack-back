from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from billing.models import ImportBatch, MonthlySynthesis, SonatelInvoice
from certification.models import CertificationBatch, CertificationResult
from core.models import Site
from esco.models import Ticket, TicketEvenement
from esco.services import tickets as T
from financial.models import FinancialEvaluation, FinancialFeeRule
from financial.views import _run_financial_evaluation

S = CertificationResult.Status


def _synthese(inv, montant, y=2026, m=10):
    z = Decimal("0")
    return MonthlySynthesis.objects.create(
        source=inv, numero_compte_contrat=inv.numero_compte_contrat, year=y, month=m,
        period_start=date(y, m, 1), period_end=date(y, m, 30), period_total_days=30, days_covered=30,
        conso=z, montant_energie=z, montant_ttc=z, montant_hors_tva=Decimal(montant), montant_redevance=z,
        montant_tco=z, montant_tva=z, montant_energie_k1=z, montant_energie_k2=z, rappel_k1=z, rappel_k2=z,
        majoration_k1=z, majoration_k2=z, montant_prime_fixe=z, montant_cosinus_phi=z, conso_reactive=z,
        majo_reactif=z, conso_h1=z, abonnement_calcule=z, penalite_abonnement_calculee=z, energie_calculee=z)


class Base(TestCase):
    def setUp(self):
        self.batch = ImportBatch.objects.create(source_filename="f.xlsx")
        FinancialFeeRule.objects.create(typology="T1", configuration="OUTDOOR", load_w=1000, redevance=Decimal("100000"))
        self.site = Site.objects.create(site_id="DKR_0001", name="Un", invoice_payment="Aktivco", grid_fee=True,
                                        billing_typology="T1", site_type="OUTDOOR", analysis_load=1000,
                                        contract_number="C1 / C2")

    def facture(self, contrat, montant, numero, statut="PAID", m=10):
        inv = SonatelInvoice.objects.create(batch=self.batch, numero_compte_contrat=contrat, numero_facture=numero,
                                            payment_status=statut, site=self.site, montant_ttc=Decimal(montant),
                                            date_debut_periode=date(2026, m, 1), date_fin_periode=date(2026, m, 30))
        _synthese(inv, montant, m=m)
        return inv


class MargeMultiContratsTests(Base):
    def test_factures_des_deux_contrats_additionnees(self):
        self.facture("C1", "70000", "F1")
        self.facture("C2", "50000", "F2")
        _run_financial_evaluation(2026, 10)
        ev = FinancialEvaluation.objects.get(site=self.site, year=2026, month=10)
        self.assertEqual(ev.montant_base_calcul, Decimal("120000"))
        self.assertEqual(ev.marge, Decimal("-20000"))
        self.assertEqual(ev.marge_statut, "NOK")
        self.assertEqual(ev.paid_invoice_count, 2)

    def test_un_seul_contrat_inchange(self):
        self.facture("C1", "70000", "F1")
        _run_financial_evaluation(2026, 10)
        self.assertEqual(FinancialEvaluation.objects.get(site=self.site).marge, Decimal("30000"))


class TicketsMargeTests(Base):
    def test_creation_mise_a_jour_fermeture_auto_reouverture(self):
        self.facture("C1", "130000", "F1")
        _run_financial_evaluation(2026, 10)
        r = T.generer_tickets(date(2026, 11, 2))
        self.assertEqual(r["marge"]["crees"], 1)
        t = Ticket.objects.get(source=Ticket.Source.MARGE_NOK)
        self.assertEqual(t.cle_source, "DKR_0001:2026-10")
        self.assertEqual(t.montant_en_jeu, Decimal("30000"))
        self.assertEqual(t.echeance, date(2026, 11, 17))
        self.assertTrue(t.reference.startswith("TK-"))
        # rejouer ne duplique rien
        self.assertEqual(T.generer_tickets(date(2026, 11, 3))["marge"]["crees"], 0)
        # la marge redevient positive → fermeture automatique
        FinancialEvaluation.objects.filter(pk=FinancialEvaluation.objects.get().pk).update(marge=Decimal("5"), marge_statut="OK")
        self.assertEqual(T.generer_tickets(date(2026, 11, 4))["marge"]["clos_auto"], 1)
        t.refresh_from_db()
        self.assertEqual((t.statut, t.cloture), ("CLOS", "AUTO"))
        self.assertIsNone(t.gain_valide)
        # l'anomalie revient → réouverture
        FinancialEvaluation.objects.update(marge=Decimal("-30000"), marge_statut="NOK")
        self.assertEqual(T.generer_tickets(date(2026, 11, 5))["marge"]["rouverts"], 1)
        t.refresh_from_db()
        self.assertEqual(t.statut, "OUVERT")

    def test_ticket_clos_par_une_personne_jamais_rouvert(self):
        self.facture("C1", "130000", "F1")
        _run_financial_evaluation(2026, 10)
        T.generer_tickets(date(2026, 11, 2))
        u = get_user_model().objects.create_user(username="m", email="m@t.sn", password="x", role="manager")
        t = Ticket.objects.get()
        T.agir(t, "clore", u, {"cloture": "RESOLU", "commentaire": "Réclamé", "gain_valide": "25 000"})
        t.refresh_from_db()
        self.assertEqual(t.gain_valide, Decimal("25000"))
        self.assertEqual(T.generer_tickets(date(2026, 11, 3))["marge"]["rouverts"], 0)
        self.assertEqual(Ticket.objects.get().statut, "CLOS")

    def test_estimation_seule_ne_cree_pas_de_ticket(self):
        FinancialEvaluation.objects.create(site=self.site, year=2026, month=10, marge=Decimal("-5"), marge_statut="NOK",
                                           calculation_source="ESTIMATION_ONLY")
        self.assertEqual(T.generer_tickets(date(2026, 11, 2))["marge"]["crees"], 0)


class TicketsCertificationTests(Base):
    def test_facture_en_anomalie_puis_decision(self):
        inv = self.facture("C1", "90000", "F9")
        cb = CertificationBatch.objects.create(import_batch=self.batch, status="DONE")
        res = CertificationResult.objects.create(cert_batch=cb, invoice=inv, site=self.site, status=S.NEEDS_REVIEW)
        today = date(2026, 11, 2)
        self.assertEqual(T.generer_tickets(today)["certification"]["crees"], 1)
        t = Ticket.objects.get(source=Ticket.Source.CERTIFICATION)
        self.assertEqual((t.montant_en_jeu, t.responsable_role), (Decimal("90000"), "CERTIFICATION"))
        CertificationResult.objects.filter(pk=res.pk).update(status=S.CERTIFIED_FMS, decision_validation="APPROVED")
        self.assertEqual(T.generer_tickets(today)["certification"]["clos_auto"], 1)

    def test_facture_certifiee_ignoree(self):
        inv = self.facture("C1", "90000", "F9")
        cb = CertificationBatch.objects.create(import_batch=self.batch, status="DONE")
        CertificationResult.objects.create(cert_batch=cb, invoice=inv, site=self.site, status=S.CERTIFIED_FMS)
        self.assertEqual(T.generer_tickets(date(2026, 11, 2))["certification"]["crees"], 0)


class ApiTests(Base):
    def setUp(self):
        super().setUp()
        self.facture("C1", "130000", "F1")
        _run_financial_evaluation(2026, 10)
        T.generer_tickets(date(2026, 11, 2))
        U = get_user_model()
        self.analyste = U.objects.create_user(username="a", email="a@t.sn", password="x", role="analyst")
        self.manager = U.objects.create_user(username="m", email="m@t.sn", password="x", role="manager")
        self.bo = U.objects.create_user(username="b", email="b@t.sn", password="x", role="bo")
        self.c = APIClient()
        self.t = Ticket.objects.get()

    def test_accueil(self):
        self.c.force_authenticate(self.analyste)
        r = self.c.get("/api/esco/accueil/")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d["marge"]["periode"], "2026-10")
        self.assertEqual(d["marge"]["marge_grid"], -30000.0)
        self.assertEqual(d["marge"]["nb_sites_nok"], 1)
        self.assertFalse(d["marge"]["carburant"]["disponible"])
        self.assertFalse(d["marge"]["om"]["disponible"])
        self.assertEqual(d["en_jeu"]["montant"], 30000.0)
        self.assertFalse(d["recupere"]["disponible"])
        self.assertFalse(d["certification"]["disponible"])
        self.assertEqual(len(d["actions"]), 1)
        self.assertEqual(d["perimetre_sites"], Site.objects.filter(country="sen").count())
        self.assertIsNone(d["actions"][0]["region"])                       # zone non renseignée : rien d'inventé
        self.assertFalse(d["actions"][0]["reclame"])
        Site.objects.filter(site_id="DKR_0001").update(zone="NDM")
        self.assertEqual(self.c.get("/api/esco/accueil/").json()["actions"][0]["region"], "Ndioum")
        self.assertEqual(self.c.get("/api/esco/tickets/").json()["results"][0]["region"], "Ndioum")
        Site.objects.create(site_id="ABJ_0001", name="Autre pays", country="civ")
        self.assertEqual(self.c.get("/api/esco/accueil/").json()["perimetre_sites"], d["perimetre_sites"])
        cles = {s["cle"] for s in d["fraicheur"]["sources"]}
        self.assertTrue({"factures_senelec", "efms", "closing_carburant", "estimation", "fuel_enoc"} <= cles)
        self.assertEqual(next(s for s in d["fraicheur"]["sources"] if s["cle"] == "efms")["etat"], "JAMAIS")

    def test_role_bo_refuse(self):
        self.c.force_authenticate(self.bo)
        self.assertEqual(self.c.get("/api/esco/accueil/").status_code, 403)

    def test_analyste_prend_mais_ne_valide_pas_de_gain(self):
        self.c.force_authenticate(self.analyste)
        url = f"/api/esco/tickets/{self.t.pk}/action/"
        self.assertEqual(self.c.post(url, {"action": "prendre"}, format="json").status_code, 200)
        r = self.c.post(url, {"action": "clore", "cloture": "RESOLU", "commentaire": "ok", "gain_valide": 10}, format="json")
        self.assertEqual(r.status_code, 403)
        r = self.c.post(url, {"action": "clore", "cloture": "RESOLU", "commentaire": "ok"}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["statut"], "CLOS")
        actions = list(TicketEvenement.objects.filter(ticket=self.t).values_list("action", flat=True))
        self.assertEqual(actions, ["CREATION", "PRISE_EN_CHARGE", "CLOTURE"])

    def test_manager_valide_gain_et_recupere(self):
        self.c.force_authenticate(self.manager)
        url = f"/api/esco/tickets/{self.t.pk}/action/"
        self.assertEqual(self.c.post(url, {"action": "clore", "cloture": "RESOLU"}, format="json").status_code, 400)
        r = self.c.post(url, {"action": "clore", "cloture": "RESOLU", "commentaire": "Avoir Sénélec",
                              "gain_valide": "12500,5"}, format="json")
        self.assertEqual(r.status_code, 200)
        Ticket.objects.filter(pk=self.t.pk).update(clos_le=self.t.cree_le)
        d = self.c.get("/api/esco/accueil/").json()
        self.assertEqual(d["recupere"]["montant"], 12500.5)

    def test_liste_paginee_et_filtres(self):
        self.c.force_authenticate(self.analyste)
        d = self.c.get("/api/esco/tickets/?source=MARGE_NOK&page_size=10").json()
        self.assertEqual(d["count"], 1)
        self.assertEqual(self.c.get("/api/esco/tickets/?statut=CLOS").json()["count"], 0)
        det = self.c.get(f"/api/esco/tickets/{self.t.pk}/").json()
        self.assertEqual(det["evenements"][0]["par"], "Automatique")

    def test_echeance_depassee(self):
        Ticket.objects.filter(pk=self.t.pk).update(echeance=date.today() - timedelta(days=1))
        self.c.force_authenticate(self.analyste)
        d = self.c.get("/api/esco/accueil/").json()
        self.assertEqual(d["en_jeu"]["nb_en_retard"], 1)
        self.assertTrue(d["actions"][0]["en_retard"])


class SourcesTests(Base):
    def setUp(self):
        super().setUp()
        from fuel_tracking.models import FuelImportBatch
        from pilotage_grid.models import PilotageDataset

        U = get_user_model()
        self.analyste = U.objects.create_user(username="a", email="a@t.sn", password="x", role="analyst")
        self.bo = U.objects.create_user(username="b", email="b@t.sn", password="x", role="bo")
        FuelImportBatch.objects.create(source_type="CLOSING", file_name="closing.xlsx", file_hash="h", status="ACCEPTED",
                                       rows_accepted=3332, rows_rejected=45)
        PilotageDataset.objects.create(key="paiements", version=1, is_active=True, data={}, checksum="c",
                                       source_file="bap.xlsx")
        self.c = APIClient()

    def test_sources_et_journal(self):
        self.c.force_authenticate(self.analyste)
        r = self.c.get("/api/esco/sources/")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        par_cle = {s["cle"]: s for s in d["sources"]}
        self.assertEqual(par_cle["pilotage_paiements"]["etat"], "A_JOUR")
        self.assertEqual(par_cle["pilotage_tarifs"]["etat"], "JAMAIS")   # jamais affiché « à jour » sans trace
        self.assertEqual(par_cle["optimisation"]["etat"], "JAMAIS")
        self.assertEqual(par_cle["factures_senelec"]["mode"], "Fichier")
        self.assertEqual(d["nb_a_jour"] + d["nb_en_retard"] + d["nb_bloquees"] + d["nb_jamais"], len(d["sources"]))
        self.assertEqual(d["dernier_import_carburant"]["lignes_rejetees"], 45)
        sources_journal = {l["source"] for l in d["journal"]}
        self.assertIn("Carburant · CLOSING", sources_journal)
        self.assertIn("Pilotage GRID · Paiements (BAP)", sources_journal)

    def test_estimation_en_echec_bloquee(self):
        from estimation.models import EstimationBatch

        EstimationBatch.objects.create(year=2026, month=7, status=EstimationBatch.Status.FAILED)
        self.c.force_authenticate(self.analyste)
        d = self.c.get("/api/esco/sources/").json()
        est = next(s for s in d["sources"] if s["cle"] == "estimation")
        self.assertTrue(est["en_echec"])
        self.assertGreaterEqual(d["nb_bloquees"], 1)

    def test_role_bo_refuse(self):
        self.c.force_authenticate(self.bo)
        self.assertEqual(self.c.get("/api/esco/sources/").status_code, 403)


class RolesEscoTests(TestCase):
    def test_matrice_maquette(self):
        from esco import droits as D

        self.assertEqual(D.niveau("CERTIFICATION", "FACTURATION"), "VALIDATION")
        self.assertIsNone(D.niveau("CERTIFICATION", "FINANCIER"))
        self.assertTrue(D.peut("GRID_MANAGER", "ENERGIE", "EDITION"))
        self.assertFalse(D.peut("NRJ_DESK", "ENERGIE", "VALIDATION"))
        self.assertFalse(D.peut("", "PILOTAGE", "LECTURE"))
        self.assertEqual(D.niveau("ADMIN", "ADMIN"), "EDITION")

    def test_api_roles_et_utilisateur(self):
        U = get_user_model()
        a = U.objects.create_user(username="a", email="a@t.sn", password="x", role="analyst", role_esco="GRID_MANAGER")
        U.objects.create_user(username="b", email="b@t.sn", password="x", role="analyst")
        c = APIClient()
        c.force_authenticate(a)
        d = c.get("/api/esco/roles/").json()
        gm = next(r for r in d["roles"] if r["cle"] == "GRID_MANAGER")
        self.assertEqual(gm["nb_utilisateurs"], 1)
        self.assertEqual(gm["droits"]["ENERGIE"], "VALIDATION")
        self.assertEqual(d["nb_sans_role"], 1)
        self.assertTrue(d["applique_aux_ecrans"])


class TicketsMvp1Tests(Base):
    def test_non_parvenue(self):
        from esco.services.tickets_mvp1 import anomalies_non_parvenues
        from pilotage_grid.models import PilotageDataset

        PilotageDataset.objects.create(key="sites", version=1, is_active=True, checksum="c", data={
            "sites": [["DKR_0001", "Un"], ["DKR_0002", "Deux"], ["SANS_ID_1", ""]],
            "gp": [["2026-09-01", "00", [0, 0], [50000, 70000]], ["2026-12-10", "33", [100, 100], [0, 0]],
                   ["2026-01-01", "00", [0], [9000]]]})
        a = anomalies_non_parvenues(date(2026, 12, 23))
        self.assertEqual(set(a), {"DKR_0001"})       # facture récente et « sans Site_ID » ignorés
        self.assertEqual(a["DKR_0001"]["montant_en_jeu"], 120000)
        self.assertEqual(a["DKR_0001"]["site"], self.site)
        self.assertEqual(a["DKR_0001"]["responsable_role"], Ticket.Role.NRJ_DESK)

    def test_penalites_seuil(self):
        from esco.services.tickets_mvp1 import anomalies_penalites

        inv = self.facture("C1", "130000", "F1")
        ms = inv.months.get()
        ms.montant_cosinus_phi, ms.penalite_abonnement_calculee = Decimal("7000"), Decimal("1000")
        ms.save()
        cos, pui = anomalies_penalites()
        self.assertEqual(cos["DKR_0001"]["montant_en_jeu"], Decimal("7000"))
        self.assertEqual(cos["DKR_0001"]["responsable_role"], Ticket.Role.OM)
        self.assertEqual(pui, {})                      # 1 000 F < 5 000 F

    def test_source_absente_ne_ferme_rien(self):
        from esco.services.tickets_mvp1 import generer_tickets_mvp1

        t = Ticket.objects.create(source=Ticket.Source.NON_PARVENUE, cle_source="DKR_0001", site_code="DKR_0001",
                                  probleme="x", responsable_role=Ticket.Role.NRJ_DESK)
        r = generer_tickets_mvp1(date(2026, 12, 23))
        self.assertIn("ignoree", r["non_parvenues"])   # jeu « sites » non importé
        t.refresh_from_db()
        self.assertEqual(t.statut, Ticket.Statut.OUVERT)


class AlertesMailTests(TestCase):
    def test_un_mail_par_responsable(self):
        from django.core import mail
        from esco.services.alertes import envoyer_alertes

        U = get_user_model()
        gm = U.objects.create_user(username="g", email="g@t.sn", password="x", role="analyst", role_esco="GRID_MANAGER")
        U.objects.create_user(username="s", email="s@t.sn", password="x", role="analyst")   # sans rôle ESCO : rien
        U.objects.create_user(username="o", email="o@t.sn", password="x", role="analyst", role_esco="OM")  # aucun ticket
        Ticket.objects.create(source=Ticket.Source.TARIF_OPTIMISABLE, cle_source="contrat:1", site_code="DKR_1",
                              probleme="Contrat optimisable", responsable_role=Ticket.Role.GRID_MANAGER,
                              montant_en_jeu=Decimal("80000"), echeance=date(2020, 1, 1))
        Ticket.objects.create(source=Ticket.Source.MARGE_NOK, cle_source="k", site_code="DKR_2", probleme="Marge",
                              responsable_role=Ticket.Role.GRID_MANAGER, statut=Ticket.Statut.CLOS)
        r = envoyer_alertes()
        self.assertEqual((r["envoyes"], r["sans_ticket"]), (1, 1))
        self.assertEqual(mail.outbox[0].to, [gm.email])
        self.assertIn("1 en retard", mail.outbox[0].subject)
        self.assertIn("EN RETARD", mail.outbox[0].body)


class ValidationTicketParRoleTests(TestCase):
    """Validation d'un ticket : admin / manager, ou rôle ESCO avec « Validation » sur le module de la source."""

    def test_valide_ticket(self):
        from esco.droits import valide_ticket
        U = get_user_model()
        gm = U.objects.create_user(username="gm", email="gm@ex.sn", password="x", role="analyst", role_esco="GRID_MANAGER")
        carb = U.objects.create_user(username="carb", email="carb@ex.sn", password="x", role="analyst", role_esco="CARBURANT")
        sans = U.objects.create_user(username="sans", email="sans@ex.sn", password="x", role="analyst")
        mgr = U.objects.create_user(username="mgr", email="mgr@ex.sn", password="x", role="manager")
        self.assertTrue(valide_ticket(gm, "TARIF_OPTIMISABLE"))
        self.assertFalse(valide_ticket(gm, "FUEL_RUPTURE"))
        self.assertTrue(valide_ticket(carb, "FUEL_RUPTURE"))
        self.assertFalse(valide_ticket(sans, "TARIF_OPTIMISABLE"))
        self.assertTrue(valide_ticket(mgr, "FUEL_RUPTURE"))


class AuditDeploiementTests(TestCase):
    """La commande d'audit tourne sur une base vide sans écrire et sans planter."""

    def test_audit_lecture_seule(self):
        from io import StringIO

        from django.core.management import call_command

        avant = Ticket.objects.count()
        out = StringIO()
        call_command("audit_deploiement_esco", stdout=out)
        texte = out.getvalue()
        self.assertIn("1. Migrations", texte)
        self.assertIn("Résumé", texte)
        self.assertIn("aucun rôle ESCO attribué", texte)
        self.assertEqual(Ticket.objects.count(), avant)

"""Écrans GRID de la maquette (28/12/2026) : colonnes de tickets, réclamation, ticket manuel, blocs de lecture."""
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from billing.models import MonthlySynthesis
from certification.models import CertificationBatch, CertificationResult
from core.models import Site
from esco.models import Ticket
from esco.services import ecrans as ECR
from esco.services import tickets as T
from esco.tests import Base
from financial.models import FinancialFeeRule
from estimation.models import EstimationBatch
from pilotage_grid.models import PgInvoice, PgInvoiceFact, PgSite


class EcransBase(Base):
    def setUp(self):
        super().setUp()
        U = get_user_model()
        self.admin = U.objects.create_user(username="adm", email="adm@t.local", password="x", role="admin")
        self.api = APIClient()
        self.api.force_authenticate(self.admin)

    def ouvrir(self, **k):
        return self.api.post("/api/esco/tickets/", {"source": "NON_PARVENUE", "site_code": "dkr_0001", "probleme": "Facture absente", **k}, format="json")


class TicketsTests(EcransBase):
    def test_reclamer_change_de_colonne_puis_rouvrir_remet_a_zero(self):
        t = self.ouvrir(montant_en_jeu="1 000").json()
        s = self.api.get("/api/esco/tickets/synthese/").json()
        self.assertEqual({c["cle"]: c["nb"] for c in s["colonnes"]}, {"A_QUALIFIER": 1, "EN_COURS": 0, "RECLAME": 0, "CLOS": 0})
        url = f"/api/esco/tickets/{t['id']}/action/"
        r = self.api.post(url, {"action": "reclamer", "commentaire": "courrier du 28/12"}, format="json").json()
        self.assertTrue(r["reclame"])
        self.assertEqual(r["statut"], "EN_COURS")
        self.assertIn("courrier du 28/12", r["evenements"][-1]["detail"])
        self.assertEqual(self.api.get("/api/esco/tickets/", {"colonne": "RECLAME"}).json()["count"], 1)
        self.assertEqual(self.api.get("/api/esco/tickets/", {"colonne": "EN_COURS"}).json()["count"], 0)
        self.assertEqual(self.api.get("/api/esco/tickets/").json()["count"], 1)          # toujours ouvert pour le reste
        self.api.post(url, {"action": "clore", "cloture": "RESOLU", "commentaire": "reçue", "gain_valide": "500"}, format="json")
        s = self.api.get("/api/esco/tickets/synthese/").json()
        self.assertEqual({c["cle"]: c["nb"] for c in s["colonnes"]}["CLOS"], 1)
        self.assertEqual((s["recupere_mois"], s["nb_clos_90j"], s["montant_en_jeu"]), (500.0, 1, None))
        r = self.api.post(url, {"action": "rouvrir", "commentaire": "erreur"}, format="json").json()
        self.assertFalse(r["reclame"])

    def test_ticket_manuel_jamais_ferme_par_la_machine(self):
        self.ouvrir()
        T.synchroniser_source("NON_PARVENUE", {}, lambda cles: set())
        self.assertEqual(Ticket.objects.get().statut, "OUVERT")

    def test_ticket_manuel_refus(self):
        for corps, attendu in (({"site_code": "XXX_9999"}, "Site inconnu"), ({"probleme": " "}, "Décrivez"), ({"montant_en_jeu": "-5"}, "Montant"),
                               ({"montant_en_jeu": "NaN"}, "Montant"), ({"source": "AUTRE"}, "Type")):
            r = self.ouvrir(**corps)
            self.assertEqual(r.status_code, 400, corps)
            self.assertIn(attendu, r.json()["detail"])
        self.assertEqual(Ticket.objects.count(), 0)

    def test_droits_d_ouverture_selon_la_matrice(self):
        U = get_user_model()
        for role, attendu in (("NRJ_DESK", 201), ("CERTIFICATION", 201), ("DIRECTION", 403), ("OM", 403), ("", 403)):
            u = U.objects.create_user(username=f"u{role}", email=f"u{role}@t.local", password="x", role="analyst", role_esco=role)
            self.api.force_authenticate(u)
            self.assertEqual(self.ouvrir().status_code, attendu, role)

    def test_tickets_non_chiffres_apres_les_montants(self):
        self.ouvrir()
        self.ouvrir(montant_en_jeu="5000")
        self.assertEqual([t["montant_en_jeu"] for t in self.api.get("/api/esco/tickets/").json()["results"]], [5000.0, None])
        self.assertEqual([t["montant_en_jeu"] for t in self.api.get("/api/esco/accueil/").json()["actions"]], [5000.0, None])

    def test_filtre_famille(self):
        self.ouvrir()
        self.ouvrir(source="PENALITE_COSPHI")
        self.assertEqual(self.api.get("/api/esco/tickets/", {"famille": "COSPHI_PUISSANCE"}).json()["count"], 1)
        self.assertEqual(self.api.get("/api/esco/tickets/synthese/", {"famille": "FACTURATION"}).json()["nb_ouverts"], 1)

    def test_delai_de_cloture_none_sans_ticket_clos(self):
        self.assertIsNone(self.api.get("/api/esco/tickets/synthese/").json()["delai_cloture_j"])


class BlocsTests(EcransBase):
    def test_tous_les_blocs_repondent_a_vide(self):
        for b in ("qualite", "paiements", "conso", "candidats", "penalites", "referentiel"):
            self.assertEqual(self.api.get(f"/api/esco/ecrans/{b}/").status_code, 200, b)
        c = self.api.get("/api/esco/ecrans/paiements/").json()["controles"]
        self.assertTrue(all(x["etat"] == "ND" and x["nb"] is None for x in c), c)
        self.assertEqual(self.api.get("/api/esco/ecrans/conso/", {"periode": "2026-13"}).status_code, 400)

    def test_paiements_controles_et_plus_anciennes(self):
        inv = self.facture("C1", "70000", "F1")
        cb = CertificationBatch.objects.create(import_batch=self.batch)
        CertificationResult.objects.create(cert_batch=cb, invoice=inv, site=self.site, status="NEEDS_REVIEW")
        PgInvoiceFact.objects.create(statut=0, porteur="Sans porteur", comptable="2026-10", region="DKR", tarif="PMP", nb=3, ttc=300)
        for n, d, st, ttc in ((1, "2026-01-01", 2, 10), (2, "2025-01-01", 4, 20), (3, "2024-01-01", 3, 30), (4, "2026-02-01", 1, 5), (5, "2026-02-01", 1, -5)):
            PgInvoice.objects.create(numero=n, contrat=7, site_id="DKR_0001", date_comptable=d, ttc=ttc, statut=st, porteur="AKTIVCO", region="DKR", tarif="PMP")
        r = ECR.controles_paiements(aujourd_hui=date(2026, 1, 11))
        c = {x["cle"]: x for x in r["controles"]}
        self.assertEqual((c["payees"]["nb"], c["payees"]["etat"]), (-2, "ECART"))
        self.assertEqual(c["annulees"]["etat"], "OK")
        self.assertEqual((c["sans_porteur"]["nb"], c["payees_non_certifiees"]["nb"]), (3, 1))
        self.assertEqual([(x["numero"], x["age_jours"]) for x in r["plus_anciennes"]], [(2, 375), (1, 10)])

    def test_penalites_bonus_et_malus_separes(self):
        for m, cos, pen in ((9, "-3000", "0"), (10, "5000", "2000")):
            self.facture("C1", "50000", f"F{m}", m=m)
            MonthlySynthesis.objects.filter(month=m).update(montant_cosinus_phi=Decimal(cos), penalite_abonnement_calculee=Decimal(pen))
        r = ECR.penalites_synthese()
        self.assertEqual((r["bonus_cosphi"], r["malus_cosphi"], r["prime_fixe"], r["a"]), (3000, 5000, 2000, "2026-10"))
        self.assertEqual((r["malus"][0]["pct_ht"], r["malus"][0]["nb_mois"]), (10.0, 1))
        self.assertIsNone(r["opportunites"])

    def test_conso_reprend_les_lignes_du_suivi_conso(self):
        self.facture("C1", "70000", "F1")
        MonthlySynthesis.objects.update(conso=Decimal("1000"))
        auj = timezone.localdate()
        prec = auj.replace(day=1) - timedelta(days=1)
        EstimationBatch.objects.create(year=prec.year, month=prec.month, status="DONE", total=5)
        r = self.api.get("/api/esco/ecrans/conso/").json()
        self.assertEqual((r["periode"], r["kpis"]["facturee_kwh"]), ("2026-10", 1000.0))
        self.assertIsNone(r["kpis"]["efms_kwh"])                       # absent ≠ 0
        self.assertEqual([l["libelle"] for l in r["lots"]][-1], "Terminé")
        self.assertEqual(r["lots"][0]["libelle"], "Non lancé")

    def test_historique_d_un_site(self):
        self.facture("C1", "70000", "F1")
        MonthlySynthesis.objects.update(conso=Decimal("1000"))
        inv = MonthlySynthesis.objects.get().source
        CertificationResult.objects.create(cert_batch=CertificationBatch.objects.create(import_batch=self.batch), invoice=inv,
                                           site=self.site, status="CERTIFIED_FMS")
        r = ECR.historique_site("dkr_0001", aujourd_hui=date(2026, 12, 5))["lignes"]
        self.assertEqual([(x["periode"], x["facturee_kwh"], x["cout_kwh"]) for x in r], [("2026-10", 1000.0, 70.0)])
        self.assertIsNone(r[0]["efms_kwh"])
        self.assertIsNone(r[0]["litres_ge"])                           # absent ≠ 0
        self.assertTrue(r[0]["certification"])
        self.assertEqual(self.api.get("/api/esco/ecrans/historique/").status_code, 400)

    def test_certification_triee_par_montant(self):
        cb = CertificationBatch.objects.create(import_batch=self.batch)
        for n, ttc in (("F1", "10"), ("F2", "900"), ("F3", None)):
            inv = self.facture("C1", "10", n)
            type(inv).objects.filter(pk=inv.pk).update(montant_ttc=ttc and Decimal(ttc))
            CertificationResult.objects.create(cert_batch=cb, invoice=inv, site=self.site, status="NEEDS_REVIEW")
        r = self.api.get("/api/certification/results/", {"tri": "montant"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["results"][0]["invoice"], CertificationResult.objects.get(invoice__numero_facture="F2").invoice_id)

    def test_candidats_efficacite_au_dessus_de_la_reference_et_pas_deja_traites(self):
        from financial.views import _run_financial_evaluation
        from pilotage_grid.models import PilotageDataset
        self.facture("C1", "70000", "F1")
        MonthlySynthesis.objects.update(conso=Decimal("1000"))
        FinancialFeeRule.objects.update(cible_kwh_j=Decimal("20"))
        _run_financial_evaluation(2026, 10)
        ds = PilotageDataset.objects.create(key="efficacite", version=1, is_active=True, data={"sites": []})
        r = ECR.candidats_efficacite()
        self.assertEqual((r["nb"], r["lignes"][0]["reference_kwh"]), (1, 620.0))        # 31 j × 20 kWh
        self.assertEqual(r["lignes"][0]["gain_an"], 380 * 12 * 70)                      # 70 F / kWh
        ds.data = {"sites": [["DKR_0001"] + [None] * 9 + [0]]}
        ds.save()
        self.assertEqual(ECR.candidats_efficacite()["nb"], 0)

    def test_referentiel_sites_inconnus_et_valeurs_a_fusionner(self):
        Site.objects.create(site_id="KLK_0002", name="K", zone="KLD", raccordement_grid="Off grid")
        Site.objects.create(site_id="KLK_0003", name="L", zone="KLK", raccordement_grid="Off-Grid")
        for k in ("DKR_0001", "ZIG_0009", "SANS_ID · 12"):
            PgSite.objects.create(site_key=k, region="DKR", tarif="PMP", tension="BT", porteur="AKTIVCO")
        r = ECR.ecarts_referentiel()
        pg = next(l for l in r["lignes"] if l["source"] == "Pilotage GRID")
        self.assertEqual((pg["nb"], pg["inconnus"], pg["exemples"], pg["etat"]), (2, 1, ["ZIG_0009"], "ECART"))
        self.assertEqual(r["contrats_sans_site"], 1)
        self.assertEqual(next(x for x in r["regions"] if x["code"] == "KLK")["autres_zones"], [{"zone": "KLD", "nb": 1}])
        self.assertEqual([f["champ"] for f in r["a_fusionner"]], ["Raccordement"])

    def test_accueil_periode_choisie_et_leviers(self):
        from financial.views import _run_financial_evaluation
        self.facture("C1", "70000", "F9", m=9)
        self.facture("C1", "150000", "F10", m=10)
        for m in (9, 10):
            _run_financial_evaluation(2026, m)
        d = self.api.get("/api/esco/accueil/").json()
        self.assertEqual((d["marge"]["periode"], d["periodes"]), ("2026-10", ["2026-10", "2026-09"]))
        self.assertEqual(self.api.get("/api/esco/accueil/", {"periode": "2026-09"}).json()["marge"]["marge_grid"], 30000.0)
        self.assertTrue({"cosphi", "prime_fixe"} <= {l["cle"] for l in d["leviers"]})
        q = {l["cle"]: l for l in self.api.get("/api/esco/ecrans/qualite/").json()["lignes"]}
        self.assertEqual((q["cause_bo"]["nb"], q["cause_bo"]["total"]), (0, 1))
        self.assertIsNone(q["modele_ge"]["pct"])

    def test_activite_des_comptes(self):
        r = self.api.get("/api/esco/roles/").json()
        self.assertIsNone(r["actifs_30j"])                             # aucune connexion connue : non disponible, pas 0
        get_user_model().objects.filter(pk=self.admin.pk).update(last_login=timezone.now())
        self.assertEqual(self.api.get("/api/esco/roles/").json()["actifs_30j"], 1)

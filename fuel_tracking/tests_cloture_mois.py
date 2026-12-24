"""Clôture carburant (vue Direction) : gel + envoi Finance, continuité M-1, export ERP, certification gelée (23/12/2026)."""
from datetime import datetime, timezone as tz
from io import BytesIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from openpyxl import load_workbook
from rest_framework.test import APIClient

from fuel_tracking.models import ClotureCarburantMois as C
from fuel_tracking.services import cloture_mois as CL

DONNEES = {
    "chiffres": {k: {"libelle": lib, "valeur": v} for (k, lib), v in zip(CL.LIGNES_FINANCE, [30, 169884, 28178, 108749, 83830, 209720, 367264, 136935])},
    "sites": [{"site_id": "DKR_1", "site_name": "Un", "zone": "DAKAR", "stock_fin_l": 500.0, "variation_l": 120.0, "certification": "CERTIFIE", "valeur_certifiee_l": 120.0},
              {"site_id": "THS_2", "site_name": "Deux", "zone": "THIES", "stock_fin_l": None, "variation_l": None, "certification": None, "valeur_certifiee_l": None}],
    "sites_non_traites": 325, "vue": {},
}


def client(**champs):
    U = get_user_model()
    u = U.objects.create_user(username=champs.pop("username", "u"), email=champs.pop("email", "u@ex.sn"), password="x", **champs)
    c = APIClient()
    c.force_authenticate(u)
    return c, u


@override_settings(FUEL_FINANCE_DESTINATAIRES=["finance@ex.sn"], FUEL_PRIX_LITRE_FCFA="636",
                   EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class ClotureTests(TestCase):
    def setUp(self):
        p = mock.patch.object(CL, "donnees_ecran", return_value=DONNEES)
        p.start()
        self.addCleanup(p.stop)

    def test_droits(self):
        c, _ = client(username="an", email="an@ex.sn", role="analyst")
        r = c.post("/api/fuel-tracking/cloture/envoyer/", {"mois": "2026-11"}, format="json")
        self.assertEqual(r.status_code, 403)
        self.assertFalse(c.get("/api/fuel-tracking/cloture/?mois=2026-11").json()["peut_envoyer"])
        fm, _ = client(username="fm", email="fm@ex.sn", role="analyst", role_fuel="FUEL_MANAGER")
        self.assertTrue(fm.get("/api/fuel-tracking/cloture/?mois=2026-11").json()["peut_envoyer"])
        esco, _ = client(username="ca", email="ca@ex.sn", role="analyst", role_esco="CARBURANT")
        self.assertTrue(esco.get("/api/fuel-tracking/cloture/?mois=2026-11").json()["peut_envoyer"])

    def test_envoi_gele_le_mois_et_envoie_le_mail(self):
        c, _ = client(username="fm", email="fm@ex.sn", role="analyst", role_fuel="FUEL_MANAGER")
        r = c.post("/api/fuel-tracking/cloture/envoyer/", {"mois": "2026-11"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertTrue(d["gele"])
        self.assertEqual(d["envoi"]["mail_statut"], "ENVOYE")
        self.assertEqual(d["envoi"]["sites_non_traites"], 325)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["finance@ex.sn"])
        self.assertIn("325 site(s) non certifié(s)", mail.outbox[0].body)
        nom, contenu, _type = mail.outbox[0].attachments[0]
        wb = load_workbook(BytesIO(contenu))
        self.assertEqual(wb["Finance"]["B5"].value, 108749)
        # deuxième envoi refusé : le mois est gelé
        self.assertEqual(c.post("/api/fuel-tracking/cloture/envoyer/", {"mois": "2026-11"}, format="json").status_code, 409)
        # fichier Finance téléchargeable par tout utilisateur connecté
        an, _ = client(username="an", email="an@ex.sn", role="analyst")
        self.assertEqual(an.get("/api/fuel-tracking/cloture/export-finance/?mois=2026-11").status_code, 200)

    @override_settings(FUEL_FINANCE_DESTINATAIRES=[])
    def test_sans_destinataire_le_mois_est_gele_quand_meme(self):
        c, _ = client(username="ad", email="ad@ex.sn", role="admin")
        d = c.post("/api/fuel-tracking/cloture/envoyer/", {"mois": "2026-11"}, format="json").json()
        self.assertEqual(d["envoi"]["mail_statut"], "NON_CONFIGURE")
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(C.objects.filter(mois="2026-11").exists())

    def test_gel_j_plus_5_parametrable(self):
        """Addendum v1.2.1 E1 : envoi Finance après J+5 (FUEL_GEL_FINANCE_JOURS), pas avant."""
        from datetime import date

        c, _ = client(username="ad", email="ad@ex.sn", role="admin")
        e = c.get("/api/fuel-tracking/cloture/?mois=2026-11").json()
        self.assertEqual((e["jours_gel"], e["date_gel_finance"], e["envoi_possible_le"]), (5, "2026-12-05", "2026-12-06"))
        with mock.patch("fuel_tracking.services.cloture_mois.timezone.localdate", return_value=date(2026, 12, 5)):
            r = c.post("/api/fuel-tracking/cloture/envoyer/", {"mois": "2026-11"}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("06/12/2026", r.json()["detail"] if "detail" in r.json() else str(r.json()))
        with mock.patch("fuel_tracking.services.cloture_mois.timezone.localdate", return_value=date(2026, 12, 6)):
            self.assertEqual(c.post("/api/fuel-tracking/cloture/envoyer/", {"mois": "2026-11"}, format="json").status_code, 200)
        with override_settings(FUEL_GEL_FINANCE_JOURS=3):
            self.assertEqual(CL.date_gel_finance("2026-12"), date(2027, 1, 3))

    def test_mois_en_cours_refuse(self):
        c, _ = client(username="ad", email="ad@ex.sn", role="admin")
        from django.utils import timezone

        mois = timezone.localdate().strftime("%Y-%m")
        self.assertEqual(c.post("/api/fuel-tracking/cloture/envoyer/", {"mois": mois}, format="json").status_code, 400)

    def test_continuite_m1_demande_une_justification(self):
        C.objects.create(mois="2026-10", chiffres={"estimation_conso_mois_l": {"valeur": 80000}, "estimation_stock_fin_l": {"valeur": 367264}})
        c, _ = client(username="ad", email="ad@ex.sn", role="admin")
        r = c.post("/api/fuel-tracking/cloture/envoyer/", {"mois": "2026-11"}, format="json")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["ecarts_m1"][0]["ecart_l"], 3830.0)
        r = c.post("/api/fuel-tracking/cloture/envoyer/", {"mois": "2026-11", "justification": "relevé tardif DKR_1"}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["envoi"]["justification"], "relevé tardif DKR_1")

    def test_export_erp(self):
        c, _ = client(username="ad", email="ad@ex.sn", role="admin")
        self.assertEqual(c.get("/api/fuel-tracking/cloture/export-erp/?mois=2026-11").status_code, 409)   # mois non gelé
        c.post("/api/fuel-tracking/cloture/envoyer/", {"mois": "2026-11"}, format="json")
        r = c.get("/api/fuel-tracking/cloture/export-erp/?mois=2026-11")
        self.assertEqual(r.status_code, 200)
        ws = load_workbook(BytesIO(r.content))["Stock valorisé"]
        self.assertEqual([ws["E2"].value, ws["F2"].value, ws["G2"].value], [500, 636, 318000])
        self.assertIsNone(ws["G3"].value)   # stock inconnu : pas de valeur inventée
        self.assertEqual(c.get("/api/fuel-tracking/cloture/?mois=2026-11").json()["export_erp"]["nb"], 1)

    def test_certification_refusee_sur_mois_gele(self):
        from fuel_tracking.models import FuelStockBalance as B

        C.objects.create(mois="2026-11", chiffres={})
        b = mock.Mock(pk=1, observation_end=datetime(2026, 11, 30, 23, 59, tzinfo=tz.utc))
        c, _ = client(username="ad", email="ad@ex.sn", role="admin")
        with mock.patch.object(B.objects, "filter", return_value=mock.Mock(first=lambda: b)):
            r = c.post("/api/fuel-tracking/stock/bilans/1/certifier/", {"decision": "CERTIFIER"}, format="json")
        self.assertEqual(r.status_code, 409)

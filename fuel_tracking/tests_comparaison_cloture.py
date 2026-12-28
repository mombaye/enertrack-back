"""Clôture en double (addendum v1.2.1 § 13) : export Finance EnerTrack comparé au fichier de clôture Excel, site par site."""
import io
from datetime import date, datetime
from io import StringIO
import tempfile

from django.core.management import call_command
from django.test import TestCase, override_settings
from openpyxl import Workbook

from fuel_tracking.services import chaine_comptable as CC
from fuel_tracking.services import comparaison_cloture as CMP
from fuel_tracking.tests_chaine_comptable import Sources, admin, demarrage, liv, rel

D = date
ENTETE = ["N°", "ID du site", "Nom du site", "Date de Relevé Initiale", "Qtité laissée à la date du relevé", "Total Livraison",
          "Qté volée", "Qté vidangée / Fuite / écart de stock", "Date de Relevé Finale", "Qtité laissée à la date du relevé",
          "Estimation Qté laissée au premier jour de DECEMBRE 2026", "Estimation Consommation Mois de NOVEMBRE 2026",
          "Estimation Consommation Mois de DECEMBRE 2026", "Estimation Qté laissée au dernier jour de DECEMBRE 2026"]


def fichier(lignes) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Synthese conso fuel"
    ws.append(["Synthèse conso fuel — décembre 2026"])
    ws.append([])
    ws.append(ENTETE)
    for i, (sid, deb, livr, vol, conso, fin, d_rel, s_rel) in enumerate(lignes, 1):
        ws.append([i, sid, "Sim", datetime(2026, 11, 30), deb, livr, vol, 0, d_rel, s_rel, deb, 999, conso, fin])
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


@override_settings(FUEL_FINANCE_DESTINATAIRES=[])
class ComparaisonTests(TestCase):
    def setUp(self):
        # SIM_01 : 600 + 400 − 380 = 620 ; SIM_02 : 600, relevé 31/12 à 600, aucune livraison → conso 0
        demarrage("SIM_01")
        demarrage("SIM_02")
        with Sources({"SIM_01": [rel(D(2026, 12, 31), 380)], "SIM_02": [rel(D(2026, 12, 31), 600)]}, {"SIM_01": [liv(D(2026, 12, 10))]}, th={}):
            CC.calculer_mois("2026-12", au=D(2027, 1, 5))

    def test_colonnes_du_mois_et_resultats(self):
        f = fichier([("SIM_01", 600, 400, 0, 630, 370, datetime(2026, 12, 31), 370),        # 10 L d'écart : concordant
                     ("SIM_02", 600, 200, 0, 300, 500, datetime(2026, 12, 28), 560),        # livraison hors ENOC : écart
                     ("SIM_99", 100, 0, 0, 50, 50, None, None)])                             # absent d'EnerTrack
        lu = CMP.lire(f, "cloture.xlsx", "2026-12")
        self.assertEqual(lu["colonnes"]["conso"], "estimation consommation mois de decembre 2026")
        self.assertEqual(lu["colonnes"]["stock_releve"], "qtite laissee a la date du releve")
        r = CMP.comparer("2026-12", f, "cloture.xlsx")
        res = {y["site_id"]: y for y in r["lignes"]}
        self.assertEqual(res["SIM_01"]["resultat"], CMP.CONCORDANT)
        self.assertEqual(res["SIM_02"]["resultat"], CMP.ECART)
        self.assertEqual(res["SIM_02"]["ecarts"], {"livraisons_l": -200, "conso_l": -300, "stock_fin_l": 100})
        self.assertIn("hors ENOC", res["SIM_02"]["piste"])
        self.assertEqual(res["SIM_99"]["resultat"], CMP.ABSENT_ENERTRACK)
        self.assertEqual((r["totaux"]["conso_l_enertrack"], r["totaux"]["conso_l_excel"]), (620, 980))
        self.assertFalse(r["concordance_totale"])
        self.assertTrue(CMP.excel(r).startswith(b"PK"))

    def test_concordance_totale_commande_et_api(self):
        f = fichier([("SIM_01", 600, 400, 0, 620, 380, datetime(2026, 12, 31), 380), ("SIM_02", 600, 0, 0, 0, 600, datetime(2026, 12, 31), 600)])
        with tempfile.NamedTemporaryFile(suffix=".xlsx") as t:
            t.write(f)
            t.flush()
            out = StringIO()
            call_command("comparer_cloture_excel", "--mois", "2026-12", "--fichier", t.name, stdout=out)
            self.assertIn("CONCORDANCE TOTALE", out.getvalue())
            out = StringIO()
            call_command("comparer_cloture_excel", "--mois", "2026-12", "--fichier", t.name, "--colonnes", stdout=out)
            self.assertIn("estimation qte laissee au dernier jour de decembre 2026", out.getvalue())
        c, _ = admin()
        r = c.post("/api/fuel-tracking/chaine-comptable/comparaison/", {"mois": "2026-12"}, format="multipart")
        self.assertEqual(r.status_code, 400)   # fichier obligatoire
        from django.core.files.uploadedfile import SimpleUploadedFile

        up = SimpleUploadedFile("cloture.xlsx", f)
        r = c.post("/api/fuel-tracking/chaine-comptable/comparaison/", {"mois": "2026-12", "fichier": up}, format="multipart")
        self.assertEqual((r.status_code, r.json()["resultats"][CMP.CONCORDANT]), (200, 2))
        up = SimpleUploadedFile("cloture.xlsx", f)
        r = c.post("/api/fuel-tracking/chaine-comptable/comparaison/", {"mois": "2026-12", "fichier": up, "format": "xlsx"}, format="multipart")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content.startswith(b"PK"))

    def test_fichier_introuvable(self):
        from django.core.management.base import CommandError

        with self.assertRaisesMessage(CommandError, "Fichier introuvable"):
            call_command("comparer_cloture_excel", "--mois", "2026-12", "--fichier", "/nulle/part.xlsb", stdout=StringIO())

    def test_fichier_non_reconnu(self):
        wb = Workbook()
        wb.active.append(["rien"])
        b = io.BytesIO()
        wb.save(b)
        with self.assertRaises(CMP.FichierNonReconnu):
            CMP.comparer("2026-12", b.getvalue(), "x.xlsx")

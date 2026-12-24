"""Import de démarrage S5 (addendum v1.2.1 § 4.7) : T14, T20, ré-import, stock figé non modifiable, annulation."""
import os
import tempfile
from datetime import datetime
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from core.models import Site
from fuel_tracking.models import ClotureCarburantMois, DemarrageChaineStock, StockComptableFige
from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import import_cloture_s5 as s5

ENTETE = ["Site ID", "Nom du site", "Région O&M", "Date de relevé finale (CE)",
          "Stock à la date du relevé (CK) — borne terrain de départ",
          "Stock au 30/11 envoyé à la Finance (CM) — SF_c figé = stock au 01/12", "Total livraison novembre (BG)",
          "Relevé postérieur au 30/11 ?",
          "Livraisons du 01/12 à la date CE, déjà déclarées en novembre — à étiqueter, ne pas recompter",
          "État de fiabilisation du stock final"]
LIGNES = [
    ["DKR_0047", "CICAD01", "DAKAR", datetime(2026, 12, 4), 240.408, 240.408, 1800, "Oui", 200, "Stock de Fuel fiabilisé"],
    ["BKL_0086", "BAKEL01", "SAINT-LOUIS", datetime(2026, 11, 30), 368.538, 368.538, 0, "Non", 0, "Stock de Fuel à fiabiliser"],
    ["THS_0001", "THIES01", "THIES", datetime(2026, 11, 25), 640, 540.5, 400, "Non", 0, "Stock de Fuel fiabilisé"],
    ["BKL_0004", "ADABERE", "SAINT-LOUIS", datetime(2026, 11, 30), 0, 0, 0, "Non", 0, "Site sans GE et sans cuve"],
]


def fichier(lignes=LIGNES, entete=ENTETE):
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Import_S5"
    ws.append(entete)
    for x in lignes:
        ws.append(x)
    f = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    wb.save(f.name)
    return f.name


class ImportS5Tests(TestCase):
    def setUp(self):
        for sid in ("DKR_0047", "BKL_0086", "THS_0001"):
            Site.objects.create(site_id=sid, name=sid, capacite_cuves_l=Decimal("1000"))
        self.f = fichier()

    def tearDown(self):
        os.unlink(self.f)

    def test_t20_t14_import_fige_cm_et_pose_la_borne_terrain(self):
        r = s5.importer(self.f, controle_enoc=False)
        self.assertEqual((r["lignes"], r["crees"], r["figes_crees"]), (4, 4, 4))
        self.assertAlmostEqual(r["total_cm_l"], 240.408 + 368.538 + 540.5, places=1)
        self.assertEqual((r["releves_avant_j"], r["releves_au_j"], r["releves_apres_j"]), (1, 2, 1))
        self.assertEqual(r["sites_inconnus_referentiel"], ["BKL_0004"])
        self.assertEqual(r["sites_sans_cuve"], 1)
        f = StockComptableFige.objects.get(site_id="THS_0001", mois="2026-11")
        self.assertEqual(f.stock_fin_l, Decimal("540.500"))     # CM tel quel, pas CK
        d = DemarrageChaineStock.objects.get(site_id="DKR_0047")
        self.assertEqual((d.date_releve.isoformat(), d.stock_releve_l), ("2026-12-04", Decimal("240.408")))
        self.assertTrue(d.releve_posterieur)
        self.assertEqual(d.livraisons_declarees_l, Decimal("200.000"))
        self.assertTrue(DemarrageChaineStock.objects.get(site_id="BKL_0004").sans_cuve)
        # T14 : continuité de décembre — stock au 01/12 = SF_c(30/11) figé, contrôle à 0
        ligne = {"mois": "2026-12", "stock_debut_l": float(f.stock_fin_l), "livraisons_l": 0.0, "rajouts_retraits_l": 0.0,
                 "pertes_l": 0.0, "pertes_regularisees_l": 0.0, "conso_declaree_l": 40.5, "stock_fin_l": 500.0,
                 "bouclage_l": 0.0}
        self.assertTrue(cs.controles([ligne], float(f.stock_fin_l))["ok"])

    def test_dry_run_n_enregistre_rien(self):
        r = s5.importer(self.f, dry_run=True, controle_enoc=False)
        self.assertEqual(r["crees"], 4)
        self.assertFalse(DemarrageChaineStock.objects.exists())
        self.assertFalse(StockComptableFige.objects.exists())

    def test_reimport_identique_sans_effet_et_rafraichissement_hors_cm(self):
        s5.importer(self.f, controle_enoc=False)
        r = s5.importer(self.f, controle_enoc=False)
        self.assertEqual((r["crees"], r["mis_a_jour"], r["inchanges"], r["figes_crees"]), (0, 0, 4, 0))
        lignes = [list(x) for x in LIGNES]
        lignes[0][8] = 400   # livraisons déjà déclarées rafraîchies (version finale du suivi refueling)
        f2 = fichier(lignes)
        try:
            r = s5.importer(f2, controle_enoc=False)
        finally:
            os.unlink(f2)
        self.assertEqual(r["mis_a_jour"], 1)
        self.assertEqual(DemarrageChaineStock.objects.get(site_id="DKR_0047").livraisons_declarees_l, Decimal("400.000"))

    def test_cm_different_refuse_tout_l_import(self):
        s5.importer(self.f, controle_enoc=False)
        lignes = [list(x) for x in LIGNES]
        lignes[2][5] = 500
        lignes[0][8] = 999
        f2 = fichier(lignes)
        try:
            with self.assertRaisesMessage(s5.ImportS5Erreur, "déjà figé"):
                s5.importer(f2, controle_enoc=False)
        finally:
            os.unlink(f2)
        self.assertEqual(DemarrageChaineStock.objects.get(site_id="DKR_0047").livraisons_declarees_l, Decimal("200.000"))

    def test_doublon_identique_ignore_doublon_different_refuse(self):
        f2 = fichier(LIGNES + [["BKL_0004\t", "BKL_0004\t", None, datetime(2026, 11, 30), 0, 0, 0, "Non", 0, ""]])
        try:
            r = s5.importer(f2, dry_run=True, controle_enoc=False)
        finally:
            os.unlink(f2)
        self.assertEqual((r["lignes"], len(r["doublons_ignores"])), (4, 1))
        f3 = fichier(LIGNES + [["THS_0001", "X", None, datetime(2026, 11, 25), 640, 600, 400, "Non", 0, ""]])
        try:
            with self.assertRaisesMessage(s5.ImportS5Erreur, "en double avec d'autres valeurs"):
                s5.importer(f3, controle_enoc=False)
        finally:
            os.unlink(f3)

    def test_stock_fige_non_modifiable(self):
        s5.importer(self.f, controle_enoc=False)
        f = StockComptableFige.objects.get(site_id="THS_0001", mois="2026-11")
        f.stock_fin_l = Decimal("1")
        with self.assertRaisesMessage(ValueError, "régularisation"):
            f.save()

    def test_valeurs_absentes_jamais_lues_comme_zero(self):
        lignes = [list(x) for x in LIGNES]
        lignes[1][5] = None
        f2 = fichier(lignes)
        try:
            with self.assertRaisesMessage(s5.ImportS5Erreur, "CM vide"):
                s5.importer(f2, controle_enoc=False)
        finally:
            os.unlink(f2)
        f3 = fichier(LIGNES, ENTETE[:5])
        try:
            with self.assertRaisesMessage(s5.ImportS5Erreur, "colonnes absentes : cm"):
                s5.importer(f3, controle_enoc=False)
        finally:
            os.unlink(f3)

    def test_alertes_valeurs_hors_bornes_importees_telles_quelles(self):
        lignes = [list(x) for x in LIGNES]
        lignes[1][4] = 5263
        f2 = fichier(lignes)
        try:
            r = s5.importer(f2, controle_enoc=False)
        finally:
            os.unlink(f2)
        self.assertTrue(any("BKL_0086 : CK" in a and "capacité" in a for a in r["alertes"]))

    def test_annulation_et_verrou_apres_envoi_de_decembre(self):
        s5.importer(self.f, controle_enoc=False)
        r = s5.annuler()
        self.assertEqual(r["figes_supprimes"], 4)
        s5.importer(self.f, controle_enoc=False)
        ClotureCarburantMois.objects.create(mois="2026-12")
        with self.assertRaises(s5.ImportS5Erreur):
            s5.annuler()
        with self.assertRaises(s5.ImportS5Erreur):
            s5.importer(self.f, controle_enoc=False)

    def test_commande(self):
        out = StringIO()
        call_command("importer_cloture_s5", self.f, "--dry-run", stdout=out)
        self.assertIn("DRY-RUN", out.getvalue())
        self.assertIn("1 149,4 L", out.getvalue())
        with self.assertRaises(CommandError):
            call_command("importer_cloture_s5", stdout=StringIO())

"""Audit des données manquantes d'un mois (services/donnees_manquantes.py, commande audit_donnees_fuel) : chaque thème, les pannes de
source, l'absence d'écriture en base, les exports et le nombre de requêtes."""
import tempfile
from datetime import timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path
from unittest import mock

import openpyxl
from django.apps import apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from fuel_tracking.models import (BilanTerrain, DemarrageChaineStock as Dem, FuelEnocQualifiedMovement as EQ, FuelImportBatch, FuelImportRow,
                                  FuelSiteDailyFacts as F, FuelSiteInventory as INV, FuelStockObservation as Obs, LigneFinanceSite as L)
from fuel_tracking.services import certification_terrain as CT
from fuel_tracking.services import chaine_comptable as CC
from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import controle_enoc as K
from fuel_tracking.services import donnees_manquantes as DM
from fuel_tracking.services import stock_initial_sources as S
from fuel_tracking.tests_chaine_comptable import demarrage
from fuel_tracking.tests_corrections_2912 import declaration
from fuel_tracking.tests_corrections_decembre import dt, ticket
from fuel_tracking.tests_corrections_restantes import Base as _Base, D, _jours

AU = D(2026, 12, 29)
VRAI_TH, VRAI_GARDIENS = CC._th, S._guard_readings      # avant leur remplacement dans la base de tests


class Base(_Base):
    au = AU

    def setUp(self):
        super().setUp()
        self.k = 0
        self.trous: dict[str, set] = {}      # jours sans conso théorique, site par site
        p = mock.patch.object(CC, "_th", side_effect=lambda s, a, b: {k: {j: v for j, v in _jours(self.rythme.get(k, 20.0)).items()
                                                                         if j not in self.trous.get(k, ())} for k in s})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(timezone, "localdate", side_effect=lambda *a, **k: self.au)
        p.start()
        self.addCleanup(p.stop)

    def site(self, s, jours=28, region="Dakar", **k):
        """Site complet au départ : clôture de novembre, région, heures de marche chaque jour, du 15/11 au 28/12."""
        demarrage(s, **k)
        Dem.objects.filter(site_id=s).update(region=region, site_name=f"NOM {s}", conso_finance_l=0, fichier="S5.xlsx")
        self.k += 1
        F.objects.bulk_create(F(country="Senegal", data_id=self.k, site_id=s, date=D(2026, 11, 30) + timedelta(days=j), dg_on_runtime_h=Decimal(4))
                              for j in range(-15 if jours else 1, jours + 1))

    def audit(self, mois="2026-12", **k):
        return DM.collecter(mois, **k)

    def de(self, r, site, theme=None):
        return [x for x in r["lignes"] if x["site_id"] == site and theme in (None, x["theme"])]

    def terrain(self, s, jour, litres=None, cm=None, **k):
        return Obs.objects.create(source_type="ENOC_TERRAIN", source_event_id=f"REL:{Obs.objects.count()}", site_id=s, observation_datetime=dt(jour),
                                  level_value=cm or litres, level_unit="CM" if cm else "L", level_cm=cm, level_liters=litres, **k)

    def section(self, r, cle):
        return next(x for x in r["sections"] if x["cle"] == cle)


class Themes(Base):
    def test_site_sans_releve_et_site_complet(self):
        self.site("SANS")
        self.site("COMPLET", ck=1000, cm=1000)
        self.base_ge("SANS", "COMPLET")
        self.gardien("COMPLET", D(2026, 12, 28), 440)
        self.mois(au=AU)
        F.objects.filter(site_id="SANS", date=D(2026, 12, 20)).update(fms_level_l=432)
        r = self.audit()
        x = self.de(r, "SANS", DM.RELEVES)[0]
        self.assertEqual((x["priorite"], x["site_name"], x["region"], x["derniere_date"], x["anciennete_j"]), (3, "NOM SANS", "Dakar", "2026-11-30", 29))
        self.assertIn("600 L", x["derniere_valeur"])
        ligne = L.objects.get(site_id="SANS", mois="2026-12")
        self.assertEqual(x["litres"], ligne.detail["certification"]["conso_estimee_l"])     # le chiffre du moteur, jamais un second calcul
        self.assertIn("non certifiés", x["consequence"])
        self.assertIn("29/12 et le 05/01", x["ou"])
        self.assertIn("Fuel Sensor : 432 L le 20/12/2026 (pour information, non utilisé par la règle)", x["detail"])
        self.assertEqual(x["qui"], "Energy Desk local")
        self.assertEqual(self.de(r, "COMPLET"), [])
        self.assertEqual((r["synthese"]["sites_suivis"], r["synthese"]["sites_complets"]), (2, 1))

    def test_mesure_trouvee_mais_non_retenue_avec_le_motif_du_moteur(self):
        self.site("REFUS")
        ticket("T-NEG", "REFUS", reel_le=D(2026, 12, 20), reel=100, approuve=100, av=-5, ap=95)
        ticket("T-ATT", "REFUS", valide=D(2026, 12, 18), approuve=80, statut="pending")
        self.gardien("REFUS", D(2026, 12, 5), 300)                   # valable, mais avant le 16/12
        Obs.objects.create(source_type="ENOC_TERRAIN", source_event_id="REL:1", site_id="REFUS", observation_datetime=dt(D(2026, 12, 22)), level_raw="45 cm",
                           level_value=45, level_unit="CM", level_cm=45, conversion_message="aucune cuve validée")
        self.mois(au=AU)
        x = self.de(self.audit(), "REFUS", DM.RELEVES)[0]
        for t in ("mesure trouvée mais non retenue : 22/12 Relevé : 45 cm non convertis en litres (aucune cuve validée)", "T-NEG : niveau négatif",
                  "300 L, valable mais avant la fenêtre du 16/12 au 05/01", "livraison ou demande sans niveau saisi : 18/12 Ticket T-ATT : demande ni validée"):
            self.assertIn(t, x["detail"])
        self.assertEqual((x["derniere_date"], x["derniere_valeur"]), ("2026-12-05", "300 L (Gardiennage)"))

    def test_stock_de_depart(self):
        self.site("ESTIME", ck=600, cm=600)
        Dem.objects.filter(site_id="ESTIME").update(etat_fiabilisation="À fiabiliser")
        self.site("VIEUX", ce=D(2026, 11, 10))
        self.site("CONTREDIT", ck=0, cm=0, sans_cuve=True)
        self.base_ge("ESTIME", "VIEUX", "ABSENT", "CONTREDIT")
        ticket("L1", "LIVRE", reel_le=D(2026, 12, 9), reel=250, approuve=250)
        self.mois(au=AU)
        with mock.patch("fuel_tracking.services.import_cloture_s5.ck_estimee", side_effect=lambda d: d.site_id == "ESTIME"):
            L.objects.all().delete()
            r = self.audit()                                         # pas encore calculé : calculé ici, sans rien enregistrer
        a = self.de(r, "ABSENT", DM.DEPART)[0]
        self.assertEqual((a["priorite"], a["genre"]), (2, "site absent de la clôture de départ"))
        b = self.de(r, "LIVRE", DM.DEPART)[0]
        self.assertEqual((b["priorite"], b["litres"]), (2, 250))
        self.assertIn("250 L livrés ce mois-ci ne sont comptés nulle part", b["consequence"])
        self.assertEqual(self.de(r, "ESTIME", DM.DEPART)[0]["genre"], "relevé de départ estimé")
        v = self.de(r, "VIEUX", DM.DEPART)[0]
        self.assertEqual((v["genre"], v["derniere_date"]), ("relevé de départ trop ancien", "2026-11-10"))
        self.assertIn("20 jours", v["detail"])
        self.assertEqual(self.de(r, "CONTREDIT", DM.DEPART)[0]["genre"], "GE déclaré, mais « sans cuve » dans la clôture")

    def test_heures_de_marche(self):
        for s, n in (("SANS_H", 0), ("TROUS", 20), ("SANS_CPH", 28)):
            self.site(s, jours=n)
        for i in range(8):
            self.site(f"AUTRE{i}")           # la plupart du parc est reçue jusqu'au 28/12
        self.site("COURT", jours=20)         # heures absentes de la base, mais théorique connue chaque jour : le bilan reste certifiable
        self.trous["TROUS"] = {D(2026, 12, j) for j in range(21, 29)}
        self.rythme.update(SANS_H=None, SANS_CPH=None)
        self.base_ge("SANS_H", "TROUS", "SANS_CPH")
        self.mois(au=AU)
        r = self.audit()
        x = self.de(r, "SANS_H", DM.THEORIQUE)[0]
        self.assertEqual((x["priorite"], x["genre"], x["derniere_valeur"]), (2, "aucune heure de marche", "aucune heure en base"))
        self.assertIn("0 jour(s) sur 28", x["detail"])
        self.assertEqual(self.de(r, "SANS_H", DM.RELEVES)[0]["priorite"], 2)
        y = self.de(r, "TROUS", DM.THEORIQUE)[0]
        self.assertEqual((y["priorite"], y["genre"]), (4, "jours sans heures ou sans CPH, complétés par le calcul : ne bloquent plus la certification"))
        self.assertIn("8 jour(s) complété(s) par le calcul", y["consequence"])
        self.assertIn("sans heures : 21/12 au 28/12 · 20 jour(s) sur 28", y["detail"])
        c = self.de(r, "COURT", DM.THEORIQUE)[0]
        self.assertEqual((c["priorite"], c["genre"]), (4, "jours d'heures manquants"))
        self.assertIn("8 jour(s) sans heures", c["consequence"])
        z = self.de(r, "SANS_CPH", DM.THEORIQUE)[0]
        self.assertEqual((z["priorite"], z["genre"]), (2, "heures présentes, CPH impossible"))
        self.assertIn("courbe CPH du modèle", z["detail"])
        self.assertIn("puissance appelée", z["detail"])
        self.assertIn("absent de l'inventaire des GE", z["detail"])
        self.assertEqual(r["synthese"]["heures_au"], "2026-12-28")

    def test_ravitaille_mais_0_l_demande_un_releve(self):
        """Même consigne que la Vue d'ensemble : le relevé de cuve d'abord, pas la Base GE."""
        self.site("ZERO")
        ticket("Z-1", "ZERO", reel_le=D(2026, 12, 10), reel=300, approuve=300)
        self.rythme.update(ZERO=0)
        self.base_ge("ZERO")
        self.mois(au=AU)
        x = self.de(self.audit(), "ZERO", DM.THEORIQUE)[0]
        self.assertEqual((x["priorite"], x["genre"], x["qui"]), (2, "site ravitaillé mais 0 L", DM.ED_LOCAL))
        self.assertTrue(x["ou"].startswith(DM.OU_RELEVE), x["ou"])
        self.assertIn("le 31/12", x["ou"])

    def test_blocage_qu_aucun_releve_ne_peut_lever(self):
        """0 L au 1er et 160 L retirés : la conso reste négative quel que soit le relevé de fin."""
        self.site("NEG", ck=0, cm=0)
        ticket("P-1", "AUTRE", "PONCTION", reel_le=D(2026, 12, 10), reel=160, approuve=160, typ="Ponction retrait", source="NEG")
        ticket("P-2", "NEG", "PONCTION", reel_le=D(2026, 12, 10), reel=160, approuve=160, typ="Ponction retrait")
        self.mois(au=AU)
        x = self.de(self.audit(), "NEG", DM.BLOCAGES)[0]
        self.assertEqual((x["priorite"], x["genre"]), (1, "Livraison ou retrait à corriger (conso négative)"))
        self.assertIn("un relevé de cuve ne suffit pas", x["consequence"])
        self.assertIn("rejeter (sans le supprimer)", x["ou"])

    def test_blocage_en_priorite_1_et_enoc(self):
        self.site("NEG", ck=300, cm=300)
        self.site("ATTENTE")
        self.gardien("NEG", D(2026, 12, 28), 1080)                   # plus de carburant qu'au départ, sans livraison
        ticket("VAL-1", "ATTENTE", "TOTAL_CARD", valide=D(2026, 12, 22), approuve=200, statut="validated")
        self.mois(au=AU)
        r = self.audit()
        x = self.de(r, "NEG", DM.BLOCAGES)[0]
        self.assertEqual((x["priorite"], x["genre"]), (1, "Livraison ou relevé à corriger (conso négative)"))
        self.assertLess(x["litres"], 0)
        self.assertIn("relevé de fin", x["ou"])
        self.assertEqual(r["lignes"][0]["site_id"], "NEG")           # le plus urgent d'abord
        t = {y["type"]: y for y in r["enoc_par_type"]}
        self.assertEqual((t[K.NEGATIF]["nombre"], t[K.NEGATIF]["bloque_envoi"], t[K.RECENT]["bloque_envoi"]), (1, True, False))
        y = next(z for z in self.de(r, "ATTENTE", DM.ENOC))
        self.assertEqual((y["priorite"], y["litres"]), (3, 200))
        self.assertIn("VAL-1", y["detail"])
        self.assertTrue(any("conso déclarée négative" in m for m in r["synthese"]["blocages_envoi"]))

    def test_blocage_vu_meme_si_le_mois_n_est_pas_enregistre(self):
        self.site("NEG", ck=300, cm=300)
        self.gardien("NEG", D(2026, 12, 28), 1080)
        r = self.audit()
        self.assertIn("rien n'est enregistré", r["synthese"]["origine"])
        self.assertEqual(self.de(r, "NEG", DM.BLOCAGES)[0]["priorite"], 1)
        self.assertEqual(L.objects.count(), 0)

    def test_pertes_sans_mois_et_a_instruire(self):
        self.site("A")
        declaration("VID-1", "A", 150, nature="perte_vidange")
        declaration("VOL-2", "A", 60, D(2026, 12, 3))
        declaration("VOL-3", "A", 40, D(2026, 12, 4), statut="VALIDATED")
        self.mois(au=AU)
        r = self.audit()
        self.assertEqual({(x["detail"], x["genre"], x["litres"]) for x in self.de(r, "A", DM.PERTES)},
                         {("VID-1", "déclaration sans mois concerné", 150), ("VOL-2", "vol ou vidange à instruire", 60)})
        self.assertIn("1 déclaration(s), 60 L", self.section(r, DM.PERTES)["resume"][0])

    def test_referentiel_cuves_et_fichiers(self):
        self.site("NU", region="")
        self.site("SOLAIRE", ck=0, cm=0, sans_cuve=True)
        ticket("L2", "SOLAIRE", reel_le=D(2026, 12, 10), reel=130, approuve=130)
        self.base_ge("AUTRE")
        FuelImportBatch.objects.filter(source_type="BASE_GE").update(received_at=dt(D(2026, 12, 17)))      # date fixe : reçu avant le jour de l'audit
        self.cap = None
        FuelImportBatch.objects.create(source_type="LOLIFORCE", file_name="Loliforce_nov.xlsx", file_hash="lo", status="ACCEPTED", received_at=dt(D(2026, 12, 2)),
                                       declared_period_start=D(2026, 11, 1), declared_period_end=D(2026, 11, 30))
        self.mois(au=AU)
        r = self.audit()
        self.assertEqual({x["genre"] for x in self.de(r, "NU", DM.REFERENTIEL)}, {"région absente", "GE absent de la Base GE"})
        self.assertEqual(self.de(r, "NU", DM.CUVES)[0]["priorite"], 4)
        s = self.de(r, "SOLAIRE", DM.REFERENTIEL)[0]
        self.assertEqual((s["genre"], s["litres"]), ("site sans GE ni cuve ravitaillé", 130))
        parc = {x["donnee"]: x for x in r["lignes"] if x["site_id"] is None}
        self.assertEqual((parc["Fichier de gardiennage Loliforce du mois"]["derniere_date"], parc["Fichier de gardiennage Loliforce du mois"]["priorite"]),
                         ("2026-11-30", 3))
        self.assertEqual(parc["Fichier de gardiennage Loliforce du mois"]["detail"], "dernier relevé lu : 30/11/2026")
        self.assertEqual(parc["Fichier de gardiennage SCSS du mois"]["priorite"], 4)       # société jamais reçue : information
        # fichier déjà en base avec une date impossible : jamais annoncée
        FuelImportBatch.objects.filter(source_type="LOLIFORCE").update(declared_period_end=D(2027, 6, 14))
        y = next(x for x in self.audit()["lignes"] if x["donnee"] == "Fichier de gardiennage Loliforce du mois")
        self.assertEqual((y["derniere_date"], y["detail"]), ("2026-12-02", "fichier reçu le 02/12/2026, sans relevé lu"))
        self.assertIn("Clôture de 2026-10", parc)
        self.assertNotIn("Clôture de novembre (import S5)", parc)
        self.assertEqual([x["fichier"] for x in r["fichiers_du_mois"]], ["Base GE.xlsx", "Loliforce_nov.xlsx"])

    def test_sans_cloture_de_novembre_tout_est_nd(self):
        r = self.audit()
        self.assertFalse(r["synthese"]["calculable"])
        self.assertIsNone(r["synthese"]["sites_suivis"])             # n.d., pas 0
        self.assertIn("import de démarrage", self.section(r, DM.RELEVES)["nd"])
        self.assertEqual([x["donnee"] for x in r["lignes"] if x["priorite"] == 1], ["Clôture de novembre (import S5)"])


class Solidite(Base):
    def prep(self, n=1, debut=0):
        for i in range(debut, debut + n):
            self.site(f"S{i:03d}", jours=20 if i % 2 else 28)
            self.rythme[f"S{i:03d}"] = None if i % 3 == 0 else 20.0
            ticket(f"R{i}", f"S{i:03d}", reel_le=D(2026, 12, 20), reel=100, approuve=100, av=-5, ap=95)

    def test_source_en_panne_nd_sans_plantage(self):
        self.prep(2)
        self.mois(au=AU)
        with mock.patch.object(K, "anomalies", side_effect=RuntimeError("mongodb://utilisateur:motdepasse@hote")), \
                mock.patch.object(DM._Audit, "_heures", side_effect=RuntimeError("compte secret")), \
                mock.patch("core.sync_freshness.sync_freshness", side_effect=RuntimeError("x")), \
                self.assertLogs("fuel_tracking.services.donnees_manquantes", "ERROR") as journal:
            r = self.audit()
            sortie = StringIO()
            call_command("audit_donnees_fuel", mois="2026-12", stdout=sortie)
        for k in (DM.ENOC, DM.THEORIQUE, DM.FICHIERS):
            self.assertIn("lecture impossible (RuntimeError)", self.section(r, k)["nd"])
        self.assertEqual(self.section(r, DM.THEORIQUE)["lignes"], 0)
        self.assertEqual(len([x for x in r["lignes"] if x["theme"] == DM.RELEVES]), 2)      # les autres thèmes restent donnés
        tout = str(r) + sortie.getvalue()
        self.assertNotIn("motdepasse", tout)
        self.assertNotIn("secret", tout)
        self.assertNotIn("motdepasse", " ".join(journal.output))
        self.assertIn("ANOMALIES À CORRIGER DANS ENOC : n.d.", sortie.getvalue())

    def test_releves_de_gardien_non_lus_le_dit(self):
        self.prep(1)
        self.mois(au=AU)
        with mock.patch.object(S, "_guard_readings", return_value=({}, "ENOC injoignable")):
            r = self.audit()
        self.assertEqual(len([a for a in r["avertissements"] if "gardien" in a]), 1)      # dit une seule fois
        with mock.patch.object(S, "relire_gardiens_vides", return_value="ENOC injoignable"):
            r = self.audit()
        self.assertEqual([a for a in r["avertissements"] if "gardien" in a],
                         ["ENOC n'a pas répondu : les relevés de gardien saisis depuis la dernière lecture peuvent manquer."])

    def test_aucune_ecriture_en_base(self):
        self.prep(3)
        self.base_ge("S000")
        compter = lambda: {m._meta.label: m.objects.count() for m in apps.get_models() if m._meta.managed}  # noqa: E731
        for enregistre in (False, True):
            if enregistre:
                self.mois(au=AU)
            avant, quand = compter(), list(L.objects.values_list("pk", "calcule_le"))
            with CaptureQueriesContext(connection) as q, tempfile.TemporaryDirectory() as d:
                call_command("audit_donnees_fuel", xlsx=str(Path(d) / "a.xlsx"), csv=str(Path(d) / "a.csv"), stdout=StringIO())
            self.assertEqual((compter(), list(L.objects.values_list("pk", "calcule_le"))), (avant, quand))
            self.assertEqual([x["sql"][:80] for x in q if x["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))], [])

    def test_ni_snowflake_ni_enoc_en_direct(self):
        """Mois déjà calculé (cas normal, calcul de nuit) : tout vient de la base, même cache vide ; ENOC n'est lu que par le contrôle ENOC.
        (`_fetch_snowflake` lit nos faits déjà copiés : c'est `request_fact_days` qui lancerait une synchronisation.)"""
        from django.core.cache import cache

        from fuel_tracking.services import enoc_mongo_service as EM

        self.prep(3)
        self.mois(au=AU)
        S.targets_sf("2026-12")                                                      # seule lecture gardée en cache par les écrans
        garde = {k: cache.get(k) for k in (f"{S.PREFIX_TARGET_SF}:2026-12",)}
        cache.clear()
        cache.set_many({k: v for k, v in garde.items() if v is not None})
        with mock.patch.object(S, "_fetch_targets_sf", return_value=({}, None)) as cibles, mock.patch.object(EM, "_connect") as mongo, \
                mock.patch.object(S, "request_fact_days") as demande:
            self.audit()
        for m in (mongo, demande):
            m.assert_not_called()
        self.assertLessEqual({c.args[0] for c in cibles.call_args_list}, {"2026-12"})        # jamais les targets des mois du calcul

    def test_mois_pas_calcule_ni_snowflake_ni_synchro(self):
        """Constat 11 : le calcul à blanc ne lance pas la synchronisation des faits et ne lit pas les targets dans Snowflake."""
        from django.core.cache import cache

        self.site("A")
        self.rythme["A"] = None
        F.objects.filter(date=D(2026, 12, 15)).delete()
        with mock.patch.object(S, "_fetch_targets_sf", return_value=({}, None)) as cibles, mock.patch("fuel_tracking.tasks.sync_fact_days.delay") as synchro:
            r = self.audit()
            cibles.assert_not_called()
            synchro.assert_not_called()
            self.assertIsNone(cache.get(f"{S.PREFIX_TARGET_SF}:2026-12"))        # rien de vide laissé dans le cache des écrans
            self.assertEqual(S.targets_sf("2026-12"), ({}, None))                # la lecture normale est rétablie ensuite
            cibles.assert_called_once()
        self.assertIsNone(r["synthese"]["certification"])
        self.assertIn("n.d.", DM.certification(r["synthese"]))

    def test_requetes_groupees(self):
        """Le nombre de requêtes ne dépend pas du nombre de sites (environ 800 en production)."""
        from django.core.cache import cache

        nb = []
        for debut, n in ((0, 6), (6, 54)):
            self.prep(n, debut)
            self.mois(au=AU)
            cache.clear()
            with CaptureQueriesContext(connection) as q:
                r = self.audit()
            nb.append(len(q))
            nc = {x["site_id"] for x in L.objects.filter(conso_declaree_l__isnull=True).values("site_id")}
            self.assertTrue(nc)
            self.assertEqual(nc - {x["site_id"] for x in r["lignes"] if x["priorite"] <= 2}, set())       # chaque site non calculable est expliqué
            self.assertEqual(r["synthese"]["sites_suivis"], debut + n)
        self.assertEqual(nb[0], nb[1])
        self.assertLess(nb[1], 180)

    def test_export_xlsx_et_csv(self):
        self.prep(3)
        Dem.objects.filter(site_id="S000").update(site_name="=1+1")
        self.mois(au=AU)
        with tempfile.TemporaryDirectory() as d:
            x, c = Path(d) / "a.xlsx", Path(d) / "a.csv"
            call_command("audit_donnees_fuel", mois="2026-12", xlsx=str(x), csv=str(c), stdout=StringIO())
            wb = openpyxl.load_workbook(BytesIO(x.read_bytes()))
            lignes = c.read_text(encoding="utf-8-sig").splitlines()
        self.assertEqual(wb.sheetnames[:3], ["Résumé", "À collecter", "Blocages envoi"])
        self.assertEqual(len(wb.sheetnames), 13)
        r = self.audit()
        ws = wb["À collecter"]
        self.assertEqual([y.value for y in ws[1]], [lib for _, lib in DM.COLONNES])
        self.assertEqual(ws.max_row - 1, sum(1 for y in r["lignes"] if y["priorite"] <= 3))
        self.assertEqual({y[0].value for y in ws.iter_rows(min_row=2)} - {1, 2, 3}, set())
        self.assertIn("'=1+1", [y.value for y in ws["D"]])           # jamais une formule
        self.assertEqual(len(lignes) - 1, len(r["lignes"]))
        self.assertIn("Mois en cours : jour 29 sur 31", [y.value for y in wb["Résumé"]["A"]])

    def test_caractere_invisible_dans_un_nom(self):
        """Constat 10 : un caractère refusé par Excel ne fait plus perdre le classeur et la liste CSV."""
        self.site("A")
        Dem.objects.filter(site_id="A").update(site_name="Nom\x0bcassé")
        self.mois(au=AU)
        with tempfile.TemporaryDirectory() as d:
            x, c = Path(d) / "a.xlsx", Path(d) / "a.csv"
            call_command("audit_donnees_fuel", mois="2026-12", xlsx=str(x), csv=str(c), stdout=StringIO())
            self.assertIn("Nomcassé", [y.value for y in openpyxl.load_workbook(x)["À collecter"]["D"]])
            self.assertIn("Nomcassé", c.read_text(encoding="utf-8-sig"))
        self.assertEqual((DM._sur("\x0b=1+1"), DM._sur(""), DM._sur(3.5)), ("'=1+1", "", 3.5))

    def test_ecran_mois_en_cours_puis_termine(self):
        self.prep(14)
        self.mois(au=AU)
        s = StringIO()
        call_command("audit_donnees_fuel", exemples=3, stdout=s)     # mois par défaut : le premier non envoyé
        t = s.getvalue()
        for x in ("DONNÉES MANQUANTES, décembre 2026 (au 29/12/2026)", "Mois en cours : jour 29 sur 31.", "Heures de marche en base jusqu'au 20/12/2026",      # la moitié du parc s'arrête là
                  "… et 6 autre(s)", "Lecture seule"):
            self.assertIn(x, t)
        self.assertLess(len(t.splitlines()), 110)
        self.au = D(2027, 1, 8)
        r = self.audit()
        self.assertTrue(r["synthese"]["termine"])
        self.assertIn("fenêtre du mois terminée le 05/01", self.de(r, "S001", DM.RELEVES)[0]["ou"])
        with self.assertRaises(CommandError):
            call_command("audit_donnees_fuel", mois="2026-13", stdout=StringIO())
        with self.assertRaises(CommandError):
            call_command("audit_donnees_fuel", xlsx="/dossier/inconnu/a.xlsx", stdout=StringIO())


class Relecture(Base):
    """Constats de la relecture du 29/12/2026 (numéros du rapport)."""

    def genres(self, r, s, theme=None):
        return [(x["priorite"], x["genre"]) for x in self.de(r, s, theme)]

    def test_0_un_jour_sans_theorique_est_dit(self):
        """Jours sans conso théorique entre les deux relevés, novembre compris : complétés quand la moitié du bilan au moins est connue
        (addendum § 2 et § 6), et le bilan se certifie ; AVANT : 20 jours inconnus sur 38, pas certifiable. Toujours dit."""
        noms = ("PLEIN", "TROU", "AVANT", "CPH1J", "OUVERT")
        for s in noms:
            self.site(s, ck=1000, cm=1000, **({"ce": D(2026, 11, 20)} if s == "AVANT" else {}))
        self.base_ge(*noms)
        F.objects.filter(site_id="TROU", date__in=[D(2026, 12, j) for j in (5, 6, 7, 8, 10)]).delete()
        self.trous.update(TROU={D(2026, 12, j) for j in (5, 6, 7, 8, 10)}, AVANT={D(2026, 11, 20) + timedelta(days=i) for i in range(1, 21)}, CPH1J={D(2026, 12, 12)}, OUVERT={D(2026, 12, 10)})
        for s in noms[:4]:
            self.gardien(s, D(2026, 12, 28), 440)
        self.mois(au=AU)
        self.assertEqual({b.site_id for b in BilanTerrain.objects.filter(statut=cs.NON_CALCULABLE)}, {"AVANT"})
        r = self.audit()
        for s, dates in (("TROU", "sans heures : 05/12 au 08/12, 10/12"), ("AVANT", "21/11 au 10/12"), ("CPH1J", "heures sans litres : 12/12"), ("OUVERT", "10/12")):
            x = self.de(r, s, DM.THEORIQUE)
            self.assertEqual([(y["priorite"], y["genre"]) for y in x], [
                (3, "jours sans heures ou sans CPH : bilan non certifiable même avec un relevé") if s == "AVANT" else (4, "jours sans heures ou sans CPH, complétés par le calcul : ne bloquent plus la certification")], s)
            self.assertIn(dates, x[0]["detail"])
        self.assertEqual(self.de(r, "PLEIN"), [])
        self.assertEqual((r["synthese"]["sites_complets"], r["synthese"]["certification"]["sites_certifies"]), (3, 3))
        self.assertTrue(any("4 site(s) ont des jours sans conso théorique" in y and "3 site(s) complétés par le calcul, 1 non" in y
                            for y in self.section(r, DM.THEORIQUE)["resume"]), self.section(r, DM.THEORIQUE))
        self.assertEqual(self.de(r, "CPH1J", DM.THEORIQUE)[0]["qui"], "Energy Desk Manager local")

    def test_0_avec_le_vrai_moteur_cph(self):
        """GE à l'arrêt mesuré (0 h = 0 L) : théorique connue chaque jour sans courbe ; un jour manquant est complété (TROU, AVANT). Site absent
        de l'inventaire ou à deux identifiants : aucun jour connu, le bilan n'est pas certifiable."""
        noms = ("PLEIN", "TROU", "AVANT", "SANSINV", "DOUBLE", "DUJOUR")
        for i, s in enumerate(noms, 1):
            demarrage(s, ce=D(2026, 11, 20) if s == "AVANT" else D(2026, 11, 30))
            Dem.objects.filter(site_id=s).update(region="Dakar", site_name=s, conso_finance_l=1, fichier="S5.xlsx")
            sauf = {"TROU": D(2026, 12, 10), "AVANT": D(2026, 11, 25)}.get(s)
            F.objects.bulk_create(F(country="Senegal", data_id=i, site_id=s, date=j, dg_on_runtime_h=Decimal(0))
                                  for j in (D(2026, 11, 15) + timedelta(days=n) for n in range(44)) if j != sauf)
            if s != "SANSINV":
                INV.objects.create(country="Senegal", data_id=i, site_id=s, site_name=s, dg_count=1, synced_at=timezone.now())
            self.gardien(s, AU if s == "DUJOUR" else D(2026, 12, 28), 600)
        INV.objects.create(country="Senegal", data_id=55, site_id="DOUBLE", site_name="D", dg_count=1, synced_at=timezone.now())
        self.base_ge(*noms)
        ecran = lambda s, a, b, au: {k: {(2026, 12): 620.0} for k in s if k in ("SANSINV", "DOUBLE")}  # noqa: E731
        with mock.patch.object(CC, "_th", VRAI_TH), mock.patch.object(CC, "_theo_ecran", side_effect=ecran):
            self.mois(au=AU)
            r = self.audit()
        self.assertEqual({b.site_id: b.statut for b in BilanTerrain.objects.all()},
                         {"PLEIN": cs.CERTIFIE, "TROU": cs.CERTIFIE, "AVANT": cs.CERTIFIE, "DUJOUR": cs.NON_CALCULABLE,
                          "SANSINV": cs.NON_CALCULABLE, "DOUBLE": cs.NON_CALCULABLE})
        for s in ("TROU", "AVANT", "SANSINV", "DOUBLE"):
            self.assertEqual([y["priorite"] for y in self.de(r, s, DM.THEORIQUE)], [3 if s in ("SANSINV", "DOUBLE") else 4], s)
        self.assertIn("heures sans litres : 01/12 au 28/12", self.de(r, "SANSINV", DM.THEORIQUE)[0]["detail"])
        # relevé du jour même, 0 h lue et 600 L en cuve (C6, version 5) : 0 L/j ne sert pas à projeter la fin du mois, relevé à faire
        self.assertEqual(self.genres(r, "DUJOUR"), [(2, "Relevé à faire : cuve vide probable ou conso non estimable")])
        self.assertEqual((r["synthese"]["sites_complets"], r["synthese"]["certification"]["sites_certifies"]), (3, 3))

    def test_0_moteur_cph_en_panne_pendant_l_audit(self):
        """L'audit reprend les jours vus par le calcul : il ne relit pas le moteur jour par jour, une panne n'y change rien."""
        self.site("A")
        self.gardien("A", D(2026, 12, 28), 40)
        self.mois(au=AU)
        L.objects.filter(site_id="A").update(detail={**L.objects.get(site_id="A").detail, "conso_theorique_methode": "conso théorique (heures GE × CPH)"})
        with mock.patch.object(CC, "_th", return_value={}) as lecture:
            r = self.audit()
        lecture.assert_not_called()
        self.assertEqual(self.de(r, "A", DM.THEORIQUE), [])          # une panne ne met pas tout le parc en « jours manquants »

    def test_1_date_limite_du_second_releve_selon_le_moteur(self):
        """Site sans heures ni CPH : la date annoncée est exactement la dernière que le moteur accepte."""
        self.au = D(2026, 12, 31)
        limites = {}
        for j in (20, 28, 29, 30):
            limites[j] = min(D(2026, 12, 31) + timedelta(days=31 - j), D(2027, 1, 5))
            for sfx, second in (("SEUL", None), ("OK", limites[j]), ("TARD", limites[j] + timedelta(days=1))):
                s = f"R{j}_{sfx}"
                self.site(s, jours=0)
                self.rythme[s] = None
                self.gardien(s, D(2026, 12, j), 200)
        self.site("AUTRE")
        self.mois(au=self.au)
        r = self.audit()
        self.assertTrue(any("12 site(s) sans heures ni CPH relevé(s) avant le 31/12 : second relevé à faire, au plus tard le 01/01" in x
                            for x in self.section(r, DM.THEORIQUE)["resume"]))
        for j, lim in limites.items():
            x = self.de(r, f"R{j}_SEUL", DM.THEORIQUE)[0]
            self.assertEqual(x["priorite"], 2)
            self.assertIn(f"relevé du {j}/12 reçu, mais les jours jusqu'au 31/12 ne sont pas estimables", x["consequence"])
            self.assertIn(f"second relevé le 31/12, sinon au plus tard le {lim:%d/%m}", x["ou"])
            self.gardien(f"R{j}_OK", lim, 150)
            self.gardien(f"R{j}_TARD", lim + timedelta(days=1), 150)
        self.au = D(2027, 1, 5)
        self.mois(au=self.au)
        conso = dict(L.objects.values_list("site_id", "conso_declaree_l"))
        for j in limites:
            self.assertIsNone(conso[f"R{j}_SEUL"])
            self.assertIsNotNone(conso[f"R{j}_OK"], j)
            self.assertIsNone(conso[f"R{j}_TARD"], j)
        r = self.audit()
        self.assertIn("trop tard pour un second relevé (il fallait le faire au plus tard le 02/01)", self.de(r, "R29_SEUL", DM.THEORIQUE)[0]["ou"])
        self.assertIn("au plus tard le 05/01", self.de(r, "R20_SEUL", DM.THEORIQUE)[0]["ou"])

    def test_1_premier_releve_demande_le_dernier_jour_du_mois(self):
        self.site("SANS_H", jours=0)
        self.site("AVEC_H")
        self.rythme["SANS_H"] = None
        self.mois(au=AU)
        r = self.audit()
        self.assertIn("relevés le 31/12, sinon au plus tôt après, jusqu'au 05/01 ; un relevé fait avant le 31/12 ne suffit pas",
                      self.de(r, "SANS_H", DM.RELEVES)[0]["ou"])
        self.assertIn("entre le 29/12 et le 05/01", self.de(r, "AVEC_H", DM.RELEVES)[0]["ou"])
        self.assertEqual(self.de(r, "SANS_H", DM.ENOC), [])          # le même relevé n'est pas demandé deux fois

    def test_2_releve_recu_depuis_le_calcul(self):
        for s in ("REL", "TICK", "RIEN"):
            self.site(s)
        self.base_ge("REL", "TICK", "RIEN")
        self.mois(au=AU)
        self.terrain("REL", D(2026, 12, 28), 400)
        ticket("T9", "TICK", reel_le=D(2026, 12, 28), reel=100, approuve=100, av=50, ap=150)
        r = self.audit()
        for s, v in (("REL", "400 L"), ("TICK", "150 L")):
            x = self.de(r, s, DM.RELEVES)
            self.assertEqual([(y["priorite"], y["genre"], y["derniere_date"]) for y in x], [(4, "relevé reçu depuis le calcul", "2026-12-28")])
            self.assertIn(v, x[0]["derniere_valeur"])
        t = self.section(r, DM.RELEVES)["resume"]
        self.assertIn("1 sites sur 3 sans relevé réel", t[0])
        recu = next(x for x in t if "2 relevé(s) reçu(s) depuis le calcul du" in x)
        self.assertIn("python manage.py calculer_chaine_comptable --mois 2026-12", recu)
        self.assertEqual((r["synthese"]["releves_depuis_calcul"], r["synthese"]["sites_complets"]), (2, 0))
        self.mois(au=AU)                                             # le calcul relancé, les relevés sont comptés
        r = self.audit()
        self.assertEqual(r["synthese"]["releves_depuis_calcul"], 0)
        self.assertNotIn("absent", " ".join(g for _p, g in self.genres(r, "REL") + self.genres(r, "TICK")))

    def test_3_gardien_saisi_apres_la_premiere_lecture(self):
        self.site("G")
        self.base_ge("G")
        enoc = {}
        with mock.patch.object(S, "_guard_readings", VRAI_GARDIENS), \
                mock.patch.object(S, "_fetch_guard", side_effect=lambda p: ({k: v for k, v in enoc.items() if k in p}, None)):
            self.mois(au=AU)
            self.assertEqual(self.genres(self.audit(), "G", DM.RELEVES), [(3, "relevé absent, conso estimée non certifiée")])
            enoc[("G", AU)] = {"litres": 350.0, "compteur": None}    # saisi l'après-midi ; le jour était gardé « vide » pour 24 h
            r = self.audit()
        self.assertEqual(self.genres(r, "G", DM.RELEVES), [(4, "relevé reçu depuis le calcul")])
        src = next(x for x in r["sources"] if x["source"] == "Relevés de gardien ENOC")
        self.assertIn("gardés jusqu'à 24 h", src["detail"])

    def test_4_a_qualifier_avec_reserve_et_nombre_de_certifies(self):
        self.site("ECART")
        self.site("RESERVE", ck=1000, cm=1000)
        self.site("BON", ck=1000, cm=1000)
        self.base_ge("ECART", "RESERVE", "BON")
        self.gardien("ECART", D(2026, 12, 28), 400)
        self.gardien("BON", D(2026, 12, 28), 440)
        self.terrain("RESERVE", D(2026, 12, 28), cm=30, estimated_liters=440, estimation_mode="CM_CONVERTI_CUVE_PROPOSEE_RESERVE")
        self.mois(au=AU)
        r = self.audit()
        x = self.de(r, "ECART", DM.RELEVES)[0]
        self.assertEqual((x["priorite"], x["genre"], x["qui"]), (3, "écart à qualifier", "Fuel Manager"))
        self.assertIn("bilan du 30/11 au 28/12 · écart −360 L, seuil 50 L", x["detail"])
        self.assertEqual(self.genres(r, "RESERVE", DM.RELEVES), [(3, "conversion à valider (cuve proposée)")])
        c = r["synthese"]["certification"]
        self.assertEqual((c["sites_certifies"], c["sites"]), (CT.compteurs("2026-12")["sites_certifies"], 3))
        self.assertEqual(c["par_statut"], {"Certifié": 1, "À qualifier": 1, "Avec réserve, à valider": 1})
        self.assertEqual(r["synthese"]["sites_complets"], 1)
        s = StringIO()
        with tempfile.TemporaryDirectory() as d:
            call_command("audit_donnees_fuel", mois="2026-12", xlsx=str(Path(d) / "a.xlsx"), stdout=s)
            res = {y[0].value: y[1].value for y in openpyxl.load_workbook(Path(d) / "a.xlsx")["Résumé"].iter_rows(max_col=2)}
        self.assertIn("Certification : 1 site(s) certifié(s) sur 3 (", s.getvalue())
        self.assertEqual((res["Sites certifiés, sur 3"], res["   À qualifier"]), (1, 1))

    def test_5_plus_de_50_blocages(self):
        noms = [f"C{i:02d}" for i in range(60)]
        for s in noms:
            self.site(s, ce=D(2026, 11, 25), ck=700, cm=1200)
            self.gardien(s, D(2026, 12, 28), 100)
        self.base_ge(*noms)
        self.mois(au=AU)
        r = self.audit()
        self.assertEqual({x["site_id"] for x in r["lignes"] if x["priorite"] == 1}, set(noms))
        self.assertEqual(r["synthese"]["sites_complets"], 0)
        L.objects.all().delete()                                     # même liste quand le mois est calculé à blanc
        self.assertEqual(self.audit()["synthese"]["par_priorite"][1]["sites"], 60)

    def test_6_dernier_jour_livre_pour_quelques_sites(self):
        for i in range(10):
            self.site(f"S{i}", jours=27)
        F.objects.create(country="Senegal", data_id=1, site_id="S0", date=D(2026, 12, 28), dg_on_runtime_h=Decimal(4))
        F.objects.create(country="Senegal", data_id=2, site_id="S1", date=D(2026, 12, 28), rectifier_slots=100)      # redresseur seul, site sur réseau
        F.objects.create(country="Senegal", data_id=999, site_id="ETRANGER", date=D(2026, 12, 28), dg_on_runtime_h=Decimal(4))
        self.mois(au=AU)
        r = self.audit()
        self.assertEqual(r["synthese"]["heures_au"], "2026-12-27")
        self.assertEqual([x for x in r["lignes"] if x["theme"] == DM.THEORIQUE], [])
        t = self.section(r, DM.THEORIQUE)["resume"]
        self.assertIn("28/12 : heures reçues pour 1 site(s), dont 1 avec le rapport du GE ; il en faut 8 et 8 : jour pas encore compté", t)
        self.assertTrue(any("10 sites sur 10 ont leurs 27 jours" in x for x in t))

    def test_7_site_booste(self):
        self.site("BOOST", ck=0, cm=0, sans_cuve=True)
        self.site("GE")
        self.base_ge("GE")
        b = FuelImportBatch.objects.get(source_type="BASE_GE")
        for i, s in enumerate(("BOOST", "BOOST2")):
            FuelImportRow.objects.create(batch=b, row_number=50 + i, site_id_raw=s, site_id_resolved=s, validation_status="ACCEPTED",
                                         raw_payload={"declare_ge": False, "inventaire": {"statut_facture_ge": "Site facturé sans GE",
                                                                                         "details_typologie_facturee_standard": "Pure Solar"}})
            ticket(f"L{i}", s, reel_le=D(2026, 12, 10), reel=130, approuve=130)
        self.mois(au=AU)
        r = self.audit()
        self.assertEqual(self.genres(r, "BOOST"), [(4, "site boosté : conso suivie à part")])
        self.assertEqual(self.genres(r, "BOOST2"), [(4, "site boosté, absent de la clôture")])
        with mock.patch("fuel_tracking.services.sites_boostes.sites_boostes", side_effect=RuntimeError("x")):
            r = self.audit()
        self.assertEqual(self.genres(r, "BOOST"), [(3, "site sans GE ni cuve ravitaillé")])
        self.assertTrue(any("Sites boostés (GE mobile) : n.d." in a for a in r["avertissements"]))

    def test_8_meme_nombre_de_non_calculables_que_l_application(self):
        self.site("SOL_STOCK", ck=300, cm=300, sans_cuve=True)
        self.site("SANS_H", jours=0)
        self.site("A")
        self.rythme["SANS_H"] = None
        self.base_ge("SANS_H", "A")
        ticket("L2", "SOL_STOCK", reel_le=D(2026, 12, 10), reel=130, approuve=130)
        self.mois(au=AU)
        s = StringIO()
        call_command("audit_donnees_fuel", stdout=s)
        self.assertEqual(CC.resume("2026-12")["controles"]["non_calculables"]["nb"], 2)
        self.assertIn("non calculables : 2 (dont 1 sans GE ni cuve)", s.getvalue())
        self.assertIn("P2 site non calculable ou absent du calcul", s.getvalue())

    def test_9_site_absent_de_la_cloture_memes_entrees_que_le_moteur(self):
        self.site("A")
        self.base_ge("A")
        ticket("P2", "PONC", "PONCTION", reel_le=D(2026, 12, 9), reel=500, approuve=500, typ="Ponction ajout")
        ticket("V1", "VALIDE", valide=D(2026, 12, 22), approuve=200, statut="validated")
        ticket("R1", "RETRAIT", "PONCTION", reel_le=D(2026, 12, 9), reel=300, approuve=300, typ="Ponction retrait")
        EQ.objects.filter(enoc_reference="R1").update(integration_status="INTEGRE", integrated_quantity_l=300)
        self.mois(au=AU)
        r = self.audit()
        self.assertEqual([(x["priorite"], x["litres"]) for x in self.de(r, "PONC")], [(2, 500)])
        self.assertIn("dont 200 L de livraison non confirmée", self.de(r, "VALIDE")[0]["detail"])
        self.assertEqual(self.de(r, "RETRAIT"), [])                  # un retrait n'est pas une livraison

    def test_12_ticket_sans_niveau_n_est_pas_une_mesure(self):
        for s in ("SANSNIV", "ATTENTE", "NEG"):
            self.site(s)
        self.base_ge("SANSNIV", "ATTENTE", "NEG")
        ticket("T1", "SANSNIV", reel_le=D(2026, 12, 20), reel=100, approuve=100)
        ticket("T2", "ATTENTE", valide=D(2026, 12, 20), approuve=80, statut="pending")
        ticket("T3", "NEG", reel_le=D(2026, 12, 20), reel=100, approuve=100, av=-5, ap=95)
        self.mois(au=AU)
        r = self.audit()
        for s, debut in (("SANSNIV", "livraison ou demande sans niveau saisi : "), ("ATTENTE", "livraison ou demande sans niveau saisi : "),
                         ("NEG", "mesure trouvée mais non retenue : ")):
            self.assertTrue(self.de(r, s, DM.RELEVES)[0]["detail"].startswith(debut), s)
        self.assertIn("1 ont une mesure dans le mois, mais non retenue (motif dans le détail) ; 2 ont seulement une livraison", self.section(r, DM.RELEVES)["resume"][1])

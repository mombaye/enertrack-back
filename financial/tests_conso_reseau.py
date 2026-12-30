"""Conso & estimation : données Snowflake reprises à chaque changement, état du réseau par site et par mois (30/12/2026)."""
from datetime import date
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from rest_framework.test import APIClient

from core.models import Site
from financial.models import FinancialConsoMonthly, FinancialConsoSyncRun
from financial.services.conso_service import FinancialConsoService
from financial.views import etat_reseau

FETCH = "financial.services.conso_service.FinancialConsoService._fetch_remote_bulk"
OK = {"snowflake": None, "solar": None, "reseau": None}
D = Decimal


def mesure(**x):
    return {"fms_grid_kwh": D("900"), "fms_acm_kwh": D("950"), "solar_kwh": 120.0, "unavail_hours": 2.0, "grid_mode": "exact",
            "grid_jours_mesures": 28, "grid_dispo_h_jour": D("22.70"), "grid_coupures": 3, "grid_coupures_min": 250, **x}


class SynchroConso(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="DKR_0001", name="Dakar 1", zone="DKR")

    def synchro(self, valeurs, erreurs=OK):
        with mock.patch(FETCH, return_value=(valeurs, {**OK, **erreurs})):
            call_command("sync_financial_conso", month="2026-11", tous_les_sites=True, stdout=StringIO())
        return FinancialConsoMonthly.objects.get(site=self.site, year=2026, month=11)

    def test_valeur_corrigee_sur_snowflake_reprise(self):
        cle = ("DKR_0001", 2026, 11)
        self.assertEqual(self.synchro({cle: mesure()}).fms_grid_kwh, 900)
        r = self.synchro({cle: mesure(fms_grid_kwh=D("1010"), solar_kwh=95.0, grid_coupures=5)})
        self.assertEqual((r.fms_grid_kwh, r.solar_kwh, r.grid_coupures), (1010, 95, 5))
        self.assertEqual(FinancialConsoMonthly.objects.count(), 1)

    def test_source_en_panne_n_efface_rien(self):
        cle = ("DKR_0001", 2026, 11)
        self.synchro({cle: mesure()})
        vide = {"fms_grid_kwh": None, "fms_acm_kwh": None, "grid_mode": "none", "solar_kwh": 130.0, "unavail_hours": 1.0}
        r = self.synchro({cle: vide}, {"snowflake": "injoignable", "reseau": "injoignable"})
        self.assertEqual((r.fms_grid_kwh, r.fms_acm_kwh, r.grid_mode, r.grid_dispo_h_jour), (900, 950, "exact", D("22.70")))
        self.assertEqual(r.solar_kwh, 130)                                                   # la source lue, elle, est mise à jour
        r = self.synchro({cle: mesure(solar_kwh=None, unavail_hours=None, fms_grid_kwh=D("905"))}, {"solar": "injoignable"})
        self.assertEqual((r.fms_grid_kwh, r.solar_kwh, r.unavail_hours), (905, 130, 1))

    def test_perimetre_sans_contrat_et_code_en_minuscules(self):
        """Audit du 30/12 : 84 sites sans contrat lié et klk_1052 (KLK_1052 sur Snowflake) n'étaient jamais lus."""
        for sid, akt in (("klk_1052", True), ("KLK_0001", True), ("klk_0001", True), ("THS_0001", False)):
            Site.objects.create(site_id=sid, name=sid, invoice_payment="Aktivco" if akt else "Sonatel", grid_fee=True)
        with mock.patch(FETCH, return_value=({("KLK_1052", 2026, 11): mesure(), ("KLK_0001", 2026, 11): mesure(fms_grid_kwh=D("7"))}, OK)) as lu:
            call_command("sync_financial_conso", month="2026-11", stdout=StringIO())
        self.assertEqual(sorted(lu.call_args.kwargs["site_ids"]), ["KLK_0001", "KLK_1052", "klk_0001", "klk_1052"])     # KLK_0001 est déjà un site : pas emprunté
        self.assertEqual(dict(FinancialConsoMonthly.objects.values_list("site__site_id", "fms_grid_kwh")), {"klk_1052": 900, "KLK_0001": 7})

    def test_reseau_illisible_note_sans_bloquer_la_conso(self):
        r = self.synchro({("DKR_0001", 2026, 11): {k: v for k, v in mesure().items() if not k.startswith("grid_") or k == "grid_mode"}},
                         {"reseau": "colonne absente"})
        run = FinancialConsoSyncRun.objects.latest("started_at")
        self.assertEqual((r.fms_grid_kwh, r.grid_jours_mesures, run.status, run.snowflake_error), (900, None, "SUCCESS", None))
        self.assertIn("réseau non lues", run.error_message)

    def test_relecture_de_13_mois_la_nuit(self):
        from financial.tasks import sync_financial_conso_auto

        nuit = settings.CELERY_BEAT_SCHEDULE["financial-conso-resync-nightly"]
        with mock.patch("django.core.cache.cache.add", return_value=True), mock.patch("django.core.management.call_command") as cc:
            sync_financial_conso_auto()
            sync_financial_conso_auto(**nuit["kwargs"])
        self.assertEqual([c.kwargs["rolling_months"] for c in cc.call_args_list], [4, 13])
        FinancialConsoMonthly.objects.create(site=self.site, year=2026, month=12)
        base = "financial.management.commands.sync_financial_conso_auto."
        with mock.patch(base + "Command._latest_month_snowflake_grid", return_value="2026-12"), \
             mock.patch(base + "Command._latest_month_snowflake_solar", return_value="2026-12"), mock.patch(base + "call_command") as cc:
            call_command("sync_financial_conso_auto", rolling_months=13, stdout=StringIO())
        self.assertEqual((cc.call_args.kwargs["from_month"], cc.call_args.kwargs["to_month"]), ("2025-12", "2026-12"))


class LectureReseau(TestCase):
    def lire(self, lignes):
        cur = mock.Mock()
        cur.fetchall.return_value = lignes
        res = {("A", 2026, 12): {"fms_grid_kwh": D("10")}}
        FinancialConsoService._lire_reseau(cur, "B.G", ["A", "B"], date(2026, 12, 1), date(2026, 12, 31), res, 400, 3)
        return cur, res

    def test_jours_mesures_seulement(self):
        cur, res = self.lire([("A", 2026, 12, 28, 22.684, 3, 250.4), ("B", 2026, 12, 2, 0, 0, 0), ("C", 2026, 12, 0, None, None, None)])
        a, b, c = (res[(s, 2026, 12)] for s in "ABC")
        self.assertEqual((a["fms_grid_kwh"], a["grid_jours_mesures"], a["grid_dispo_h_jour"], a["grid_coupures"], a["grid_coupures_min"]),
                         (10, 28, D("22.68"), 3, 250))
        self.assertEqual((b["grid_jours_mesures"], b["grid_dispo_h_jour"], b["grid_coupures"]), (2, None, None))   # trop peu de jours : jamais 0
        self.assertEqual((c["grid_jours_mesures"], c["grid_dispo_h_jour"]), (0, None))
        sql, params = cur.execute.call_args.args
        self.assertEqual((sql.count("%s"), len(params)), (4, 4))
        self.assertIn("METERING_AC_UNAVAILABILITY_H, 0) < 23", sql)
        self.assertRegex(sql.strip(), r"^SELECT ")

    def test_etat_affiche(self):
        m = mesure()
        self.assertEqual((etat_reseau(m, "On Grid")["grid_etat"], etat_reseau(m, "On Grid")["grid_dispo_h_jour"]), ("MESURE", 22.7))
        zero = etat_reseau({**m, "grid_dispo_h_jour": D("0")}, "On Grid")
        self.assertEqual((zero["grid_etat"], zero["grid_dispo_h_jour"]), ("MESURE", 0.0))                          # vrai 0 h mesuré
        hors = etat_reseau({**m, "grid_dispo_h_jour": D("0")}, "Off Grid")
        self.assertEqual((hors["grid_etat"], hors["grid_dispo_h_jour"], hors["grid_coupures"]), ("HORS_RESEAU", None, None))
        self.assertEqual(etat_reseau({}, "Off-Grid")["grid_etat"], "HORS_RESEAU")
        self.assertIn("Aucun relevé", etat_reseau({}, None)["grid_motif"])
        self.assertIn("compteur muet", etat_reseau({"grid_jours_mesures": 0}, "On Grid")["grid_motif"])
        self.assertIn("Seulement 2 jours mesurés", etat_reseau({"grid_jours_mesures": 2}, "On Grid")["grid_motif"])


class EcranConso(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(get_user_model().objects.create_user(username="u", email="u@x.test", password="x"))
        a = Site.objects.create(site_id="DKR_0001", name="A", zone="DKR", raccordement_grid="On Grid")
        b = Site.objects.create(site_id="DKR_0002", name="B", zone="DKR", raccordement_grid="Off Grid")
        FinancialConsoMonthly.objects.create(site=a, year=2026, month=11, **mesure())
        FinancialConsoMonthly.objects.create(site=b, year=2026, month=11, grid_jours_mesures=4, grid_dispo_h_jour=0, grid_coupures=0, grid_coupures_min=0)

    def lire(self, **p):
        return self.client.get("/api/financial/suivi-conso/", {"year_start": 2026, "month_start": 11, "year_end": 2026, "month_end": 11, **p})

    def test_lignes_et_totaux(self):
        lignes = {r["site_id"]: r for r in self.lire().data["results"]}
        self.assertEqual((lignes["DKR_0001"]["grid_dispo_h_jour"], lignes["DKR_0001"]["grid_coupures"], lignes["DKR_0001"]["fms_grid_kwh"]), (22.7, 3, "900.000"))
        self.assertEqual((lignes["DKR_0002"]["grid_etat"], lignes["DKR_0002"]["grid_dispo_h_jour"]), ("HORS_RESEAU", None))
        # un état du réseau sans consommation n'ajoute pas de ligne « sans donnée » aux totaux
        self.assertEqual([r["site_id"] for r in self.lire(avec_sites_sans_donnees=0).data["results"]], ["DKR_0001"])

    def test_export(self):
        texte = self.lire(export="csv", columns="site_id,grid_dispo_h_jour,grid_coupures,grid_motif").content.decode("utf-8-sig")
        self.assertIn("Disponibilité réseau (h/jour)", texte)
        self.assertIn("DKR_0001,22.7,3,", texte)
        self.assertIn("DKR_0002,,,Site non raccordé au réseau.", texte)

"""Load du mois pris dans la partie Fuel quand il n'est pas importé, et écart avec la redevance facturée par Aktivco (30/12/2026)."""
import tempfile
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from io import StringIO
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient

from core.models import Site
from financial.models import FinancialEvaluation, FinancialFeeRule, RedevanceFacturee, SiteMonthlyLoad
from financial.services import facture_aktivco as FA
from financial.services.loads import loads_du_mois
from financial.views import _run_financial_evaluation
from fuel_tracking.models import FuelImportBatch, FuelSiteDailyFacts


def mesurer(code, w, y, m, jours, data_id=1):
    FuelSiteDailyFacts.objects.bulk_create([FuelSiteDailyFacts(country="Senegal", data_id=data_id, site_id=code, date=date(y, m, 1) + timedelta(days=i),
                                                               load_dc_w=w) for i in range(jours)])


def lot(nom="targets.xlsx", statut="ACCEPTED", type_="TARGET_FUEL", **k):
    return FuelImportBatch.objects.create(source_type=type_, file_name=nom, file_hash=nom, status=statut, **k)


def facture(jour, **sites):
    b = lot(f"facture_{jour}.xlsx")
    for code, v in sites.items():
        RedevanceFacturee.objects.create(date_facture=jour, site_code=code, lot=b, **{"typologie": "A_Ax_GG", "configuration": "Outdoor",
                                                                                     "prorata": 1, "redevance": 200000, **v})
    return b


ENTETE = ["Site ID", "Typologie facturée", "Configuration", "Puissance Facturée", "Prorata\nGrid", "Grid", "Reference Monthly Grid Targets"]


def onglet(*lignes, jour=datetime(2026, 10, 1)):
    return [[1, 2, 3], ["Nbr de sites", len(lignes)], ["Date Facture", jour], [], ENTETE, *map(list, lignes)]


def onglet_oui(*lignes, jour=datetime(2026, 10, 1)):
    """Forme du fichier « Fuel & Grid Targets » : statut de facturation, sans montant ni cible."""
    return [[1, 2, 3], [], ["Date Facture", jour], [], [*ENTETE[:5], "Redevance Grid\nfacturée"], *map(list, lignes)]


class LireOnglet(SimpleTestCase):
    def test_lecture(self):
        jour, s, montants = FA.lire_onglet(onglet(("dkr_0001 ", "A_Ax_GG S1", "Outdoor", 2000.0, 0.5, 100000.25, 900), ("DKR_0002", "", None, "", None, 0, ""),
                                        ("DKR_0001", "doublon", "Indoor", 1, 1, 1, 1), ("Total", None, None, None, None, 5, None)))
        self.assertEqual((jour, montants), (date(2026, 10, 1), True))
        self.assertEqual(s, {"DKR_0001": {"typologie": "A_Ax_GG S1", "configuration": "Outdoor", "load_w": D("2000.0"), "prorata": D("0.5"),
                                          "redevance": D("100000.25"), "cible_kwh": D("900")},
                             "DKR_0002": {"typologie": None, "configuration": None, "load_w": None, "prorata": None, "redevance": D("0"), "cible_kwh": None}})

    def test_statut_sans_montant(self):
        """« ESCO Senegal_Fuel & Grid Targets.xlsx » réel : « Redevance Grid facturée » vaut « Oui » ou « 0 », jamais un montant."""
        jour, s, montants = FA.lire_onglet(onglet_oui(("DKR_0001", "A_Ax_GG ", "Outdoor", 2000, 1, "Oui"), ("DKR_0002", "A_Ax_GG", "Outdoor", 2000, 1, "0"),
                                                      ("DKR_0003", "A_Ax_GG", "Outdoor", 2000, 1, 0), ("DKR_0004", "A_Ax_GG", "Outdoor", 2000, 1, None)))
        self.assertEqual((jour, montants, {c: v["redevance"] for c, v in s.items()}),
                         (date(2026, 10, 1), False, {"DKR_0001": None, "DKR_0002": D("0"), "DKR_0003": D("0")}))      # statut vide : site absent

    def test_onglet_inutilisable(self):
        self.assertEqual(FA.lire_onglet([["rien"]]), (None, {}, True))
        self.assertEqual(FA.lire_onglet(onglet(jour=None)), (None, {}, True))
        self.assertEqual(FA.lire_onglet([r if r != ENTETE else ENTETE[:5] for r in onglet(("DKR_0001",))]), (None, {}, True))


class Base(TestCase):
    def setUp(self):
        self.site = self.creer("DKR_0001")
        for conf, w, r in (("OUTDOOR", 2000, 200000), ("OUTDOOR", 2500, 250000), ("OUTDOOR", 3000, 300000), ("INDOOR", 2000, 180000)):
            FinancialFeeRule.objects.create(typology="A_Ax_GG", configuration=conf, load_w=w, redevance=r, cible_kwh_j=D(w) / 100)
        self.api = APIClient()
        self.api.force_authenticate(get_user_model().objects.create_user(username="u", email="u@x.test", password="x"))

    def creer(self, code, **k):
        from billing.models import ContractSiteLink

        s = Site.objects.create(**{"site_id": code, "name": code, "zone": "DKR", "invoice_payment": "Aktivco", "grid_fee": True,
                                   "billing_typology": "A_Ax_GG", "site_type": "OUTDOOR", **k})
        ContractSiteLink.objects.create(numero_compte_contrat=f"C{code}", site=s)
        return s

    def load(self, m, w, y=2026):
        SiteMonthlyLoad.objects.create(site=self.site, year=y, month=m, load_w=w)

    def un(self, m=11):
        x = loads_du_mois([self.site], 2026, m).get(self.site.pk)
        return x and (x["w"], x["origine"], x["mois"])


class LoadsDuMois(Base):
    def test_ordre(self):
        self.assertIsNone(self.un())
        facture(date(2026, 10, 1), DKR_0001={"load_w": 3000})
        self.assertEqual(self.un(), (3000, "FACTURE", "2026-10"))
        self.assertIsNone(self.un(9))                                           # facture d'octobre : rien à dire de septembre
        mesurer("DKR_0001", 2100, 2026, 11, 20)
        self.assertEqual(self.un(), (2500, "MESURE", "2026-11"))
        self.load(8, 2000)                                                      # dernier load importé avant la mesure (contrôle du 30/12)
        self.assertEqual(self.un(), (2000, "DERNIER_CONNU", "2026-08"))
        self.site.analysis_load = 1800
        self.assertEqual(self.un(), (1800, "REFERENTIEL", None))                # inchangé
        self.load(11, 3000)
        self.assertEqual(self.un(), (3000, "MOIS", "2026-11"))                  # le load importé l'emporte toujours

    def test_mesure_ecartee(self):
        mesurer("DKR_0001", 2100, 2026, 9, 9)                                   # 9 jours : trop peu
        mesurer("DKR_0001", 900, 2026, 10, 10)
        mesurer("DKR_0001", 2100, 2026, 11, 20)
        mesurer("DKR_0001", 2900, 2026, 11, 20, data_id=2)                      # deux identifiants Snowflake pour le même code
        self.assertEqual([self.un(m) for m in (9, 10, 11)], [None, (1000, "MESURE", "2026-10"), None])

    def test_code_en_minuscules(self):
        self.site = self.creer("klk_1052")
        mesurer("KLK_1052", 2400, 2026, 11, 30)
        self.assertEqual(self.un(), (2500, "MESURE", "2026-11"))


class Evaluation(Base):
    def evaluer(self):
        r = _run_financial_evaluation(2026, 11)
        return r, FinancialEvaluation.objects.get(site=self.site)

    def test_redevance_provisoire_puis_confirmee(self):
        mesurer("DKR_0001", 2100, 2026, 11, 24)
        r, e = self.evaluer()
        self.assertEqual((e.load_w, e.load_origine, e.load_mois, e.redevance, e.is_provisional), (2500, "MESURE", "2026-11", D("250000"), True))
        self.assertIn("load mesuré sur 24 jours", e.calculation_warning)
        self.assertEqual((r["load_provisoire"], r["no_load"]), (1, 0))
        self.load(11, 3000)
        r, e = self.evaluer()
        self.assertEqual((e.load_w, e.load_origine, e.redevance), (3000, "MOIS", D("300000")))
        self.assertNotIn("Load", e.calculation_warning)
        self.assertEqual(r["load_provisoire"], 0)

    def test_sans_aucun_load(self):
        r, e = self.evaluer()
        self.assertEqual((e.load_w, e.load_origine, e.redevance, r["no_load"]), (None, None, None, 1))

    def payee(self):
        from billing.models import ImportBatch, MonthlySynthesis, SonatelInvoice

        f = SonatelInvoice.objects.create(batch=ImportBatch.objects.create(source_filename="f.xlsx"), site=self.site, numero_compte_contrat="CDKR_0001", numero_facture="F1", payment_status="PAID",
                                          date_debut_periode=date(2026, 11, 1), date_fin_periode=date(2026, 11, 30))
        MonthlySynthesis.objects.create(source=f, numero_compte_contrat="CDKR_0001", numero_facture="F1", year=2026, month=11, montant_hors_tva=400000,
                                        period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), period_total_days=30, days_covered=30, conso=1000)

    def test_pas_de_ticket_sur_un_load_provisoire(self):
        from esco.services.accueil import bloc_marge
        from esco.services.tickets import anomalies_marge

        self.payee()
        mesurer("DKR_0001", 2100, 2026, 11, 24)
        _, e = self.evaluer()
        self.assertEqual((e.calculation_source, e.marge_statut, e.is_provisional), ("PAID_INVOICE", "NOK", True))
        self.assertEqual(anomalies_marge([(2026, 11)]), {})
        m = bloc_marge(2026, 11)
        self.assertEqual((m["marge_grid"], m["nb_load_provisoire"]), (-150000.0, 1))
        self.load(11, 3000)
        _, e = self.evaluer()
        self.assertEqual((e.marge_statut, e.is_provisional), ("NOK", False))
        self.assertEqual(list(anomalies_marge([(2026, 11)])), ["DKR_0001:2026-11"])

    def test_suivi_conso_signale_l_origine(self):
        def ligne():
            r = self.api.get("/api/financial/suivi-conso/", {"year_start": 2026, "month_start": 11, "year_end": 2026, "month_end": 11})
            x = r.data["results"][0]
            return x["load_w"], x["load_origine"], x["load_repris_de"], x["conso_target"]

        mesurer("DKR_0001", 2100, 2026, 11, 24)
        attendu = (2500, "MESURE", None, "750.000")
        self.assertEqual(ligne(), attendu)                                      # pas encore évalué
        self.evaluer()
        self.assertEqual(ligne(), attendu)                                      # évalué : même load, même target
        FuelSiteDailyFacts.objects.all().delete()
        self.load(9, 2000)
        self.evaluer()
        self.assertEqual(ligne(), (2000, "DERNIER_CONNU", "2026-09", "600.000"))

    def test_estimation_inchangee(self):
        """La cible issue d'un load provisoire est montrée, jamais utilisée pour estimer, même quand le mois est évalué."""
        from estimation.models import EstimationBatch, EstimationResult
        from estimation.tasks import estimer_site, preparer_batch

        mesurer("DKR_0001", 2100, 2026, 11, 24)
        self.evaluer()
        b = EstimationBatch.objects.create(year=2026, month=11, status="DONE")
        with mock.patch("estimation.services.fms_v1.lire_mesures", return_value={}), mock.patch("estimation.services.fms_v1.lire_loads", return_value={}):
            preparer_batch(b, [self.site])
            r = EstimationResult.objects.create(batch=b, site=self.site)
            estimer_site(r)
        self.assertEqual((r.source_utilisee, r.conso_estimee_kwh, r.diagnostic["cible"]["origine"]), ("NC", None, "MESURE"))
        self.assertEqual(r.diagnostic["cible"]["kwh"], 750.0)


class Ecarts(Base):
    def setUp(self):
        super().setUp()
        self.load(11, 2500)
        for code, k in (("DKR_0002", {}), ("DKR_0003", {}), ("DKR_0004", {}), ("DKR_0005", {}), ("DKR_0006", {"billing_typology": "INCONNUE"})):
            SiteMonthlyLoad.objects.create(site=self.creer(code, **k), year=2026, month=11, load_w=2000)
        facture(date(2026, 10, 1), DKR_0001={"load_w": 2000}, DKR_0002={"load_w": 2000, "prorata": D("0.5"), "redevance": 100000},
                DKR_0003={"load_w": 2000, "configuration": "Indoor", "redevance": 180000}, DKR_0004={"load_w": 2000, "redevance": 0},
                DKR_0006={"load_w": 2000}, DKR_0099={"load_w": 2000}, DKR_0098={"redevance": 0})
        _run_financial_evaluation(2026, 11)

    def test_ecart_et_cause_par_site(self):
        r = FA.ecarts_du_mois(2026, 11)
        self.assertEqual({l["site_id"]: (l["ecart"], l["cause"]) for l in r["lignes"]}, {
            "DKR_0001": (D("50000"), "LOAD"), "DKR_0002": (D("0"), "EGAL"), "DKR_0003": (D("20000"), "TYPOLOGIE"), "DKR_0004": (None, "NON_FACTURE"),
            "DKR_0005": (None, "ABSENT_FACTURE"), "DKR_0006": (None, "SANS_REDEVANCE"), "DKR_0099": (None, "SANS_REDEVANCE")})
        self.assertEqual((r["sites_compares"], r["sites_en_ecart"], r["redevance_enertrack"], r["redevance_facturee"], r["ecart_plus"], r["ecart_moins"]),
                         (3, 2, D("650000"), D("580000"), D("70000"), D("0")))
        self.assertEqual((r["date_facture"], r["loads"]), (date(2026, 10, 1), {"MOIS": 6}))
        self.assertEqual([l["site_id"] for l in r["lignes"][:2]], ["DKR_0001", "DKR_0003"])        # les plus gros écarts d'abord

    def test_raison_des_sites_factures_sans_redevance(self):
        """31/12/2026 : 155 sites facturés par Aktivco n'avaient pas d'évaluation, sans que l'écran dise pourquoi."""
        from billing.models import ContractSiteLink

        for code, k in (("DKR_0010", {"invoice_payment": "Sonatel"}), ("DKR_0011", {"grid_fee": False}), ("DKR_0012", {"invoice_payment": None, "grid_fee": None}),
                        ("DKR_0013", {}), ("DKR_0014", {})):
            self.creer(code, **k)
        ContractSiteLink.objects.filter(site__site_id="DKR_0013").delete()
        facture(date(2026, 10, 2), **{c: {"load_w": 2000} for c in ("DKR_0001", "DKR_0006", "DKR_0010", "DKR_0011", "DKR_0012", "DKR_0013", "DKR_0014", "DKR_0099")})
        self.assertEqual({l["site_id"]: l["raison"] for l in FA.ecarts_du_mois(2026, 11)["lignes"] if l["raison"]}, {
            "DKR_0006": "combinaison absente du catalogue", "DKR_0010": "« Paiement facture » = Sonatel, pas Aktivco", "DKR_0011": "« Redevance Grid » à Non",
            "DKR_0012": "« Paiement facture » non renseigné ; « Redevance Grid » non renseignée", "DKR_0013": "évaluation du mois à relancer",
            "DKR_0014": "évaluation du mois à relancer", "DKR_0099": "site absent de la Gestion des sites"})

    def test_site_sans_contrat_senelec_evalue_sans_marge(self):
        """31/12/2026 : fournisseur tiers ou pas de contrat, la redevance est due ; sans coût connu la marge reste n.d. et ne gonfle aucun total."""
        from billing.models import ContractSiteLink
        from esco.services.accueil import bloc_marge

        for code, fiche in (("DKR_0020", "Fournisseurs Tiers"), ("DKR_0021", None), ("DKR_0022", "Prepaid"), ("DKR_0023", "x"), ("DKR_0024", "x")):
            s = self.creer(code, **({"invoice_payment": "Sonatel"} if code == "DKR_0023" else {"grid_fee": False} if code == "DKR_0024" else {}))
            Site.objects.filter(pk=s.pk).update(contract_number=fiche)
            SiteMonthlyLoad.objects.create(site=s, year=2026, month=11, load_w=2000)
        ContractSiteLink.objects.filter(site__site_id__in=["DKR_0020", "DKR_0021", "DKR_0022", "DKR_0023", "DKR_0024"]).delete()
        ContractSiteLink.objects.create(numero_compte_contrat="Prepaid", site=Site.objects.get(site_id="DKR_0022"))
        avant, pilotage = self.api.get("/api/financial/evaluations/stats/", {"year": 2026, "month": 11}).json(), bloc_marge(2026, 11)
        r = _run_financial_evaluation(2026, 11)
        self.assertEqual(r["sans_contrat"], 3)
        evs = {e.site.site_id: e for e in FinancialEvaluation.objects.select_related("site").filter(year=2026, month=11)}
        self.assertFalse({"DKR_0023", "DKR_0024"} & set(evs))                          # Sonatel paie, ou pas de redevance Grid : toujours exclus
        for code, dit in (("DKR_0020", "« Fournisseurs Tiers »"), ("DKR_0021", "contrat non renseigné"), ("DKR_0022", "« Prepaid »")):
            e = evs[code]
            self.assertEqual((e.redevance, e.montant_base_calcul, e.marge, e.marge_statut, e.calculation_source, e.is_provisional),
                             (D("200000"), None, None, None, "NO_DATA", True))
            self.assertIn(dit, e.calculation_warning)
            self.assertIn("marge n.d.", e.calculation_warning)
        self.assertNotIn("contrat", evs["DKR_0001"].calculation_warning)
        fiche = self.api.get("/api/financial/evaluations/DKR_0020/detail/", {"year": 2026, "month": 11}).json()
        self.assertEqual((fiche["summary"]["total_marge"], fiche["history"][0]["marge"], D(fiche["history"][0]["redevance"])), (None, None, D("200000")))
        apres = self.api.get("/api/financial/evaluations/stats/", {"year": 2026, "month": 11}).json()
        self.assertEqual([apres[k] for k in ("total_marge", "total_facture", "count_ok", "count_nok")], [avant[k] for k in ("total_marge", "total_facture", "count_ok", "count_nok")])
        self.assertEqual((D(apres["total_redevance"]) - D(avant["total_redevance"]), D(apres["redevance_sans_cout"]) - D(avant["redevance_sans_cout"]),
                          apres["count_sans_cout"] - avant["count_sans_cout"]), (D("600000"), D("600000"), 3))
        p = bloc_marge(2026, 11)
        self.assertEqual([p[k] for k in ("redevance_grid", "cout_grid_ht", "marge_grid")], [pilotage[k] for k in ("redevance_grid", "cout_grid_ht", "marge_grid")])
        m = self.api.get("/api/financial/dashboard/factures-vs-redevances/", {"year": 2026, "month": 11}).json()[0]
        self.assertEqual((m["redevance_sans_cout"], m["count_sans_cout"]), (apres["redevance_sans_cout"], apres["count_sans_cout"]))
        facture(date(2026, 10, 2), DKR_0001={"load_w": 2000}, DKR_0020={"load_w": 2000}, DKR_0021={"load_w": 2000, "redevance": 0})
        out = StringIO()
        call_command("sync_redevances_facturees", mois="2026-11", stdout=out)
        self.assertIn("évalués sans contrat Senelec : 2 sites, redevance EnerTrack 400 000 F", out.getvalue().replace("\u202f", " ").replace("\xa0", " "))
        self.assertIn("(DKR_0021)", out.getvalue())

    def test_site_sans_contrat_avec_un_cout_estime_a_une_marge(self):
        """Un coût connu suffit : montant de l'estimation, ou provision du lot validé par le Grid Manager."""
        from billing.models import ContractSiteLink
        from estimation.models import EstimationBatch, EstimationResult

        ContractSiteLink.objects.filter(site=self.site).delete()
        b = EstimationBatch.objects.create(year=2026, month=11, status="DONE")
        EstimationResult.objects.create(batch=b, site=self.site, montant_estime=D("150000"))
        _run_financial_evaluation(2026, 11)
        e = FinancialEvaluation.objects.get(site=self.site, year=2026, month=11)
        self.assertEqual((e.marge, e.marge_statut, e.calculation_source), (D("100000"), "OK", "ESTIMATION_ONLY"))

    def test_api_liste_et_export(self):
        url = "/api/financial/ecarts-redevance/"
        self.assertEqual(self.api.get(url, {"year": 2026, "month": 13}).status_code, 400)
        self.assertEqual(self.api.get(url, {"year": 2026}).status_code, 400)
        self.assertEqual(self.api.get(url, {"year": 2026, "month": 11}).json()["sites_en_ecart"], 2)
        csv = self.api.get(url, {"year": 2026, "month": 11, "export": "csv"}).content.decode("utf-8-sig")
        self.assertIn("DKR_0001,DKR_0001,DKR,250000.000,200000.000,50000.000,Load différent,A_Ax_GG,OUTDOOR,2500,MOIS,A_Ax_GG,Outdoor,2000", csv)
        self.assertTrue(csv.splitlines()[1].endswith(",facture,"))
        self.assertTrue(next(x for x in csv.splitlines() if x.startswith("DKR_0099,")).endswith(",facture,site absent de la Gestion des sites"))
        r = self.api.get(url, {"year": 2026, "month": 9}).json()                                     # aucune facture à cette date
        self.assertEqual((r["date_facture"], r["lignes"]), (None, []))
        l = {x["site_id"]: x for x in self.api.get("/api/financial/evaluations/", {"year": 2026, "month": 11}).json()["results"]}
        self.assertEqual([l["DKR_0002"][k] for k in ("redevance_facturee", "ecart_redevance", "ecart_cause", "facture_aktivco")], ["200000.000", "0", "EGAL", "2026-10-01"])
        self.assertEqual([l["DKR_0005"][k] for k in ("redevance_facturee", "ecart_redevance", "ecart_cause")], [None, None, "ABSENT_FACTURE"])
        self.assertEqual(APIClient().get(url, {"year": 2026, "month": 11}).status_code, 401)

    def test_facture_la_plus_recente_avant_la_fin_du_mois(self):
        facture(date(2026, 11, 30), DKR_0001={"load_w": 2500, "redevance": 250000})
        facture(date(2026, 12, 1), DKR_0001={"load_w": 3000, "redevance": 300000})
        self.assertEqual(FA.factures_du_mois(2026, 11)["date_facture"], date(2026, 11, 30))
        self.assertEqual(FA.factures_du_mois(2026, 12)["date_facture"], date(2026, 12, 1))
        self.assertEqual(FA.factures_du_mois(2026, 10)["date_facture"], date(2026, 10, 1))


class Synchronisation(TestCase):
    def fichier(self, nom, rows, **k):
        import openpyxl

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Akt Inv. Senegal"
        for r in rows:
            ws.append(r)
        chemin = Path(self.dossier.name) / nom
        wb.save(chemin)
        return lot(nom, archive_path=str(chemin), **k)

    def setUp(self):
        self.dossier = tempfile.TemporaryDirectory()
        self.addCleanup(self.dossier.cleanup)

    def valeurs(self):
        return list(RedevanceFacturee.objects.order_by("date_facture").values_list("date_facture", "redevance"))

    def test_lecture_remplacement_et_retrait(self):
        ligne = ("DKR_0001", "A_Ax_GG", "Outdoor", 2000, 1, 200000, 900)
        a = self.fichier("a.xlsx", onglet(ligne), summary={"format": "x"})
        self.fichier("refuse.xlsx", onglet(ligne, jour=datetime(2026, 11, 1)), statut="REJECTED")
        lot("perdu.xlsx", archive_path="/nulle/part.xlsx", type_="CLOSING")
        r = {x["fichier"]: x for x in FA.synchroniser()}
        self.assertEqual((r["a.xlsx"]["sites"], r["perdu.xlsx"]["erreur"], len(r)), (1, "fichier introuvable sur le serveur", 2))
        self.assertEqual(self.valeurs(), [(date(2026, 10, 1), D("200000"))])
        a.refresh_from_db()
        self.assertEqual((a.summary["format"], a.summary[FA.MARQUE]["sites"]), ("x", 1))             # le résumé du Fuel est gardé
        self.assertEqual([x["fichier"] for x in FA.synchroniser()], ["perdu.xlsx"])                  # déjà lu : pas relu
        b = self.fichier("b.xlsx", onglet((*ligne[:5], 210000, 900)))
        FA.synchroniser()
        self.assertEqual(self.valeurs(), [(date(2026, 10, 1), D("210000"))])                         # même date : le dernier reçu l'emporte
        b.status = "REJECTED"
        b.save()
        FA.synchroniser()
        self.assertEqual(self.valeurs(), [(date(2026, 10, 1), D("200000"))])                         # fichier retiré : le précédent revient

    def test_fichier_illisible_et_commande(self):
        chemin = Path(self.dossier.name) / "casse.xlsx"
        chemin.write_bytes(b"pas un classeur")
        lot("casse.xlsx", archive_path=str(chemin))
        self.fichier("a.xlsx", onglet(("DKR_0001", "A_Ax_GG", "Outdoor", 2000, 1, 200000, 900)))
        out = StringIO()
        with self.assertLogs("financial.services.facture_aktivco", "ERROR"):
            call_command("sync_redevances_facturees", "--mois", "2026-09,2026-11", stdout=out)
        t = out.getvalue()
        self.assertIn("casse.xlsx : lecture impossible", t)
        self.assertIn("a.xlsx : facture du 01/10/2026, 1 sites, dont 1 facturés pour le Grid", t)
        self.assertNotIn("archive absente", t)
        self.assertIn("2026-09 : aucune facture Aktivco", t)
        self.assertIn("Facturé, sans redevance dans EnerTrack", t)
        self.assertRegex(t, r"sans redevance, (site absent de la Gestion des sites|évaluation du mois à relancer) : 1 sites, 200 000 F facturés \(DKR_0001\)")

    def test_fichier_disparu_renvoye(self):
        """Constat en production le 30/12/2026 : les copies d'archive des targets n'étaient plus sur le serveur."""
        import openpyxl

        from financial.tasks import lire_factures_aktivco
        from fuel_tracking.services import stock_import_pipeline as P

        wb = openpyxl.Workbook()
        wb.active.title = "Akt Inv. Senegal"
        for r in onglet(("DKR_0001", "A_Ax_GG", "Outdoor", 2000, 1, 200000, 900)):
            wb.active.append(r)
        wb.save(Path(self.dossier.name) / "t.xlsx")
        data = (Path(self.dossier.name) / "t.xlsx").read_bytes()
        envoyer = lambda: P.process_bytes(data, "t.xlsx", "TARGET_FUEL", origin="UPLOAD")  # noqa: E731
        with self.settings(FUEL_IMPORT_ROOT=self.dossier.name), mock.patch("financial.tasks.lire_factures_aktivco.delay") as tache:
            b = lot("t.xlsx", archive_path="/nulle/part/t.xlsx")
            b.file_hash = P.sha256(data)
            b.save()
            out = StringIO()
            call_command("sync_redevances_facturees", "--mois", "2026-11", stdout=out)
            self.assertIn("1 copie(s) d'archive absente(s) du serveur, par exemple /nulle/part/t.xlsx", out.getvalue())
            with self.captureOnCommitCallbacks(execute=True):
                double = envoyer()
            self.assertEqual((double.status, double.duplicate_of_id, tache.call_count), ("REJECTED", b.pk, 1))
            self.assertIn("ses données ne changent pas. Sa copie, absente du serveur, a été remise en place.", double.status_message)
            self.assertEqual(double.summary, {"archive_remise": True})
            b.refresh_from_db()
            self.assertEqual(Path(b.archive_path).read_bytes(), data)
            self.assertEqual([x["sites"] for x in lire_factures_aktivco()], ["1"])
            self.assertEqual(self.valeurs(), [(date(2026, 10, 1), D("200000"))])
            with self.captureOnCommitCallbacks(execute=True):                                          # la copie est là : rien à refaire
                self.assertNotIn("remise en place", envoyer().status_message)
            self.assertEqual(tache.call_count, 1)

    def test_facture_en_vigueur_dans_configuration_pas_encore_lue(self):
        from fuel_tracking.services.fuel_targets_calc import FORMAT

        self.assertIsNone(FA.ecarts_du_mois(2026, 11)["non_lu"])
        chemin = Path(self.dossier.name) / "targets.xlsx"
        lot(archive_path=str(chemin), summary={"format": FORMAT, "date_facture": "2026-10-01"})
        attendu = {"fichier": "targets.xlsx", "date_facture": "2026-10-01", "copie": False, "sans_grid": False}
        self.assertEqual(FA.ecarts_du_mois(2026, 11)["non_lu"], attendu)
        self.assertIsNone(FA.ecarts_du_mois(2026, 9)["non_lu"])                                          # facture d'octobre : pas pour septembre
        out = StringIO()
        call_command("sync_redevances_facturees", "--mois", "2026-11", stdout=out)
        self.assertIn("facture du 2026-10-01 présente dans Configuration (targets.xlsx)", out.getvalue())
        chemin.write_bytes(b"x")
        self.assertEqual(FA.ecarts_du_mois(2026, 11)["non_lu"], {**attendu, "copie": True})
        with mock.patch.object(FA, "lire_onglet", return_value=(None, {}, True)), mock.patch("fuel_tracking.services.stock_import_files.iter_sheets", return_value=[("x", [])]):
            FA.synchroniser()                                                                             # lu, mais sans colonne Grid
        self.assertTrue(FA.ecarts_du_mois(2026, 11)["non_lu"]["sans_grid"])
        facture(date(2026, 10, 1), DKR_0001={"load_w": 2000})
        self.assertIsNone(FA.ecarts_du_mois(2026, 11)["non_lu"])

    def test_lecture_demandee_apres_chaque_import(self):
        from fuel_tracking.services.stock_import_pipeline import demander_factures_aktivco

        with mock.patch("financial.tasks.lire_factures_aktivco.delay", side_effect=OSError("broker")) as tache:
            with self.captureOnCommitCallbacks(execute=True):
                demander_factures_aktivco("BASE_GE")
            self.assertFalse(tache.called)
            with self.assertLogs("fuel_tracking.services.stock_import_pipeline", "ERROR"), self.captureOnCommitCallbacks(execute=True):
                demander_factures_aktivco("CLOSING")                                                    # broker absent : l'import continue
            self.assertTrue(tache.called)


class MontantRecalcule(Base):
    """Constat en production le 30/12/2026 : le fichier « Fuel & Grid Targets » dit « Oui » ou « 0 », sans montant."""
    fichier = Synchronisation.fichier

    def setUp(self):
        super().setUp()
        self.dossier = tempfile.TemporaryDirectory()
        self.addCleanup(self.dossier.cleanup)
        self.load(11, 2500)
        for code in ("DKR_0002", "DKR_0003", "DKR_0004", "DKR_0005"):
            SiteMonthlyLoad.objects.create(site=self.creer(code), year=2026, month=11, load_w=2000)
        _run_financial_evaluation(2026, 11)
        self.lignes = [("DKR_0001", "a_ax GG ", "Outdoor", 2000, 1, "Oui"), ("DKR_0002", "A_Ax_GG", "Outdoor", 2000, 0.5, "Oui"),
                       ("DKR_0003", "A_Ax_GG", "Indoor", 2000, 1, "Oui"), ("DKR_0004", "A_Ax_GG", "Outdoor", 2000, 1, "0"), ("DKR_0005", "A_Ax_GG", "Outdoor", 2100, 1, "Oui")]

    def importer(self, **k):
        return self.fichier("targets.xlsx", onglet_oui(*self.lignes), summary={"format": "x", "date_facture": "2026-10-01"}, **k)

    def test_montant_repris_dans_le_catalogue_et_signale(self):
        ancien = lot("ancien.xlsx", archive_path="/nulle/part.xlsx", summary={"date_facture": "2026-10-01"})
        b = self.importer()
        b.summary = {**b.summary, "facture_aktivco_v1": {"sites": 0, "date_facture": None}}              # lu avant la correction : relu
        b.save()
        out = StringIO()
        call_command("sync_redevances_facturees", "--mois", "2026-11", stdout=out)
        self.assertIn("5 sites, dont 4 facturés pour le Grid (Oui / 0 dans le fichier : montants recalculés avec le catalogue)", out.getvalue())
        self.assertIn("montants facturés recalculés", out.getvalue())
        self.assertNotIn(f"lot {ancien.pk}", out.getvalue())                                             # même facture déjà lue : plus réclamée
        r = FA.ecarts_du_mois(2026, 11)
        self.assertEqual({l["site_id"]: (l["ecart"], l["cause"], l["aktivco"]["mois_entier"], l["aktivco"]["redevance"], l["aktivco"]["recalcule"]) for l in r["lignes"]}, {
            "DKR_0001": (D("50000"), "LOAD", D("200000"), D("200000"), True), "DKR_0002": (D("0"), "EGAL", D("200000"), D("100000"), True),
            "DKR_0003": (D("20000"), "TYPOLOGIE", D("180000"), D("180000"), True), "DKR_0004": (None, "NON_FACTURE", D("0"), D("0"), False),
            "DKR_0005": (None, "MONTANT_INCONNU", None, None, True)})                                    # 2 100 W hors catalogue : pas de montant inventé
        self.assertEqual((r["montants"], r["non_lu"], r["redevance_facturee"], r["sites_compares"]), ("CATALOGUE", None, D("580000"), 3))
        csv = self.api.get("/api/financial/ecarts-redevance/", {"year": 2026, "month": 11, "export": "csv"}).content.decode("utf-8-sig")
        self.assertIn("recalculé avec le catalogue", csv)
        l = {x["site_id"]: x for x in self.api.get("/api/financial/evaluations/", {"year": 2026, "month": 11}).json()["results"]}
        self.assertEqual([l[c]["redevance_facturee_recalculee"] for c in ("DKR_0001", "DKR_0004")], [True, False])

    def test_les_vrais_montants_priment(self):
        reel = self.fichier("closing.xlsx", onglet(("DKR_0001", "A_Ax_GG", "Outdoor", 2000, 1, 210000, 900)), type_="CLOSING")
        self.importer()
        FA.synchroniser()
        r = FA.ecarts_du_mois(2026, 11)
        self.assertEqual((r["montants"], r["fichier"], r["redevance_facturee"]), ("FICHIER", "closing.xlsx", D("210000")))
        self.assertEqual(FA.synchroniser(), [])
        reel.status = "REJECTED"
        reel.save()
        FA.synchroniser()                                                                                # closing retiré : le statut revient
        self.assertEqual(FA.ecarts_du_mois(2026, 11)["montants"], "CATALOGUE")

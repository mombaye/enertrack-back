"""Points restants de l'audit du 29/12/2026 (module Fuel) : un test par correction côté serveur."""
from decimal import Decimal
from io import BytesIO
from unittest import mock

from django.core.cache import cache
from django.utils import timezone

from fuel_tracking.models import ClotureCarburantMois, FuelMovement as MV, LigneFinanceCloture as LC, LigneFinanceSite as L
from fuel_tracking.services import certification_terrain as CT
from fuel_tracking.services import chaine_comptable as CC
from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import cloture_mois as CL
from fuel_tracking.services import controle_enoc as K
from fuel_tracking.services import cph_conso_retenue as R
from fuel_tracking.services import cph_engine as E
from fuel_tracking.services import declarations_pertes_enoc as DP
from fuel_tracking.services import moteur_unique as MU
from fuel_tracking.services import periode_chaines as PC
from fuel_tracking.services import relances_periodes_ouvertes as RP
from fuel_tracking.services.vue_ensemble import HIST_KEY, vue_ensemble
from fuel_tracking.tests_chaine_comptable import admin, demarrage
from fuel_tracking.tests_corrections_decembre import dt, ticket
from fuel_tracking.tests_corrections_restantes import Base, D, D1, D31

AU = D(2027, 1, 5)


def _au(jour=AU):
    return mock.patch.object(timezone, "localdate", return_value=jour)


def declaration(ref, site, litres, jour=None, nature="vol", statut="DECLARED"):
    return MV.objects.create(source_type="ENOC", source_event_id=f"{DP.PREFIXE}{ref}", ticket_reference=ref, site_id=site,
                             movement_type="THEFT" if nature == "vol" else "DRAIN", raw_operation_type=nature, status=statut,
                             movement_datetime=dt(jour) if jour else None, quantity_l=Decimal(litres), retained_in_stock=jour is not None)


class PeriodeDAnalyse(Base):
    def test_le_stock_de_depart_ne_se_dit_jamais_certifie(self):
        demarrage("REPORTE", ce=D(2026, 11, 20), ck=900, cm=700)        # 11 j × 20 L avant le 01/12
        demarrage("VIDE", ce=D(2026, 11, 20), ck=100, cm=100)           # 220 L de conso pour 100 L : ramené à 0
        demarrage("PILE", ce=D(2026, 12, 1), ck=500, cm=500, posterieur=True)
        self.gardien("REPORTE", D(2026, 12, 15), 300)
        x = {y["site_id"]: y for y in PC.analyse(D1, D(2026, 12, 15), au=D(2026, 12, 20))["lignes"]}
        self.assertEqual(x["REPORTE"]["debut"]["libelle"], "RELEVÉ REPORTÉ (11 j)")
        self.assertEqual((x["VIDE"]["debut"]["stock_l"], x["VIDE"]["debut"]["libelle"]), (0, "ESTIMÉ — cuve vide probable"))
        self.assertEqual(x["PILE"]["debut"]["libelle"], "RELEVÉ")
        for y in x.values():
            for b in ("debut", "fin"):
                self.assertNotIn("CERTIFI", (y.get(b) or {}).get("libelle") or "")

    def test_confiance_dans_l_excel_d_analyse(self):
        import openpyxl

        demarrage("REPORTE", ce=D(2026, 11, 20), ck=900, cm=700)
        self.gardien("REPORTE", D(2026, 12, 15), 300)
        with _au(D(2026, 12, 20)):
            ws = openpyxl.load_workbook(BytesIO(CL.fichier_periode(D1, D(2026, 12, 15))[1]))["Analyse par site"]
        ligne = dict(zip([c.value for c in ws[1]], [c.value for c in ws[2]]))
        self.assertEqual((ligne["Confiance du début"], ligne["Confiance de la fin"]), ("faible", "haute"))
        self.assertNotIn("CERTIFI", str(list(ligne.values())))

    def test_plus_de_projection_taux_fois_jours(self):
        row = {"moteur": {"type": "ANALYSE", "conso_l": 100}}
        am = {"estimation_mois_l": 344.4, "equivalent_n1_l": 300, "delta_l": 44.4, "alerte": "Conforme", "conso_moyenne_l_j": 11.1, "jours_mois_n": 31}
        for t in ("ANALYSE", "MOIS_MULTIPLES"):
            row["moteur"]["type"] = t
            a = MU.analyse_mensuelle(row, am)
            self.assertEqual((a["estimation_mois_l"], a["equivalent_n1_l"], a["delta_l"], a["alerte"]), (None,) * 4)
            self.assertEqual(a["conso_moyenne_l_j"], 11.1)                    # la moyenne de la période reste une information
            self.assertIn("choisir un mois entier", a["delta_motif"])


class MoisEntier(Base):
    def test_un_stock_non_calculable_n_a_pas_de_confiance(self):
        demarrage("NEG", ck=300, cm=300)
        self.gardien("NEG", D31, 1080)
        x = self.mois()["NEG"]
        self.assertEqual((x["statut_stock"], x["stock_fin_l"], x["confiance"]), (cs.NON_CALCULABLE, None, None))
        self.assertEqual(L.objects.get(site_id="NEG").confiance, "")

    def test_mois_envoye_la_quantite_volee_ne_bouge_plus(self):
        demarrage("SIM_01")
        declaration("VOL-1", "SIM_01", 300, D(2026, 12, 10))
        _, u = admin()
        self.mois()
        self.assertEqual(CC.chiffres_ecran("2026-12")["vol_a_instruire_l"], 300)
        with _au(D(2027, 1, 6)), mock.patch.object(CL, "_chaine_finale", side_effect=lambda m: CC.calculer_mois(m, au=AU)), \
                mock.patch.object(CL, "donnees_ecran", return_value={"chiffres": {}, "sites": [], "sites_non_traites": 0}):
            CL.envoyer("2026-12", u)
        self.assertEqual(ClotureCarburantMois.objects.get(mois="2026-12").chiffres["vol_probable_l"]["valeur"], 300)
        declaration("VOL-2", "SIM_01", 80, D(2026, 12, 20))                          # ajouté dans ENOC après l'envoi
        MV.objects.filter(ticket_reference="VOL-1").update(status="VALIDATED")       # et le premier est validé
        self.assertEqual(CC.vols_a_instruire("2026-12")["litres"], 80)
        self.assertEqual(CC.chiffres_ecran("2026-12")["vol_a_instruire_l"], 300)     # le chiffre reçu par la Finance


class ControleEnoc(Base):
    def test_termine_sans_quantite_meme_compte_que_la_vue_direction(self):
        demarrage("SIM_01")
        demarrage("SIM_02")
        ticket("PON-1", "SIM_01", "PONCTION", reel_le=D(2026, 12, 9), approuve=120, typ="Ponction ajout")     # terminée, sans réalisé
        ticket("VAL-1", "SIM_02", "TOTAL_CARD", valide=D(2026, 12, 22), approuve=200, statut="validated")
        self.mois()
        s = CC.synthese_non_confirmees(CC.resume("2026-12")["lignes"])
        with _au():
            r = K.liste("2026-12", K.RECENT)
        self.assertEqual({x["ref"] for x in r["lignes"]}, {"PON-1", "VAL-1"})
        sq = s["sans_quantite"]           # D10 (30/12) : « non confirmée » = pas clôturée ; clôturée sans quantité, à part. Ensemble : la même liste
        self.assertEqual((s["demandes"], s["litres"], sq["demandes"], sq["litres"]), (1, 200, 1, 120))
        self.assertEqual((s["demandes"] + sq["demandes"], s["litres"] + sq["litres"]),
                         (r["total"], next(p["litres"] for p in r["par_type"] if p["type"] == K.RECENT)))
        self.assertIn("sans quantité réalisée", next(x["motif"] for x in r["lignes"] if x["ref"] == "PON-1"))

    def test_perte_saisie_sans_mois_est_listee(self):
        demarrage("SIM_01")
        declaration("VID-1", "SIM_01", 150, nature="perte_vidange")
        declaration("VOL-2", "SIM_01", 90, statut="REJECTED")
        declaration("VOL-3", "SIM_01", 60, D(2026, 12, 3))
        self.mois()
        with _au():
            r = K.liste("2026-12", K.SANS_MOIS)["lignes"]
        self.assertEqual([(x["ref"], x["quantite_l"], x["compte"], x["nature"]) for x in r], [("VID-1", 150, False, "Perte (vidange cuve)")])
        self.assertIn("mois concerné absent", r[0]["motif"])
        self.assertEqual(L.objects.get(site_id="SIM_01").pertes_l, 0)
        with self.settings(FUEL_ENOC_DECLARATIONS_PERTES=False), _au():               # règle désactivée : rien n'est lu
            self.assertEqual([x for x in K.anomalies("2026-12")["lignes"] if x["type"] == K.SANS_MOIS], [])

    def test_site_ge_muet_sans_cuve_ou_absent_de_novembre(self):
        demarrage("AVEC_CUVE")
        demarrage("SANS_CUVE", ck=0, cm=0, sans_cuve=True)
        demarrage("SOLAIRE", ck=0, cm=0, sans_cuve=True)
        self.base_ge("AVEC_CUVE", "SANS_CUVE", "NOUVEAU")
        self.assertEqual({x["site_id"] for x in RP.liste_j_moins_3("2026-12", D(2026, 12, 28))}, {"AVEC_CUVE", "SANS_CUVE", "NOUVEAU"})
        self.mois()
        with _au():
            self.assertEqual({x["site_id"] for x in K.liste("2026-12", K.MUET)["lignes"]}, {"AVEC_CUVE", "SANS_CUVE", "NOUVEAU"})
        self.gardien("NOUVEAU", D(2026, 12, 20), 400)                                 # un relevé suffit pour sortir de la liste
        self.assertEqual({x["site_id"] for x in RP.liste_j_moins_3("2026-12", D(2026, 12, 28))}, {"AVEC_CUVE", "SANS_CUVE"})


class DeuxNovembre(Base):
    """P1-1 : le novembre clôturé dans Excel est la seule référence ; le recalcul est nommé « Calcul EnerTrack (test) »."""
    CLOTURE = {"estimation_conso_mois_l": 123054, "estimation_livraison_l": 192625, "vol_probable_l": 31584, "ecart_theorique_l": 35403,
               "estimation_stock_fin_prec_l": 221298}

    def setUp(self):
        super().setUp()
        demarrage("SIM_01", ck=215457, cm=215457)
        for k, v in self.CLOTURE.items():
            LC.objects.create(mois="2026-11", cle=k, libelle=k, valeur_l=v)

    def novembre(self, enregistrer=True, d1=D(2026, 11, 1)):
        rows = [{"site_id": "SIM_01", "analyse_variation": {"variation_l": 140000, "conso_theorique_retenue_l": 130000},
                 "ravitaillement": {"eydon_l": 180000}}]
        an = {"total": {"conso_theorique_l": 130000, "variation_l": 140000}, "meme_perimetre": {"variation_pct_theorique": 107.7}}
        synth = {"estimation_stock_fin_l": {"valeur": 215457, "chaine": "comptable"}, "vol_probable_l": {"valeur": 31584},
                 "estimation_conso_prec_l": {"valeur": 120000}}
        v = vue_ensemble(rows, synth, an, d1, D(2026, 11, 30), enregistrer=enregistrer)
        return v, {i["cle"]: i for i in v["indicateurs"]}

    def test_vue_analyste_de_novembre(self):
        v, i = self.novembre()
        self.assertEqual((i["conso_variation_l"]["valeur"], i["conso_variation_l"]["calcul_test_l"]), (123054, 140000))
        self.assertEqual((i["livraisons_l"]["valeur"], i["livraisons_l"]["calcul_test_l"]), (192625, 180000))
        self.assertEqual({k: x["origine"] for k, x in i.items()},
                         {"conso_theorique_l": "calcul_test", "conso_variation_l": "cloture", "mesure_theorique_pct": "calcul_test",
                          "vol_probable_l": "cloture", "livraisons_l": "cloture", "stock_fin_l": "cloture"})
        self.assertEqual(i["conso_theorique_l"]["calcul_test_libelle"], "Calcul EnerTrack (test)")
        self.assertEqual(i["conso_variation_l"]["ecart_mois_precedent"], 3054)       # clôture contre clôture, jamais contre un recalcul
        self.assertTrue(v["bilan"]["note"].startswith("Calcul EnerTrack (test)"))
        # filtre actif ou période partielle : la clôture n'est connue que pour tout le parc et le mois entier
        for kw in ({"enregistrer": False}, {"d1": D(2026, 11, 10)}):
            _, i = self.novembre(**kw)
            self.assertEqual((i["conso_variation_l"]["valeur"], i["conso_variation_l"]["origine"]), (140000, "calcul_test"))

    def test_decembre_se_compare_au_novembre_cloture(self):
        cache.set(HIST_KEY + "2026-11", {"conso_theorique_l": 130000, "conso_variation_l": 140000, "livraisons_l": 180000}, None)
        self.mois()
        with _au():
            v = {x["cle"]: x for x in self.ecran(D1, D31)[3]["indicateurs"]}
            c = v["conso_variation_l"]
            self.assertEqual(c["historique"][-2], {"mois": "2026-11", "valeur": 123054})
            self.assertEqual(c["ecart_mois_precedent"], round(c["valeur"] - 123054, 1))
            self.assertEqual(v["livraisons_l"]["historique"][-2]["valeur"], 192625)
            self.assertEqual(v["conso_theorique_l"]["historique"][-2]["valeur"], 130000)
            self.assertNotIn("origine", c)
            # quinze jours de décembre ne se comparent pas à un mois entier
            self.assertIsNone({x["cle"]: x for x in self.ecran(D1, D(2026, 12, 15))[3]["indicateurs"]}["conso_theorique_l"]["ecart_mois_precedent"])

    def test_sans_cloture_importee_rien_ne_change(self):
        LC.objects.all().delete()
        from fuel_tracking.models import DemarrageChaineStock, StockComptableFige

        DemarrageChaineStock.objects.all().delete()
        StockComptableFige.objects.all().delete()
        _, i = self.novembre()
        self.assertEqual(i["conso_variation_l"]["valeur"], 140000)
        self.assertNotIn("origine", i["conso_variation_l"])


class CertificationUnique(Base):
    def _row(self, sid, th="620"):
        return {"site_id": sid, "perimetre": E.PERIMETRE_GE, "conso_theorique_l": Decimal(th), "cph_days": 31, "rapprochement": {}, "rapprochement_statut": None}

    def _val(self, retenue, statut, libelle, motif=None, estimee=False):
        return {"retenue_l": retenue, "conso_comparee_l": retenue, "theorique_l": 620, "theorique_comparee_l": 620, "ecart_l": None if estimee else retenue - 620, "stock_initial_l": 1000, "stock_final_l": 380, "livraisons_l": 0, "rajouts_l": 0, "retraits_l": 0, "enoc": True,
                "type": "MOIS", "certification_unique": {"statut": statut, "libelle": libelle, "motif": motif}, "estimee": estimee}

    def test_controle_cph_un_bilan_estime_n_est_jamais_certifie(self):
        rows = [self._row(s) for s in ("ESTIME", "CERTIFIE", "ECART", "LIVRAISON")]
        m = R.appliquer(rows, D1, D31, valeurs={
            "ESTIME": self._val(620, "NON_CALCULABLE", "Période ouverte", "période ouverte", estimee=True),
            "CERTIFIE": self._val(900, "CERTIFIE", "Certifié"),        # écart du mois hors seuil, bilan terrain certifié : même statut que Suivi Conso
            "ECART": self._val(620, "NON_CERTIFIE", "À qualifier", "écart hors seuil, à qualifier"),
            "LIVRAISON": self._val(630, "NON_CALCULABLE", "Non certifiable", "borne ou livraison estimée")})
        x = {r["site_id"]: r for r in rows}
        self.assertEqual({s: r["rapprochement_statut"] for s, r in x.items()},
                         {"ESTIME": E.R_DONNEES_INCOMPLETES, "CERTIFIE": E.R_CERTIFIE, "ECART": E.R_NON_CERTIFIE, "LIVRAISON": E.R_DONNEES_INCOMPLETES})
        self.assertEqual((x["ESTIME"]["rapprochement"]["ecart_l"], x["ESTIME"]["rapprochement"]["conso_stock_l"]), (None, 620))      # montrée comme dans Suivi Conso, sans écart ni verdict
        self.assertIn("écart non mesurable", x["ESTIME"]["rapprochement"]["motifs"][0])
        self.assertEqual(x["LIVRAISON"]["rapprochement"]["ecart_l"], 10)              # l'écart reste affiché, pour information
        self.assertEqual(x["LIVRAISON"]["statut_rapprochement_calcul"], E.SR_CALCULE)
        self.assertIn("bilans terrain", m["libelle"])

    def test_meme_nombre_de_sites_certifies_dans_validation_conso_et_controle_cph(self):
        from fuel_tracking.models import FuelValidationRun

        demarrage("OK", ck=1000, cm=1000)
        demarrage("ECART", ck=1000, cm=1000)
        demarrage("OUVERT", ck=1000, cm=1000)
        self.gardien("OK", D31, 380)
        self.gardien("ECART", D31, 100)
        self.mois()
        k = CT.compteurs("2026-12")
        self.assertEqual((k["sites"], k["sites_certifies"]), (3, 1))
        self.assertEqual(CT.compteur_du_mois(D1, D31)["sites_certifies"], 1)
        for a, b in ((D1, D(2026, 12, 15)), (D(2026, 11, 1), D(2026, 11, 30)), (D1, D(2027, 1, 31)), (None, None)):
            self.assertIsNone(CT.compteur_du_mois(a, b))
        # Contrôle CPH : lit la certification de la ligne de Suivi Conso, pas une seconde règle
        self.base_ge("OK", "ECART", "OUVERT")
        with _au():
            v = R.retenues(D1, D31)
        self.assertEqual({s: (x["certification_unique"]["statut"], x["estimee"]) for s, x in v.items()},
                         {"OK": ("CERTIFIE", False), "ECART": ("NON_CERTIFIE", False), "OUVERT": ("NON_CALCULABLE", True)})
        for m in (D1, D(2026, 11, 1)):
            FuelValidationRun.objects.create(mois=m, resume={})
        c, _ = admin()
        runs = {r["mois"]: r["certification_unique"] for r in c.get("/api/fuel-tracking/validation/runs/").json()["runs"]}
        self.assertEqual((runs["2026-12"]["sites_certifies"], runs["2026-11"]), (1, None))

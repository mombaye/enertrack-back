"""Corrections demandées le 28/12/2026 pour la clôture de décembre (P1-1 à P1-15), en base : tickets ENOC réels, transition site par
site, un seul moteur, contrôle ENOC, vols et écarts de novembre, envoi à la Finance. Les tests T31 à T39 du moteur pur et le jeu
de données SIM sont dans tests_sim_cloture."""
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from core.models import Site
from fuel_tracking.models import (DemarrageChaineStock as Dem, FuelEnocMovement as EM, FuelEnocQualifiedMovement as EQ, FuelMovement as MV,
                                  FuelStockObservation as Obs, LigneFinanceCloture as LC, LigneFinanceSite as L, StockComptableFige as Fig)
from fuel_tracking.services import certification_terrain as CT
from fuel_tracking.services import chaine_comptable as CC
from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import cloture_mois as CL
from fuel_tracking.services import controle_enoc as K
from fuel_tracking.services import declarations_cloture as DC
from fuel_tracking.services import declarations_pertes_enoc as DP
from fuel_tracking.services import moteur_unique as MU
from fuel_tracking.services import periode_chaines as PC
from fuel_tracking.services import stock_initial_sources as S
from fuel_tracking.services.closing_kpis import analyse_synthese, table_kpis
from fuel_tracking.services.vue_ensemble import vue_ensemble
from fuel_tracking.tests_chaine_comptable import VINGT, Sources, admin, demarrage, envoyer, liv, rel

D = date
FICHIER_VOL = "ESCO SN_Cas vols détectés Clotûre de Nov 2026.xlsx"
FICHIER_ECART = "ESCO SN_Ecart de stock identifés clôture de Nov 2026.xlsx"


def dt(j):
    return timezone.make_aware(datetime(j.year, j.month, j.day, 10))


def ticket(ref, site, fam="TRUCK", valide=None, reel_le=None, approuve=None, reel=None, av=None, ap=None, statut="done", typ=None, source=None,
           tech=None, h=None):
    integre = reel is not None and fam != "PONCTION"
    f = lambda v: None if v is None else Decimal(str(v))  # noqa: E731
    return EQ.objects.create(
        enoc_movement=EM.objects.create(source_id=f"S-{ref}-{EM.objects.count()}"), enoc_reference=ref, site_id_resolved=site, type_family=fam,
        raw_movement_type=typ, raw_status=statut, requested_at=dt(valide or reel_le), approved_at=dt(valide or reel_le),
        actual_operation_at=dt(reel_le) if reel_le else None, approved_quantity_l=f(approuve), actual_quantity_l=f(reel),
        tank_level_before_l=f(av), tank_level_after_l=f(ap), integration_status="INTEGRE" if integre else "NON_INTEGRABLE",
        integrated_quantity_l=f(reel) if integre else None, accounting_at=dt(reel_le) if integre else None, technician_name=tech,
        ponction_source_site_resolved=source, generator_hourmeter_after_h=f(h), business_classification="X", execution_state="TERMINEE")


def heures_simulees():
    """Heures × CPH de l'écran, à partir des litres par jour fixés pour le test (CPH de 5 L/h) : remplacements à démarrer."""
    def hcph(fenetres):
        out = {}
        for s, (a, b) in fenetres.items():
            n = (b - a).days + 1
            vals = [v for j, v in (CC._th({s}, a, b).get(s) or {}).items() if a <= j <= b and v is not None]
            if n > 0:
                x = round(sum(vals), 6) if vals else None
                out[s] = {"litres": x, "heures": None if x is None else x / 5, "source": "FMS" if vals else None, "cph_l_h": 5.0, "jours": n, "jours_vus": len(vals),
                          "du": a.isoformat(), "au": b.isoformat(), "motif": None if vals else "temps de marche n.d.",
                          "reserve": "heures vues moins de la moitié du temps" if vals and 2 * len(vals) <= n else None, "alerte": None, "arret_confirme": False}
        return out

    def mois(a, m, sites, au):
        return hcph({s: (D(a, m, 1), min(cs.dernier_jour(a, m), au - timedelta(days=1))) for s in sites})

    return (mock.patch.object(CC, "dernier_jour_recu", return_value=D(2027, 12, 31)), mock.patch.object(CC, "theorique_hcph", side_effect=hcph),
            mock.patch.object(CC, "theorique_mois", side_effect=mois))


class Base(TestCase):
    """Tickets lus dans la copie ENOC ; relevés de gardien et heures GE remplacés par des valeurs fixes."""
    cap = 5000.0
    gardiens: dict = {}

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.gardiens = {}
        for p in (mock.patch.object(S, "_guard_readings", side_effect=lambda pairs, fetch=True: ({k: v for k, v in self.gardiens.items() if k in pairs}, None)),
                  mock.patch.object(CC, "_th", side_effect=lambda s, a, b: {k: VINGT for k in s}),
                  mock.patch.object(CC, "_capacites", side_effect=lambda s: {k: self.cap for k in s}),
                  mock.patch.object(K, "_gardiens_futurs", return_value=[])):
            p.start()
            self.addCleanup(p.stop)

    def gardien(self, site, j, litres, **k):
        self.gardiens[(site, j)] = {"litres": litres, "compteur": None, **k}

    def mois(self, mois="2026-12", au=D(2027, 1, 5), **k):
        return {x["site_id"]: x for x in CC.calculer_mois(mois, au=au, **k)["lignes"]}


class TicketsTests(Base):
    def test_t33_ticket_valide_non_cloture(self):
        demarrage()
        demarrage("SIM_02")
        ticket("FUEL-VIEUX", "SIM_01", "TOTAL_CARD", valide=D(2026, 12, 5), approuve=200, av=50, statut="validated")
        ticket("FUEL-RECENT", "SIM_02", "TOTAL_CARD", valide=D(2026, 12, 22), approuve=200, av=50, statut="validated")
        x = self.mois()
        self.assertEqual((x["SIM_01"]["livraisons_l"], x["SIM_01"]["livraison_non_confirmee"]), (0, False))
        self.assertEqual((x["SIM_02"]["livraisons_l"], x["SIM_02"]["livraison_non_confirmee"]), (200, True))
        self.assertEqual(CT.statuts_par_site("2026-12")["SIM_02"]["statut"], cs.NON_CERTIFIABLE)
        with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 5)):
            r = K.anomalies("2026-12", D(2027, 1, 5))["lignes"]
        t = {(y["ref"], y["type"]) for y in r if y["ref"]}
        self.assertEqual(t, {("FUEL-VIEUX", K.ANCIEN), ("FUEL-RECENT", K.RECENT)})
        # clôturé le 10/01 à 180 L, décembre envoyé : régularisation de −20 L en janvier, décembre inchangé
        _, u = admin()
        with mock.patch.object(CL, "_chaine_finale", side_effect=lambda m: CC.calculer_mois(m, au=D(2027, 1, 5))):
            envoyer("2026-12", u, D(2027, 1, 6))
        avant = list(L.objects.filter(mois="2026-12").order_by("site_id").values("livraisons_l", "conso_declaree_l", "stock_fin_l"))
        EQ.objects.filter(enoc_reference="FUEL-RECENT").update(raw_status="done", actual_quantity_l=180, integrated_quantity_l=180,
                                                              integration_status="INTEGRE", actual_operation_at=dt(D(2026, 12, 22)))
        j = self.mois("2027-01", au=D(2027, 1, 20))
        self.assertEqual(j["SIM_02"]["regularisation_livraisons_l"], -20)
        self.assertEqual(j["SIM_01"]["regularisation_livraisons_l"], 0)
        self.assertEqual(list(L.objects.filter(mois="2026-12").order_by("site_id").values("livraisons_l", "conso_declaree_l", "stock_fin_l")), avant)
        self.assertLess(abs(j["SIM_02"]["bouclage_l"]), 0.01)

    def test_t36_p1_13_un_seul_retrait_sur_le_site_de_la_demande(self):
        demarrage("SIM_01")
        demarrage("SIM_02")
        ticket("FUEL-R", "SIM_01", "PONCTION", reel_le=D(2026, 12, 9), reel=-200, approuve=200, typ="Ponction retrait")
        ticket("FUEL-A", "SIM_02", "PONCTION", reel_le=D(2026, 12, 12), reel=500, approuve=500, typ="Ponction ajout", source="SIM_01")
        x = self.mois()
        m = [(y["ref"], y["jour"], y["litres"]) for y in x["SIM_01"]["mouvements"]]
        self.assertEqual(m, [("FUEL-R", "2026-12-09", -200)])     # l'ajout d'un autre site n'écrit plus rien ici
        self.assertEqual(x["SIM_01"]["rajouts_retraits_l"], -200)
        self.assertEqual(x["SIM_02"]["rajouts_retraits_l"], 500)
        a = K.anomalies("2026-12", D(2027, 1, 5))
        self.assertEqual([y["ref"] for y in a["lignes"] if y["type"] == K.PONCTION], ["FUEL-A"])
        self.assertEqual(a["ponctions"], {"ajoutes_l": 500, "retires_l": 200})

    def test_t35_transition_apres_le_30_novembre(self):
        # BANTAKHO_COUTA : CE 06/12, CK 330,6 ; 200 L le 02/12 et 300 L le 05/12 déclarées en novembre ; camion 1 000 L le 12/12
        demarrage("KDG_0116", ce=D(2026, 12, 6), ck="330.6", cm="180", posterieur=True)
        ticket("CT-1", "KDG_0116", "TOTAL_CARD", reel_le=D(2026, 12, 2), reel=200, approuve=200)
        ticket("CT-2", "KDG_0116", "TOTAL_CARD", reel_le=D(2026, 12, 5), reel=300, approuve=300)
        ticket("CAM", "KDG_0116", reel_le=D(2026, 12, 12), reel=1000, approuve=1000)
        x = self.mois()["KDG_0116"]
        self.assertEqual((x["stock_debut_l"], x["livraisons_l"]), (180, 1000))
        self.assertEqual({y["ref"]: y["statut"] for y in x["mouvements"]}, {"CT-1": "déclarée en novembre", "CT-2": "déclarée en novembre", "CAM": "confirmé"})
        self.assertEqual((x["demarrage"]["ce"], round(x["demarrage"]["ck_l"], 1)), ("2026-12-06", 330.6))
        a = PC.analyse(D(2026, 12, 1), D(2026, 12, 20), au=D(2026, 12, 28))["lignes"][0]
        self.assertEqual((a["debut"]["jour"], a["debut"]["stock_l"], a["entrees_l"]), ("2026-12-06", 330.6, 1000))

    def test_t34_rien_ne_bouge_apres_gel(self):
        demarrage()
        LC.objects.create(mois="2026-11", cle="estimation_conso_mois_l", libelle="Conso", valeur_l=123054)
        avant = CC.chiffres_ecran("2026-11")
        ticket("TARD", "SIM_01", reel_le=D(2026, 11, 20), reel=400, approuve=400)
        self.mois(au=D(2026, 12, 28))
        self.assertEqual(CC.chiffres_ecran("2026-11"), avant)
        with self.assertRaises(ValueError):
            x = LC.objects.get()
            x.valeur_l = 1
            x.save()
        f = Fig.objects.get()
        f.stock_fin_l = 1
        with self.assertRaises(ValueError):
            f.save()


class MoteurUniqueTests(Base):
    """P1-11, T15, T16, T37 : la page entière lit le même calcul."""

    def lignes(self, d1, d2, sites=("SIM_01", "SIM_02", "SIM_03")):
        rows = [{"site_id": s, "site_name": s, "stock": {}, "periode": {"debut": d1.isoformat(), "fin": d2.isoformat()},
                 "ravitaillement": {}, "estimation_theorique": {"type_ge": ["X"]}, "analyse_mensuelle": {"jours_mois_n": 31}} for s in sites]
        self.assertTrue(MU.appliquer(rows, d1, d2))
        for r in rows:
            r["analyse_variation"] = S.stock_vs_theoretical(r)
            r["analyse_mensuelle"] = MU.analyse_mensuelle(r, {"jours_mois_n": 31})
            r["estimation_stock"] = MU.estimation_stock(r, {})
        return rows

    def prep(self):
        demarrage("SIM_01", ce=D(2026, 11, 25), ck=640, cm=540)      # relevé de fin au 09/12
        demarrage("SIM_02", ce=D(2026, 12, 4), ck=300, cm=300, posterieur=True)   # aucun relevé de fin
        self.gardien("SIM_01", D(2026, 12, 9), 300)

    def test_t15_meme_variation_partout_et_t37(self):
        self.prep()
        for p in heures_simulees():
            p.start()
            self.addCleanup(p.stop)
        d1, d2 = D(2026, 12, 1), D(2026, 12, 9)
        with mock.patch.object(timezone, "localdate", return_value=D(2026, 12, 28)):
            rows = self.lignes(d1, d2)
            bloc = PC.analyse(d1, d2)
            kp = CC.aligner_lignes_finance(table_kpis(rows, d1, d2), d1, d2, {r["site_id"] for r in rows})
            an = analyse_synthese(rows)
            v = vue_ensemble(rows, kp, an, d1, d2)
        # SIM_01 : 520 au 01/12 → 300 : 220 L ; SIM_02 : estimé, 5 jours × 20 = 100 L ; SIM_03 : absent de la clôture
        self.assertEqual(bloc["totaux"]["conso_l"], 320)
        ind = {i["cle"]: i for i in v["indicateurs"]}
        self.assertEqual((ind["conso_variation_l"]["valeur"], ind["conso_variation_l"]["sites"]), (320, 2))
        self.assertEqual(kp["estimation_conso_mois_l"]["valeur"], 320)
        self.assertEqual((kp["conso_releves_l"]["valeur"], kp["check_l"]["valeur"]), (320, 0))
        self.assertNotIn("nb_jours", kp)
        x = {r["site_id"]: r["analyse_variation"] for r in rows}
        self.assertEqual((x["SIM_02"]["variation_l"], x["SIM_02"]["delta_l"]), (100, None))     # T37 : estimée, non mesurable
        self.assertIn("n.d. — borne estimée", x["SIM_02"]["motif"])                            # C8.4
        self.assertIn("non mesurable", x["SIM_02"]["alerte_detail"])
        self.assertIn("absent de la clôture", x["SIM_03"]["variation_motif"])
        self.assertIsNone(v["certification"]["certifies"])                                    # analyse : jamais certifiée
        # A1 (version 5) : SIM_03, absent de la clôture, est hors de la chaîne comptable : dit à part
        self.assertEqual((v["perimetre"]["sites"], v["perimetre"]["calcules"], v["perimetre"]["exclus"], v["perimetre"]["hors_chaine"]["sites"]), (2, 2, [], 1))
        self.assertEqual({g["cle"]: g["sites"] for g in an["groupes"]}, {"certifies": 1 if abs(220 - 160) <= 50 else 0, "alerte": 1, "sans_theorique": 1,
                                                                        "non_calculables": 1})
        # chaque site qui a une borne de départ a sa variation (01/12 → 09/12)
        self.assertEqual(bloc["compteurs"]["non_calculables"], 0)

    def test_mois_entier_meme_chiffre_que_la_finance(self):
        self.prep()
        Dem.objects.filter(site_id="SIM_01").update(conso_finance_l=700)
        self.gardien("SIM_01", D(2026, 12, 31), 80)
        self.mois(au=D(2027, 1, 2))
        d1, d2 = D(2026, 12, 1), D(2026, 12, 31)
        rows = self.lignes(d1, d2, ("SIM_01",))
        rows += MU.lignes_hors_tableau(rows, d1, d2)
        self.assertEqual([r["site_id"] for r in rows], ["SIM_01", "SIM_02"])
        kp = CC.aligner_lignes_finance(table_kpis(rows, d1, d2), d1, d2)
        an = analyse_synthese(rows)
        v = vue_ensemble(rows, kp, an, d1, d2, enregistrer=True)
        lf = {x.site_id: x for x in L.objects.filter(mois="2026-12")}
        self.assertEqual(rows[0]["analyse_variation"]["variation_l"], float(lf["SIM_01"].conso_declaree_l))
        self.assertEqual(kp["stock_initial_l"]["valeur"], 840)                      # stock figé, même hors tableau (T14, T20)
        self.assertEqual(kp["estimation_stock_fin_prec_l"]["valeur"], 840)
        self.assertEqual((kp["conso_releves_l"]["valeur"], kp["check_l"]["valeur"]), (kp["estimation_conso_mois_l"]["valeur"], 0))
        self.assertEqual(rows[0]["analyse_mensuelle"]["conso_n1_l"], 700)
        from fuel_tracking.services.certification_terrain import compteurs

        self.assertEqual((v["certification"]["certifies"], v["certification"]["sites"]), (compteurs("2026-12")["sites_certifies"], 2))
        self.assertEqual(v["certification"]["certifies"], next(g["sites"] for g in an["groupes"] if g["cle"] == "certifies"))

    def test_novembre_garde_son_calcul(self):
        self.prep()
        rows = [{"site_id": "SIM_01", "periode": {"debut": "2026-11-01", "fin": "2026-11-30"}}]
        self.assertFalse(MU.appliquer(rows, *MU.periode_des_lignes(rows)))
        self.assertNotIn("moteur", rows[0])

    def test_panne_des_sources_jamais_un_autre_calcul(self):
        self.prep()
        with mock.patch.object(MU, "calcul", side_effect=RuntimeError):
            rows = self.lignes(D(2026, 12, 1), D(2026, 12, 9), ("SIM_01",))
        self.assertIsNone(rows[0]["analyse_variation"]["variation_l"])
        self.assertIn("indisponible", rows[0]["analyse_variation"]["variation_motif"])


class ControleTests(Base):
    def test_types_filtres_et_excel(self):
        for i in range(1, 5):
            demarrage(f"SIM_0{i}")
        Dem.objects.filter(site_id="SIM_01").update(region="KAOLACK", site_name="DAHRA")
        ticket("T31", "SIM_01", reel_le=D(2026, 12, 10), reel=3020, approuve=3020, av=0.001, ap=20, tech="Awa", h=1)
        ticket("T32", "SIM_02", reel_le=D(2026, 12, 11), reel=500, approuve=500, av=500, ap=500, h=1)
        ticket("OK", "SIM_03", reel_le=D(2026, 12, 12), reel=400, approuve=400, av=100, ap=500, h=1)
        ticket("FUTUR", "SIM_03", reel_le=D(2027, 6, 14), reel=100, approuve=100)
        Obs.objects.create(source_type="ENOC_TERRAIN", source_event_id="REL:9", site_id="SIM_03", observation_datetime=dt(D(2027, 6, 14)),
                           level_raw="10 L", level_liters=10, source_reference="ENOC REL-9")
        with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 4)):
            r = K.liste("2026-12", limite=100)
            n = {x["type"]: x["nombre"] for x in r["par_type"]}
            self.assertEqual((n[K.REFUSE], n[K.COMPTEUR], n[K.FUTUR]), (2, 3, 2))
            self.assertGreaterEqual(n[K.MUET], 1)                      # SIM_04 : aucune donnée
            m = {x["ref"]: x for x in r["lignes"] if x["type"] == K.REFUSE}
            self.assertIn("incohérent (écart −3 000 L)", m["T31"]["motif"])
            self.assertIn("identiques", m["T32"]["motif"])
            self.assertTrue(m["T31"]["compte"])                         # la quantité reste une entrée
            self.assertEqual({x["site_id"] for x in K.liste("2026-12", region="KAOLACK")["lignes"]}, {"SIM_01"})
            self.assertEqual(K.liste("2026-12", technicien="Awa", typ=K.REFUSE)["total"], 1)
            c, _ = admin()
            rep = c.get("/api/fuel-tracking/chaine-comptable/controle-enoc/?mois=2026-12&fichier=xlsx")
            self.assertEqual((rep.status_code, rep.content[:2]), (200, b"PK"))
            self.assertEqual(c.get("/api/fuel-tracking/chaine-comptable/controle-enoc/?mois=2026-12&type=X").status_code, 400)
            self.assertEqual(c.get("/api/fuel-tracking/chaine-comptable/controle-enoc/?mois=abc").status_code, 400)

    def test_a10_zero_litre_contredit_par_une_hauteur(self):
        from fuel_tracking.services import releves_terrain_enoc as TE

        demarrage("SIM_01")
        demarrage("SIM_02")
        doc = {"type": TE.TYPE_MONGO, "date_releve": "2026-12-30", "status": "submitted"}
        TE.importer([{**doc, "code": "REL-D", "site_id": "SIM_01", "level_liters": 0, "level_cm": 45},
                     {**doc, "code": "REL-V", "site_id": "SIM_02", "level_liters": 0, "level_cm": 0}])
        lus = TE.releves({"SIM_01", "SIM_02"}, D(2026, 12, 1), D(2027, 1, 5))
        self.assertNotIn(("SIM_01", D(2026, 12, 30)), lus)                   # sans cuve connue : aucun litre, jamais 0 L
        self.assertEqual(lus[("SIM_02", D(2026, 12, 30))]["litres"], 0.0)    # vraie cuve vide : 0 L gardé
        g = S._parse_guard_doc({"date_releve": "2026-12-29", "tanks": [{"level_liters": 0, "level_cm": 45}]})
        self.assertEqual((g["litres"], g["cm_sans_litres"]), (None, 45.0))
        self.assertEqual(S._parse_guard_doc({"date_releve": "2026-12-29", "tanks": [{"level_liters": 0, "level_cm": 0}]})["litres"], 0.0)
        self.gardien("SIM_02", D(2026, 12, 29), None, cm_sans_litres=45.0)
        with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 4)):
            r = [x for x in K.liste("2026-12", limite=100)["lignes"] if x["type"] == K.CONTREDIT]
        self.assertEqual({(x["site_id"], x["valeur"]) for x in r}, {("SIM_01", "45 cm"), ("SIM_02", "45 cm")})

    def test_enoc_injoignable_est_dit(self):
        demarrage()
        with mock.patch.object(K, "_gardiens_futurs", side_effect=RuntimeError):
            self.assertTrue(K.anomalies("2026-12", D(2027, 1, 4))["avertissements"])


class VolsNovembreTests(Base):
    def setUp(self):
        super().setUp()
        for s in ("SIM_01", "SIM_02"):
            Site.objects.create(site_id=s, name=s)
            demarrage(s)
        for i, (c, v) in enumerate((("ecart_theorique_l", 2000), ("vol_probable_l", 130))):
            LC.objects.create(mois="2026-11", cle=c, libelle=c, valeur_l=v, ordre=i)
        base = {"status": "submitted", "submitted_by_name": "Energy Desk", "submitted_at": datetime(2026, 12, 24)}
        DP.importer([{"code": "VOL-1", "type": "vol", "site_id": "SIM_01", "quantity_liters": 130, "detection_date": "2026-12-06",
                      "import_file": FICHIER_VOL, **base},
                     {"code": "PER-1", "type": "perte_ecart", "nature": "ecart_stock", "site_id": "SIM_02", "quantity_liters": 1920,
                      "import_file": FICHIER_ECART, **base}])

    def test_t38_t39_liste_validation_et_regularisation(self):
        c, u = admin()
        r = c.get("/api/fuel-tracking/chaine-comptable/declarations/?mois=2026-11").json()
        f = {x["famille"]: x for x in r["familles"]}
        self.assertEqual((f["VOL"]["litres"], f["VOL"]["ecart_l"]), (130, 0))
        self.assertEqual((f["ECART"]["litres"], f["ECART"]["cloture_excel_l"], f["ECART"]["ecart_l"]), (1920, 2000, 80))   # écart affiché
        x = next(y for y in r["lignes"] if y["code"] == "VOL-1")
        self.assertEqual((x["saisi_par"], x["valide_par"], x["detecte_le"], x["statut_libelle"], x["decidable"]),
                         ("Energy Desk", None, "2026-12-06", "à instruire", True))
        self.assertEqual(DC.liste("2026-12")["total"], 0)
        # non validé : ni perte de décembre, ni régularisation
        a = self.mois()["SIM_01"]
        self.assertEqual((a["pertes_l"], a["pertes_regularisees_l"]), (0, 0))
        rep = c.post(f"/api/fuel-tracking/stock/mouvements/{x['id']}/valider/", {"reason": "vol confirmé", "motif": "vol confirmé"}, format="json")
        self.assertEqual(rep.status_code, 200, rep.content)
        b = self.mois()["SIM_01"]
        self.assertEqual((b["pertes_l"], b["pertes_regularisees_l"]), (0, 130))           # régularisé, jamais une perte de décembre
        self.assertLess(abs(b["bouclage_l"]), 0.01)
        self.assertTrue(DC.liste("2026-11")["lignes"][0]["valide_par"] or DC.liste("2026-11")["lignes"][1]["valide_par"])
        e = self.mois()["SIM_02"]
        self.assertEqual(e["ecart_inventaire_l"], 0)                                       # déjà dans la clôture de novembre

    def test_lignes_de_novembre_verrouillees(self):
        LC.objects.create(mois="2026-11", cle="estimation_conso_mois_l", libelle="x", valeur_l=123054, ordre=2)
        kp = {k: {"libelle": k, "valeur": 88006} for k in ("estimation_conso_mois_l", "estimation_stock_fin_l", "ecart_theorique_l", "vol_probable_l", "nb_jours")}
        r = CC.aligner_lignes_finance(kp, D(2026, 11, 1), D(2026, 11, 30))
        self.assertEqual((r["estimation_conso_mois_l"]["valeur"], r["ecart_theorique_l"]["valeur"], r["vol_probable_l"]["valeur"]), (123054, 2000, 130))
        self.assertNotIn("nb_jours", r)
        t = {x["cle"]: x for x in r["_calcul_enertrack"]["lignes"]}
        self.assertEqual((t["estimation_conso_mois_l"]["calcul_l"], t["estimation_conso_mois_l"]["cloture_l"]), (88006, 123054))


@override_settings(FUEL_FINANCE_DESTINATAIRES=[], EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class EnvoiTests(TestCase):
    def test_bouton_controles_et_export(self):
        demarrage(ce=D(2026, 11, 30), ck=600, cm=600)
        Dem.objects.update(conso_finance_l=700)
        with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 2)):
            self.assertIn("lignes Finance pas encore calculées", CL.envoi_autorise("2026-12")[1])
        _, u = admin()
        with Sources({"SIM_01": [rel(D(2026, 12, 31), 380)]}, {"SIM_01": [liv(D(2026, 12, 10))]}):
            CC.calculer_mois("2026-12", au=D(2027, 1, 5))
            with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 5)):
                self.assertEqual(len(CL.envoi_autorise("2026-12")[1]), 1)                 # encore J+5
            with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 6)):
                self.assertEqual(CL.envoi_autorise("2026-12"), (True, []))
                self.assertFalse(CL.envoi_autorise("2026-11")[0])
                with self.assertRaises(CL.ClotureRefusee):
                    CL.envoyer("2026-11", u)
            e = envoyer("2026-12", u, D(2027, 1, 6))
        ch = e["envoi"]["chiffres"]
        self.assertEqual((ch["estimation_stock_fin_prec_l"]["valeur"], ch["estimation_livraison_l"]["valeur"], ch["estimation_conso_mois_l"]["valeur"],
                          ch["estimation_stock_fin_l"]["valeur"], ch["estimation_conso_prec_l"]["valeur"]), (600, 400, 620, 380, 700))
        self.assertNotIn("nb_jours", ch)
        from openpyxl import load_workbook
        from fuel_tracking.models import ClotureCarburantMois as C

        wb = load_workbook(BytesIO(CL.fichier_finance(C.objects.get())[1]))
        self.assertIn("Mouvements ENOC", wb.sheetnames)
        tetes = [c.value for c in wb["Export Finance par site"][1]]
        for t in ("Statut du stock au dernier jour", "Confiance", "Verdict du bilan terrain", "Écart d'inventaire (L)", "Livraisons non confirmées (L)"):
            self.assertIn(t, tetes)
        self.assertNotIn("Nbre de jour Mois actuel", [r[0].value for r in wb["Finance"].iter_rows()])

    def test_decembre_propose_en_mois_entier_des_le_1er_janvier(self):
        demarrage()
        c, _ = admin()
        with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 1)):
            p = c.get("/api/fuel-tracking/consommations/periodes/").json()["periodes"]
        self.assertIn(("2026-12-01", "2026-12-31"), {(x["debut"], x["fin"]) for x in p})
        self.assertNotIn("2027-01-01", {x["debut"] for x in p})     # décembre pas encore envoyé : janvier non calculable, non proposé

    def test_mois_en_cours_propose_dans_la_liste(self):
        c, _ = admin()
        with mock.patch.object(timezone, "localdate", return_value=D(2026, 12, 28)):
            self.assertNotIn("2026-12-01", {x["debut"] for x in c.get("/api/fuel-tracking/consommations/periodes/").json()["periodes"]})
            demarrage()
            r = c.get("/api/fuel-tracking/consommations/periodes/").json()
        self.assertEqual([(x["debut"], x["fin"]) for x in r["periodes"] if x["en_cours"]], [("2026-12-01", "2026-12-31")])
        self.assertEqual(r["periodes"][0]["debut"], "2026-12-01")
        self.assertEqual(r["defaut"], {"debut": "2026-12-01", "fin": "2026-12-31"})        # 29/12/2026 : les pages s'ouvrent sur le mois en cours

    def test_ouverture_sur_le_mois_precedent_si_le_mois_en_cours_n_est_pas_calculable(self):
        from fuel_tracking.views_comparison import _period, periode_defaut

        nov, dec = (D(2026, 11, 1), D(2026, 11, 30)), (D(2026, 12, 1), D(2026, 12, 31))
        self.assertEqual(periode_defaut(D(2026, 12, 28)), nov)          # chaîne pas encore démarrée
        demarrage()
        self.assertEqual(periode_defaut(D(2026, 12, 28)), dec)
        self.assertEqual(periode_defaut(D(2027, 1, 2)), dec)            # décembre pas encore envoyé à la Finance : janvier non calculable
        with mock.patch.object(timezone, "localdate", return_value=D(2026, 12, 28)):
            self.assertEqual(_period({}), (*dec, True))
            self.assertEqual(_period({"date_debut": "2026-11-01", "date_fin": "2026-11-30"}), (*nov, False))      # un mois choisi reste choisi


class CommandesTests(Base):
    def test_expliquer_et_verifier(self):
        from io import StringIO

        from django.core.management import call_command

        demarrage("SIM_01")
        ticket("FUEL-261225-TK", "SIM_01", "PONCTION", valide=D(2026, 12, 25), approuve=100, typ="Ponction retrait", statut="validated")
        ticket("AJOUT", "SIM_09", "PONCTION", reel_le=D(2026, 12, 12), reel=500, approuve=500, typ="Ponction ajout", source="SIM_01")
        self.mois(au=D(2026, 12, 28))
        out = StringIO()
        with mock.patch.object(timezone, "localdate", return_value=D(2026, 12, 28)):
            call_command("expliquer_mouvements", "SIM_01", "ABSENT", "--mois", "2026-12", stdout=out)
        t = out.getvalue()
        self.assertIn("FUEL-261225-TK", t)
        self.assertIn("AJOUT", t)
        self.assertIn("ABSENT : site absent", t)
        out = StringIO()
        with mock.patch.object(timezone, "localdate", return_value=D(2026, 12, 28)):
            try:
                call_command("verifier_corrections_decembre", stdout=out)
            except SystemExit:
                pass
        t = out.getvalue()
        for i in range(1, 16):
            self.assertIn(f"P1-{i} ", t)
        for x in ("P2 E7 ", "P2 Doc ", "A10 ", *(f"C{i} " for i in range(1, 7)), *(f"A{i} " for i in range(1, 8))):
            self.assertIn(x, t)
        self.assertNotIn("Traceback", t)
        self.assertNotIn("interrompu", t)


class EcransTests(Base):
    def test_detail_par_site_et_sources(self):
        demarrage("SIM_01")
        demarrage("SIM_02")
        ticket("FUEL-R", "SIM_01", "PONCTION", reel_le=D(2026, 12, 9), reel=-200, approuve=200, typ="Ponction retrait")
        self.mois()
        c, _ = admin()
        u = "/api/fuel-tracking/chaine-comptable/?mois=2026-12&lignes=sites"
        r = c.get(u + "&filtre=mouvements").json()
        self.assertEqual((r["total"], r["lignes"][0]["mouvements"][0]["ref"], r["filtres"]["mouvements"]), (1, "FUEL-R", 1))
        self.assertEqual(c.get(u + "&q=sim_02").json()["lignes"][0]["site_id"], "SIM_02")
        self.assertEqual(len(c.get(u + "&limite=1").json()["lignes"]), 1)
        with mock.patch.object(timezone, "localdate", return_value=D(2026, 12, 28)):
            s = c.get("/api/fuel-tracking/sources/").json()["closing"]
        self.assertTrue(s["mois"]["2026-11"])
        self.assertNotIn("2026-11", s["manquants"])
        g = c.get("/api/fuel-tracking/sources/").json()["regles"]            # Documentation : règles lues dans le moteur
        self.assertIn("v1.2.1", g["version"])
        self.assertEqual([x["code"] for x in g["ordre_sources"]], ["RELEVE_ENOC", "GARDIENNAGE", "REFUELING"])
        self.assertEqual((g["seuil_fixe_l"], g["seuil_pct"], g["ticket_valide_age_max_j"], g["mois_cloture_importe"]), (50.0, 5.0, 15, "2026-11"))

    def test_relance_excel(self):
        demarrage()
        c, _ = admin()
        r = c.get("/api/fuel-tracking/chaine-comptable/relances/?mois=2026-12&etape=j-3&fichier=xlsx")
        self.assertEqual((r.status_code, r.content[:2]), (200, b"PK"))


class OrdreSourcesTests(TestCase):
    """E7 : priorité des sources le même jour, réglable."""

    def test_ordre_reglable_et_applique(self):
        from django.test import override_settings

        self.assertEqual(cs.ordre_sources(), cs.ORDRE_SOURCES)
        j = D(2026, 12, 31)
        d = [cs.Donnee(j, cs.RELEVE_ENOC, stock_l=300.0), cs.Donnee(j, cs.GARDIENNAGE, stock_l=280.0)]
        self.assertEqual(cs.choisir_fin(d, D(2026, 11, 30), j, 1000)[0].stock_l, 300.0)
        with override_settings(FUEL_ORDRE_SOURCES="gardiennage, INCONNU"):   # code inconnu ignoré, sources oubliées après
            self.assertEqual(cs.ordre_sources(), (cs.GARDIENNAGE, cs.RELEVE_ENOC, cs.REFUELING))
            self.assertEqual(cs.choisir_fin(d, D(2026, 11, 30), j, 1000)[0].stock_l, 280.0)
            self.assertEqual(cs.premiere_donnee(d, D(2026, 11, 30), j, 1000)[0].stock_l, 280.0)


class TheoriqueEcranTests(TestCase):
    """§ 6 : la conso théorique de l'écran Suivi Conso sert quand le calcul jour par jour est incomplet (constat en prod du 28/12 :
    567 sites « non calculables » alors que l'écran avait leur théorique)."""

    def setUp(self):
        from django.core.cache import cache

        from fuel_tracking.models import FuelSiteDailyFacts as F
        from fuel_tracking.services import ge_info as G

        cache.clear()
        Site.objects.create(site_id="SIM_01")
        ge = {"type_ge": "J33", "prp_kva": [25.0], "prp_kw": [20.0], "courbes_cph": [(0.0, 4.0, 1.0)]}   # charge 50 % : 3 L/h
        p = mock.patch.object(G, "sites_info", side_effect=lambda ids, c=None: {str(s).upper(): dict(ge) for s in ids})
        p.start()
        self.addCleanup(p.stop)
        for m, n in ((11, 30), (12, 27)):
            for j in range(1, n + 1):
                if (m, j) != (12, 9):                          # un jour sans données : la somme jour par jour est impossible
                    F.objects.create(country="Senegal", data_id=1, site_id="SIM_01", date=D(2026, m, j), dg_on_runtime_h=Decimal("2"),
                                     load_dc_w=Decimal("10000"))

    def test_theorique_ecran_en_litres_par_jour(self):
        x = CC._theo_ecran_periode({"SIM_01", "SIM_02"}, D(2026, 12, 1), D(2026, 12, 27))
        self.assertAlmostEqual(x["SIM_01"], 6.0, places=2)     # 26 jours vus, 2 h × 3 L/h : le jour manquant ne baisse pas le taux
        self.assertIsNone(x["SIM_02"])                         # sans heures : rien d'inventé

    def test_stock_calcule_mois_entier_et_analyse(self):
        demarrage("SIM_01", cm=500, ck=500)
        demarrage("SIM_02", cm=300, ck=300)
        r = CC.calculer_mois("2026-12", au=D(2026, 12, 28))
        x = {y["site_id"]: y for y in r["lignes"]}
        self.assertAlmostEqual(x["SIM_01"]["conso_declaree_l"], 186.0, delta=0.5)        # 6 L/j × 31 j
        self.assertAlmostEqual(x["SIM_01"]["stock_fin_l"], 314.0, delta=0.5)
        self.assertIn("CPH", x["SIM_01"]["conso_theorique_methode"])
        self.assertEqual(x["SIM_02"]["statut_stock"], cs.NON_CALCULABLE)
        v = MU.calcul(D(2026, 12, 1), D(2026, 12, 20), D(2026, 12, 28))["sites"]         # pas de boucle écran ↔ moteur
        self.assertAlmostEqual(v["SIM_01"]["conso_theorique_l"], 108.0, delta=0.5)       # C8 : 18 jours d'heures × CPH entre le 01/12 et le 20/12
        self.assertAlmostEqual(v["SIM_01"]["theorique_comparee_l"], 114.0, delta=0.5)    # ramenée aux 19 jours, comme la conso
        self.assertTrue(v["SIM_01"]["conso_estimee"])

    def test_jour_par_jour_prioritaire(self):
        with mock.patch.object(CC, "_theo_ecran") as e:
            c = CC.cph_mois_sites({"A": {D(2026, 12, j): 20.0 for j in range(1, 28)}}, {"A"}, D(2026, 12, 1), D(2026, 12, 31), D(2026, 12, 28))
        e.assert_not_called()
        self.assertEqual(c["A"][(2026, 12)], 620.0)

    def test_taux_du_mois_precedent_est_dit(self):
        c = CC.cph_mois({D(2026, 11, j): 10.0 for j in range(1, 31)}, D(2026, 11, 1), D(2026, 12, 31), D(2026, 12, 28))
        self.assertEqual((round(c[(2026, 12)]), set(c.repris)), (310, {(2026, 12)}))
        x = cs.conso_estimee(D(2026, 11, 30), D(2026, 12, 31), cs.Contexte(cph_mois=c))
        self.assertEqual((round(x["litres"]), x["libelle"]), (310, cs.LIBELLE_CPH_PRECEDENT))
        self.assertNotEqual(cs.conso_estimee(D(2026, 11, 1), D(2026, 11, 30), cs.Contexte(cph_mois=c))["libelle"], cs.LIBELLE_CPH_PRECEDENT)

    def test_site_booste_avec_stock_compte_une_fois(self):
        demarrage("SIM_01", cm=500, ck=500)
        d1, d2 = D(2026, 12, 1), D(2026, 12, 9)
        with mock.patch.object(timezone, "localdate", return_value=D(2026, 12, 28)):
            bloc = PC.analyse(d1, d2)["totaux"]["conso_l"]
            for rows in ([{"site_id": "SIM_01", "boost": {"sous_palier": "Pure Solar boosté"}}], []):
                hors = MU.lignes_hors_tableau(rows, d1, d2)
                self.assertEqual([x["site_id"] for x in hors], ["SIM_01"])
                self.assertAlmostEqual(analyse_synthese(rows + hors)["total"]["variation_l"], bloc, delta=0.2)   # T15

    def test_jours_de_marche_sans_litres_ne_donnent_pas_zero(self):
        """Prod du 28/12 : KDG_2385, 26,67 h de marche en décembre et 0 L compté (seuls les jours d'arrêt étaient calculés)."""
        jour = lambda j, h, l, dg=None: {"date": D(2026, 12, j), "runtime_h": h, "conso_l": l, "raw": {"DSE": h, "DAY_DG_ON": dg}}  # noqa: E731
        lignes = [{"site_id": "A", "daily": [jour(j, 0, 0) for j in range(1, 21)] + [jour(j, 4, None) for j in range(21, 28)]},
                  {"site_id": "B", "daily": [jour(j, 0, 0, dg=16) for j in range(1, 28)]},        # contrôleur figé à 0, alarme à 16 h/j
                  {"site_id": "C", "daily": [jour(j, 0, 0, dg=0) for j in range(1, 28)]}]         # vraiment à l'arrêt
        a, b, au = D(2026, 12, 1), D(2026, 12, 31), D(2026, 12, 28)
        with mock.patch("fuel_tracking.services.cph_service.compute_period", return_value=lignes):
            th = CC._th({"A", "B", "C"}, a, au)
        with mock.patch.object(CC, "_theo_ecran", return_value={"A": {(2026, 12): 93.0}}) as e:
            c = CC.cph_mois_sites(th, {"A", "B", "C"}, a, b, au)
        self.assertEqual(e.call_args[0][0], {"A", "B"})
        self.assertEqual(c["A"][(2026, 12)], 93.0)
        self.assertNotIn((2026, 12), c["B"])                   # ni théorique de l'écran : non calculable, jamais 0
        self.assertEqual(c["C"][(2026, 12)], 0.0)
        self.assertEqual(set(th["B"].values()), {None})

    def heures(self, site, nov, dec, champ="dg_on_runtime_h", autres=None):
        """Heures par jour en novembre (30 jours) et en décembre (27 jours)."""
        from fuel_tracking.models import FuelSiteDailyFacts as F

        self.k = getattr(self, "k", 100) + 1
        for m, n, h in ((11, 30, nov), (12, 27, dec)):
            for j in range(1, n + 1):
                v = h(j) if callable(h) else h
                F.objects.create(country="Senegal", data_id=self.k, site_id=site, date=D(2026, m, j), **{champ: None if v is None else Decimal(str(v))},
                                 **{k: Decimal(str(f(m, j))) for k, f in (autres or {}).items() if f(m, j) is not None})

    def test_ge_redemarre_sans_cph_ne_reprend_pas_le_0_de_novembre(self):
        """Prod du 28/12 : KDG_2709, KDG_2748 et KLD_0317, en marche en décembre, étaient à 0 L (taux nul de novembre repris)."""
        from fuel_tracking.services import ge_info as G

        for s in ("REPRIS", "ARRET", "LIVRE", "AVEC_CPH"):
            demarrage(s, cm=500, ck=500)
        ge = {"type_ge": "J33", "prp_kva": [25.0], "prp_kw": [20.0], "courbes_cph": [(0.0, 4.0, 1.0)]}
        marche = lambda j: 3 if j > 20 else 0  # noqa: E731
        for s, h in (("REPRIS", marche), ("ARRET", 0), ("LIVRE", marche)):
            self.heures(s, 0, h)
        self.heures("AVEC_CPH", 0, marche, autres={"load_dc_w": lambda m, j: 10000})
        ticket("L1", "LIVRE", reel_le=D(2026, 12, 15), reel=100, approuve=100)
        with mock.patch.object(G, "sites_info", side_effect=lambda ids, c=None: {str(s).upper(): dict(ge) if str(s).upper() == "AVEC_CPH" else {} for s in ids}):
            x = {y["site_id"]: y for y in CC.calculer_mois("2026-12", au=D(2026, 12, 28))["lignes"]}
            v = MU.calcul(D(2026, 12, 1), D(2026, 12, 20), D(2026, 12, 28))["sites"]
        self.assertEqual((x["ARRET"]["conso_theorique_mois_l"], x["ARRET"]["stock_fin_l"]), (0, None))         # 0 h lue, mais 500 L en cuve : relevé à faire
        self.assertTrue(x["ARRET"]["releve_a_faire"])
        self.assertGreater(x["AVEC_CPH"]["conso_theorique_mois_l"], 0)                                          # CPH connu : calculé
        r = x["REPRIS"]
        self.assertEqual((r["statut_stock"], r["conso_theorique_mois_l"], r["conso_declaree_l"], r["stock_fin_l"]), (cs.NON_CALCULABLE, None, None, None))
        self.assertIn("voit le GE tourner", r["phrase"])
        self.assertIn("GE en marche", MU.motif_court(r["phrase"]))
        self.assertFalse(r["releve_a_faire"])
        self.assertEqual((x["LIVRE"]["statut_stock"], x["LIVRE"]["releve_a_faire"]), (cs.NON_CALCULABLE, True))  # C6 inchangé
        self.assertIn("voit le GE tourner", v["REPRIS"]["motif"])                                                # période d'analyse aussi

    def test_zero_de_l_ecran_refuse_si_une_source_voit_le_ge(self):
        a, b, au, dec = D(2026, 12, 1), D(2026, 12, 31), D(2026, 12, 28), (2026, 12)

        def th(h):
            t = CC.JoursTh()
            t.vues = {D(2026, 12, j): h for j in range(1, 5)} | {au: 24.0}
            return t

        c = CC.cph_mois(th(5), a, b, au, {dec: 0.0})
        self.assertEqual((dec in c, c.contredits), (False, frozenset({dec})))
        self.assertIsNone(cs.conso_estimee(D(2026, 11, 30), b, cs.Contexte(cph_mois=c))["litres"])
        self.assertEqual(CC.cph_mois(th(5), a, b, au, {dec: CC.ArretConfirme(0)})[dec], 0)       # compteur lu sur site : arrêt confirmé
        self.assertEqual(CC.cph_mois(th(0.1), a, b, au, {dec: 0.0})[dec], 0)                     # 0,4 h, et le jour même n'est pas compté
        self.assertEqual(CC.cph_mois(th(5), a, b, au, {dec: 40.0})[dec], 40)
        zero = th(5)
        zero.update({D(2026, 12, j): 0.0 for j in range(5, 28)})
        with mock.patch.object(CC, "_theo_ecran", return_value={"A": {dec: 40.0}}) as e:         # moyenne nulle contredite : l'écran est lu
            self.assertEqual(CC.cph_mois_sites({"A": zero}, {"A"}, a, b, au)["A"][dec], 40)
        e.assert_called_once()
        nov = (2026, 11)      # novembre à 270 L, 0 L de décembre refusé : le taux de novembre n'est pas repris à sa place
        c = CC.cph_mois(th(5), D(2026, 11, 1), b, au, {nov: 270.0, dec: 0.0})
        self.assertEqual((dict(c), c.contredits), ({nov: 270.0}, frozenset({dec})))
        self.assertAlmostEqual(CC.cph_mois(th(5), D(2026, 11, 1), b, au, {nov: 270.0})[dec], 279)      # sans valeur en décembre : inchangé

    def test_bilan_certifie_a_zero_puis_ge_redemarre(self):
        """Un bilan certifié à 0 L (GE à l'arrêt) ne donne pas 0 L/j au GE redémarré ensuite ; un taux certifié positif reste admis."""
        self.heures("A", 0, lambda j: 5 if j >= 25 else 0)
        demarrage("A", cm=500, ck=500)
        with mock.patch.object(S, "_guard_readings", side_effect=lambda p, fetch=True: ({k: {"litres": 500.0} for k in p if k == ("A", D(2026, 12, 21))}, None)), \
                mock.patch("fuel_tracking.services.cph_service.compute_period", return_value=[{"site_id": "A", "daily": [
                    {"date": D(2026, m, j), "runtime_h": h, "conso_l": None if h else 0, "raw": {"DAY_DG_ON": h}}
                    for m, n in ((11, 30), (12, 27)) for j in range(1, n + 1) for h in (5 if (m, j) >= (12, 25) else 0,)]}]):
            r = CC.calculer_mois("2026-12", au=D(2026, 12, 28))["lignes"][0]
        self.assertEqual([v["statut"] for v in r["verdicts"]], [cs.CERTIFIE])
        self.assertEqual((r["statut_stock"], r["conso_declaree_l"]), (cs.NON_CALCULABLE, None))
        self.assertIn("voit le GE tourner", r["phrase"])

    def test_heures_vues_meme_sans_detail_par_jour(self):
        """Site rattaché à plusieurs DATA_ID (aucune heure dans le détail), et panne du moteur CPH : les heures restent lues."""
        self.heures("DEUX", 0, lambda j: 3 if j > 20 else 0)
        a, b = D(2026, 11, 1), D(2026, 12, 27)
        vide = [{"site_id": "DEUX", "daily": [{"date": D(2026, 12, 25), "runtime_h": None, "conso_l": None, "raw": {"DAY_DG_ON": None}}]}]
        for k in ({"return_value": vide}, {"side_effect": ValueError("panne")}):
            with mock.patch("fuel_tracking.services.cph_service.compute_period", **k):
                self.assertEqual(CC.heures_vues(CC._th({"DEUX"}, a, b)["DEUX"], D(2026, 12, 28)), {(2026, 12): 21.0})

    def test_arret_confirme_seulement_si_le_compteur_n_a_pas_avance(self):
        for h, attendu in ((0.0, True), (8.0, False), (None, False)):
            with mock.patch.object(S, "enrich", side_effect=lambda rows, fetch=False: [r.update(estimation_theorique={
                    "conso_theorique_l": 0.0, "tm_terrain_h": h, "tm_source": "FMS"}) for r in rows]):
                x = CC._theo_ecran_periode({"A"}, D(2026, 12, 1), D(2026, 12, 27))["A"]
            self.assertEqual((x, isinstance(x, CC.ArretConfirme)), (0, attendu))

    def test_heures_arrivees_depuis_changent_le_cache(self):
        from fuel_tracking.models import FuelDailyFactsSyncRun as Run, FuelSiteDailyFacts as F

        a, b, au = D(2026, 12, 1), D(2026, 12, 31), D(2026, 12, 28)
        lire = lambda: CC._theo_ecran({"SIM_01"}, a, b, au)["SIM_01"][(2026, 12)]  # noqa: E731
        self.assertAlmostEqual(lire(), 186.0, places=1)
        F.objects.filter(site_id="SIM_01", date__month=12).update(dg_on_runtime_h=Decimal("4"))
        self.assertAlmostEqual(lire(), 186.0, places=1)          # rien de nouveau n'est annoncé : valeur en mémoire
        Run.objects.create(date_from=D(2026, 12, 25), date_to=au, status=Run.Status.SUCCESS, finished_at=dt(au))
        self.assertAlmostEqual(lire(), 372.0, places=1)

    def test_verificateur_separe_les_ge_a_0h(self):
        import csv
        import io
        import os
        import tempfile

        from fuel_tracking.management.commands.verifier_corrections_decembre import Command
        from fuel_tracking.models import FuelSiteDailyFacts as F

        for i, (site, hn, hm) in enumerate((("Z_ALARME", 0, 0), ("Z_ARRET", 5, 0), ("Z_FAUX", 5, 5)), start=10):
            for m, h in ((11, hn), (12, hm)):
                F.objects.create(country="Senegal", data_id=i, site_id=site, date=D(2026, m, 5), dg_on_runtime_h=Decimal(h))
        ids = ["Z_ALARME", "Z_ARRET", "Z_FAUX"]
        c = Command(stdout=io.StringIO())
        c.n = {"OK": 0, "KO": 0, "INFO": 0}
        f = os.path.join(tempfile.mkdtemp(), "x.csv")
        c.ge_arret({"mois": "2026-12", "csv_ge_arret": f}, ids, dict.fromkeys(ids, 100.0), {s: {} for s in ids})
        self.assertEqual(c.n, {"OK": 0, "KO": 1, "INFO": 1})   # Z_FAUX : en marche mais 0 L
        with open(f, encoding="utf-8-sig") as h:
            r = {x["Site"]: x["Constat"] for x in csv.DictReader(h, delimiter=";")}
        self.assertRegex(c.stdout.getvalue(), r"Z_FAUX : alarme 5\.0 h")
        self.assertIn("déjà 0 h", r["Z_ALARME"])
        self.assertIn("0 h depuis ce mois-ci", r["Z_ARRET"])

    def test_verificateur_compte_les_memes_jours_que_le_calcul(self):
        """Les heures du jour même, ou moins d'une heure dans le mois, ne sont pas un « GE en marche compté à 0 L »."""
        import io

        from fuel_tracking.management.commands.verifier_corrections_decembre import Command
        from fuel_tracking.models import FuelSiteDailyFacts as F

        for i, (site, j, h) in enumerate((("Z_JOUR", 28, 6), ("Z_PEU", 5, 0.5), ("Z_FOU", 5, 30)), start=20):
            F.objects.create(country="Senegal", data_id=i, site_id=site, date=D(2026, 12, j), dg_on_runtime_h=Decimal(str(h)))
        ids = ["Z_JOUR", "Z_PEU", "Z_FOU"]
        c = Command(stdout=io.StringIO())
        c.n = {"OK": 0, "KO": 0, "INFO": 0}
        with mock.patch.object(timezone, "localdate", return_value=D(2026, 12, 28)):
            c.ge_arret({"mois": "2026-12"}, ids, dict.fromkeys(ids, 100.0), {s: {} for s in ids})
        self.assertEqual(c.n, {"OK": 1, "KO": 0, "INFO": 1})
        self.assertIn("redémarré aujourd'hui", c.stdout.getvalue())
        self.assertIn("moins de 1 h", c.stdout.getvalue())

    def test_verificateur_arret_confirme_et_sites_sans_conso_en_novembre(self):
        import io

        from fuel_tracking.management.commands.verifier_corrections_decembre import Command

        self.heures("CONFIRME", 0, 5)
        self.heures("PETIT", 0, 5)          # à 0 L aussi, mais pas de conso en novembre : contrôlé quand même
        c = Command(stdout=io.StringIO())
        c.n = {"OK": 0, "KO": 0, "INFO": 0}
        with mock.patch.object(timezone, "localdate", return_value=D(2026, 12, 28)), \
                mock.patch.object(CC, "theorique_mois", return_value={"CONFIRME": {"litres": 0, "arret_confirme": True}, "PETIT": {"litres": 0, "arret_confirme": False}}):
            c.ge_arret({"mois": "2026-12"}, ["CONFIRME"], {"CONFIRME": 100.0}, {s: {"conso_theorique_mois_l": 0} for s in ("CONFIRME", "PETIT")})
        t = c.stdout.getvalue()
        self.assertEqual(c.n, {"OK": 0, "KO": 1, "INFO": 1})
        self.assertIn("1 site(s)\n         - PETIT : alarme 135.0 h", t)
        self.assertIn("arrêt confirmé par le compteur lu sur site", t)

    def test_verificateur_c1_c2_sites_par_nom_et_detail_des_negatifs(self):
        import io

        from fuel_tracking.management.commands.verifier_corrections_decembre import Command
        from fuel_tracking.models import DemarrageChaineStock as Dem

        demarrage("KLD_0203", cm=0, ck=500)
        demarrage("MBR_0638", cm=1000, ck=1000)
        Dem.objects.filter(site_id="KLD_0203").update(site_name="BOUNKILING")
        Dem.objects.filter(site_id="MBR_0638").update(site_name="Fatick01")
        with mock.patch.object(S, "_guard_readings", side_effect=lambda p, fetch=True: ({k: {"litres": 900.0} for k in p if k == ("KLD_0203", D(2026, 12, 20))}, None)), \
                mock.patch.object(CC, "_th", side_effect=lambda s, a, b: {k: VINGT for k in s}):
            CC.calculer_mois("2026-12", au=D(2026, 12, 28))
        c = Command(stdout=io.StringIO())
        c.n = {"OK": 0, "KO": 0, "INFO": 0}
        with mock.patch.object(CL, "fichier_mois", return_value=("x.xlsx", b"PK")):
            c.corrections_c({"mois": "2026-12"})
        s = c.stdout.getvalue()
        self.assertRegex(s, r"\[OK  \] C1 ")
        self.assertIn("1 site(s) projetés : 1 depuis la clôture figée ; 0 sans base", s)
        self.assertIn("MBR_0638 FATICK01 : stock 01/12", s)
        self.assertIn("KLD_0203 BOUNKILING : stock 01/12", s)
        self.assertRegex(s, r"\[KO  \] C2 ")
        self.assertIn("- KLD_0203 BOUNKILING : conso négative", s)
        self.assertIn("FARARE absent", s)

    def test_verificateur_reconnait_la_base_de_projection(self):
        from fuel_tracking.management.commands.verifier_corrections_decembre import Command

        demarrage("FIGE", cm=500, ck=500)
        demarrage("APRES", ce=D(2026, 12, 4), cm=500, ck=500, posterieur=True)
        demarrage("RELEVE", cm=500, ck=500)
        with mock.patch.object(S, "_guard_readings", side_effect=lambda p, fetch=True: ({k: {"litres": 400.0} for k in p if k == ("RELEVE", D(2026, 12, 10))}, None)), \
                mock.patch.object(CC, "_th", side_effect=lambda s, a, b: {k: VINGT for k in s}):
            x = {y["site_id"]: y for y in CC.calculer_mois("2026-12", au=D(2026, 12, 28))["lignes"]}
        base = lambda y: Command.base_projection(y, D(2026, 12, 31), D(2026, 11, 30))  # noqa: E731
        self.assertEqual((base(x["FIGE"]), base(x["APRES"]), base(x["RELEVE"])),
                         ("la clôture figée", "la clôture, relevée après le 30/11", "un relevé du mois (Gardiennage)"))
        self.assertNotIn("depuis", x["RELEVE"]["libelle_statut"])          # libellé du jeu SIM-01, sans le mot « depuis »
        self.assertIn("estimé", base({"libelle_statut": "ESTIMÉ PROJETÉ (−0 j)", "jours_report": 0, "phrase": "Relevé du 31/12/2026 : 300 L (Relevé ENOC)"}))
        self.assertIsNone(base({"libelle_statut": "ESTIMÉ PROJETÉ (−40 j)", "jours_report": -40, "phrase": "21/11/2026, 400 L (Gardiennage)"}))
        self.assertIsNone(base({"libelle_statut": "ESTIMÉ PROJETÉ (−3 j)", "jours_report": -3, "phrase": ""}))

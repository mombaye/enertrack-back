"""Corrections restantes P1 du 28/12/2026 (document de l'Energy Desk, version 3) : C1 à C6 et A1 à A7, avec les sites et les chiffres
cités dans le document. Les conso théoriques sont fixées site par site pour retrouver les valeurs attendues."""
from datetime import timedelta
from io import BytesIO
from unittest import mock

from django.utils import timezone

from fuel_tracking.models import (DemarrageChaineStock as Dem, FuelImportBatch, FuelImportRow, FuelMovement as MV, LigneFinanceCloture as LC,
                                  LigneFinanceSite as L)
from fuel_tracking.services import chaine_comptable as CC
from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import cloture_mois as CL
from fuel_tracking.services import controle_enoc as K
from fuel_tracking.services import declarations_cloture as DC
from fuel_tracking.services import declarations_pertes_enoc as DP
from fuel_tracking.services import demandes_enoc as DE
from fuel_tracking.services import moteur_unique as MU
from fuel_tracking.services import periode_chaines as PC
from fuel_tracking.services import sources_fuel as SF
from fuel_tracking.services import stock_initial_sources as S
from fuel_tracking.services.closing_kpis import analyse_synthese, table_kpis
from fuel_tracking.services.vue_ensemble import vue_ensemble
from fuel_tracking.tests_chaine_comptable import admin, demarrage
from fuel_tracking.tests_corrections_decembre import Base as _Base, D, dt, heures_simulees, ticket

D1, D31 = D(2026, 12, 1), D(2026, 12, 31)


def _jours(litres):
    """Conso théorique fixe, jour par jour, d'octobre 2026 à janvier 2027 ; None : aucune donnée de marche."""
    return {} if litres is None else {D(2026, 10, 1) + timedelta(days=i): litres for i in range(123)}


class Base(_Base):
    rythme: dict = {}

    def setUp(self):
        super().setUp()
        self.rythme = {}
        for p in (mock.patch.object(CC, "_th", side_effect=lambda s, a, b: {k: _jours(self.rythme.get(k, 20.0)) for k in s}),
                  *heures_simulees()):
            p.start()
            self.addCleanup(p.stop)

    def base_ge(self, *sites):
        b = FuelImportBatch.objects.create(source_type="BASE_GE", file_name="Base GE.xlsx", file_hash="ge", status="ACCEPTED",
                                           received_at=timezone.now(), summary={"perimetre_ge": len(sites)})
        for i, s in enumerate(sites):
            FuelImportRow.objects.create(batch=b, row_number=i + 1, site_id_raw=s, site_id_resolved=s,
                                         raw_payload={"type_ge": "X", "declare_ge": True}, validation_status="ACCEPTED")

    def ecran(self, d1, d2):
        """Les lignes, les totaux et la vue d'ensemble de l'écran, sans filtre."""
        rows = MU.lignes_hors_tableau([], d1, d2)
        kp = CC.aligner_lignes_finance(table_kpis(rows, d1, d2), d1, d2)
        an = analyse_synthese(rows)
        return rows, kp, an, vue_ensemble(rows, kp, an, d1, d2, enregistrer=True)


class C1BaseDeProjection(Base):
    def test_projection_depuis_le_stock_cloture(self):
        for s, ce, ck, cm, t in (("KLD_0203", D(2026, 11, 29), "4245.6", "0", 6.6), ("MBR_0638", D(2026, 11, 5), "2023", "1184.7", 4.1),
                                 ("STL_1682", D(2026, 11, 19), "363.9", "356.6", 5), ("KLK_0763", D(2026, 11, 18), "1677", "1259.8", 0.1),
                                 ("ORG_1856", D(2026, 11, 19), "1680.7", "1360", 0)):
            demarrage(s, ce=ce, ck=ck, cm=cm)
            self.rythme[s] = t
        x = self.mois()
        # RANEROU : 1 360 L en cuve et 0 L/j : ce n'est pas une conso nulle (C6, version 5), sauf si la conso de novembre donne un taux
        self.assertEqual((x["ORG_1856"]["conso_declaree_l"], x["ORG_1856"]["libelle_statut"]), (None, "NON CALCULABLE — conso non estimable"))
        self.assertIn("la cuve contient", x["ORG_1856"]["phrase"])
        x = {s: y for s, y in x.items() if s != "ORG_1856"}
        # BOUNKILING : stock au 1er 0 L, aucune entrée → 0 L au 31/12, conso ≥ 0
        self.assertEqual((x["KLD_0203"]["stock_fin_l"], x["KLD_0203"]["conso_declaree_l"]), (0, 0))
        # FATICK01 : 1 184,7 − théorique de décembre ; conso déclarée = théorique, estimée
        f = x["MBR_0638"]
        self.assertAlmostEqual(f["stock_fin_l"], 1184.7 - 31 * 4.1, places=1)
        self.assertAlmostEqual(f["conso_declaree_l"], 31 * 4.1, places=1)
        self.assertEqual((f["libelle_statut"], f["confiance"]), ("ESTIMÉ PROJETÉ depuis la clôture (−31 j)", "TRES_FAIBLE"))
        self.assertTrue(all(y["conso_declaree_l"] >= 0 and y["stock_fin_l"] >= 0 for y in x.values()))
        self.assertTrue(CC.resume("2026-12")["controles"]["negatifs"]["ok"])
        # la chaîne terrain garde la CK du 05/11
        self.assertEqual(x["MBR_0638"]["demarrage"]["ck_l"], 2023)

    def test_un_releve_reel_apres_la_cloture_reste_la_base(self):
        demarrage("MBR_0638", ce=D(2026, 11, 5), ck="2023", cm="1184.7")
        self.gardien("MBR_0638", D(2026, 12, 10), 900)
        f = self.mois()["MBR_0638"]
        self.assertEqual((f["stock_fin_l"], f["libelle_statut"]), (900 - 21 * 20, "ESTIMÉ PROJETÉ (−21 j)"))
        self.assertAlmostEqual(f["conso_declaree_l"], 1184.7 - 480, places=1)

    def test_niveau_de_ticket_hors_fenetre_et_estimation_ne_servent_pas(self):
        """SIM-01 (T28) : le niveau après d'un ticket du 10/12 est hors de la fenêtre J−15 ; une estimation n'est pas un relevé."""
        demarrage("MBR_0638", ce=D(2026, 11, 5), ck="2023", cm="1184.7")
        ticket("T", "MBR_0638", reel_le=D(2026, 12, 10), reel=400, approuve=400, av=300, ap=700)
        self.gardien("MBR_0638", D(2026, 12, 12), 650, estimation=True)
        f = self.mois()["MBR_0638"]
        self.assertAlmostEqual(f["stock_fin_l"], 1184.7 + 400 - 620, places=1)
        self.assertEqual(f["libelle_statut"], "ESTIMÉ PROJETÉ depuis la clôture (−31 j)")


class C2Negatifs(Base):
    def test_cuve_vide_probable(self):
        demarrage("KLK_2466", ce=D(2026, 11, 18), ck="587.7", cm="571.4")      # TOUBACOUTA
        demarrage("KDG_2707", ce=D(2026, 12, 6), ck="213.9", cm="213.9", posterieur=True)      # Bondala, relevé après le 30/11
        self.rythme.update(KLK_2466=89, KDG_2707=40)
        x = self.mois()
        t = x["KLK_2466"]
        self.assertEqual((t["stock_fin_l"], t["conso_declaree_l"], t["libelle_statut"]), (0, 571.4, "ESTIMÉ — cuve vide probable"))
        b = x["KDG_2707"]
        self.assertEqual((b["stock_fin_l"], b["conso_declaree_l"]), (0, 213.9))
        self.assertLess(max(abs(y["bouclage_l"]) for y in x.values()), .01)
        r = CC.resume("2026-12")
        self.assertEqual((r["controles"]["negatifs"]["ok"], r["cuves_vides"], r["releves_a_faire"]), (True, 2, 2))
        with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 5)):
            c = K.liste("2026-12", K.RELEVE)
        self.assertEqual({y["site_id"] for y in c["lignes"]}, {"KLK_2466", "KDG_2707"})
        self.assertIn("relevé à faire", c["lignes"][0]["motif"])

    def test_conso_negative_nd_et_envoi_bloque(self):
        demarrage("STL_1682", ce=D(2026, 11, 19), ck="363.9", cm="356.6")      # NIOMRE : relevé plus haut que tout ce qui est entré
        demarrage("SIM_01")
        self.gardien("STL_1682", D31, 1080)
        x = self.mois()["STL_1682"]
        self.assertEqual((x["conso_declaree_l"], x["stock_fin_l"], x["statut_stock"]), (None, None, cs.NON_CALCULABLE))
        self.assertIn("conso négative", x["phrase"])
        k = CC.resume("2026-12")["controles"]["negatifs"]
        self.assertEqual((k["ok"], k["sites"]), (False, ["STL_1682"]))
        with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 6)):
            ok, motifs = CL.envoi_autorise("2026-12")
            self.assertFalse(ok)
            self.assertTrue(any("négati" in m for m in motifs))
            self.assertEqual([y["site_id"] for y in K.liste("2026-12", K.NEGATIF)["lignes"]], ["STL_1682"])
        # corrigé (livraison retrouvée) : le contrôle repasse au vert
        ticket("RETROUVEE", "STL_1682", reel_le=D(2026, 12, 20), reel=1000, approuve=1000)
        self.assertEqual(self.mois()["STL_1682"]["conso_declaree_l"], 276.6)
        self.assertTrue(CC.resume("2026-12")["controles"]["negatifs"]["ok"])

    def test_periode_d_analyse_sans_negatif(self):
        demarrage("DALOTO", ce=D(2026, 11, 10), ck=100, cm=0)
        demarrage("BEMBOU", ce=D(2026, 11, 28), ck=40, cm=0)
        ls = {x["site_id"]: x for x in PC.analyse(D1, D(2026, 12, 15), au=D(2026, 12, 28))["lignes"]}
        for x in ls.values():
            self.assertGreaterEqual(x["debut"]["stock_l"], 0)
            self.assertGreaterEqual(x["fin"]["stock_l"], 0)
            self.assertGreaterEqual(x["conso_l"], 0)
        self.assertEqual(ls["DALOTO"]["debut"]["stock_l"], 0)
        self.assertTrue(any("cuve vide probable" in a for a in ls["DALOTO"]["alertes"]))


class C3Bouclage(Base):
    def test_direction_analyste_et_export_bouclent_au_litre(self):
        demarrage("A", cm=600)
        demarrage("B", ce=D(2026, 12, 4), ck=300, cm=300, posterieur=True)
        demarrage("NC", cm=900)
        ticket("L1", "A", reel_le=D(2026, 12, 10), reel=400, approuve=400)
        ticket("L2", "NC", reel_le=D(2026, 12, 10), reel=250, approuve=250)
        ticket("P1", "A", "PONCTION", reel_le=D(2026, 12, 12), reel=-50, approuve=50, typ="Ponction retrait")
        self.gardien("A", D31, 380)
        self.rythme["NC"] = None
        self.mois()
        r = CC.resume("2026-12")
        b = r["bilan"]
        signes = {"": 1, "+": 1, "−": -1}
        self.assertAlmostEqual(sum(signes[x["signe"]] * x["valeur"] for x in b["lignes"]), b["conso_declaree_l"], places=1)
        self.assertEqual(b["check_l"], 0)
        self.assertEqual((r["totaux"]["stock_debut_l"], r["non_calculables"]["stock_debut_l"], r["totaux_parc"]["stock_debut_l"]), (900, 900, 1800))
        self.assertEqual((r["totaux"]["livraisons_l"], r["non_calculables"]["livraisons_l"], r["totaux_parc"]["livraisons_l"]), (400, 250, 650))
        # vue Analyste : mêmes postes, mêmes chiffres, CHECK recalculé
        _rows, kp, _an, v = self.ecran(D1, D31)
        m = {x["cle"]: x["valeur"] for x in v["bilan"]["lignes"]}
        self.assertEqual((m["stock_initial_l"], m["livree_l"], m["autre_l"], m["stock_final_l"], m["conso_releves_l"], m["check_l"]),
                         tuple(r["totaux"][k] for k in ("stock_debut_l", "livraisons_l", "rajouts_retraits_l", "stock_fin_l", "conso_declaree_l")) + (0,))
        s = sum(signes[x["signe"]] * x["valeur"] for x in v["bilan"]["lignes"] if not x.get("total") and not x.get("controle"))
        self.assertAlmostEqual(s, m["conso_releves_l"], places=1)
        self.assertEqual((v["bilan"]["a_part"]["sites"], v["bilan"]["a_part"]["stock_initial_l"]), (1, 900))

    def test_check_jamais_force_a_zero(self):
        tot = dict.fromkeys([k for k, _l, _s in CC.POSTES], 0.0) | {"stock_debut_l": 215457, "livraisons_l": 65593, "rajouts_retraits_l": 16259,
                                                                  "stock_fin_l": 197468, "conso_declaree_l": 87621}
        self.assertEqual(CC.bilan_matiere(tot)["check_l"], 12220)        # les chiffres affichés le 28/12 : l'écart se voit


class C4Transition(Base):
    CAS = {"KLD_1533": (D(2026, 12, 2), "350.064", 300, 46.1, -46.1), "KLD_0574": (D(2026, 12, 1), "100", 200, 3.4, -3.4),
           "ZIG_1749": (D(2026, 12, 2), "300", 300, 0, 0), "KDG_0116": (D(2026, 12, 6), "330.6", 600, 327.5, -327.5),
           "DBL_1135": (D(2026, 12, 3), "198", 198, 79.5, -79.5), "KLK_2728": (D(2026, 12, 4), "30", 30, 0, 0)}

    def test_regularisation_moins_conso_jamais_les_livraisons(self):
        for i, (s, (ce, ck, livre, conso, _a)) in enumerate(self.CAS.items()):
            demarrage(s, ce=ce, ck=ck, cm=ck, posterieur=True)
            self.rythme[s] = conso / (ce - D(2026, 11, 30)).days
            fam, typ = ("PONCTION", "Ponction ajout") if i % 2 == 0 else ("TRUCK", None)      # camion ou ponction : déjà dans la clôture
            ticket(f"T{i}", s, fam, reel_le=ce, reel=livre, approuve=livre, typ=typ)
        demarrage("KLD_2035", ce=D(2026, 11, 29), ck=2800, cm="2799.5")       # SARE_YOBA : relevé avant le 30/11 → R6
        self.gardien("KLD_2035", D(2026, 12, 20), 2380)
        x = self.mois()
        for s, (_ce, _ck, _l, _c, attendu) in self.CAS.items():
            self.assertAlmostEqual(x[s]["regularisation_cloture_l"], attendu, places=1, msg=s)
            self.assertEqual((x[s]["livraisons_l"], x[s]["rajouts_retraits_l"]), (0, 0), s)
            self.assertEqual({m["statut"] for m in x[s]["mouvements"]}, {"déclarée en novembre"}, s)
        r = CC.resume("2026-12")["regularisations"]
        self.assertAlmostEqual(r["TRANSITION"]["litres"], sum(c[4] for c in self.CAS.values()), places=1)
        self.assertEqual((r["TRANSITION"]["sites"], r["R6"]["sites"]), (4, 1))
        self.assertIn("prorata du bilan", x["KLD_2035"]["motif_regularisation"])
        self.assertIn("transition", x["KDG_0116"]["motif_regularisation"])


class C5Export(Base):
    def test_export_finance_provisoire_egal_a_l_ecran(self):
        from openpyxl import load_workbook

        demarrage("A", cm=600)
        demarrage("NC", cm=900)
        ticket("FUEL-1", "A", reel_le=D(2026, 12, 10), reel=400, approuve=400)
        ticket("FUEL-2", "A", "TOTAL_CARD", valide=D(2026, 12, 28), approuve=80, statut="validated")
        ticket("FUEL-3", "A", "TOTAL_CARD", valide=D(2026, 12, 2), approuve=70, statut="validated")
        ticket("FUEL-4", "A", reel_le=D(2026, 12, 11), reel=10, approuve=10)
        from fuel_tracking.models import FuelEnocQualifiedMovement as EQ

        EQ.objects.filter(enoc_reference="FUEL-4").update(execution_state="REJETEE", raw_status="rejected")
        ticket("FUEL-5", "A", reel_le=D(2026, 12, 12), reel=3020, approuve=3020, av=10, ap=20)
        self.rythme["NC"] = None
        self.cap = 9000.0
        self.mois(au=D(2027, 1, 5))
        c, _ = admin()
        with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 5)):
            r = c.get("/api/fuel-tracking/cloture/export-finance/", {"mois": "2026-12"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("cloture_carburant_2026-12_provisoire.xlsx", r["Content-Disposition"])
        wb = load_workbook(BytesIO(r.content))
        for f in ("Finance", "Export Finance par site", "Bilan matière", "Tableau de passage", "Mouvements ENOC", "Contrôles"):
            self.assertIn(f, wb.sheetnames)
        ws = wb["Export Finance par site"]
        t = [x.value for x in ws[1]]
        lignes = {row[0].value: dict(zip(t, [x.value for x in row])) for row in ws.iter_rows(min_row=2)}
        a = lignes["A"]
        self.assertEqual((a["Stock au 1er jour, figé (L)"], a["Livraisons confirmées (L)"], a["Livraisons non confirmées (L)"]), (600, 3420, 80))
        self.assertEqual(a["N° des demandes ENOC"], "FUEL-1 ; FUEL-5 ; FUEL-2")
        self.assertIsNotNone(a["Statut du stock au dernier jour"])
        # totaux = écran
        s = CC.resume("2026-12")
        parc = next(v for k, v in lignes.items() if k.startswith("Total du parc"))
        calc = next(v for k, v in lignes.items() if k.startswith("Total, 1 sites calculés"))
        ec = CC.chiffres_ecran("2026-12")
        self.assertEqual(parc["Stock au 1er jour, figé (L)"], ec["stock_debut_l"])
        self.assertEqual(parc["Livraisons confirmées (L)"] + parc["Livraisons non confirmées (L)"], ec["livraisons_l"])
        self.assertEqual(calc["Conso déclarée (L)"], s["totaux"]["conso_declaree_l"])
        self.assertEqual(calc["Conso déclarée (L)"], ec["conso_partielle_l"])
        self.assertIsNone(lignes["NC"]["Conso déclarée (L)"])
        self.assertTrue(lignes["NC"]["Motif si non calculable"])
        # mouvements : chaque demande, retenue ou exclue, avec son motif
        wm = wb["Mouvements ENOC"]
        tm = [x.value for x in wm[1]]
        m = {row[2].value: dict(zip(tm, [x.value for x in row])) for row in wm.iter_rows(min_row=2)}
        self.assertEqual({k: v["Retenue ou exclue"] for k, v in m.items()},
                         {"FUEL-1": "Retenue", "FUEL-2": "Retenue", "FUEL-3": "Exclue", "FUEL-4": "Exclue", "FUEL-5": "Retenue"})
        self.assertIn("rejetée", m["FUEL-4"]["Motif"])
        self.assertIn("sans clôture", m["FUEL-3"]["Motif"])
        self.assertIn("incohérent", m["FUEL-5"]["Niveau utilisé comme borne"])
        self.assertEqual(sum(v["Litres comptés dans le mois"] for v in m.values()), ec["livraisons_l"])

    def test_periode_d_analyse_et_mois_non_calcule(self):
        demarrage("A", cm=600)
        c, _ = admin()
        self.assertEqual(c.get("/api/fuel-tracking/cloture/export-finance/", {"mois": "2026-12"}).status_code, 409)
        self.assertEqual(c.get("/api/fuel-tracking/cloture/export-finance/", {"mois": "2026-09"}).status_code, 404)
        r = c.get("/api/fuel-tracking/cloture/export-finance/", {"debut": "2026-12-01", "fin": "2026-12-15"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("analyse_carburant_2026-12-01_2026-12-15.xlsx", r["Content-Disposition"])


class C6JamaisZero(Base):
    def test_site_livre_a_zero_litre_par_jour(self):
        for i, (s, q) in enumerate((("AROUNDOU", 200), ("BOUSRAH", 200), ("FARARE", 210), ("NDIARAO", 220), ("SARE_SARA", 160))):
            demarrage(s, cm=100)
            self.rythme[s] = 0
            ticket(f"L{i}", s, reel_le=D(2026, 12, 10), reel=q, approuve=q)
        demarrage("DIANE", cm=100)
        self.rythme["DIANE"] = 0
        ticket("PONC", "DIANE", "PONCTION", reel_le=D(2026, 12, 9), reel=200, approuve=200, typ="Ponction ajout")
        demarrage("ARRET", cm=100)              # rien reçu, mais 100 L en cuve et 0 L/j sans preuve d'arrêt : pas une conso nulle (version 5)
        self.rythme["ARRET"] = 0
        demarrage("VIDE", cm=0, ck=0)           # rien en cuve, rien reçu : 0 L est une vraie valeur
        self.rythme["VIDE"] = 0
        x = self.mois()
        for s in ("AROUNDOU", "BOUSRAH", "FARARE", "NDIARAO", "SARE_SARA", "DIANE"):
            self.assertEqual((x[s]["conso_declaree_l"], x[s]["libelle_statut"]), (None, "NON CALCULABLE — conso non estimable"), s)
            self.assertIn("relevé à faire", x[s]["phrase"])
            self.assertIsNone(x[s]["conso_theorique_mois_l"])
        self.assertEqual((x["ARRET"]["conso_declaree_l"], x["ARRET"]["stock_fin_l"]), (None, None))
        self.assertEqual((x["VIDE"]["conso_declaree_l"], x["VIDE"]["stock_fin_l"]), (0, 0))
        r = CC.resume("2026-12")
        self.assertEqual((r["releves_a_faire"], r["controles"]["conso_nulle"]["ok"]), (7, True))
        with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 5)):
            self.assertEqual(K.liste("2026-12", K.RELEVE)["total"], 7)
        # même règle sur une période d'analyse
        a = {y["site_id"]: y for y in PC.analyse(D1, D(2026, 12, 15), au=D(2026, 12, 28))["lignes"]}
        self.assertIsNone(a["DIANE"]["conso_l"])
        self.assertIn("relevé à faire", a["DIANE"]["motif"])

    def test_cascade_cph_avant_non_calculable(self):
        demarrage("AROUNDOU", cm=100)
        ctx = cs.Contexte(mouvements=[cs.Mouvement(D(2026, 12, 10), 200, cs.LIVRAISON)], th=lambda _j: 0.0, capacite_l=1000, cph_mois={(2026, 12): 155.0})
        r = cs.conso_estimee(D(2026, 11, 30), D31, ctx, [], 200)
        self.assertEqual((r["methode"], round(r["litres"], 1)), (2, 155.0))


class AlignementTests(Base):
    def test_a1_un_seul_perimetre(self):
        demarrage("A", cm=600)
        demarrage("B", cm=600)
        self.gardien("A", D31, 380)
        self.mois()
        rows, _kp, an, v = self.ecran(D1, D31)
        rows.append({"site_id": "NOUVEAU", "stock": {}, "periode": {"debut": "2026-12-01", "fin": "2026-12-31"}, "analyse_variation": {}, "moteur": {"hors_chaine": True}})
        kp = CC.aligner_lignes_finance(table_kpis(rows, D1, D31), D1, D31)
        v = vue_ensemble(rows, kp, analyse_synthese(rows), D1, D31, enregistrer=True)
        # version 5 : périmètre de la chaîne comptable ; le site hors clôture de novembre est dit à part, jamais ajouté au dénominateur
        self.assertEqual((v["certification"]["sites"], v["perimetre"]["sites"], v["perimetre"]["hors_chaine"]["sites"]), (2, 2, 1))
        self.assertIn("/ 2 sites", v["cloture"][0]["detail"])
        c = v["certification"]
        self.assertEqual((c["certifies"] or 0) + c["non_certifies"]["total"] + c["non_calculables"]["total"], 2)

    def test_a2_borne_estimee_non_certifiable_hors_compteurs(self):
        demarrage("BACCO", ce=D(2026, 11, 30), ck=600, cm=600)
        ticket("CARTE", "BACCO", "TOTAL_CARD", valide=D(2026, 12, 14), approuve=200, av=100, ap=300, statut="validated")
        demarrage("DIANE", ce=D(2026, 11, 30), ck=600, cm=600)
        demarrage("OK", ce=D(2026, 11, 30), ck=600, cm=600)
        self.gardien("OK", D(2026, 12, 15), 300)
        with mock.patch.object(timezone, "localdate", return_value=D(2026, 12, 20)):
            b = PC.analyse(D1, D(2026, 12, 15), au=D(2026, 12, 20))
            rows, _kp, an, v = self.ecran(D1, D(2026, 12, 15))
        ls = {x["site_id"]: x for x in b["lignes"]}
        self.assertEqual(ls["BACCO"]["ecart_libelle"], "n.d. — borne estimée")       # C8.4 : fin projetée depuis le ticket du 14/12
        self.assertNotIn("seuil", ls["DIANE"]["ecart_libelle"])
        self.assertEqual((b["totaux"]["sites_dans_seuil"] + b["totaux"]["sites_hors_seuil"], b["totaux"]["sites_ecart"]), (1, 1))
        a = v["certification"]["analyse"]
        self.assertEqual((a["mesurables"], a["dans_seuil"], a["hors_seuil"], a["non_certifiables"]), (1, 1, 0, 0))
        self.assertIsNone(next(r for r in rows if r["site_id"] == "BACCO")["analyse_variation"]["alerte"])
        self.assertEqual({g["cle"]: g["sites"] for g in an["groupes"]}["alerte"], 0)

    def test_a3_trois_natures_et_valideur(self):
        demarrage("ZIG_0157")
        for ref, op, typ, q in (("VOL-1", "vol", "THEFT", 100), ("VOL-2", "perte_vidange", "DRAIN", 40), ("PER-1", "ecart_stock", "DRAIN", 2756)):
            MV.objects.create(source_type="ENOC", source_event_id=f"{DP.PREFIXE}{ref}", ticket_reference=ref, site_id="ZIG_0157", movement_type=typ,
                              raw_operation_type=op, movement_datetime=dt(D(2026, 11, 20)), quantity_l=q, retained_in_stock=True, status="DECLARED")
        _, u = admin()
        r = DC.liste("2026-11", u)
        n = {x["nature"]: (x["declarations"], x["litres"]) for x in r["natures"]}
        self.assertEqual(n, {"VOL": (1, 100), "VIDANGE": (1, 40), "ECART": (1, 2756)})
        self.assertEqual({f["famille"]: f["litres"] for f in r["familles"]}, {"VOL": 140, "ECART": 2756})
        self.assertEqual((r["mode"], r["valideur"], r["peut_valider"]), ("transition", "ad", True))
        from django.contrib.auth import get_user_model
        from fuel_tracking import droits_fuel as DF

        fm = get_user_model().objects.create_user(username="fm", email="fm@ex.sn", password="x", role="viewer", role_fuel=DF.FUEL_MANAGER)
        self.assertTrue(DF.peut(fm, DF.VALIDER_QUANTITE))
        self.assertFalse(DF.peut(fm, DF.CERTIFIER))

    def test_a4_conso_d_octobre(self):
        demarrage()
        LC.objects.create(mois="2026-11", cle="estimation_conso_mois_l", libelle="Conso", valeur_l=123054)
        kp = lambda: {"estimation_conso_prec_l": {"libelle": "l", "valeur": 18188}, "savings_l": {"libelle": "s", "valeur": -104866},  # noqa: E731
                      "estimation_conso_mois_l": {"libelle": "c", "valeur": 1}}
        k = CC.aligner_lignes_finance(kp(), D(2026, 11, 1), D(2026, 11, 30))
        self.assertEqual((k["estimation_conso_prec_l"]["valeur"], k["savings_l"]["valeur"]), (None, None))
        self.assertIn("clôture d’octobre 2026 non importée", k["estimation_conso_prec_l"]["motif_nd"])
        with mock.patch("fuel_tracking.services.closing_kpis._file_kpis", return_value={"kpis": {"estimation_conso_mois_l": {"valeur": 120000}}}):
            k = CC.aligner_lignes_finance(kp(), D(2026, 11, 1), D(2026, 11, 30))
        self.assertEqual((k["estimation_conso_prec_l"]["valeur"], k["savings_l"]["valeur"]), (120000, -3054))

    def test_a5_volumes_du_controle(self):
        for s in ("GE_1", "GE_2", "SOLAIRE"):
            demarrage(s)
        self.base_ge("GE_1", "GE_2")
        ticket("TRES-VIEUX", "GE_1", valide=D(2026, 10, 1), approuve=100, statut="validated")
        ticket("VIEUX", "GE_1", valide=D(2026, 12, 2), approuve=100, statut="validated")
        ticket("RECENT", "GE_1", valide=D(2026, 12, 28), approuve=80, statut="validated")
        ticket("RETRAIT", "GE_1", "PONCTION", valide=D(2026, 12, 28), approuve=100, statut="validated", typ="Ponction retrait")
        ticket("AJOUT", "GE_2", "PONCTION", reel_le=D(2026, 12, 27), reel=100, approuve=100, typ="Ponction ajout")
        self.mois(au=D(2027, 1, 5))
        with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 5)):
            c = K.liste("2026-12", limite=0)
        t = {x["type"]: x for x in c["par_type"]}
        self.assertEqual([x["ref"] for x in c["lignes"] if x["type"] == K.ANCIEN], ["VIEUX"])
        n = CC.resume("2026-12")["livraisons_non_confirmees"]
        self.assertEqual((t[K.RECENT]["nombre"], t[K.RECENT]["sites"], t[K.RECENT]["litres"]), (n["demandes"], n["sites"], n["litres"]))
        self.assertEqual((n["demandes"], n["litres"]), (2, 180))
        self.assertEqual(t[K.PONCTION]["nombre"], 0)          # le retrait de 100 L validé le lendemain est retrouvé sans site source
        self.assertNotIn("SOLAIRE", {x["site_id"] for x in c["lignes"] if x["type"] == K.MUET})
        self.assertTrue(any("1 demande(s) validée(s) avant" in x for x in c["notes"]))

    def test_a1_totaux_et_perimetre_avec_un_filtre_de_colonne(self):
        """Un filtre de colonne est un filtre : le périmètre et les totaux portent sur les seules lignes gardées, sans site ajouté."""
        import json

        for s in ("A", "B", "HORS_PARC"):
            demarrage(s)
            self.rythme[s] = 10          # 600 − 10 × 31 = 290 L au 31/12
        self.base_ge("A", "B")
        self.mois(au=D(2026, 12, 28))
        c, _ = admin()
        q = {"date_debut": "2026-12-01", "date_fin": "2026-12-31"}
        with mock.patch.object(timezone, "localdate", return_value=D(2026, 12, 28)):
            tout = c.get("/api/fuel-tracking/consommations/", q).json()
            un = c.get("/api/fuel-tracking/consommations/", {**q, "filtres_colonnes": json.dumps({"site_id": ["A"]})}).json()
        p, f = tout["vue_ensemble"]["perimetre"], un["vue_ensemble"]["perimetre"]
        self.assertEqual((tout["total"], p["sites"], p["hors_tableau"]), (2, 3, 1))
        self.assertEqual((un["total"], f["sites"], f["hors_tableau"]), (1, 1, 0))
        k = "estimation_stock_fin_l"
        self.assertEqual([x["kpis_closing"]["kpis"][k]["valeur"] for x in (tout, un)], [870, 290])

    def test_a6_import_de_novembre_visible(self):
        demarrage("A")
        demarrage("B")
        Dem.objects.update(fichier="Import_S5_cloture_novembre_2026.xlsx", conso_finance_l=1)
        ticket("NIV", "A", reel_le=D(2026, 12, 20), reel=100, approuve=100, av=50, ap=150)
        self.base_ge("A", "B")
        c, _ = admin()
        with mock.patch.object(timezone, "localdate", return_value=D(2026, 12, 28)), \
                mock.patch("fuel_tracking.services.perimetre_ge.ensemble", return_value={"A", "B"}):
            r = c.get("/api/fuel-tracking/sources/").json()
            cov = SF.couverture_enoc()
        self.assertEqual((list(r["closing"]["mois"]), r["closing"]["manquants"]), (["2026-11"], []))
        self.assertIn("Import_S5_cloture_novembre_2026.xlsx", [x["fichier"] for x in r["journal"]])
        self.assertEqual((cov["sites_releve_enoc_recent"], cov["pct"]), (1, 50.0))
        s5 = c.get("/api/fuel-tracking/configuration/closing/").json()["cloture_demarrage"]
        self.assertEqual((s5["sites"], s5["sites_conso"], s5["complet"]), (2, 2, True))

    def test_a7_site_sans_ge_ni_cuve_livre(self):
        demarrage("DBL_1589", ce=D(2026, 12, 5), ck=40, cm=40, posterieur=True, sans_cuve=True)      # NDOKA_PEULH
        demarrage("SOL", ck=0, cm=0, sans_cuve=True)
        demarrage("CONFIRME", ck=40, cm=40, sans_cuve=True)
        demarrage("NORMAL")
        for i, s in enumerate(("DBL_1589", "SOL", "CONFIRME")):
            ticket(f"FUEL-261127-X{i}", s, reel_le=D(2026, 12, 10), reel=130, approuve=130)
        self.base_ge("CONFIRME", "NORMAL")
        self.rythme["CONFIRME"] = 2
        x = self.mois()
        n = x["DBL_1589"]
        self.assertEqual((n["conso_declaree_l"], n["stock_fin_l"], n["stock_debut_l"], n["statut_stock"]), (None, None, 40, cs.NON_CALCULABLE))
        self.assertIn("livraison sur un site sans GE ni cuve (S5)", n["phrase"])
        self.assertEqual((x["SOL"]["conso_declaree_l"], x["SOL"]["pertes_sites_solaires_l"]), (0, 130))
        self.assertEqual((x["CONFIRME"]["conso_declaree_l"], x["CONFIRME"]["stock_fin_l"]), (62, 108))       # la Base GE confirme le GE
        r = CC.resume("2026-12")
        self.assertEqual((r["sites_hors_ge"]["sites"], r["sites_hors_ge"]["litres"]), (2, 260))
        self.assertFalse(L.objects.get(site_id="DBL_1589").detail["certification"].get("certifiable"))
        with mock.patch.object(timezone, "localdate", return_value=D(2027, 1, 5)):
            c = K.liste("2026-12", K.HORS_GE)
        self.assertEqual({y["site_id"] for y in c["lignes"]}, {"DBL_1589", "SOL"})
        self.assertIn("(S5)", c["lignes"][0]["motif"])
        d = {y["ref"]: y for y in DE.liste("2026-12")}
        self.assertEqual(d["FUEL-261127-X1"]["decision"], "Exclue")

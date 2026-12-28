"""Calcul mensuel des deux chaînes en base (addendum v1.2.1, étape 4) : décembre puis janvier, gel à l'envoi Finance,
continuité, régularisation, reclassement d'un vol qualifié en retard, chaînage obligatoire (T22), lecture des tickets (E7)."""
from datetime import date, datetime
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from fuel_tracking.models import (BilanTerrain, ClotureCarburantMois as C, DemarrageChaineStock as Dem, LigneFinanceSite as L,
                                  StockComptableFige as Fig)
from fuel_tracking.services import chaine_comptable as CC
from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import cloture_mois as CL

D = date
VINGT = {D(2026, 11, 1).fromordinal(D(2026, 11, 1).toordinal() + i): 20.0 for i in range(120)}


def demarrage(site="SIM_01", ce=D(2026, 11, 30), ck=600, cm=600, posterieur=False, sans_cuve=False):
    Dem.objects.create(site_id=site, mois_cloture="2026-11", date_releve=ce, stock_releve_l=Decimal(ck), stock_fige_l=Decimal(cm),
                       releve_posterieur=posterieur, sans_cuve=sans_cuve)
    Fig.objects.create(site_id=site, mois="2026-11", stock_fin_l=Decimal(cm), origine=Fig.Origine.IMPORT_CLOTURE)


class Sources:
    """Remplace la lecture des sources par des données fixes (le moteur pur est testé à part)."""

    def __init__(self, donnees=None, mouvements=None, th=VINGT, cap=1000.0):
        self.donnees, self.mouvements, self.th, self.cap = donnees or {}, mouvements or {}, th, cap

    def __enter__(self):
        self.ps = [mock.patch.object(CC, "_donnees_terrain", side_effect=lambda s, d0, d1, gel=None: {k: [x for x in self.donnees.get(k, []) if x.jour <= d1] for k in s}),
                   mock.patch.object(CC, "_mouvements", side_effect=lambda s, d0, d1, gel=None: {k: self.mouvements.get(k, []) for k in s}),
                   mock.patch.object(CC, "_th", side_effect=lambda s, d0, d1, gel=None: {k: self.th for k in s}),
                   mock.patch.object(CC, "_capacites", side_effect=lambda s: {k: self.cap for k in s})]
        for p in self.ps:
            p.start()
        return self

    def __exit__(self, *a):
        for p in self.ps:
            p.stop()


def liv(j, l=400.0):
    return (cs.Mouvement(j, l, cs.LIVRAISON), None, False)


def rel(j, l, src=cs.RELEVE_ENOC):
    return cs.Donnee(j, src, stock_l=l)


def admin():
    u = get_user_model().objects.create_user(username="ad", email="ad@ex.sn", password="x", role="admin")
    c = APIClient()
    c.force_authenticate(u)
    return c, u


def envoyer(mois, user, jour):
    with mock.patch.object(CL, "donnees_ecran", return_value={"chiffres": {}, "sites": [], "sites_non_traites": 0}), \
            mock.patch("django.utils.timezone.localdate", return_value=jour):
        return CL.envoyer(mois, user)


@override_settings(FUEL_FINANCE_DESTINATAIRES=[], EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class ChaineComptableTests(TestCase):
    def test_sans_demarrage_rien_a_calculer(self):
        self.assertEqual(CC.mois_calculable("2026-12"), (False, "import de démarrage (clôture de novembre, lot S5) non fait"))
        self.assertIsNone(CC.mois_ouvert())

    def test_t30_transition_puis_janvier_avec_gel(self):
        demarrage(ce=D(2026, 12, 4), ck=300, cm=300, posterieur=True)
        src = Sources({"SIM_01": [rel(D(2026, 12, 31), 160), rel(D(2027, 1, 31), 40)]},
                      {"SIM_01": [liv(D(2026, 12, 4), 200), liv(D(2026, 12, 10)), liv(D(2027, 1, 15), 500)]})
        with src:
            r = CC.calculer_mois("2026-12", au=D(2027, 1, 5))
        x = r["lignes"][0]
        self.assertEqual((x["livraisons_l"], x["regularisation_cloture_l"], x["conso_declaree_l"], x["stock_fin_l"]), (400, -80, 540, 160))
        self.assertTrue(r["bloquant"])   # seule raison : commentaire obligatoire sur la régularisation de −80 L
        k = r["controles"]
        self.assertEqual((k["bouclage_ligne"]["ok"], k["continuite"]["ok"], k["cumul"]["ok"], k["commentaires_manquants"]["nb"]),
                         (True, True, True, 1))
        b = BilanTerrain.objects.get(site_id="SIM_01")
        self.assertEqual((b.debut_jour, b.fin_jour, b.statut), (D(2026, 12, 4), D(2026, 12, 31), cs.CERTIFIE))
        # janvier impossible tant que décembre n'est pas envoyé
        self.assertFalse(CC.mois_calculable("2027-01")[0])
        # régularisation de −80 L : commentaire obligatoire (> 50 L) avant l'envoi
        _, u = admin()
        with src, self.assertRaisesMessage(CL.ClotureRefusee, "commentaires de régularisation manquants 1"):
            envoyer("2026-12", u, D(2027, 1, 6))
        CC.commenter("2026-12", "SIM_01", "conso du 01/12 au 04/12 non déclarée en novembre (transition)")
        with src:
            envoyer("2026-12", u, D(2027, 1, 6))
        self.assertEqual(Fig.objects.get(site_id="SIM_01", mois="2026-12").stock_fin_l, Decimal("160.000"))
        self.assertTrue(L.objects.get(mois="2026-12").fige)
        self.assertTrue(BilanTerrain.objects.get(site_id="SIM_01").bornes_figees)
        with src:
            r = CC.calculer_mois("2027-01", au=D(2027, 2, 5))
        x = r["lignes"][0]
        self.assertEqual((x["stock_debut_l"], x["livraisons_l"], x["conso_declaree_l"], x["stock_fin_l"]), (160, 500, 620, 40))
        self.assertTrue(r["controles"]["continuite"]["ok"])
        # un mois envoyé n'est jamais recalculé
        self.assertEqual(CC.calculer_mois("2026-12")["lignes"][0]["conso_declaree_l"], 540)

    def test_t4_t6_bornes_figees_et_regularisation_en_janvier(self):
        demarrage(ce=D(2026, 11, 25), ck=640, cm=540)
        g18, t02 = rel(D(2026, 12, 18), 570, cs.GARDIENNAGE), cs.Donnee(D(2027, 1, 2), cs.REFUELING, quantite_l=400, niveau_apres_l=640)
        mv = {"SIM_01": [liv(D(2026, 12, 5)), liv(D(2027, 1, 2)), liv(D(2027, 1, 15), 500)]}
        _, u = admin()
        with Sources({"SIM_01": [g18]}, mv):
            r = CC.calculer_mois("2026-12", au=D(2027, 1, 5))
            self.assertEqual(r["lignes"][0]["stock_fin_l"], 310)
            envoyer("2026-12", u, D(2027, 1, 6))
        with Sources({"SIM_01": [g18, t02, rel(D(2027, 1, 30), 520, cs.GARDIENNAGE)]}, mv):
            r = CC.calculer_mois("2027-01", au=D(2027, 2, 5))
        x = r["lignes"][0]
        self.assertAlmostEqual(x["regularisation_cloture_l"], 27.2, delta=0.1)
        self.assertAlmostEqual(x["conso_declaree_l"], 710, delta=0.1)
        bl = list(BilanTerrain.objects.filter(site_id="SIM_01").order_by("debut_jour").values_list("debut_jour", "fin_jour", "statut"))
        self.assertEqual(bl, [(D(2026, 11, 25), D(2026, 12, 18), cs.CERTIFIE), (D(2026, 12, 18), D(2027, 1, 30), cs.A_QUALIFIER)])

    def test_t29_vol_qualifie_apres_le_gel_reclasse_en_janvier(self):
        demarrage()
        _, u = admin()
        donnees = {"SIM_01": [rel(D(2026, 12, 31), 280), rel(D(2027, 1, 31), 160)]}
        vol = (cs.Mouvement(D(2026, 12, 28), 100, cs.VOL), 77, True)
        with Sources(donnees, {"SIM_01": [liv(D(2026, 12, 10)), liv(D(2027, 1, 15), 500)]}):
            self.assertEqual(CC.calculer_mois("2026-12", au=D(2027, 1, 5))["lignes"][0]["conso_declaree_l"], 720)
            envoyer("2026-12", u, D(2027, 1, 6))
        with Sources(donnees, {"SIM_01": [liv(D(2026, 12, 10)), liv(D(2027, 1, 15), 500), vol]}):
            x = CC.calculer_mois("2027-01", au=D(2027, 2, 5))["lignes"][0]
        self.assertEqual((x["pertes_regularisees_l"], x["reclassement_l"], x["conso_courante_l"], x["conso_declaree_l"]), (100, -100, 620, 520))
        self.assertEqual(x["pertes_ids"], [77])

    def test_site_sans_cuve_et_stock_fige_absent(self):
        demarrage(site="SOL_01", ck=0, cm=0, sans_cuve=True)
        Dem.objects.create(site_id="NEW_01", mois_cloture="2026-11", date_releve=D(2026, 11, 30), stock_releve_l=0, stock_fige_l=0)
        with Sources({}, {"SOL_01": [liv(D(2026, 12, 15), 200)]}):
            r = CC.calculer_mois("2026-12", au=D(2027, 1, 5))
        ls = {x["site_id"]: x for x in r["lignes"]}
        self.assertEqual((ls["SOL_01"]["conso_declaree_l"], ls["SOL_01"]["pertes_sites_solaires_l"]), (0, 200))
        self.assertEqual(ls["NEW_01"]["statut_stock"], cs.NON_CALCULABLE)
        self.assertEqual(r["controles"]["non_calculables"]["nb"], 1)

    def test_t22_rupture_de_chainage_refusee(self):
        BilanTerrain.objects.create(site_id="S", mois="2026-12", debut_jour=D(2026, 11, 30), debut_stock_l=600, debut_source="X",
                                    fin_jour=D(2026, 12, 31), fin_stock_l=380, statut=cs.CERTIFIE)
        with self.assertRaisesMessage(ValueError, "Rupture de chaînage"):
            BilanTerrain.objects.create(site_id="S", mois="2027-01", debut_jour=D(2026, 12, 31), debut_stock_l=400, debut_source="X",
                                        statut=cs.PERIODE_OUVERTE)
        BilanTerrain.objects.create(site_id="S", mois="2027-01", debut_jour=D(2026, 12, 31), debut_stock_l=380, debut_source="X",
                                    statut=cs.PERIODE_OUVERTE)

    def test_api(self):
        demarrage()
        c, _ = admin()
        with Sources({"SIM_01": [rel(D(2026, 12, 20), 600, cs.GARDIENNAGE)]}, {"SIM_01": [liv(D(2026, 12, 10))]}), \
                mock.patch("fuel_tracking.services.chaine_comptable.timezone.localdate", return_value=D(2027, 1, 5)):
            r = c.post("/api/fuel-tracking/chaine-comptable/recalculer/", {"mois": "2026-12"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        d = c.get("/api/fuel-tracking/chaine-comptable/?mois=2026-12").json()
        self.assertEqual((d["totaux"]["conso_declaree_l"], d["calculable"], d["premier_mois"]), (620, True, "2026-12"))
        self.assertEqual(d["lignes"][0]["certification"], {"statut": None})
        an = APIClient()
        an.force_authenticate(get_user_model().objects.create_user(username="an", email="an@ex.sn", password="x", role="analyst"))
        self.assertEqual(an.post("/api/fuel-tracking/chaine-comptable/recalculer/", {"mois": "2026-12"}, format="json").status_code, 403)


class LectureSourcesTests(TestCase):
    def test_e7_ticket_niveau_avant_vide_jamais_zero(self):
        from fuel_tracking.models import FuelEnocMovement as EM, FuelEnocQualifiedMovement as EQ

        t = timezone.make_aware(datetime(2027, 1, 2, 10))
        for i, (av, cm, ap) in enumerate([(None, None, 400), (0, None, None), (240, None, None)]):
            EQ.objects.create(enoc_movement=EM.objects.create(source_id=f"T{i}"), enoc_reference=f"R{i}", site_id_resolved="SIM_01",
                              type_family="TRUCK", raw_status="validated", requested_at=t, approved_at=t, actual_operation_at=t,
                              approved_quantity_l=Decimal(400), tank_level_before_l=None if av is None else Decimal(av),
                              tank_level_before_cm=cm, tank_level_after_l=None if ap is None else Decimal(ap),
                              integration_status="INTEGRE", integrated_quantity_l=Decimal(400), accounting_at=t)
        with mock.patch("fuel_tracking.services.stock_initial_sources._guard_readings", return_value=({}, None)):
            d = CC._donnees_terrain({"SIM_01"}, D(2026, 12, 1), D(2027, 1, 5))["SIM_01"]
        vals = sorted((x.ref, cs.valeur_borne(x, 1000)[0]) for x in d)
        self.assertEqual(vals, [("R0", None), ("R1", None), ("R2", 640.0)])
        mv = CC._mouvements({"SIM_01"}, D(2026, 12, 1), D(2027, 1, 5))["SIM_01"]
        self.assertEqual(sorted(m.litres for m, _, _ in mv), [400.0, 400.0, 400.0])


class CertificationUniqueTests(TestCase):
    """§ 15.3 : T21 (un seul compteur), T23 (à qualifier : Certifier inactif), T24 (borne projetée : aucune action), réserve,
    contestation, A_RECERTIFIER."""

    def bilan(self, statut, site="S1", debut=D(2026, 11, 30), fin=D(2026, 12, 31), **kw):
        return BilanTerrain.objects.create(site_id=site, mois="2026-12", debut_jour=debut, debut_stock_l=600, debut_source="X",
                                           fin_jour=fin, fin_stock_l=None if fin is None else 300, statut=statut,
                                           variation_retenue_l=700 if fin else None, conso_theorique_l=620 if fin else None, **kw)

    def test_regles(self):
        from fuel_tracking.services import certification_terrain as CT

        c, u = admin()
        aq = self.bilan(cs.A_QUALIFIER, "S1")
        self.assertEqual(CT.actions(aq, u), ["QUALIFIER", "REFUSER"])          # T23 : pas de « Certifier »
        with self.assertRaisesMessage(CT.DecisionRefusee, "qualifier l'écart"):
            CT.decider(aq.pk, "CERTIFIER", "x", u)
        ouv = self.bilan(cs.PERIODE_OUVERTE, "S2", fin=None)
        self.assertEqual(CT.actions(ouv, u), [])                               # T24 : même pour un administrateur
        r = c.post(f"/api/fuel-tracking/bilans-terrain/{ouv.pk}/decision/", {"action": "CERTIFIER_RESERVE", "motif": "x"}, format="json")
        self.assertEqual(r.status_code, 409)
        res = self.bilan(cs.A_VALIDER_RESERVE, "S3", reserve_conversion=True)
        with self.assertRaisesMessage(CT.DecisionRefusee, "obligatoire"):
            CT.decider(res.pk, "CERTIFIER_RESERVE", "", u)
        self.assertEqual(CT.decider(res.pk, "CERTIFIER_RESERVE", "cuve sans plaque, jauge cohérente", u)["statut"], CT.CERTIFIE_AVEC_RESERVE)
        auto = self.bilan(cs.CERTIFIE, "S4")
        self.assertEqual(CT.decider(auto.pk, "CONTESTER", "relevé douteux", u)["statut"], CT.NON_CERTIFIE)
        # A_RECERTIFIER : les chiffres changent après la décision
        res.refresh_from_db()
        res.fin_stock_l = Decimal(250)
        res.save()
        self.assertEqual(CT.statut_effectif(res), CT.A_RECERTIFIER)
        # T21 : un seul compteur (API bilans terrain = vue d'ensemble = chaîne comptable)
        k = CT.compteurs("2026-12")
        self.assertEqual((k["sites"], k["sites_certifies"]), (4, 0))
        d = c.get("/api/fuel-tracking/bilans-terrain/?mois=2026-12").json()
        self.assertEqual(d["compteurs"], k)
        an = APIClient()
        an.force_authenticate(get_user_model().objects.create_user(username="an", email="an@ex.sn", password="x", role="analyst"))
        self.assertEqual(an.post(f"/api/fuel-tracking/bilans-terrain/{aq.pk}/decision/", {"action": "REFUSER", "motif": "x"},
                                 format="json").status_code, 403)

    def test_reserve_jamais_certifiee_automatiquement(self):
        debut = cs.Borne(D(2026, 11, 30), 600, cs.RELEVE_ENOC)
        fin = cs.Borne(D(2026, 12, 31), 380, cs.GARDIENNAGE, conversion_incertaine=True)
        b = cs.bilan_mesure(debut, fin, cs.Contexte(mouvements=[cs.Mouvement(D(2026, 12, 10), 400)], th=lambda _d: 20.0))
        self.assertEqual(b.statut, cs.A_VALIDER_RESERVE)


@override_settings(FUEL_FINANCE_DESTINATAIRES=["fin@ex.sn"], EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class ExportFinanceTests(TestCase):
    def test_export_par_site_passage_et_chiffres_de_la_chaine(self):
        import io

        from openpyxl import load_workbook

        demarrage()
        _, u = admin()
        with Sources({"SIM_01": [rel(D(2026, 12, 31), 380)]}, {"SIM_01": [liv(D(2026, 12, 10))]}):
            envoyer("2026-12", u, D(2027, 1, 6))
        c = C.objects.get(mois="2026-12")
        self.assertEqual(c.chiffres["estimation_conso_mois_l"]["valeur"], 620)          # E4 : conso de la chaîne
        self.assertEqual(c.chiffres["estimation_stock_fin_l"]["valeur"], 380)
        self.assertTrue(c.chiffres["chaine_comptable"]["controles"]["cumul"]["ok"])
        wb = load_workbook(io.BytesIO(CL.fichier_finance(c)[1]))
        self.assertIn("Export Finance par site", wb.sheetnames)
        ws = wb["Export Finance par site"]
        vals = [[x.value for x in r] for r in ws.iter_rows()]
        i = next(n for n, r in enumerate(vals) if r and r[0] == "SIM_01")
        hdr = vals[i - 1]
        self.assertEqual(vals[i][hdr.index("Conso déclarée (L)")], 620)
        self.assertEqual(vals[i][hdr.index("Bouclage (L)")], 0)
        p = [[x.value for x in r] for r in wb["Tableau de passage"].iter_rows()]
        ligne = next(r for r in p if r and r[0] == "SIM_01")
        self.assertEqual(ligne[1:3], [620, 0])                                           # tout mesuré, rien d'estimé
        self.assertIn("Contrôles", wb.sheetnames)
        erp = load_workbook(io.BytesIO(CL.export_erp("2026-12", u)[1])).active
        self.assertIn(380, [r[4].value for r in erp.iter_rows()])


class CommandeTests(TestCase):
    def test_commande_a_blanc(self):
        import io

        from django.core.management import call_command

        demarrage()
        out = io.StringIO()
        with Sources({"SIM_01": [rel(D(2026, 12, 31), 380)]}, {"SIM_01": [liv(D(2026, 12, 10))]}), \
                mock.patch("fuel_tracking.services.chaine_comptable.timezone.localdate", return_value=D(2027, 1, 5)):
            call_command("calculer_chaine_comptable", "--mois", "2026-12", "--dry-run", "--detail", "3", stdout=out)
        self.assertIn("620,0 L", out.getvalue())
        self.assertIn("possible (contrôles OK)", out.getvalue())
        self.assertFalse(L.objects.exists())


class SansCuveAvecStockTests(TestCase):
    def test_sans_cuve_avec_stock_calcule_comme_site_avec_cuve(self):
        """Clôture de novembre : 21 sites « sans GE et sans cuve » ont un CM ≠ 0 (3 935,6 L) ; la continuité doit tenir."""
        demarrage(site="DBL_1480", ck=200, cm=200, sans_cuve=True)
        demarrage(site="SOL_02", ck=0, cm=0, sans_cuve=True)
        with Sources({"DBL_1480": [rel(D(2026, 12, 31), 150)]}, {}):
            r = CC.calculer_mois("2026-12", au=D(2027, 1, 5))
        ls = {x["site_id"]: x for x in r["lignes"]}
        self.assertEqual((ls["DBL_1480"]["stock_debut_l"], ls["DBL_1480"]["conso_declaree_l"]), (200, 50))
        self.assertEqual(ls["SOL_02"]["statut_stock"], cs.PAS_DE_BILAN)
        self.assertTrue(r["controles"]["continuite"]["ok"])


class ChiffreUniqueTests(TestCase):
    """§ 15.5 / T20 : stock et conso de l'écran = chaîne comptable (même chiffre que l'export Finance)."""

    def kp(self):
        v = lambda x: {"libelle": "l", "valeur": x, "detail": {"source": "écran"}}  # noqa: E731
        return {"estimation_stock_fin_l": v(220658), "estimation_stock_fin_prec_l": v(191549), "estimation_conso_mois_l": v(103584),
                "estimation_conso_prec_l": v(99000), "estimation_livraison_l": v(50000), "savings_l": v(-4584), "nb_jours": v(30)}

    def test_novembre_stock_fige_215457(self):
        demarrage(site="A", ck=600, cm=215000)
        demarrage(site="B", ck=500, cm=457)
        kp = CC.aligner_lignes_finance(self.kp(), D(2026, 11, 1), D(2026, 11, 30))
        self.assertEqual((kp["estimation_stock_fin_l"]["valeur"], kp["estimation_stock_fin_l"]["chaine"]), (215457.0, "comptable"))
        self.assertEqual(kp["estimation_conso_mois_l"]["valeur"], 103584)          # conso de novembre : inchangée (non importée)
        self.assertEqual(kp["estimation_stock_fin_l"]["detail"]["composantes"][1]["valeur"], 220658)
        # période qui n'est pas un mois entier : rien ne change
        self.assertEqual(CC.aligner_lignes_finance(self.kp(), D(2026, 11, 3), D(2026, 11, 30))["estimation_stock_fin_l"]["valeur"], 220658)

    def test_decembre_lignes_finance_et_total_nd_si_site_manquant(self):
        demarrage()
        demarrage(site="SIM_02")
        with Sources({"SIM_01": [rel(D(2026, 12, 31), 380)]}, {"SIM_01": [liv(D(2026, 12, 10))], "SIM_02": [liv(D(2026, 12, 12), 100)]},
                     th={}):   # pas de conso théorique : SIM_02 (sans relevé) n'a pas de stock au dernier jour
            CC.calculer_mois("2026-12", au=D(2027, 1, 5))
        kp = CC.aligner_lignes_finance(self.kp(), D(2026, 12, 1), D(2026, 12, 31))
        self.assertEqual(kp["estimation_stock_fin_prec_l"]["valeur"], 1200)        # 2 × 600 figés au 30/11
        self.assertEqual(kp["estimation_livraison_l"]["valeur"], 500)
        self.assertIsNone(kp["estimation_conso_mois_l"]["valeur"])                 # SIM_02 sans stock de fin : n.d., jamais partiel
        self.assertIn("1 site(s) sans stock", kp["estimation_conso_mois_l"]["detail"]["source"])
        self.assertIsNone(kp["savings_l"]["valeur"])
        kp1 = CC.aligner_lignes_finance(self.kp(), D(2026, 12, 1), D(2026, 12, 31), {"SIM_01"})   # filtre de l'écran
        self.assertEqual((kp1["estimation_conso_mois_l"]["valeur"], kp1["estimation_stock_fin_l"]["valeur"]), (620, 380))

    def test_sans_demarrage_rien_ne_change(self):
        self.assertEqual(CC.aligner_lignes_finance(self.kp(), D(2026, 12, 1), D(2026, 12, 31))["estimation_conso_mois_l"]["valeur"], 103584)

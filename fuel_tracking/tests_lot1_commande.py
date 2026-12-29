"""Lot 1 des corrections de l'audit du 29/12/2026, groupe B — Commande Fuel : novembre clôturé comme mois de référence de janvier
(défaut 3), et quantité refusée jamais enregistrée ni envoyée au fournisseur (défaut 4)."""
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import Site
from fuel_tracking.models import DemarrageChaineStock as Dem
from fuel_tracking.models import FuelCommandeCycle, FuelCommandeLigne, FuelSuiviCommandeSite
from fuel_tracking.services import commande_cycle as C

D = date
URL = "/api/fuel-tracking/commandes/cycle/"
CLOTURE_NOV = "clôture de novembre 2026 reçue par la Finance"


class Base(TestCase):
    SITES = ()

    def setUp(self):
        cache.clear()
        U = get_user_model().objects
        self.fm = U.create_user("fm", "f@x.sn", "p", role="analyst", role_fuel="FUEL_MANAGER")
        U.create_user("edl", "e@x.sn", "p", role="analyst", role_fuel="ENERGY_DESK_LOCAL")   # rôles Fuel actifs (lot R7)
        for sid in self.SITES:
            Site.objects.create(site_id=sid, name=sid, statut_ge="GE_FIXE", capacite_cuves_l=5000)
        self.c = APIClient()
        self.c.force_authenticate(self.fm)

    def post(self, chemin, **corps):
        return self.c.post(URL + chemin, corps, format="json")

    def calculer(self, mois, jour=D(2026, 12, 29), sites=None):
        """Calcul « test » d'EnerTrack : 10 L/j et 400 L de stock de fin chaque mois, certifié."""
        def build(a, b, _p):
            return {"rows": [{"site_id": s, "stock_initial_sources": {"date": (a - timedelta(days=1)).isoformat()},
                              "stock_final_sources": {"date": b.isoformat(), "retenue_l": 400.0},
                              "analyse_variation": {"variation_l": 10.0 * b.day, "certification": {"statut": "CERTIFIE"}}}
                             for s in (self.SITES if sites is None else sites)]}
        with mock.patch("fuel_tracking.views_comparison._cached_build", side_effect=build), \
                mock.patch("fuel_tracking.services.stock_initial_sources.enriched_copy", side_effect=lambda r: r), \
                mock.patch.object(C, "mois_a_preparer", return_value=[]), mock.patch("django.utils.timezone.localdate", return_value=jour):
            r = self.post("calculer/", mois=mois)
        self.assertEqual(r.status_code, 200, r.content)
        return self.lire(mois)

    def lire(self, mois):
        d = self.c.get(f"{URL}?mois={mois}").json()
        return d, {x["site_id"]: x for x in d["lignes"]}


class MoisClotureTests(Base):
    """Défaut 3 : la conso (FB) et le relevé final (CK, CE) de la clôture de novembre font foi pour la commande de janvier."""
    SITES = ("CLO", "POST", "SANS_FB", "ABSENT", "SANS_CUVE", "FIAB", "HORS")

    def setUp(self):
        super().setUp()
        self.n = 0
        self.dem("CLO", fb=600, ck=500, cm=333, ce=D(2026, 11, 28))
        self.dem("POST", fb=600, ck=500, ce=D(2026, 12, 3))
        self.dem("SANS_FB", fb=None, ck=500, ce=D(2026, 11, 30))
        self.dem("ABSENT", fb=600, ck=500, ce=D(2026, 11, 30))
        self.dem("SANS_CUVE", fb=0, ck=0, cm=0, ce=D(2026, 11, 30), sans_cuve=True)
        self.dem("FIAB", fb=600, ck=500, ce=D(2026, 11, 30), etat="Stock de Fuel à fiabiliser")

    def dem(self, sid, fb, ck, ce, cm=None, sans_cuve=False, etat=""):
        Dem.objects.create(site_id=sid, mois_cloture="2026-11", date_releve=ce, stock_releve_l=ck, stock_fige_l=ck if cm is None else cm,
                           releve_posterieur=ce > D(2026, 11, 30), conso_finance_l=fb, sans_cuve=sans_cuve, etat_fiabilisation=etat)

    def ticket(self, sid, fait, q, avant=None, valide=None):
        from fuel_tracking.models import FuelEnocMovement, FuelEnocQualifiedMovement as EQ

        self.n += 1
        dt = lambda d: None if d is None else timezone.make_aware(timezone.datetime(d.year, d.month, d.day, 9))  # noqa: E731
        EQ.objects.create(enoc_movement=FuelEnocMovement.objects.create(source_id=f"t{self.n}"), enoc_reference=f"T{self.n}", site_id_resolved=sid,
                          raw_status="closed" if fait else "validated", type_family="TRUCK", raw_movement_type="Truck",
                          execution_state="ELIGIBLE_STOCK_REEL" if fait else "APPROUVEE", integration_status="INTEGRE" if fait else "NON_INTEGRABLE",
                          approved_at=dt(valide or fait), actual_operation_at=dt(fait), approved_quantity_l=q, actual_quantity_l=q if fait else None,
                          tank_level_before_l=avant)

    def janvier(self, jour=D(2026, 12, 29)):
        return self.calculer("2027-01", jour, sites=[s for s in self.SITES if s != "ABSENT"])

    def test_conso_et_stock_de_la_cloture(self):
        d, L = self.janvier()
        x = L["CLO"]   # 600 L sur 30 j et 500 L le 28/11, pas les 300 L et 400 L du calcul « test » ; le stock figé (333 L) n'est pas un relevé
        self.assertEqual((x["mois_ref"], x["conso_mois_ref_l"], x["conso_jour_l"]), ("2026-11", 600.0, 20.0))
        self.assertEqual((x["stock_actuel_l"], x["date_stock"]), (500.0, "2026-11-28"))
        self.assertEqual((x["source_conso"], x["source_conso_libelle"], x["source_stock_libelle"]), ("CLOTURE", CLOTURE_NOV, CLOTURE_NOV))
        # reçu par la Finance ne veut pas dire certifié : ni « non certifiée », ni compté comme mois certifié (octobre et septembre seulement)
        self.assertEqual((x["motif_calcul"], x["mois_certifies"], x["jours_couverts"]), (None, 2, 91))
        # site absent du calcul EnerTrack mais présent dans la clôture : il a un historique
        self.assertEqual((L["ABSENT"]["statut_calcul"], L["ABSENT"]["conso_jour_l"], L["ABSENT"]["stock_actuel_l"]), ("CALCULE", 20.0, 500.0))
        self.assertGreater(L["ABSENT"]["besoin_l"], 0)
        # FB absente : la conso d'EnerTrack reste, avec sa source ; le stock vient quand même de la clôture
        x = L["SANS_FB"]
        self.assertEqual((x["conso_mois_ref_l"], x["source_conso"], x["stock_actuel_l"], x["source_stock"]), (300.0, "CALCUL", 500.0, "CLOTURE"))
        # sans cuve : le « 0 L » de la clôture n'est pas un relevé
        self.assertEqual((L["SANS_CUVE"]["conso_mois_ref_l"], L["SANS_CUVE"]["source_stock"]), (0.0, "CALCUL"))
        self.assertIn("à fiabiliser", L["FIAB"]["motif_calcul"])
        # site hors clôture : calcul actuel
        self.assertEqual((L["HORS"]["conso_mois_ref_l"], L["HORS"]["stock_actuel_l"], L["HORS"]["source_conso"]), (300.0, 400.0, "CALCUL"))
        self.assertNotIn("sources_cloture", d["parametres"])

    def test_sans_cuve_absent_du_calcul_stock_inconnu(self):
        _d, L = self.calculer("2027-01", sites=[])
        self.assertEqual((L["SANS_CUVE"]["stock_actuel_l"], L["SANS_CUVE"]["statut_calcul"]), (None, "RELEVE_REQUIS"))

    def test_livraisons_depuis_le_releve_comptees_une_fois(self):
        self.ticket("POST", D(2026, 12, 2), 1000)                      # avant le relevé du 03/12 : déjà dans les 500 L
        self.ticket("CLO", D(2026, 11, 27), 1000)                      # avant le relevé du 28/11 : idem
        self.ticket("ABSENT", D(2026, 12, 5), 1000)                    # après le relevé, sans niveau de cuve : ajoutée une fois
        self.ticket("SANS_FB", D(2026, 12, 5), 1000, avant=120)        # après le relevé, niveau lu : avant + livré
        self.ticket("FIAB", None, 700, valide=D(2026, 12, 20))         # commandé, pas encore livré
        _d, L = self.janvier()
        self.assertEqual((L["POST"]["stock_actuel_l"], L["POST"]["date_stock"]), (500.0, "2026-12-03"))
        self.assertEqual(L["POST"]["conso_fin_mois_l"], 20.0 * 29)     # projeté du 03/12 au 31/12, pas depuis le 30/11
        self.assertEqual((L["CLO"]["stock_actuel_l"], L["CLO"]["non_livre_l"]), (500.0, 0.0))
        self.assertEqual((L["ABSENT"]["stock_actuel_l"], L["ABSENT"]["source_stock"]), (1500.0, "CALCUL"))
        self.assertEqual((L["SANS_FB"]["stock_actuel_l"], L["SANS_FB"]["source_stock"]), (1120.0, "CALCUL"))
        self.assertEqual((L["FIAB"]["stock_actuel_l"], L["FIAB"]["non_livre_l"]), (500.0, 700.0))

    def test_ticket_apres_un_vieux_releve_de_cloture(self):
        """MBR_0638 : clôture relevée le 05/11, puis ticket du 11/11. Le ticket, plus récent, n'est pas refusé pour son âge (44 jours)."""
        Dem.objects.filter(site_id="CLO").update(date_releve=D(2026, 11, 5))
        self.ticket("CLO", D(2026, 11, 11), 300, avant=100)
        _d, L = self.janvier()
        self.assertEqual((L["CLO"]["statut_calcul"], L["CLO"]["stock_actuel_l"], L["CLO"]["date_stock"]), ("CALCULE", 400.0, "2026-11-11"))
        self.assertGreater(L["CLO"]["besoin_l"], 0)

    def test_reste_d_arrondi_du_classeur_n_est_pas_une_conso_negative(self):
        Dem.objects.filter(site_id="CLO").update(conso_finance_l=Decimal("-0.004"))
        Dem.objects.filter(site_id="POST").update(conso_finance_l=-50)
        _d, L = self.janvier()
        self.assertEqual((L["CLO"]["mois_ref"], L["CLO"]["conso_mois_ref_l"], L["CLO"]["besoin_l"]), ("2026-11", 0.0, 0.0))
        self.assertEqual(L["POST"]["mois_ref"], "2026-10")             # vraie conso négative, à corriger : le mois d'avant reste la référence

    def test_un_releve_recent_debloque_un_site_sans_stock_de_cloture(self):
        from fuel_tracking.models import FuelStockObservation as O

        for s in ("VIEUX", "CLO"):
            O.objects.create(source_type="ENOC_TERRAIN", source_event_id=s, site_id=s, observation_datetime=timezone.make_aware(timezone.datetime(2026, 12, 15, 9)),
                             level_value=250, level_unit="L", level_liters=250)
        fins = {"2026-11": {"CLO": {"stock_l": 500.0, "date": D(2026, 11, 28)}}, "2026-10": {"VIEUX": {"stock_l": 900.0, "date": D(2026, 10, 30)}}}
        x, _n = C.stocks_commande(D(2026, 12, 25), fins, ["2026-11", "2026-10"])
        self.assertEqual((x["VIEUX"]["stock_l"], x["VIEUX"]["date"]), (250.0, D(2026, 12, 15)))
        self.assertEqual((x["CLO"]["stock_l"], x["CLO"]["date"]), (500.0, D(2026, 11, 28)))       # règle du fichier : clôture, puis tickets

    def test_releve_posterieur_a_la_date_de_commande(self):
        """Relevé fait après le jour où la commande est arrêtée : inconnu ce jour-là. Commande de janvier vue en janvier (arrêtée au 25/12)."""
        Dem.objects.filter(site_id="POST").update(date_releve=D(2026, 12, 27))
        d, L = self.janvier(D(2027, 1, 4))
        self.assertEqual((d["parametres"]["date_calcul"], d["parametres"]["retroactif"]), ("2026-12-25", True))
        self.assertEqual((L["POST"]["stock_actuel_l"], L["POST"]["date_stock"], L["POST"]["source_stock"]), (400.0, "2026-11-30", "CALCUL"))
        self.assertEqual((L["POST"]["conso_mois_ref_l"], L["CLO"]["stock_actuel_l"]), (600.0, 500.0))

    def test_commande_de_decembre_inchangee(self):
        """Référence octobre : novembre n'était pas terminé au 25/11. Avec ou sans la clôture importée, mêmes lignes."""
        champs = [f.name for f in FuelCommandeLigne._meta.fields if f.name not in ("id", "cycle")]
        lignes = lambda: list(FuelCommandeLigne.objects.filter(cycle__mois="2026-12").order_by("site_id").values(*champs))  # noqa: E731
        d, L = self.calculer("2026-12")
        avec = lignes()
        self.assertEqual((d["parametres"]["date_calcul"], L["CLO"]["mois_ref"], L["CLO"]["conso_mois_ref_l"], L["CLO"]["date_stock"]),
                         ("2026-11-25", "2026-10", 310.0, "2026-10-31"))
        self.assertEqual({(x["source_conso"], x["source_stock"]) for x in L.values()}, {("CALCUL", "CALCUL")})
        Dem.objects.all().delete()
        self.calculer("2026-12")
        self.assertEqual(lignes(), avec)

    def test_commande_calculee_avant_la_correction(self):
        """Source non notée à l'époque : null, jamais une source supposée."""
        self.janvier()
        cycle = FuelCommandeCycle.objects.get(mois="2027-01")
        cycle.parametres.pop("sources_cloture")
        cycle.save()
        self.assertEqual({x["source_conso"] for x in self.lire("2027-01")[1].values()}, {None})


class RefusEtValidationTests(Base):
    """Défaut 4 : une quantité refusée n'est jamais enregistrée ; la validation Ops ne vaut que pour les quantités vues."""
    SITES = ("AAA_0001", "BBB_0002")

    def setUp(self):
        super().setUp()
        self.d, self.L = self.calculer("2026-12")

    def saisir(self, q, just="", sid="AAA_0001"):
        return self.post(f"lignes/{self.L[sid]['id']}/", quantite_l=q, justification=just)

    def etape(self):
        return next(e for e in self.lire("2026-12")[0]["etapes"] if e["etape"] == "VALIDATION_OPS")

    def valider(self):
        r = self.post("valider-ops/", mois="2026-12")
        self.assertEqual(r.status_code, 200, r.content)

    def test_refus_rien_enregistre(self):
        self.valider()
        avant = FuelCommandeLigne.objects.filter(pk=self.L["AAA_0001"]["id"]).values().get()
        etapes = FuelCommandeCycle.objects.get(mois="2026-12").etapes
        r = self.saisir(5000)
        self.assertEqual((r.status_code, [c["code"] for c in r.json()["controles"]]), (400, ["ECART_20"]))
        self.assertIn("Justification obligatoire", r.json()["detail"])
        self.assertEqual(FuelCommandeLigne.objects.filter(pk=self.L["AAA_0001"]["id"]).values().get(), avant)
        self.assertEqual(FuelCommandeCycle.objects.get(mois="2026-12").etapes, etapes)
        self.assertEqual(self.post("geler/", mois="2026-12").status_code, 200)
        self.assertIn("AAA_0001;AAA_0001;;400;", self.c.get(f"{URL}bon/?mois=2026-12").content.decode())   # la quantité validée, pas les 5 000 L

    def test_justification_donnee_enregistre(self):
        self.assertEqual(self.saisir(5000, "nouveau GE").status_code, 200)
        x = self.lire("2026-12")[1]["AAA_0001"]
        self.assertEqual((x["quantite_validee_l"], x["justification"], x["bloquant"]), (5000.0, "nouveau GE", False))
        self.assertEqual(self.etape()["statut"], "EN_COURS")

    def test_modification_apres_validation(self):
        self.valider()
        self.assertEqual(self.saisir(400).status_code, 200)              # rien ne change : la validation reste faite
        self.assertEqual(self.etape()["statut"], "FAIT")
        self.assertEqual(self.saisir(5000, "nouveau GE").status_code, 200)
        e = self.etape()
        self.assertEqual((e["statut"], e["par"]), ("A_FAIRE", "fm"))
        self.assertIn("quantité de AAA_0001 modifiée (400 L → 5000 L)", e["note"])
        r = self.post("geler/", mois="2026-12")
        self.assertEqual(r.status_code, 400)
        self.assertIn("AAA_0001 modifiée", r.json()["detail"])
        self.assertFalse(FuelCommandeCycle.objects.get(mois="2026-12").gelee)
        self.assertEqual(self.saisir(400, sid="BBB_0002").status_code, 200)   # une autre saisie n'efface pas le motif
        self.assertEqual((self.etape()["statut"], self.etape()["note"]), ("A_FAIRE", e["note"]))
        self.valider()
        self.assertEqual(self.saisir(5000, "deux nouveaux GE").status_code, 200)   # justification seule
        self.assertIn("justification de AAA_0001 modifiée", self.etape()["note"])

    def test_recalcul_apres_validation(self):
        self.valider()
        self.calculer("2026-12")
        self.assertEqual(self.etape()["statut"], "A_FAIRE")
        self.assertIn("recalculé", self.etape()["note"])
        self.assertEqual(self.post("geler/", mois="2026-12").status_code, 400)

    def test_gel_refait_les_controles(self):
        """Site ou typologie devenu bloquant depuis la validation : le gel refuse avec la même liste que la validation Ops."""
        self.valider()
        ligne = FuelCommandeLigne.objects.filter(pk=self.L["AAA_0001"]["id"])
        ligne.update(controles=[{"code": "ECART_20", "libelle": "x", "detail": "y"}])
        r = self.post("geler/", mois="2026-12")
        self.assertEqual((r.status_code, r.json()["sites"], r.json()["typologies"]), (400, ["AAA_0001"], []))
        ligne.update(controles=[])
        FuelSuiviCommandeSite.objects.create(month_year="2026-11", site_id="AAA_0001", commande_avec_marge_l=Decimal("100"), typologie_facturee="—")
        r = self.post("geler/", mois="2026-12")
        self.assertEqual((r.status_code, r.json()["sites"], r.json()["typologies"]), (400, [], ["—"]))
        self.assertFalse(FuelCommandeCycle.objects.get(mois="2026-12").gelee)
        # la validation Ops donne le même refus, et n'enregistre pas une justification partielle
        FuelCommandeLigne.objects.filter(pk=self.L["BBB_0002"]["id"]).update(controles=[{"code": "ECART_20", "libelle": "x", "detail": "y"}])
        r = self.post("valider-ops/", mois="2026-12", justifications_typologie={"—": "sites ajoutés"})
        self.assertEqual((r.status_code, r.json()["sites"], r.json()["typologies"]), (400, ["BBB_0002"], []))
        self.assertEqual(FuelCommandeCycle.objects.get(mois="2026-12").justifications_typologie, {})

    def test_parcours_complet(self):
        self.assertEqual(self.post("geler/", mois="2026-12").status_code, 400)   # pas encore validée
        self.assertEqual(self.saisir(5000, "nouveau GE").status_code, 200)
        self.valider()
        self.assertEqual(self.post("geler/", mois="2026-12").status_code, 200)
        self.assertIn("AAA_0001;AAA_0001;;5000;EYDON (camion)", self.c.get(f"{URL}bon/?mois=2026-12").content.decode())
        self.assertEqual(self.saisir(400).status_code, 409)

    def test_gel_pendant_un_calcul_en_tache_de_fond(self):
        """Bon émis pendant que le calcul lit ses sources : le calcul s'arrête sans toucher aux lignes du bon."""
        def geler(*_a):
            FuelCommandeCycle.objects.filter(mois="2026-12").update(gelee=True)
            return {}, {}, {}, {}
        avant = list(FuelCommandeLigne.objects.order_by("pk").values())
        with mock.patch.object(C, "historique_certifie", side_effect=geler), self.assertRaisesMessage(ValueError, "gelée"):
            C.calculer("2026-12", self.fm)
        self.assertEqual(list(FuelCommandeLigne.objects.order_by("pk").values()), avant)

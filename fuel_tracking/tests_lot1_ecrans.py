"""Lot 1 du 29/12/2026 (audit Fuel) : à partir de décembre 2026, le Dashboard, le menu « Statut du bilan », la colonne « Action » et le motif
d'un mois pas encore calculable lisent le moteur unique, plus l'ancien bilan. Novembre 2026 ne bouge pas. Sites et litres fictifs."""
from __future__ import annotations

import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils import timezone

from fuel_tracking import views_comparison as V
from fuel_tracking.models import FuelStockBalance
from fuel_tracking.services import certification_terrain as CT
from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import conso_comparison as C
from fuel_tracking.services import moteur_unique as MU
from fuel_tracking.services.period_utils import day_bounds
from fuel_tracking.tests_chaine_comptable import demarrage, envoyer
from fuel_tracking.tests_corrections_decembre import ticket
from fuel_tracking.tests_corrections_restantes import D, D1, D31
from fuel_tracking.tests_version5 import Base

N1, N30 = D(2026, 11, 1), D(2026, 11, 30)
J1, J31 = D(2027, 1, 1), D(2027, 1, 31)
PARC = ("PILE", "ECART", "OUVERT", "TICKET", "SANS_TARGET")


def targets(sites=PARC[:4], litres=500.0):
    """Fichier Fuel & Grid Targets fictif : même target mensuel pour chaque site."""
    return mock.patch("fuel_tracking.services.fuel_targets_calc.targets_for", return_value={
        "fichier": "T", "date_facture": "x", "sites": {s: {"methode": "KPIs par site", "target_mensuel_l": litres} for s in sites}})


class Parc(Base):
    """Théorique 620 L par site. PILE : 380 L au 31/12 (certifié). ECART : 100 L au 31/12 (à qualifier). OUVERT : pas de relevé de fin.
    TICKET : fin par un ticket validé, pas encore clôturé (non certifiable). SANS_TARGET : certifié, absent du fichier des targets."""

    def setUp(self):
        super().setUp()
        for s in PARC:
            demarrage(s, ck=1000, cm=1000)
            self.rythme[s] = 20
        for s, litres in (("PILE", 380), ("ECART", 100), ("SANS_TARGET", 380)):
            self.gardien(s, D31, litres)
        ticket("T-9", "TICKET", valide=D(2026, 12, 28), approuve=100, av=300, ap=400, statut="validated")
        self.base_ge(*PARC)
        self.au = D(2027, 1, 5)
        self.mois(au=self.au)
        for s in PARC:       # ancien bilan : 900 L partout, « prêt à certifier » ; plus aucun écran de décembre ne doit le lire
            for a, b in ((D1, D31), (N1, N30)):
                x, y = day_bounds(a, b)
                FuelStockBalance.objects.create(site_id=s, observation_start=x, observation_end=y, statut_bilan="PRET_A_CERTIFIER",
                                                niveau_certification="NON_CERTIFIE", variation_stock_l=900)
        cache.clear()


class ConsoFaceAuTarget(Parc):
    def test_meme_ecart_que_la_ligne_total(self):
        with targets():
            d = self.conso()
            page = self.get("/api/fuel-tracking/consommations/", date_debut="2026-12-01", date_fin="2026-12-31", page=1, page_size=1)
        t, total = d["kpis"]["target"], d["totaux"]["analyse_target"]["delta_l"]
        lignes = [r["analyse_target"] for r in d["rows"] if r["analyse_target"]["delta_l"] is not None]
        self.assertEqual((t["sites_comparables"], total["sites"], t["sites_sans_target"], t["motif_nd"]), (4, 4, 1, None))
        self.assertAlmostEqual(t["ecart_global_l"], -total["total"], places=2)
        self.assertAlmostEqual(t["ecart_global_l"], sum(x["estimation_mois_l"] - x["target_mois_l"] for x in lignes), places=1)
        self.assertAlmostEqual(t["ecart_global_pct"], round(t["ecart_global_l"] / 2000 * 100, 1), places=1)
        # conso déclarée de chaque site, jamais les 900 L de l'ancien bilan
        self.assertAlmostEqual(t["variation_moyenne_site_l"] * 4, sum(r["moteur"]["conso_l"] for r in d["rows"] if r["site_id"] != "SANS_TARGET"), delta=0.5)
        self.assertNotAlmostEqual(t["variation_moyenne_site_l"], 900, places=0)
        self.assertEqual(page["kpis"]["target"], t)                       # une ligne par page : même total
        self.assertEqual(len(page["rows"]), 1)

    def test_c10_sites_non_mesures_comptes_sans_verdict(self):
        with targets():
            d = self.conso()
        nd = [r["site_id"] for r in d["rows"] if r["analyse_target"].get("alerte_nd") and r["analyse_target"]["delta_l"] is not None]
        self.assertEqual(sorted(nd), ["OUVERT", "TICKET"])
        self.assertEqual(d["kpis"]["target"]["sites_non_mesures"], 2)

    def test_le_filtre_change_les_deux_de_la_meme_facon(self):
        with targets():
            d = self.conso(filtres_colonnes=json.dumps({"site_id": ["PILE", "SANS_TARGET"]}))
        self.assertEqual((d["kpis"]["target"]["sites_comparables"], d["kpis"]["target"]["ecart_global_l"]), (1, 120))      # 620 L contre 500 L
        self.assertEqual(d["totaux"]["analyse_target"]["delta_l"]["total"], -120)

    def test_aucun_site_comparable_nd_avec_son_motif(self):
        with targets(sites=()):
            t = self.conso()["kpis"]["target"]
        self.assertEqual((t["sites_comparables"], t["ecart_global_l"], t["ecart_global_pct"]), (0, None, None))
        self.assertIn("target n.d.", t["motif_nd"])
        with targets():
            t = self.conso(D1, D(2026, 12, 15))["kpis"]["target"]        # période d'analyse : pas de conso du mois
        self.assertEqual((t["sites_comparables"], t["ecart_global_l"], t["motif_nd"]), (0, None, MU.MOTIF_PAS_DE_PROJECTION))

    def test_totaux_en_panne_jamais_l_ancien_ecart(self):
        with targets(), mock.patch.object(V, "_cached_totals", return_value=(None, None)):
            t = self.conso()["kpis"]["target"]
        self.assertEqual((t["ecart_global_l"], t["motif_nd"]), (None, "totaux du tableau indisponibles"))


class StatutDuBilan(Parc):
    def controle(self, d1=D1, d2=D31, **p):
        """Compteurs = lignes obtenues en filtrant = libellé de la colonne Statut."""
        d = self.conso(d1, d2, **p)
        f = d["facettes"]
        libs = {}
        for r in d["rows"]:
            lib = r["analyse_variation"]["certification"]["libelle"]
            libs.setdefault(lib, set()).add(r["site_id"])
        self.assertEqual({f["statuts_libelles"][k]: n for k, n in f["statuts_compte"].items()}, {k: len(x) for k, x in libs.items()})
        for code in f["statuts_bilan"]:
            x = self.conso(d1, d2, statut_bilan=code, **p)
            self.assertEqual({r["site_id"] for r in x["rows"]}, libs.get(f["statuts_libelles"][code], set()), code)
            self.assertEqual((x["total"], x["facettes"]["statuts_compte"]), (f["statuts_compte"].get(code, 0), f["statuts_compte"]), code)
        return f["statuts_compte"]

    def test_mois_entier(self):
        self.assertEqual(self.controle(), {cs.CERTIFIE: 2, cs.A_QUALIFIER: 1, cs.PERIODE_OUVERTE: 1, cs.NON_CERTIFIABLE: 1})

    def test_avec_un_autre_filtre(self):
        self.assertEqual(self.controle(filtres_colonnes=json.dumps({"site_id": ["PILE", "ECART"]})), {cs.CERTIFIE: 1, cs.A_QUALIFIER: 1})
        self.assertEqual(self.controle(site="ouv"), {cs.PERIODE_OUVERTE: 1})

    def test_periode_d_analyse(self):
        self.assertEqual(set(self.controle(D1, D(2026, 12, 15))), {MU.SANS_OBJET})

    def test_une_decision_change_le_filtre_sans_attendre_le_cache(self):
        avant = self.conso()["facettes"]["statuts_compte"]
        from fuel_tracking.models import BilanTerrain
        BilanTerrain.objects.filter(site_id="ECART").update(statut=CT.NON_CERTIFIE, decision_le=timezone.now())
        apres = self.conso()["facettes"]["statuts_compte"]
        self.assertEqual((avant.get(cs.A_QUALIFIER), apres.get(cs.A_QUALIFIER)), (1, None))

    def test_une_decision_change_aussi_la_ligne_total_et_le_target(self):
        from fuel_tracking.models import BilanTerrain
        lire = lambda: self.conso(statut_bilan=cs.A_QUALIFIER)  # noqa: E731
        with targets():
            avant = lire()
            BilanTerrain.objects.filter(site_id="ECART").update(statut=CT.NON_CERTIFIE, decision_le=timezone.now())
            apres = lire()
        self.assertEqual((avant["totaux_lignes"][0]["sites"], avant["kpis"]["target"]["sites_comparables"]), (1, 1))
        self.assertEqual((apres["total"], apres["totaux_lignes"][0]["sites"], apres["kpis"]["target"]["sites_comparables"]), (0, 0, 0))
        self.assertIsNone(apres["kpis"]["target"]["ecart_global_l"])

    def test_export_csv_accepte_un_filtre_en_novembre(self):
        with mock.patch.object(timezone, "localdate", side_effect=lambda *a, **k: self.au):
            self.conso(N1, N30)
            for f in ({"zone": "Thies"}, {"site": "ecart"}, {"statut_bilan": "PRET_A_CERTIFIER"}):
                r = self.api.get("/api/fuel-tracking/consommations/export/controle_complet/", {"date_debut": "2026-11-01", "date_fin": "2026-11-30", **f})
                self.assertEqual(r.status_code, 200, f)

    def test_pagination_totaux_et_valeurs_de_colonne(self):
        p = {"date_debut": "2026-12-01", "date_fin": "2026-12-31", "statut_bilan": cs.CERTIFIE}
        a = self.get("/api/fuel-tracking/consommations/", page=1, page_size=1, **p)
        b = self.get("/api/fuel-tracking/consommations/", page=2, page_size=1, **p)
        self.assertEqual((a["total"], [r["site_id"] for r in a["rows"] + b["rows"]]), (2, ["PILE", "SANS_TARGET"]))
        self.assertEqual((a["totaux_lignes"][0]["sites"], a["kpis"]["sites"]), (2, 2))
        v = self.get("/api/fuel-tracking/consommations/valeurs/", colonne="site_id", **p)["valeurs"]
        self.assertEqual({x.get("v", x.get("valeur")) for x in v}, {"PILE", "SANS_TARGET"})

    def test_export_csv_garde_les_lignes_de_l_ecran(self):
        with mock.patch.object(timezone, "localdate", side_effect=lambda *a, **k: self.au):
            self.conso()
            r = self.api.get("/api/fuel-tracking/consommations/export/controle_complet/",
                             {"date_debut": "2026-12-01", "date_fin": "2026-12-31", "statut_bilan": cs.A_QUALIFIER})
        self.assertEqual((r.status_code, r["X-Row-Count"]), (200, "1"))
        self.assertIn("ECART", r.content.decode())


class ColonneAction(Parc):
    def test_chaque_statut_donne_son_action(self):
        a = {s: r["stock"]["action"] for s, r in self.lignes().items()}
        self.assertEqual(a, {"PILE": "Aucune action", "SANS_TARGET": "Aucune action", "TICKET": "Livraison à confirmer dans ENOC : T-9",
                             "OUVERT": "Relevé de fin à faire entre le 31/12/2026 et le 05/01/2027",
                             "ECART": "Écart à qualifier : 280 L consommés de plus que la conso théorique"})

    def test_apres_j_plus_5_le_releve_est_en_retard(self):
        self.au = D(2027, 1, 9)
        self.assertEqual(self.lignes()["OUVERT"]["stock"]["action"], "Relevé réel à faire : aucun reçu entre le 31/12/2026 et le 05/01/2027")

    def test_periode_d_analyse_sans_releve_de_fin_exige(self):
        self.assertEqual(self.lignes(D1, D(2026, 12, 15))["OUVERT"]["stock"]["action"], "Aucune action")


class UneSeuleActionLaPlusUrgente(SimpleTestCase):
    def action(self, au=D(2027, 1, 3), d2=D31, **mu):
        base = {"type": "MOIS", "conso_l": 600.0, "conso_theorique_l": 620.0, "certification": cs.CERTIFIE, "certifie": False, "mouvements": []}
        with mock.patch.object(timezone, "localdate", return_value=au):
            return MU.action({**base, **mu}, D1, d2)

    def test_ordre_d_urgence(self):
        mv = [{"ref": "R1", "jour": "2026-12-12", "nature": cs.LIVRAISON, "litres": 500, "statut": "livraison non confirmée"},
              {"ref": "R0", "jour": "2027-01-03", "nature": cs.LIVRAISON, "litres": 500, "statut": "livraison non confirmée"}]
        tout = {"conso_negative_l": -700.4, "conso_l": None, "motif": "aucun relevé réel.", "livraison_non_confirmee": True, "mouvements": mv,
                "borne_estimee": True, "certification": cs.PERIODE_OUVERTE}
        self.assertEqual(self.action(**tout), "Conso négative (−700 L) à corriger : livraison manquante dans ENOC ou relevé faux")
        tout["conso_negative_l"] = None
        self.assertEqual(self.action(**tout), "Donnée manquante : aucun relevé réel")
        self.assertEqual(self.action(**tout, mois_bloque=True), "En attente : aucun relevé réel")
        tout["conso_l"] = 600.0
        self.assertEqual(self.action(**tout), "Livraison à confirmer dans ENOC : R1")          # R0 : hors de la période
        tout["livraison_non_confirmee"] = False
        self.assertEqual(self.action(**tout), "Relevé de fin à faire entre le 31/12/2026 et le 05/01/2027")

    def test_site_non_certifie_a_toujours_une_action(self):
        mv = [{"ref": "R0", "jour": "2027-01-03", "nature": cs.LIVRAISON, "litres": 500, "statut": "livraison non confirmée"}]
        self.assertEqual(self.action(certification=cs.NON_CERTIFIABLE, non_certifiable="livraison non confirmée", mouvements=mv), "Livraison à confirmer dans ENOC : R0")
        self.assertEqual(self.action(certification=cs.NON_CALCULABLE, motif="conso théorique non calculable : trop de jours sans heures de marche"),
                         "Donnée manquante : conso théorique non calculable : trop de jours sans heures de marche")
        nf = {"non_fiable": True, "motif": "temps de marche non fiable : 0 h lue (FMS), alors que la cuve a baissé de 620 L"}
        self.assertEqual(self.action(certification=cs.A_QUALIFIER, ecart_l=620.0, theorique_detail=nf),
                         "Temps de marche à vérifier : 0 h lue (FMS), alors que la cuve a baissé de 620 L")
        for st in (cs.NON_CERTIFIABLE, cs.NON_CALCULABLE, cs.A_QUALIFIER, cs.PERIODE_OUVERTE, cs.A_VALIDER_RESERVE, CT.A_RECERTIFIER, CT.NON_CERTIFIE):
            self.assertNotEqual(self.action(certification=st, non_certifiable="livraison non confirmée" if st == cs.NON_CERTIFIABLE else None), "Aucune action", st)

    def test_autres_statuts(self):
        self.assertTrue(self.action(certification=cs.A_VALIDER_RESERVE).startswith("Réserve à valider"))
        self.assertTrue(self.action(certification=CT.A_RECERTIFIER).startswith("Bilan à recertifier"))
        self.assertTrue(self.action(certification=CT.NON_CERTIFIE).startswith("Bilan refusé ou contesté"))
        self.assertEqual(self.action(certification=cs.NON_CALCULABLE, conso_theorique_l=None, motif="heures de marche absentes"),
                         "Donnée manquante : heures de marche absentes")
        bt = {"debut": "2026-11-05", "fin": "2026-12-31", "ecart_l": 80.0, "seuil_l": 56.0}
        self.assertEqual(self.action(certification=cs.A_QUALIFIER, ecart_l=-20.0, bilan_terrain=bt),
                         "Écart de 80 L à qualifier sur le bilan terrain du 05/11/2026 au 31/12/2026")
        self.assertIn("à qualifier sur le bilan terrain", self.action(certification=cs.A_QUALIFIER, ecart_l=None, borne_estimee=True, bilan_terrain=bt))
        an = {"type": "ANALYSE", "certification": None, "mesurable": True}
        self.assertEqual(self.action(**an, ecart_l=-90.0), "Écart à vérifier : 90 L consommés de moins que la conso théorique")
        self.assertEqual(self.action(**an, ecart_l=30.0), "Aucune action")
        self.assertEqual(self.action(**an, releve_a_faire=True, cuve_vide=True), "Relevé à faire : cuve vide probable")


class JanvierAvantLEnvoiDeDecembre(Parc):
    MOTIF = "le mois précédent (2026-12) n'est pas encore envoyé à la Finance"

    def setUp(self):
        super().setUp()
        self.au = D(2027, 2, 2)

    def test_vrai_motif_et_dans_la_chaine(self):
        self.base_ge(*PARC, "NOUVEAU")                 # NOUVEAU : dans la Base GE, absent de la clôture de novembre
        cache.clear()
        d = self.conso(J1, J31)
        r = {x["site_id"]: x for x in d["rows"]}
        for s in PARC:
            self.assertEqual((r[s]["moteur"]["motif"], r[s]["moteur"]["hors_chaine"], r[s]["moteur"]["conso_l"]), (self.MOTIF, False, None), s)
            self.assertEqual(r[s]["stock"]["action"], f"En attente : {self.MOTIF}")
        self.assertIn("absent de la clôture de novembre (import S5)", r["NOUVEAU"]["moteur"]["motif"])
        self.assertTrue(r["NOUVEAU"]["moteur"]["hors_chaine"])
        p = d["vue_ensemble"]["perimetre"]
        self.assertEqual((p["sites"], p["calcules"], p["exclus"][0]["motif"], p["exclus"][0]["sites"], p["hors_chaine"]["sites"]), (5, 0, self.MOTIF, 5, 1))
        self.assertIsNone(d["kpis"]["target"]["ecart_global_l"])

    def test_decembre_et_janvier_ensemble(self):
        r = self.lignes(D1, J31)["PILE"]
        self.assertEqual((r["moteur"]["motif"], r["moteur"]["hors_chaine"]), (self.MOTIF, False))
        self.assertEqual(r["stock_initial_sources"]["retenue_l"], 1000)          # stock figé au 1er décembre : connu
        self.assertIsNone(r["stock_final_sources"]["retenue_l"])                 # celui du 31/12 n'est pas le stock du 31/01

    def test_une_fois_decembre_envoye(self):
        self.lignes()
        envoyer("2026-12", get_user_model().objects.get(username="ad"), D(2027, 1, 6))
        cache.clear()
        with mock.patch.object(timezone, "localdate", side_effect=lambda *a, **k: self.au):
            v = MU.calcul(J1, J31)["sites"]["PILE"]
        self.assertNotEqual(v["motif"], self.MOTIF)
        self.assertIsNotNone(v["debut"]["stock_l"])


class NovembreNeBougePas(Parc):
    def test_reponse_de_l_api_identique_au_calcul_d_avant(self):
        """Novembre : target, facettes, compteurs, indicateurs et action sortent tels quels de l'ancien calcul (`C.build`), sans champ ajouté, et
        aucune des fonctions de ce lot n'est appelée."""
        with targets():
            d = self.conso(N1, N30)
            avant = json.loads(json.dumps(C.build(N1, N30, {}), default=str))
            f = self.conso(N1, N30, statut_bilan="PRET_A_CERTIFIER")
            vide = self.conso(N1, N30, statut_bilan=cs.PERIODE_OUVERTE)
            cache.clear()
            interdit = AssertionError("calcul de décembre appelé pour novembre")
            with mock.patch.multiple(MU, action=mock.Mock(side_effect=interdit), kpis_target=mock.Mock(side_effect=interdit),
                                     statuts_bilan=mock.Mock(side_effect=interdit), _mois_bloque=mock.Mock(side_effect=interdit)):
                self.assertEqual(self.conso(N1, N30), d)
        for bloc in ("kpis", "facettes"):
            self.assertEqual(d[bloc], avant[bloc], bloc)
        lu = lambda x: {r["site_id"]: [r["stock"][k] for k in ("action", "statut", "variation_l", "motif")] for r in x["rows"]}  # noqa: E731
        self.assertEqual(lu(d), lu(avant))
        self.assertEqual((d["facettes"]["statuts_bilan"], "statuts_libelles" in d["facettes"], "motif_nd" in d["kpis"]["target"]),
                         (list(C.STATUTS_BILAN), False, False))
        self.assertTrue(all("moteur" not in r for r in d["rows"]))
        self.assertNotIn("_kpis_target", d["kpis_closing"]["kpis"])
        self.assertEqual((f["total"], vide["total"]), (d["facettes"]["statuts_compte"].get("PRET_A_CERTIFIER", 0), 0))

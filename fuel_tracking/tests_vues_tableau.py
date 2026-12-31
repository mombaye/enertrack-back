"""F11 (note de l'Energy Desk du 31/12/2026) : vues enregistrées du tableau « Sites à traiter ». Données fictives."""
from __future__ import annotations

import json

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient

from fuel_tracking.models import VueTableauFuel
from fuel_tracking.services import conso_column_filters as CF
from fuel_tracking.services import vues_tableau as VT
from fuel_tracking.tests_chaine_comptable import demarrage
from fuel_tracking.tests_corrections_decembre import ticket
from fuel_tracking.tests_corrections_restantes import D
from fuel_tracking.tests_version6 import AU, Base

URL = "/api/fuel-tracking/consommations/vues/"


class Reglages(SimpleTestCase):
    def test_seuls_les_reglages_connus_sont_gardes(self):
        r = VT.nettoyer({"filtres_colonnes": {"site_id": ["A", 3], "inconnue.x": ["1"], "fin_periode.etat": "Fermée"}, "tri_colonne": "x.y:asc", "blocs_replies": ["target", "autre", "inventaire"],
                         "final_detaille": True, "zone": " Kolda ", "site": "", "statut_bilan": None, "seuil": "50_5"})
        self.assertEqual(r, {"filtres_colonnes": {"site_id": ["A", "3"]}, "blocs_replies": ["inventaire", "target"], "final_detaille": True, "zone": "Kolda"})
        repartition = {"type_ge": "GEP30", "fabricant_ge": "FG Wilson", "typologie": "Outdoor", "typologie_energie": "Grid + GE"}      # posés par un clic dans « Répartition »
        self.assertEqual(VT.nettoyer(repartition), repartition)
        self.assertEqual(VT.nettoyer({}), {})
        for x in (None, [], "x", {"site": "x" * (VT.MAX_OCTETS + 1)}):
            with self.assertRaises(VT.VueRefusee):
                VT.nettoyer(x)

    def test_les_vues_pretes_ne_citent_que_des_colonnes_et_des_blocs_connus(self):
        for v in VT.pretes():
            self.assertEqual(VT.nettoyer(v["etat"]), v["etat"], v["nom"])
            self.assertTrue(set(v["etat"]["filtres_colonnes"]) <= set(CF.FILTER_KEYS))


class VuesParUtilisateur(TestCase):
    def client_de(self, nom):
        c = APIClient()
        c.force_authenticate(get_user_model().objects.create_user(username=nom, email=f"{nom}@ex.sn", password="x", role="analyst"))
        return c

    def test_chacun_ses_vues(self):
        a, b = self.client_de("a"), self.client_de("b")
        r = a.post(URL, {"nom": "  Ma   zone ", "etat": {"zone": "Kolda", "tri_colonne": "site_id:desc"}}, format="json")
        self.assertEqual((r.status_code, r.json()["nom"], r.json()["etat"]), (201, "Ma zone", {"zone": "Kolda", "tri_colonne": "site_id:desc"}))
        self.assertEqual([v["nom"] for v in a.get(URL).json()["personnelles"]], ["Ma zone"])
        self.assertEqual((len(b.get(URL).json()["pretes"]), b.get(URL).json()["personnelles"]), (4, []))
        self.assertEqual(b.delete(f"{URL}{r.json()['id']}/").status_code, 404)                       # la vue d'un autre
        self.assertEqual(b.post(URL, {"nom": "Ma zone", "etat": {}}, format="json").status_code, 201)      # même nom, autre personne
        x = a.post(URL, {"nom": "ma zone", "etat": {"zone": "Thiès"}}, format="json")                # même nom : remplacée, pas doublée
        self.assertEqual((x.status_code, x.json()["id"], x.json()["etat"]), (200, r.json()["id"], {"zone": "Thiès"}))
        self.assertEqual((a.delete(f"{URL}{r.json()['id']}/").status_code, a.get(URL).json()["personnelles"], VueTableauFuel.objects.count()), (204, [], 1))

    def test_refus_expliques(self):
        a = self.client_de("a")
        for corps, mot in (({"nom": " ", "etat": {}}, "nom"), ({"nom": "x" * 81, "etat": {}}, "80"), ({"nom": "à qualifier", "etat": {}}, "prête"), ({"nom": "V"}, "illisibles")):
            r = a.post(URL, corps, format="json")
            self.assertEqual(r.status_code, 400, corps)
            self.assertIn(mot, r.json()["detail"])
        VueTableauFuel.objects.bulk_create(VueTableauFuel(utilisateur=get_user_model().objects.get(username="a"), nom=f"V{i}") for i in range(VT.MAX_VUES))
        self.assertIn("supprimez-en une", a.post(URL, {"nom": "De trop", "etat": {}}, format="json").json()["detail"])
        self.assertEqual(a.post(URL, {"nom": "V3", "etat": {}}, format="json").status_code, 200)      # remplacer reste possible
        self.assertIn(APIClient().get(URL).status_code, (401, 403))


class VuesPretes(Base):
    def test_chaque_vue_prete_garde_les_bons_sites(self):
        for s, ck in (("VIEUX", 600), ("JEUNE", 600), ("PETIT", 900), ("GRAND", 900)):
            demarrage(s, ck=ck, cm=ck)
        demarrage("REFUS", ck=600, cm=600)
        self.gardien("JEUNE", D(2026, 12, 5), 500)                       # relevé trop tôt : pas « aucun relevé depuis le départ »
        self.gardien("PETIT", D(2026, 12, 20), 380)
        self.gardien("GRAND", D(2026, 12, 20), 100)
        ticket("NIV", "REFUS", reel_le=D(2026, 12, 20), reel=200, approuve=200, av=200, ap=200)      # niveaux identiques à la quantité : refusé comme relevé
        self.base_ge("VIEUX", "JEUNE", "PETIT", "GRAND", "REFUS")
        self.mois(au=AU)
        cache.clear()
        tous = self.lignes()
        vues = {}
        for v in VT.pretes():
            e = v["etat"]
            vues[v["cle"]] = [r["site_id"] for r in self.conso(filtres_colonnes=json.dumps(e["filtres_colonnes"]), **({"tri_colonne": e["tri_colonne"]} if e.get("tri_colonne") else {}))["rows"]]
        self.assertIn("VIEUX", vues["prioritaires"])
        self.assertFalse({"JEUNE", "PETIT", "GRAND"} & set(vues["prioritaires"]), vues)
        jours = [tous[s]["fin_periode"]["jours"] for s in vues["prioritaires"]]
        self.assertEqual(jours, sorted(jours, reverse=True))
        self.assertEqual(set(vues["a_qualifier"]), {s for s, r in tous.items() if r["analyse_variation"]["certification"]["libelle"] == "À qualifier"})
        self.assertTrue({"PETIT", "GRAND"} & set(vues["a_qualifier"]), {s: r["analyse_variation"]["certification"]["libelle"] for s, r in tous.items()})
        deltas = [tous[s]["analyse_variation"]["delta_mesure_l"] for s in vues["a_qualifier"]]
        self.assertEqual(deltas, sorted(deltas, reverse=True))
        self.assertEqual(vues["tickets"], [s for s in sorted(tous) if tous[s]["tickets_refuses"].get("nb")], {s: r["tickets_refuses"] for s, r in tous.items()})
        self.assertEqual(vues["tickets"], ["REFUS"])
        self.assertEqual(set(vues["incoherences"]), {s for s, r in tous.items() if r["incoherences"]["codes"]})

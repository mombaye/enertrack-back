"""Lot R7 (addendum PO-1, 17/12/2026) : rôle Fuel séparé et matrice des droits, contrôlée côté serveur."""
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from core.models import Site
from fuel_tracking import droits_fuel as D

STATUT = "/api/fuel-tracking/referentiel-ge/sites/DKR_0001/statut/"
CORPS = {"statut_ge": "SANS_GE", "motif": "vérifié sur site"}


class DroitsFuelTests(TestCase):
    def setUp(self):
        cache.clear()
        Site.objects.create(site_id="DKR_0001", name="Dakar 1")
        U = get_user_model()
        self.admin = U.objects.create_user("adm", "adm@x.sn", "p", role="admin")
        self.analyste = U.objects.create_user("ana", "ana@x.sn", "p", role="analyst")
        self.fm = U.objects.create_user("fm", "fm@x.sn", "p", role="analyst", role_fuel=D.FUEL_MANAGER)
        self.support = U.objects.create_user("sup", "sup@x.sn", "p", role="manager", role_fuel=D.SUPPORT_REGIONAL)

    def _post(self, user, url=STATUT, data=CORPS):
        c = APIClient()
        c.force_authenticate(user)
        return c.post(url, data, format="json")

    def test_transition_ancienne_regle_tant_qu_aucun_energy_desk_local(self):
        self.assertFalse(D.mode_strict())
        self.assertEqual(self._post(self.admin).status_code, 200)       # admin / manager valident comme avant
        self.assertEqual(self._post(self.analyste).status_code, 403)
        self.assertEqual(self._post(self.fm).status_code, 403)          # rôle plateforme analyste : pas encore de droit

    def test_matrice_stricte_des_qu_un_energy_desk_local_existe(self):
        edl = get_user_model().objects.create_user("edl", "edl@x.sn", "p", role="analyst", role_fuel=D.ENERGY_DESK_LOCAL)
        self.assertTrue(D.mode_strict())                                 # cache vidé par le signal de création
        self.assertEqual(self._post(self.admin).status_code, 200)       # l'admin garde tous les droits (décision 17/12)
        r = self._post(self.support)
        self.assertEqual(r.status_code, 403)                            # support régional : aucune écriture
        self.assertIn("lot R7", r.json()["detail"])
        self.assertEqual(self._post(self.fm).status_code, 403)          # référentiel : Energy Desk local seul
        self.assertEqual(self._post(edl).status_code, 200)
        self.assertTrue(D.peut(self.fm, D.IMPORTER) and D.peut(self.fm, D.VALIDER_QUANTITE))
        self.assertFalse(D.peut(self.fm, D.CERTIFIER) or D.peut(self.fm, D.VALIDER_CPH))
        edl.is_active = False
        edl.save()
        self.assertFalse(D.mode_strict())                                # plus aucun valideur actif : retour à la transition

    def test_droits_renvoyes_au_front(self):
        get_user_model().objects.create_user("edl", "edl@x.sn", "p", role_fuel=D.ENERGY_DESK_LOCAL)
        c = APIClient()
        c.force_authenticate(self.fm)
        d = c.get("/api/fuel-tracking/droits/").json()
        self.assertEqual((d["role_fuel"], d["mode"]), ("FUEL_MANAGER", "strict"))
        self.assertEqual(d["actions"], {"importer": True, "certifier": False, "valider_quantite": True, "valider_cph": False,
                                        "corriger_referentiel": False, "envoyer_demande": True})
        c.force_authenticate(self.admin)
        self.assertTrue(all(c.get("/api/fuel-tracking/droits/").json()["actions"].values()))   # admin : tout

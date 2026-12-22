"""
Vue « Suivi refueling » : corrections de suivi d'un ticket ENOC (22/12/2026, AFFICHAGE SEULEMENT).
La copie ENOC n'est jamais modifiée, aucun calcul ne lit les corrections, chaque changement est tracé avec son motif.
"""
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from fuel_tracking.models import FuelEnocCorrection, FuelRegistryCorrection
from fuel_tracking.services import stock_enoc as E
from fuel_tracking.tests_enoc_qualification import EnocBase

URL = "/api/fuel-tracking/stock/enoc/mouvements/"


class EnocCorrectionSuiviTests(EnocBase):
    def setUp(self):
        super().setUp()
        U = get_user_model()
        self.admin = U.objects.create_user("adm", "adm@x.sn", "p", role="admin")
        self.analyst = U.objects.create_user("ana", "ana@x.sn", "p", role="analyst")
        self.client = APIClient()
        self.carte = self.q(self.mk("TC-90"))
        self.ponction = self.q(self.mk("PO-90", typ="PONCTION"))

    def corriger(self, q, champ, valeur, motif="Jauge relue sur la photo"):
        return self.client.post(f"{URL}{q.pk}/corriger/", {"champ": champ, "valeur": valeur, "motif": motif}, format="json")

    def test_reserve_aux_valideurs(self):
        self.client.force_authenticate(self.analyst)
        self.assertEqual(self.corriger(self.carte, "niveau_apres_cm", "75").status_code, 403)
        self.assertFalse(FuelEnocCorrection.objects.exists())

    def test_correction_affichee_trace_et_copie_enoc_intacte(self):
        self.client.force_authenticate(self.admin)
        avant_enoc = self.carte.tank_level_after_cm
        r = self.corriger(self.carte, "niveau_apres_cm", "75,5")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["corrections"], {"niveau_apres_cm": 75.5})
        self.assertEqual(r.json()["niveau_apres_cm"], float(avant_enoc))  # la valeur ENOC reste servie à côté
        self.assertEqual(r.json()["corrige_par"], "adm")
        self.carte.refresh_from_db()
        self.assertEqual(self.carte.tank_level_after_cm, avant_enoc)
        audit = FuelRegistryCorrection.objects.get(entity="ENOC_MOVEMENT", entity_id=self.carte.pk, field="suivi:niveau_apres_cm")
        self.assertEqual((audit.action, audit.new_value, audit.reason), ("CORRECT", "75.5", "Jauge relue sur la photo"))
        self.assertEqual(float(audit.old_value), float(avant_enoc))
        liste = self.client.get(URL).json()["data"]
        self.assertEqual(next(x for x in liste if x["id"] == self.carte.pk)["corrections"], {"niveau_apres_cm": 75.5})
        self.assertEqual(next(x for x in liste if x["id"] == self.ponction.pk)["corrections"], {})

    def test_valeur_vide_revient_a_enoc(self):
        self.client.force_authenticate(self.admin)
        self.corriger(self.carte, "ticket_fms", "6271131")
        r = self.corriger(self.carte, "ticket_fms", "", motif="Erreur de ticket")
        self.assertEqual(r.json()["corrections"], {})
        self.assertIsNone(r.json()["corrige_par"])

    def test_controles_de_saisie(self):
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.corriger(self.carte, "niveau_apres_cm", "75", motif=" ").status_code, 400)
        self.assertEqual(self.corriger(self.carte, "niveau_apres_cm", "abc").status_code, 400)
        self.assertEqual(self.corriger(self.carte, "quantite_reelle_l", "-20").status_code, 400)
        self.assertEqual(self.corriger(self.carte, "site_id", "DKR_0002").status_code, 400)          # champ ENOC non corrigeable
        self.assertEqual(self.corriger(self.carte, "quantite_approuvee_l", "100").status_code, 400)
        self.assertEqual(self.corriger(self.carte, "site_source", "DKR_0002").status_code, 400)     # réservé aux Ponctions
        r = self.corriger(self.ponction, "site_source", "dkr_0002")
        self.assertEqual(r.json()["corrections"], {"site_source": "DKR_0002"})

    def test_aucun_calcul_ne_lit_la_correction(self):
        self.client.force_authenticate(self.admin)
        E.sync_enoc_to_registry()
        from fuel_tracking.models import FuelMovement
        avant = list(FuelMovement.objects.order_by("pk").values_list("quantity_l", flat=True))
        self.corriger(self.carte, "quantite_reelle_l", "999")
        E.sync_enoc_to_registry()
        self.assertEqual(list(FuelMovement.objects.order_by("pk").values_list("quantity_l", flat=True)), avant)

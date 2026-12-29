"""Lot 1 des corrections de l'audit du 29/12/2026, points trouvés à la relecture : commande calculée avant la prise en compte de la
clôture, reprise du calcul de la nuit quand une source est muette, état des relances."""
from datetime import date
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from fuel_tracking import tasks
from fuel_tracking.models import DemarrageChaineStock as Dem
from fuel_tracking.models import FuelCommandeCycle
from fuel_tracking.services import chaine_comptable as CC
from fuel_tracking.tests_lot1_commande import CLOTURE_NOV, Base


class CommandeAvantClotureTests(Base):
    SITES = ("CLO",)

    def test_validation_et_gel_refuses_tant_que_le_besoin_n_est_pas_recalcule(self):
        d, _ = self.calculer("2027-01")                                  # avant l'import de la clôture : novembre « test »
        self.assertIsNone(d["recalcul_requis"])
        self.assertIsNone(d["cloture_reference"])
        Dem.objects.create(site_id="CLO", mois_cloture="2026-11", date_releve=date(2026, 11, 30), stock_releve_l=500, stock_fige_l=500, conso_finance_l=600)
        with mock.patch("django.utils.timezone.localdate", return_value=date(2026, 12, 29)):
            d, _ = self.lire("2027-01")
            self.assertIn(CLOTURE_NOV, d["recalcul_requis"])
            r = self.post("valider-ops/", mois="2027-01", justifications_typologie={"n.d.": "ok", "Non renseignée": "ok"})
            self.assertEqual(r.status_code, 400)
            self.assertIn("relancer le calcul", r.json()["detail"])
            FuelCommandeCycle.objects.filter(mois="2027-01").update(etapes={"VALIDATION_OPS": {"statut": "FAIT"}})
            self.assertEqual(self.post("geler/", mois="2027-01").status_code, 400)      # validée avant la mise en ligne : bloquée aussi
        self.assertFalse(FuelCommandeCycle.objects.get(mois="2027-01").gelee)
        d, _ = self.calculer("2027-01")
        self.assertIsNone(d["recalcul_requis"])
        self.assertEqual(d["cloture_reference"], CLOTURE_NOV)

    def test_autre_mois_de_reference_non_concerne(self):
        d, _ = self.calculer("2026-12")
        Dem.objects.create(site_id="CLO", mois_cloture="2026-11", date_releve=date(2026, 11, 30), stock_releve_l=500, stock_fige_l=500, conso_finance_l=600)
        with mock.patch("django.utils.timezone.localdate", return_value=date(2026, 12, 29)):
            self.assertIsNone(self.lire("2026-12")[0]["recalcul_requis"])       # décembre se réfère à octobre


class RepriseCalculNuitTests(TestCase):
    def setUp(self):
        cache.clear()

    def lancer(self, reprise=0, **calcul):
        with mock.patch.object(CC, "mois_ouvert", return_value="2026-12"), mock.patch.object(CC, "calculer_mois", **calcul), \
                mock.patch.object(tasks.chaine_comptable_quotidienne, "apply_async") as suite:
            return tasks.chaine_comptable_quotidienne.apply(kwargs={"reprise": reprise}).get(), suite

    def test_source_muette_repris_une_heure_plus_tard(self):
        r, suite = self.lancer(side_effect=CC.SourcesNonLues(["Relevés de gardien ENOC non lus"]))
        self.assertEqual((r["statut"], r["reprise_dans_s"]), ("indisponible", 3600))
        suite.assert_called_once_with(kwargs={"reprise": 1}, countdown=3600)

    def test_reprises_limitees_et_calcul_reussi_sans_reprise(self):
        _r, suite = self.lancer(reprise=tasks.REPRISES, side_effect=CC.SourcesNonLues(["Relevés de gardien ENOC non lus"]))
        suite.assert_not_called()
        r, suite = self.lancer(return_value={"sites": 3, "bloquant": False, "sources_non_lues": []})
        self.assertEqual(r["statut"], "ok")
        suite.assert_not_called()

    def test_mois_non_calculable_n_est_pas_une_panne(self):
        _r, suite = self.lancer(side_effect=CC.ChaineIndisponible("le mois précédent n'est pas encore envoyé à la Finance"))
        suite.assert_not_called()


class EtatRelancesApiTests(TestCase):
    def test_etat_sans_recalculer_les_listes(self):
        Dem.objects.create(site_id="S1", mois_cloture="2026-11", date_releve=date(2026, 11, 30), stock_releve_l=500, stock_fige_l=500)
        c = APIClient()
        c.force_authenticate(get_user_model().objects.create_user("u", "u@x.sn", "p", role="admin"))
        with mock.patch("fuel_tracking.services.relances_periodes_ouvertes.liste_j_moins_3") as liste:
            r = c.get("/api/fuel-tracking/chaine-comptable/relances/?mois=2026-12&etat=1")
        self.assertEqual(r.status_code, 200)
        self.assertEqual([e["etape"] for e in r.json()["etapes"]], ["j-3", "j+5"])
        liste.assert_not_called()

"""Lot R4 § 4.3 : plafond cartes sans site affiché à part, totaux Dashboard = Commandes avec CHECK = 0."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from fuel_tracking.models import FuelCommandeSynthese, FuelSuiviCommandeSite
from fuel_tracking.services.commande_totaux import totaux


def ligne(label, total, is_total=False):
    return {"label": label, "total_l": total, "is_total_row": is_total}


class TotauxTests(TestCase):
    def test_boucle_avec_cartes_et_rattrapage(self):
        cat = [ligne("Batch 1", 100000), ligne("Batch 2", 29700), ligne("TOTAL SITES", 129700, True),
               ligne("Plafond cartes TOTAL", 45500), ligne("Rattrapage", 2500), ligne("TOTAL COMMANDE", 177700, True)]
        t = totaux(cat, 129700.0, 120)
        self.assertEqual((t["statut"], t["check_l"], t["sans_site_l"], t["ecart_total_sites_l"]), ("BOUCLE", 0, 48000, 0))
        self.assertIn("plafond cartes", t["sans_site"][0]["motif"])

    def test_non_boucle_dit_l_ecart(self):
        t = totaux([ligne("Plafond cartes", 45500), ligne("TOTAL COMMANDE", 177700, True)], 129000.0, 120)
        self.assertEqual((t["statut"], t["check_l"]), ("NON_BOUCLE", 3200))

    def test_sans_total_non_calculable(self):
        t = totaux([ligne("Batch 1", 100)], 100.0, 1)
        self.assertEqual((t["statut"], t["check_l"], t["total_fichier_l"]), ("NON_CALCULABLE", None, None))


class VueTests(TestCase):
    def test_bloc_dans_l_api(self):
        z = dict(nb_sites=0, commande_normale_l=0, commande_hivernale_l=0, nb_sites_prev=0, commande_normale_prev_l=0,
                 commande_hivernale_prev_l=0, total_prev_l=0, ecart_sites=0, ecart_qte_l=0)
        for i, (lab, tot, is_t) in enumerate([("Plafond cartes TOTAL", 45500, False), ("TOTAL COMMANDE", 46200, True)]):
            FuelCommandeSynthese.objects.create(month_year="2026-08", group_type="CATEGORIE", order_index=i, label=lab,
                                                is_total_row=is_t, total_l=tot, **z)
        FuelSuiviCommandeSite.objects.create(month_year="2026-08", site_id="ADA_0001", commande_avec_marge_l=700, load_commande=0, conso_moy_jour_l=0, commande_sans_marge_l=0, estimation_stock_final_l=0)
        u = get_user_model().objects.create_user("t_tot", "t@x.sn", "x", role="admin")
        c = APIClient(); c.force_authenticate(u)
        t = c.get("/api/fuel-tracking/commandes/?month=2026-08").json()["totaux"]
        self.assertEqual((t["statut"], t["sites_l"], t["sans_site_l"], t["total_fichier_l"]), ("BOUCLE", 700, 45500, 46200))

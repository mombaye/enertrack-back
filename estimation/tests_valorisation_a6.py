"""A6 de la note grid du 22/12/2026 : composantes du montant estimé et règle cos φ (réponses B4 et B5 proposées le 28/12)."""
from datetime import date
from decimal import Decimal as D

from billing.models import GridParameter
from estimation.tasks import _compute_montant_from_conso, cosphi_estimation
from estimation.tests import Base
from billing import senelec_engine as eng

MOIS = [(date(2026, 3, 1), date(2026, 3, 31)), (date(2026, 4, 1), date(2026, 4, 30)), (date(2026, 5, 1), date(2026, 5, 31))]


class CosphiTests(Base):
    def factures(self, *cosphis):
        for (d1, d2), c in zip(MOIS, cosphis):
            self.facture("PGP", d1=d1, d2=d2, puissance_souscrite=D("17"), valeur_cosinus_phi=D(c) if c else None)

    def regle(self):
        return cosphi_estimation(self.site, date(2026, 7, 1), eng.get_params(date(2026, 7, 1)))

    def test_bonus_sur_les_trois_factures_repris(self):
        self.factures("0.99", "0.98", "1.00")        # −3,00 ; −2,25 ; −3,75
        r = self.regle()
        self.assertEqual((r["source"], r["taux"]), ("BONUS", D("-3.0000")))

    def test_bonus_moyen_sans_bonus_partout_non_repris(self):
        self.factures("0.99", "0.99", "0.90")        # −3 ; −3 ; 0 → moyenne −2, mais pas un bonus sur chaque facture
        r = self.regle()
        self.assertEqual((r["source"], r["taux"]), ("BONUS_NON_RETENU", None))

    def test_moins_de_trois_factures_pas_de_bonus(self):
        self.factures("0.99", "0.99")
        self.assertEqual(self.regle()["source"], "BONUS_NON_RETENU")

    def test_malus_toujours_repris(self):
        self.factures("0.75", "0.90")                # 5 ; 0 → malus 2,5 %
        r = self.regle()
        self.assertEqual((r["source"], r["taux"]), ("MALUS", D("2.5000")))

    def test_non_mesure(self):
        self.factures(None, None, None)
        self.assertEqual(self.regle(), {"taux": None, "source": "NON_MESURE", "taux_factures": []})

    def test_regles_moyenne_et_aucune_par_parametre_date(self):
        self.factures("0.99", "0.99", "0.90")
        GridParameter.objects.create(cle="COSPHI_ESTIMATION_REGLE", valeur="MOYENNE", date_debut=date(2026, 6, 1))
        self.assertEqual((self.regle()["source"], self.regle()["taux"]), ("BONUS", D("-2.0000")))
        GridParameter.objects.create(cle="COSPHI_ESTIMATION_REGLE", valeur="AUCUNE", date_debut=date(2026, 6, 15))
        self.assertEqual(self.regle()["source"], "REGLE_AUCUNE")

    def test_montant_avec_bonus_et_somme_des_postes(self):
        self.factures("0.99", "0.98", "1.00")
        r = _compute_montant_from_conso(self.site, D("1000"), 31, date(2026, 7, 1))
        energie, prime = 830 * 140.74 + 170 * 232.23, 2868 * 17 * 31 / 30
        self.assertAlmostEqual(float(r["montant_cosphi"]), (energie + prime) * -0.03, delta=0.01)
        self.assertAlmostEqual(float(r["montant_tco"]), (energie + prime) * 0.97 * 0.025, delta=0.01)
        somme = sum(float(r[k]) for k in ("montant_nrj", "montant_abonnement", "montant_cosphi", "montant_redevance", "montant_tco"))
        self.assertAlmostEqual(somme, float(r["montant_estime"]), delta=0.01)

    def test_bt_sans_cosphi(self):
        self.facture("PMP")
        r = _compute_montant_from_conso(self.site, D("500"), 30, date(2026, 7, 1))
        self.assertEqual((r["cosphi_source"], r["montant_cosphi"]), ("SANS_OBJET_BT", 0))

    def test_certification_inchangee(self):
        """Le taux imposé ne sert qu'à l'estimation : une facture recalculée garde son cos φ propre."""
        q = eng.Quantites(police="PGP", nb_jours=30, conso_k1=D("100"), cosphi=D("0.99"), ps=D("10"))
        t = eng.charger_tarif("PGP", date(2026, 7, 1))
        r = eng.calculer_htva(q, t, eng.get_params(date(2026, 7, 1)))
        self.assertAlmostEqual(float(r.montant_cosphi), float(r.montant_nrj) * -0.03, places=2)


class ControleValorisationTests(Base):
    def test_moteur_retrouve_la_facture(self):
        from io import StringIO

        from django.core.management import call_command

        from billing.models import SonatelInvoice
        from estimation.services import valorisation as V

        self.facture("PGP", d1=date(2026, 7, 1), d2=date(2026, 7, 30), k=(830, 170), puissance_souscrite=D("17"))
        inv = SonatelInvoice.objects.get()
        from certification.services.billing_check import compute_detail

        juste = compute_detail(inv).htva
        inv.montant_hors_tva = juste
        inv.save()
        self.facture("PGP", n="F2", d1=date(2026, 7, 2), d2=date(2026, 7, 31), k=(830, 170), puissance_souscrite=D("17"),
                     montant_hors_tva=juste * D("1.10"))          # facture 10 % plus chère que la grille
        r = V.controler("2026-07")
        self.assertEqual((r["total"]["calculees"], r["total"]["pct_dans_seuil"]), (2, 50.0))
        self.assertFalse(r["accepte"])
        self.assertEqual(r["lignes"][0]["facture"], "F2")
        self.assertTrue(V.excel(r).startswith(b"PK"))
        out = StringIO()
        with self.assertRaises(SystemExit):
            call_command("controle_valorisation_grid", "--mois", "2026-07", stdout=out)
        self.assertIn("NON ACCEPTÉ", out.getvalue())

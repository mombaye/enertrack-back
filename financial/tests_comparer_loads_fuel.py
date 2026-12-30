import io
from datetime import date
from decimal import Decimal

from django.core.management import CommandError, call_command
from django.test import TestCase

from financial.models import SiteMonthlyLoad
from financial.services.loads import palier
from financial.tests_loads_factures import facture, mesurer


class ComparerLoadsFuelTests(TestCase):
    def setUp(self):
        from core.models import Site
        from financial.models import FinancialFeeRule

        for w, r in ((2000, 200000), (2500, 250000), (3000, 300000)):
            FinancialFeeRule.objects.create(typology="A_Ax_GG", configuration="OUTDOOR", load_w=w, redevance=r, cible_kwh=w)
        s = [Site.objects.create(site_id=f"DKR_000{i}", name="x", zone="DKR", billing_typology="A_Ax_GG", site_type="OUTDOOR",
                                 invoice_payment="Aktivco", grid_fee=True) for i in (1, 2, 3)]
        Site.objects.create(site_id="DKR_0009", name="hors perimetre", zone="DKR", grid_fee=False)
        for site, m, w in ((s[0], 9, 2000), (s[1], 9, 2500), (s[0], 10, 2500), (s[1], 10, 2500)):
            SiteMonthlyLoad.objects.create(site=site, year=2026, month=m, load_w=w)
        facture(date(2026, 10, 1), DKR_0001={"load_w": 2000}, DKR_0003={"load_w": 3000})

    def lancer(self, mois):
        out = io.StringIO()
        call_command("comparer_loads_fuel", "--mois", mois, stdout=out)
        return out.getvalue()

    def test_palier(self):
        self.assertEqual([palier(x) for x in (2000, Decimal("2000.69"), 1.0, 0, None)], [2000, 2500, 500, None, None])

    def test_mois_avec_loads(self):
        for i, (code, w, n) in enumerate((("DKR_0001", 2120, 31), ("DKR_0002", 2499, 31), ("DKR_0003", 2600, 20))):
            mesurer(code, w, 2026, 10, n, data_id=i)
        t = self.lancer("2026-10")
        self.assertIn("load importé pour 2 sites sur 3", t)
        self.assertIn("[facture du 01/10/2026]", t)
        self.assertRegex(t, r"load mesuré \(palier 500 W\)\s+n=2\s+égal 100\.0 %.*écart par site 0\.0 %, total \+0\.0 %")
        self.assertRegex(t, r"dernier load importé\s+n=2\s+égal  50\.0 %.*écart par site 10\.0 %, total -10\.0 %")
        self.assertRegex(t, r"puissance facturée \(Fuel\)\s+n=1\s+égal   0\.0 %")
        self.assertRegex(t, r"règle appliquée\s+n=2\s+égal  50\.0 %")                            # dernier load importé d'abord
        self.assertIn("0 sites mesurés moins de 10 jours, 0 de 10 à 19, 3 20 et plus", t)
        for lecture in ("mesuré : médiane des jours", "mesuré : 9e décile", "mesuré 20 jours et plus", "mesuré si proche du dernier"):
            self.assertRegex(t, lecture + r"\s+n=2\s+égal 100\.0 %")
        self.assertIn("sans aucun load sur 12 mois : 1 — DKR_0003 (mesuré 3000, facturé 3000)", t)

    def test_mois_sans_load(self):
        t = self.lancer("2026-11")
        self.assertIn("3 sites sans load importé", t)
        self.assertRegex(t, r"dernier load importé\s+2 sites, dont 2 au catalogue : redevance 500 000 F")
        self.assertRegex(t, r"règle appliquée\s+3 sites, dont 3 au catalogue : redevance 800 000 F")
        self.assertEqual(SiteMonthlyLoad.objects.count(), 4)   # lecture seule

    def test_mois_invalide(self):
        with self.assertRaises(CommandError):
            self.lancer("2026-13")

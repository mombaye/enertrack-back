"""Import « Base cuves » (BASE_CUVES, fichier Base GE VF7, blocs Dimension Cuve #1 / #2) — décision du 15/12/2026 :
le dernier fichier fait foi pour les cuves qu'il décrit ; un site sans cuve dans le fichier garde ses anciennes cuves."""
from django.contrib.auth import get_user_model
from django.test import TestCase

from core.models import Site
from fuel_tracking.models import FuelImportRow, FuelTankMaster, FuelTankModel
from fuel_tracking.services import stock_import_files as F
from fuel_tracking.services import stock_import_pipeline as P
from fuel_tracking.services import stock_tanks as T
from fuel_tracking.tests_stock_registry import tank, xlsx

BLOC = ["Type de Cuve", "Géométrie de cuve", "Cote 1 — Ø Diamàtre W [cm]", "Cote 2 — flèche du fond Z [cm]",
        "Cote 3 — Longueur L [cm]", "Cote 4 — Largeur A [cm]", "Cote 5 — Hauteur H / B [cm]", "Capacité Cuve [L]", "Réf. modèle",
        "Niveau de carburant mesuré h [cm]", "Niveau de carburant L [L]"]
HC_BOMBE = "Horizontale circulaire Bombé ellipsoïdal (flèche Z)"
RECT = "Rectangulaire / cubique "


def cuve(geo=None, c1=0, z=0, c3=0, c4=0, c5=0, cap=None, ref=""):
    return ["Externe" if geo else "", geo or "", c1 if geo else "", z if geo else "", c3 if geo else "", c4 if geo else "",
            c5 if geo else "", cap, ref, None, None]


def fichier(lignes) -> bytes:
    rows = [[None, None, None, "Dimension Cuve #1"] + [None] * 10 + ["Dimension Cuve #2"],
            [None, "Site ID", "NOM"] + BLOC + BLOC]
    for sid, c1, c2 in lignes:
        rows.append([None, sid, f"NOM_{sid}"] + c1 + (c2 or cuve()))
    return xlsx({"Liste": rows})


class BaseCuvesImportTests(TestCase):
    def setUp(self):
        for s in ("AAA_0001", "BBB_0002", "CCC_0003", "DDD_0004", "EEE_0005"):
            Site.objects.create(site_id=s, name=s)
        FuelTankModel.objects.create(tank_model_id="HC-5000", shape_code="h-circ", dimension_1_cm=150, dimension_3_cm=275,
                                     bottom_profile="ellip", bottom_z_cm=25, top_profile="plat", nominal_capacity_l=5000)

    def _import(self, lignes, name="Base_GE_VF7.xlsx"):
        return P.process_bytes(fichier(lignes), name, "BASE_CUVES", origin="UPLOAD", move_files=False)

    def test_dernier_fichier_fait_foi_et_cuves_en_trop_desactivees(self):
        tank("AAA_0001", "1", family="h-circ", dims=(105, None, 267), plate=5000, source_type="CLOSING")
        tank("AAA_0001", "2", family="h-circ", dims=(150, None, 270), plate=None, source_type="CLOSING")
        b = self._import([("AAA_0001", cuve(RECT, c3=222, c4=90, c5=78, cap=1558.44, ref="RECT-1500"), None)])
        t1 = FuelTankMaster.objects.get(site_id="AAA_0001", tank_id="1")
        self.assertEqual((t1.shape_family, float(t1.dimension_1_cm), float(t1.dimension_2_cm), float(t1.dimension_3_cm)),
                         ("rect", 90.0, 78.0, 222.0))
        self.assertEqual((t1.source_type, t1.validation_status, t1.number_of_tanks_on_site), ("BASE_CUVES", "VALIDEE", 1))
        self.assertEqual(float(t1.capacity_l), 1558.44)          # volume du fichier = capacité déclarée…
        self.assertIsNone(t1.capacity_plate_l)                   # …jamais une plaque ; ancienne plaque 5 000 L ≠ 1 558 L : écartée
        t2 = FuelTankMaster.objects.get(site_id="AAA_0001", tank_id="2")
        self.assertFalse(t2.active)
        self.assertEqual(b.summary["cuves_desactivees"], 1)
        # un fichier suivant qui décrit de nouveau 2 cuves réactive la cuve 2
        self._import([("AAA_0001", cuve(RECT, c3=222, c4=90, c5=78), cuve(HC_BOMBE, c1=150, z=25, c3=270))], name="Base_GE_VF8.xlsx")
        t2.refresh_from_db()
        self.assertTrue(t2.active)
        self.assertEqual((t2.source_type, t2.bottom_profile, float(t2.bottom_z_cm)), ("BASE_CUVES", "ellip", 25.0))

    def test_ancienne_plaque_gardee_si_coherente(self):
        tank("AAA_0001", "1", family="h-circ", dims=(157, None, 268), plate=1500, source_type="CLOSING")
        self._import([("AAA_0001", cuve(RECT, c3=222, c4=90, c5=78, cap=1558.44), None)])
        self.assertEqual(float(FuelTankMaster.objects.get(site_id="AAA_0001").capacity_plate_l), 1500.0)

    def test_site_sans_cuve_dans_le_fichier_garde_ses_anciennes_cuves(self):
        old = tank("BBB_0002", "1", family="h-circ", dims=(150, None, 270), source_type="CLOSING")
        b = self._import([("BBB_0002", cuve(), None)])
        old.refresh_from_db()
        self.assertTrue(old.active)
        self.assertEqual((old.source_type, float(old.dimension_1_cm)), ("CLOSING", 150.0))
        self.assertEqual(b.summary["sites_sans_cuve_gardes"], 1)
        row = FuelImportRow.objects.get(batch=b, site_id_resolved="BBB_0002")
        self.assertIn("NO_TANK_KEEP_PREVIOUS", [m["code"] for m in row.messages])

    def test_cuve_validee_par_un_humain_jamais_modifiee(self):
        u = get_user_model().objects.create_user(username="fm", password="x")
        t = tank("CCC_0003", "1", family="h-circ", dims=(150, None, 270), validated_by=u, source_type="MANUAL")
        b = self._import([("CCC_0003", cuve(HC_BOMBE, c1=160, z=25, c3=300), None)])
        t.refresh_from_db()
        self.assertEqual(float(t.dimension_1_cm), 150.0)
        self.assertEqual(b.summary["ecarts_cuve_validee_humain"], 1)
        row = FuelImportRow.objects.get(batch=b, site_id_resolved="CCC_0003")
        self.assertEqual(row.validation_status, "WARNING")

    def test_creation_deux_cuves_plaque_du_modele_si_cotes_concordantes(self):
        self._import([("DDD_0004", cuve(HC_BOMBE, c1=150, z=25, c3=275, cap=5448.7, ref="HC-5000"),
                       cuve("Horizontale circulaire Plat (sans fond bombé)", c1=100, c3=300, cap=2356.2, ref="HC-5000"))])
        t1, t2 = FuelTankMaster.objects.filter(site_id="DDD_0004").order_by("tank_id")
        self.assertEqual((t1.tank_model.tank_model_id, float(t1.capacity_plate_l)), ("HC-5000", 5000.0))
        self.assertEqual((t2.bottom_profile, t2.bottom_z_cm, t2.capacity_plate_l), ("plat", None, None))   # Ø 100 ≠ HC-5000
        self.assertEqual(t1.number_of_tanks_on_site, 2)

    def test_closing_importe_ensuite_ne_remplace_pas_la_cuve_base_cuves(self):
        self._import([("EEE_0005", cuve(RECT, c3=210, c4=75, c5=67), None)])
        from fuel_tracking.models import FuelImportBatch
        closing = FuelImportBatch.objects.create(source_type="CLOSING", file_name="closing.xlsx", file_hash="h", file_size=1)
        msgs = []
        out = F._upsert_tank(closing, "EEE_0005", "1", {"shape_family": "h-circ", "dimension_1_cm": 156, "dimension_3_cm": 273,
                                                       "validation_status": "VALIDEE", "validation_reason": "closing"}, msgs)
        self.assertEqual(out, "differs_validated")
        t = FuelTankMaster.objects.get(site_id="EEE_0005", tank_id="1")
        self.assertEqual((t.shape_family, t.source_type), ("rect", "BASE_CUVES"))
        # la réévaluation automatique des cuves garde le statut donné par le fichier
        T.evaluate_site_tanks()
        t.refresh_from_db()
        self.assertEqual(t.validation_status, "VALIDEE")

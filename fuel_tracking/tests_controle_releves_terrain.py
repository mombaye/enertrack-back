from datetime import date

from django.test import SimpleTestCase

from fuel_tracking.management.commands.controle_releves_terrain_enoc import classer, lire_releves


class _Col:
    def __init__(self, docs):
        self.docs = docs

    def find(self, q):
        return [d for d in self.docs if d.get("type") == q["type"] and d.get("status") != "cancelled"]


class _Db:
    def __init__(self, docs):
        self.fuel_declarations = _Col(docs)


A, B = date(2026, 11, 1), date(2026, 11, 30)


class ReleveTerrainTests(SimpleTestCase):
    def test_lecture_filtre_type_mois_et_annules(self):
        db = _Db([
            {"type": "releve_terrain", "site_id": "bkl_1012", "date_releve": "2026-11-19", "level_liters": 605.5, "status": "submitted", "code": "R1"},
            {"type": "releve_terrain", "site_id": "BKL_1012", "date_releve": "2026-11-30", "level_liters": 500, "status": "submitted", "code": "R2"},
            {"type": "releve_terrain", "site_id": "BKL_0442", "date_releve": "2026-12-01", "level_liters": 10, "status": "submitted"},
            {"type": "releve_terrain", "site_id": "BKL_0443", "date_releve": "2026-11-30", "level_liters": 10, "status": "cancelled"},
            {"type": "vol", "site_id": "BKL_0444", "date_releve": "2026-11-30", "quantity_liters": 10, "status": "submitted"},
        ])
        r = lire_releves(db, A, B)
        self.assertEqual(list(r), ["BKL_1012"])
        self.assertEqual([x["code"] for x in r["BKL_1012"]], ["R1", "R2"])

    def test_categories(self):
        rel = lambda j, l, cm=None: [{"code": "R", "date": date(2026, 11, j), "litres": l, "cm": cm, "saisi_le": None}]
        releves = {"A": rel(30, 100), "B": rel(30, 100), "C": rel(30, 100), "D": rel(25, 100), "E": rel(30, None, 45), "F": rel(30, 0)}
        bilans = {
            "A": {"litres": None, "date": None, "source": None},
            "B": {"litres": 100.4, "date": date(2026, 11, 30), "source": "FMS"},
            "C": {"litres": 300, "date": date(2026, 11, 30), "source": "ENOC"},
            "D": {"litres": 300, "date": date(2026, 11, 30), "source": "ENOC"},
            "E": {"litres": 300, "date": date(2026, 11, 30), "source": "ENOC"},
        }
        cats = {x["site"]: x["cat"] for x in classer(releves, bilans)}
        self.assertEqual(cats, {"A": "STOCK_FINAL_ND", "B": "IDENTIQUE", "C": "MEME_JOUR_VALEUR_DIFFERENTE", "D": "AUTRE_DATE",
                                "E": "RELEVE_EN_CM", "F": "SANS_BILAN"})

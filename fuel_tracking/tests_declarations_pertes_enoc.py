"""Vols, pertes et écarts déclarés dans ENOC (codes VOL-… / PER-…) : copie, mois, doublons, déduction (demande du 28/12/2026)."""
from datetime import date, datetime
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from core.models import Site
from fuel_tracking.models import FuelMovement as MV
from fuel_tracking.services import declarations_pertes_enoc as DP
from fuel_tracking.services import stock_initial_sources as S

FICHIER = "ESCO SN_Ecart de stock identifiés clôture de Nov 2026.xlsx"


def per(code="PER-20261224-0001", site="SIM_01", q=120, fichier=FICHIER, nature="ecart_stock", status="submitted", **k):
    return {"_id": object(), "code": code, "type": "perte_ecart", "site_id": site, "nature": nature, "quantity_liters": q, "status": status,
            "submitted_by_name": "Fuel Manager", "submitted_at": datetime(2026, 12, 24, 9, 25), "import_file": fichier,
            "comment": "Qté non-existante dans la cuve du site", **k}


def vol(code="VOL-1", site="SIM_01", q=80, jour="2026-11-15", status="submitted"):
    return {"code": code, "type": "vol", "site_id": site, "quantity_liters": q, "detection_date": jour, "status": status,
            "submitted_at": datetime(2026, 11, 16)}


class MoisTests(SimpleTestCase):
    def test_mois_du_nom_de_fichier(self):
        for t, attendu in ((FICHIER, (2026, 11)), ("Pertes Décembre 2026.xlsx", (2026, 12)), ("pertes_aout-26.xlsx", (2026, 8)),
                           ("ecarts 11-2026.xlsx", (2026, 11)), ("ecarts_2026-11.xlsx", (2026, 11)), ("ecarts.xlsx", None), (None, None),
                           ("écarts oct 2026 et nov 2026.xlsx", None), ("marseille 2026.xlsx", None)):
            self.assertEqual(DP.mois_du_texte(t), attendu, t)

    def test_date_de_saisie_jamais_utilisee(self):
        self.assertEqual(DP._date_declaration(per())[0], date(2026, 11, 30))
        self.assertEqual(DP._date_declaration(per(fichier=None)), (None, DP.SRC_AUCUNE))
        self.assertEqual(DP._date_declaration(per(fichier=None, mois_concerne="2026-10")), (date(2026, 10, 31), DP.SRC_CHAMP))
        self.assertIsNone(DP._date_declaration(per(fichier="clôture mars 2027.xlsx"))[0])   # mois à venir : pas crédible


class Base(TestCase):
    def setUp(self):
        for s in ("SIM_01", "SIM_02"):
            Site.objects.create(site_id=s, name=s)

    def mv(self, code="PER-20261224-0001"):
        return MV.objects.get(source_event_id=f"DECL:{code}")


class ImportTests(Base):
    def test_creation_mise_a_jour_annulation(self):
        s = DP.importer([per(), vol(), per("PER-2", site="INCONNU"), per("PER-3", q=0), {"code": "REL-1", "type": "releve_terrain"}])
        self.assertEqual((s["lus"], s["crees"], s["site_inconnu"], s["invalides"]), (4, 2, 1, 1))
        m = self.mv()
        self.assertEqual((m.movement_type, m.status, float(m.quantity_l), m.source_user), ("DRAIN", "DECLARED", 120.0, "Fuel Manager"))
        self.assertEqual(DP.importer([per(), vol()])["inchanges"], 2)
        m.status = "VALIDATED"
        m.save()
        DP.importer([per(comment="précision")])
        self.assertEqual(self.mv().status, "VALIDATED")            # décision EnerTrack gardée
        DP.importer([per(q=90)])
        self.assertEqual((self.mv().status, float(self.mv().quantity_l)), ("DECLARED", 90.0))   # quantité changée : à revoir
        self.assertEqual(DP.importer([per(q=90, status="cancelled")])["annules"], 1)
        self.assertEqual(self.mv().status, "REJECTED")
        DP.importer([per(q=90)])
        self.assertEqual(self.mv().status, "DECLARED")

    def test_doublons(self):
        MV.objects.create(source_type="ENOC", source_event_id="OP1", site_id="SIM_01", movement_type="DRAIN", quantity_l=Decimal(120),
                          movement_datetime=timezone.make_aware(datetime(2026, 11, 20)), retained_in_stock=True, status="VALIDATED")
        self.assertEqual(DP.importer([per(), per("PER-2", site="SIM_02"), per("PER-3", site="SIM_02"), per("PER-4", site="SIM_02", q=50)])["doublons"], 2)
        self.assertEqual([self.mv(c).retained_in_stock for c in ("PER-20261224-0001", "PER-2", "PER-3", "PER-4")], [False, True, False, True])
        self.assertEqual(DP.importer([per("PER-3", site="SIM_02")])["inchanges"], 1)   # stable d'une synchro à l'autre
        DP.importer([per("PER-2", site="SIM_02", status="cancelled")])
        self.assertTrue(self.mv("PER-3").retained_in_stock)        # l'autre est annulée : celle-ci compte


@override_settings(FUEL_APP_STOCK_START="2026-11-01")
class CalculTests(Base):
    def ligne(self, debut="2026-11-01", fin="2026-11-30", ini="2026-10-31", final="2026-11-28", site="SIM_01"):
        return {"site_id": site, "periode": {"debut": debut, "fin": fin},
                "stock": {"bilan_id": None, "date_initial": ini, "date_final": final}}

    def rav(self, **k):
        r = self.ligne(**k)
        S.ravitaillement([r])
        S.ravitaillement_closing([r], {})
        return r["ravitaillement"]

    @override_settings(FUEL_ENOC_DECLARATIONS_PERTES=False)
    def test_desactive_montre_sans_compter(self):
        DP.importer([per(), vol()])
        rv = self.rav()
        self.assertEqual((rv["vole_retenu_l"], rv["vidange_retenu_l"]), (0.0, 0.0))
        self.assertEqual((rv["declarations_enoc"]["active"], rv["declarations_enoc"]["comptees"], len(rv["declarations_enoc"]["lignes"])),
                         (False, False, 2))

    def test_active_par_defaut_deduit_en_novembre_jamais_en_decembre(self):
        DP.importer([per(), vol(), per("PER-9", q=33, fichier=None)])
        rv = self.rav()                                            # relevé final le 28/11, perte datée du 30/11 : bien en novembre
        self.assertEqual((rv["vole_retenu_l"], rv["vidange_retenu_l"], rv["pertes_source"]), (80.0, 120.0, S.PERTES_SRC_ENOC_APP))
        self.assertEqual(rv["declarations_enoc"]["litres_comptes"], 200.0)
        x = next(x for x in rv["declarations_enoc"]["lignes"] if x["code"] == "PER-9")
        self.assertEqual((x["compte"], x["mois"]), (False, None))   # mois à préciser : montrée, pas comptée
        d = self.rav(debut="2026-12-01", fin="2026-12-31", ini="2026-11-28", final="2026-12-31")
        self.assertEqual((d["vole_retenu_l"], d["vidange_retenu_l"]), (0.0, 0.0))
        r = {"stock_initial_sources": {"retenue_l": 1000}, "stock_final_sources": {"retenue_l": 600},
             "estimation_theorique": {"conso_retenue_l": 200}, "ravitaillement": rv}
        self.assertEqual(S.stock_vs_theoretical(r)["variation_l"], 200.0)

    @override_settings(FUEL_ENOC_DECLARATIONS_PERTES=False)
    def test_chaine_comptable_et_validation(self):
        from fuel_tracking.services import chaine_comptable as CC, validation_v12 as V, validation_v12_inputs as I

        DP.importer([per(), per("PER-D", q=70, fichier="clôture Dec 2026.xlsx")])
        lu = lambda: sorted((m.litres, ok) for m, _, ok in CC._mouvements({"SIM_01"}, date(2026, 11, 1), date(2027, 1, 5))["SIM_01"])  # noqa: E731
        with mock.patch.object(CC, "mois_demarrage", return_value="2026-11"):
            self.assertEqual(lu(), [])                             # règle désactivée
            with override_settings(FUEL_ENOC_DECLARATIONS_PERTES=True):
                # P1-8 : l'écart de stock de décembre est un écart d'inventaire (ni conso, ni perte) : aucune validation requise ;
                # celui de novembre est déjà dans la clôture. Une perte, elle, attend toujours sa validation.
                self.assertEqual(lu(), [(70.0, True)])
                DP.importer([vol("VOL-DEC", jour="2026-12-10", q=30)])
                self.assertIn((30.0, False), lu())
                DP.importer([vol("VOL-DEC", jour="2026-12-10", q=30, status="cancelled")])
        self.assertEqual(I.movements({"SIM_01"}, date(2026, 11, 1), date(2026, 11, 30)), {})
        with override_settings(FUEL_ENOC_DECLARATIONS_PERTES=True):
            mv = I.movements({"SIM_01"}, date(2026, 11, 1), date(2027, 1, 1))["SIM_01"]
        a, _ = V.admit_movements(mv, datetime(2026, 10, 31, 8), datetime(2026, 11, 28, 8), {}, {}, V.Flags())
        self.assertEqual([m["qte"] for m in a], [120.0])
        a, _ = V.admit_movements(mv, datetime(2026, 11, 28, 8), datetime(2026, 12, 31, 8), {}, {}, V.Flags())
        self.assertEqual([m["qte"] for m in a], [70.0])

    def test_commande_avant_apres(self):
        DP.importer([per(), per("PER-S2", site="SIM_02"), vol("VOL-D", jour="2026-12-01", q=10), vol("VOL-T", jour="2026-12-20")])
        base = [self.ligne(final="2026-12-02")]

        def enrich(rows, fetch=None):
            self.assertFalse(fetch)                                # jamais de lecture Snowflake par défaut
            S.ravitaillement(rows)
            S.ravitaillement_closing(rows, {})
            for r in rows:
                r["stock_initial_sources"], r["stock_final_sources"] = {"retenue_l": 1000}, {"retenue_l": 600}
                r["estimation_theorique"] = {"conso_retenue_l": 280}
                r["analyse_variation"] = S.stock_vs_theoretical(r)

        out = StringIO()
        with mock.patch("fuel_tracking.views_comparison._cached_build", return_value={"rows": base}), mock.patch.object(S, "enrich", enrich), \
                mock.patch.object(S, "_guard_readings", return_value=({}, None)), mock.patch.object(S, "_cached", return_value=({("SIM_01", date(2026, 11, 28)): {"_err": "panne"}}, set())):
            call_command("comparer_declarations_pertes_enoc", mois="2026-11", stdout=out)
        t = out.getvalue()
        for attendu in ("2 sur 1 sites, 130 L, dont comptées 2", "400 → 270", "1 vol(s) détecté(s) après le 30/11 (10 L)", "vol du 01/12, relevés du 31/10 au 02/12",
                        "absentes de ce tableau : 2", "site absent du tableau du mois : 1", "autre mois : 12/2026 : 1", "120 L → 10 L", "se rapproche", "sans déclaration : 0", "pour 1 site(s), dont 1 avec"):
            self.assertIn(attendu, t)

    def test_option_snowflake_relit_les_echecs(self):
        paire = ("SIM_01", date(2026, 11, 28))
        S.cache.set(S._pkey(S.PREFIX_FIAB, *paire), {"_err": "panne"}, 60)
        self.addCleanup(S.cache.delete, S._pkey(S.PREFIX_FIAB, *paire))
        with mock.patch("fuel_tracking.views_comparison._cached_build", return_value={"rows": []}), mock.patch.object(S, "enrich", return_value=None), \
                mock.patch.object(S, "row_pairs", return_value={paire}), mock.patch.object(S, "_guard_readings", return_value=({}, None)), \
                mock.patch.object(S, "_fetch_fms_reliability", return_value=({paire: {"fiabilite_pct": 90}}, None)) as lu:
            out = StringIO()
            call_command("comparer_declarations_pertes_enoc", mois="2026-11", snowflake=True, stdout=out)
        self.assertEqual(lu.call_count, 1)
        self.assertNotIn("PROVISOIRES", out.getvalue())

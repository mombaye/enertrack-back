"""Lot 1 de l'audit du 29/12/2026, groupe « données » : clôture Excel de décembre importée après des calculs EnerTrack, relances J−3 et
J+5 rattrapées, chaîne comptable relancée après un import de gardiennage, Configuration sans fichier attendu à partir de décembre."""
import os
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from unittest import mock

from celery.exceptions import Retry
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from core.models import Site
from fuel_tracking import tasks
from fuel_tracking.models import (BilanTerrain, ClotureCarburantMois as C, DemarrageChaineStock as Dem, FuelImportBatch, FuelStockObservation,
                                  FuelValidationAudit as Audit, LigneFinanceCloture as LC, LigneFinanceSite as L, StockComptableFige as Fig)
from fuel_tracking.services import certification_terrain as CT
from fuel_tracking.services import chaine_comptable as CC
from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import import_cloture_s5 as s5
from fuel_tracking.services import relances_periodes_ouvertes as R
from fuel_tracking.services import stock_import_pipeline as P
from fuel_tracking.tests_audit_1412 import client
from fuel_tracking.tests_chaine_comptable import Sources, admin, demarrage, envoyer, liv, rel
from fuel_tracking.tests_import_cloture_s5 import ENTETE, fichier
from fuel_tracking.tests_stock_registry import HEAD, TmpRootMixin, guard_row, xlsx

D = date
FB = [*ENTETE, "Conso Finance (FB)"]
SITES = ("SIM_01", "SIM_02")


def ligne(site, ce, ck, cm, fb):
    return [site, site, "DAKAR", datetime(ce.year, ce.month, ce.day), ck, cm, 0, "Non", 0, "Stock de Fuel fiabilisé", fb]


def importer(lignes, mois, entete=FB, **kw):
    f = fichier(lignes, entete)
    try:
        return s5.importer(f, mois, controle_enoc=False, **kw)
    finally:
        os.unlink(f)


@override_settings(FUEL_FINANCE_DESTINATAIRES=[], EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class ImportDecembreTests(TestCase):
    """Défaut 6 (compta-3) : décembre calculé dans EnerTrack, puis sa clôture Excel importée."""
    NOV = [ligne("SIM_01", D(2026, 11, 30), 600, 600, 150), ligne("SIM_02", D(2026, 11, 30), 500, 500, 100)]
    DEC = [ligne("SIM_01", D(2026, 12, 30), 350, 330, 610), ligne("SIM_02", D(2026, 12, 31), 290, 290, 620)]

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        for s in SITES:
            Site.objects.create(site_id=s, name=s, capacite_cuves_l=Decimal(1000))
        importer(self.NOV, "2026-11")
        LC.objects.create(mois="2026-11", cle="estimation_livraison_l", libelle="Livraisons", valeur_l=192625)
        self.src = Sources({s: [rel(D(2026, 12, 31), 300), rel(D(2027, 1, 31), 100)] for s in SITES},
                           {s: [liv(D(2026, 12, 10)), liv(D(2027, 1, 15))] for s in SITES})
        with self.src:
            CC.calculer_mois("2026-12", au=D(2027, 1, 5))

    def chiffres_novembre(self):
        return [CC.chiffres_ecran("2026-11", x) for x in (None, {"SIM_01"}, {"INCONNU"})]

    def test_decembre_importe_puis_janvier_calcule_et_novembre_lisible(self):
        avant, recu = self.chiffres_novembre(), Dem.objects.get(site_id="SIM_01").importe_le
        self.assertEqual((avant[0]["conso_declaree_l"], avant[0]["stock_fin_l"], avant[0]["livraisons_l"], avant[1]["conso_declaree_l"]), (250, 1100, 192625, 150))
        r = importer(self.DEC, "2026-12")
        self.assertEqual((r["depart_remplace"]["mois_remplace"], r["depart_remplace"]["bilans_retires"], r["depart_remplace"]["lignes_retirees"]),
                         ("2026-11", 2, 2))
        self.assertFalse(BilanTerrain.objects.exists() or L.objects.exists())
        self.assertGreater(Dem.objects.get(site_id="SIM_01").importe_le, recu)
        self.assertEqual((CC.mois_demarrage(), CC.mois_ouvert()), ("2026-12", "2027-01"))
        with self.src:
            j = CC.calculer_mois("2027-01", au=D(2027, 2, 5))
        x = {y["site_id"]: y for y in j["lignes"]}
        self.assertEqual((x["SIM_01"]["stock_debut_l"], x["SIM_02"]["stock_debut_l"], x["SIM_01"]["stock_fin_l"]), (330, 290, 100))   # CM importés
        self.assertEqual(BilanTerrain.objects.get(site_id="SIM_01").debut_jour, D(2026, 12, 30))      # nouvelle borne
        self.assertEqual(self.chiffres_novembre(), avant)
        self.assertEqual(CC.chiffres_ecran("2026-12")["conso_declaree_l"], 1230)
        self.assertEqual(CC.chiffres_ecran("2027-01")["conso_prec_l"], 1230)

    def test_decembre_sans_colonne_fb_ne_reprend_pas_la_conso_de_novembre(self):
        importer([x[:-1] for x in self.DEC], "2026-12", ENTETE)
        self.assertIsNone(CC.chiffres_ecran("2026-12")["conso_declaree_l"])
        self.assertEqual(CC.chiffres_ecran("2026-11")["conso_declaree_l"], 250)

    def test_decision_du_validateur_listee_et_gardee_au_journal(self):
        _, u = admin()
        b = BilanTerrain.objects.get(site_id="SIM_01")
        BilanTerrain.objects.filter(pk=b.pk).update(decision=CT.QUALIFIE, decision_motif="vol constaté",
                                                    decision_par=u, decision_le=timezone.now(), qualification_nature="VOL", qualification_l=80)
        L.objects.filter(site_id="SIM_02").update(commentaire_regularisation="à revoir")
        r = importer(self.DEC, "2026-12")
        d, = r["depart_remplace"]["decisions_retirees"]
        self.assertEqual((d["site_id"], d["debut"], d["fin"], d["decision"], d["litres"], d["par"]), ("SIM_01", "2026-11-30", "2026-12-31", "QUALIFIE", 80, "ad"))
        self.assertIn("1 décision(s) du validateur retirée(s)", r["alertes"][0])
        a = Audit.objects.get(action=s5.ACTION_DEPART)
        self.assertEqual((a.avant["decisions_retirees"][0]["motif"], a.avant["commentaires_retires"]),
                         ("vol constaté", [{"site_id": "SIM_02", "commentaire": "à revoir"}]))

    def test_dry_run_ne_change_rien(self):
        r = importer(self.DEC, "2026-12", dry_run=True)
        self.assertEqual(r["depart_remplace"]["bilans_retires"], 2)
        self.assertEqual((BilanTerrain.objects.count(), L.objects.filter(mois="2026-12").count(), CC.mois_demarrage()), (2, 2, "2026-11"))
        self.assertFalse(Fig.objects.filter(mois="2026-12").exists() or Audit.objects.exists())

    def test_site_absent_du_fichier_refuse_tout(self):
        for sec in (True, False):
            with self.assertRaisesMessage(s5.ImportS5Erreur, "1 site(s) de la clôture de novembre 2026 absent(s) du fichier : SIM_02"):
                importer(self.DEC[:1], "2026-12", dry_run=sec)
        self.assertEqual((BilanTerrain.objects.count(), set(Dem.objects.values_list("mois_cloture", flat=True))), (2, {"2026-11"}))

    def test_mois_deja_envoye_ou_saute_refuse(self):
        with self.assertRaisesMessage(s5.ImportS5Erreur, "La clôture de décembre 2026 manque"):
            importer(self.DEC, "2027-01")
        _, u = admin()
        with self.src:
            envoyer("2026-12", u, D(2027, 1, 6))
        with self.assertRaisesMessage(s5.ImportS5Erreur, "Décembre 2026 a déjà été envoyé à la Finance depuis EnerTrack"):
            importer(self.DEC, "2026-12")
        with self.assertRaisesMessage(s5.ImportS5Erreur, "Clôturer janvier 2027 dans EnerTrack"):
            importer(self.DEC, "2027-01")
        self.assertEqual(BilanTerrain.objects.filter(bornes_figees=True).count(), 2)

    def test_calcul_en_cours_import_a_relancer(self):
        cache.set(tasks.VERROU_CHAINE, "x", 60)
        with self.assertRaisesMessage(s5.ImportS5Erreur, "calcul de la chaîne comptable est en cours"):
            importer(self.DEC, "2026-12")
        self.assertEqual(BilanTerrain.objects.count(), 2)

    def test_import_pendant_un_calcul_qui_ne_tient_pas_le_verrou(self):
        """Calcul lancé par la commande, import fait avant qu'il écrive : ses lignes provisoires ne reviennent pas."""
        vrai = CC._persister

        def ecrire(*a, **k):
            importer(self.DEC, "2026-12")
            return vrai(*a, **k)

        with mock.patch.object(CC, "_persister", side_effect=ecrire), self.assertRaisesMessage(CC.ChaineIndisponible, "rien n'a été réécrit"):
            CC.calculer_mois("2026-12", au=D(2026, 12, 29))
        self.assertFalse(L.objects.filter(mois="2026-12").exists())
        CC.calculer_mois("2027-01", au=D(2027, 1, 20))                      # janvier part sans rupture de chaînage

    def test_calcul_termine_apres_l_envoi_ne_reecrit_rien(self):
        vrai, (_api, u) = CC._persister, admin()
        fige = lambda: (list(BilanTerrain.objects.order_by("pk").values()), list(L.objects.order_by("pk").values()))  # noqa: E731
        etats = []

        def ecrire(*a, **k):
            L.objects.filter(mois="2026-12").update(fige=True)
            BilanTerrain.objects.update(bornes_figees=True)
            C.objects.create(mois="2026-12", envoye_par=u)
            etats.append(fige())
            return vrai(*a, **k)

        with mock.patch.object(CC, "_persister", side_effect=ecrire), self.assertRaisesMessage(CC.ChaineIndisponible, "envoyé à la Finance pendant ce calcul"):
            CC.calculer_mois("2026-12", au=D(2026, 12, 29))
        self.assertEqual(fige(), etats[0])

    def test_releve_de_depart_corrige_plus_tard_janvier_repart(self):
        importer(self.DEC, "2026-12")
        CC.calculer_mois("2027-01", au=D(2027, 1, 20))
        Dem.objects.filter(site_id="SIM_01").update(date_releve=D(2027, 1, 2))
        CC.calculer_mois("2027-01", au=D(2027, 1, 20))
        self.assertEqual(BilanTerrain.objects.filter(site_id="SIM_01", bornes_figees=False).order_by("debut_jour").first().debut_jour, D(2027, 1, 2))

    def test_correction_du_mois_de_demarrage_inchangee(self):
        cache.set(tasks.VERROU_CHAINE, "x", 60)
        r = importer([ligne("SIM_01", D(2026, 11, 30), 610, 600, 150)], "2026-11")       # un seul site, comme aujourd'hui
        self.assertEqual((r["mis_a_jour"], r["depart_remplace"], BilanTerrain.objects.count()), (1, None, 2))

    def test_retour_en_arriere_refuse_sans_perdre_novembre(self):
        importer(self.DEC, "2026-12")
        with self.assertRaisesMessage(s5.ImportS5Erreur, "La chaîne démarre à la clôture de décembre 2026"):
            importer(self.NOV, "2026-11")
        with self.assertRaisesMessage(s5.ImportS5Erreur, "La chaîne démarre à la clôture de décembre 2026"):
            s5.annuler("2026-11")           # mois par défaut de la commande --annuler
        self.assertEqual(Fig.objects.filter(mois="2026-11").count(), 2)
        s5.annuler("2026-12")
        importer(self.NOV, "2026-11")
        self.assertEqual((CC.mois_ouvert(), CC.chiffres_ecran("2026-11")["conso_declaree_l"]), ("2026-12", 250))


@override_settings(FUEL_FINANCE_DESTINATAIRES=[], FUEL_RELANCE_DESTINATAIRES=["fm@ex.sn"], EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class RelancesRattrapeesTests(TestCase):
    """Défaut 7 (autonomie-4, stock-6, compta-10)."""

    def setUp(self):
        demarrage("SIM_01")
        self.src = Sources()
        self.src.__enter__()
        self.addCleanup(self.src.__exit__)

    def decembre(self):
        CC.calculer_mois("2026-12", au=D(2027, 1, 5))

    def essais(self, objet):
        return [a["statut"] for a in Audit.objects.filter(action=R.ACTION_JOURNAL, objet=objet).order_by("ts").values_list("apres", flat=True)]

    def test_j_moins_3_rattrapee_une_seule_fois(self):
        self.assertNotIn("j-3", R.tache_du_jour(au=D(2026, 12, 27)))
        with override_settings(FUEL_RELANCE_DESTINATAIRES=[]):
            self.assertEqual(R.tache_du_jour(au=D(2026, 12, 28))["j-3"]["statut"], "non_configure")
        e = R.etat_relances("2026-12", au=D(2026, 12, 28))["etapes"][0]
        self.assertEqual((e["statut"], e["essais"], "Aucun destinataire" in e["motif"]), ("non_partie", 1, True))
        with mock.patch.object(R, "liste_j_moins_3", wraps=R.liste_j_moins_3) as lire:
            self.assertEqual(R.tache_du_jour(au=D(2026, 12, 29))["j-3"]["statut"], "envoye")
        lire.assert_called_once_with("2026-12", D(2026, 12, 29))           # liste du jour de l'envoi
        self.assertNotIn("j-3", R.tache_du_jour(au=D(2026, 12, 30)))
        self.assertEqual((len(mail.outbox), self.essais("2026-12 j-3")), (1, ["non_configure", "envoye"]))
        a = Audit.objects.filter(action=R.ACTION_JOURNAL).order_by("ts").last()
        self.assertEqual((a.apres["sites"], a.apres["destinataires"], a.apres["le"]), (1, 1, "2026-12-29"))
        self.assertNotIn("@", str([a.utilisateur, a.objet, a.apres]))
        e, f = R.etat_relances("2026-12", au=D(2026, 12, 30))["etapes"]
        self.assertEqual((e["partie"], e["le"], e["motif"], f["statut"], f["due_du"], f["due_au"]),
                         (True, "2026-12-29", None, "a_venir", D(2027, 1, 5), D(2027, 1, 10)))

    def test_source_muette_la_liste_attend_le_lendemain(self):
        """ENOC ne répond pas : des sites déjà relevés seraient relancés à tort. Réessayée, puis envoyée le dernier jour avec un avertissement."""
        vrai = CC._donnees_terrain

        def muet(*a, **k):
            return CC.Lecture(vrai(*a, **k), erreurs=[CC.GARDIENS_NON_LUS])
        with mock.patch.object(CC, "_donnees_terrain", side_effect=muet):
            r = R.tache_du_jour(au=D(2026, 12, 29))["j-3"]
            self.assertEqual((r["statut"], r["detail"], len(mail.outbox)), ("echec", f"liste incomplète : {CC.GARDIENS_NON_LUS}", 0))
            self.assertEqual(R.tache_du_jour(au=D(2026, 12, 31))["j-3"]["statut"], "envoye")
        self.assertIn(CC.GARDIENS_NON_LUS, mail.outbox[0].body)

    def test_j_plus_5_jusqu_a_j_plus_10(self):
        r = R.tache_du_jour(au=D(2027, 1, 5))["j+5"]                      # aucune ligne calculée : pas « rien à envoyer »
        self.assertEqual((r["statut"], r["detail"]), ("echec", "lignes du mois pas encore calculées"))
        self.decembre()
        self.assertNotIn("j+5", R.tache_du_jour(au=D(2027, 1, 11)))
        self.assertEqual(R.etat_relances("2026-12", au=D(2027, 1, 11))["etapes"][1]["statut"], "manquee")
        self.assertEqual(R.tache_du_jour(au=D(2027, 1, 10))["j+5"]["statut"], "envoye")
        self.assertNotIn("j+5", R.tache_du_jour(au=D(2027, 1, 10)))

    def test_rien_a_envoyer_compte_comme_fait(self):
        with mock.patch.object(R, "liste_j_moins_3", return_value=[]):
            self.assertEqual(R.tache_du_jour(au=D(2026, 12, 28))["j-3"]["statut"], "rien_a_envoyer")
        self.assertNotIn("j-3", R.tache_du_jour(au=D(2026, 12, 29)))
        self.assertEqual(mail.outbox, [])

    def test_serveur_mail_non_regle_ou_en_erreur_reessaye_et_45_jours_non_marques(self):
        self.decembre()
        b = BilanTerrain.objects.get(site_id="SIM_01")
        self.assertIsNone(b.fin_jour)
        quand = D(2027, 1, 20)
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend"):
            self.assertEqual(R.tache_du_jour(au=D(2027, 1, 6))["j+5"]["statut"], "non_envoye")
            self.assertEqual(R.tache_du_jour(au=quand)["45j"]["statut"], "non_envoye")
        with mock.patch("django.core.mail.EmailMessage.send", side_effect=OSError("refusé pour fm@ex.sn")):
            r = R.tache_du_jour(au=D(2027, 1, 7))["j+5"]
            self.assertEqual(R.tache_du_jour(au=quand)["45j"]["statut"], "echec")
        self.assertEqual(r["detail"], "le serveur mail a refusé l'envoi (OSError)")
        b.refresh_from_db()
        self.assertIsNone(b.alerte_45j_le)
        self.assertEqual(R.tache_du_jour(au=D(2027, 1, 8))["j+5"]["statut"], "envoye")
        self.assertEqual(self.essais("2026-12 j+5"), ["non_envoye", "echec", "envoye"])

    def test_une_erreur_n_empeche_pas_les_autres_etapes(self):
        BilanTerrain.objects.create(site_id="SIM_01", mois="2026-11", debut_jour=D(2026, 11, 1), debut_stock_l=1, debut_source="X", statut=cs.PERIODE_OUVERTE)
        with mock.patch.object(R, "liste_j_moins_3", side_effect=RuntimeError("ENOC")):
            r = R.tache_du_jour(au=D(2026, 12, 28))
        self.assertEqual((r["j-3"]["statut"], r["45j"]["statut"]), ("echec", "envoye"))
        with mock.patch.object(R, "periodes_ouvertes_45j", side_effect=RuntimeError("base")):
            r = R.tache_du_jour(au=D(2026, 12, 29))
        self.assertEqual((r["j-3"]["statut"], r["45j"]["statut"]), ("envoye", "echec"))


class ChaineApresImportTests(TmpRootMixin, TestCase):
    """Défaut 8 (config-3)."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        Site.objects.create(site_id="SIM_01", name="SIM_01")
        demarrage("SIM_01")

    def deposer(self, dossier, nom, litres):
        P.ensure_dirs()
        (Path(self.tmp) / "incoming" / dossier / nom).write_bytes(xlsx({"DAKAR": [HEAD, guard_row("SIM_01", l=litres, d=datetime(2026, 12, 28), guard=dossier.upper())]}))

    def lot(self):
        return FuelImportBatch.objects.create(source_type="LOLIFORCE", file_name="l.xlsx", file_hash="a" * 64, file_size=1, status="ACCEPTED")

    def chaine(self, b):
        b.refresh_from_db()
        return b.summary["chaine_comptable"]

    def test_dossier_deux_fichiers_un_seul_calcul(self):
        self.deposer("loliforce", "l.xlsx", 300)
        self.deposer("scss", "s.xlsx", 280)
        with mock.patch.object(tasks.chaine_comptable_apres_import, "delay") as d, self.captureOnCommitCallbacks(execute=True):
            lots = P.scan_incoming()
        self.assertEqual([b.source_type for b in lots], ["LOLIFORCE", "SCSS"])
        d.assert_called_once_with([b.pk for b in lots])
        self.assertEqual([(self.chaine(b)["statut"], self.chaine(b)["mois"]) for b in lots], [("EN_ATTENTE", "2026-12")] * 2)
        self.deposer("loliforce", "bis.xlsx", 300)                 # mêmes relevés : rien de nouveau à calculer
        with mock.patch.object(tasks.chaine_comptable_apres_import, "delay") as d, self.captureOnCommitCallbacks(execute=True):
            P.scan_incoming()
        d.assert_not_called()

    def test_import_par_l_ecran(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        f = SimpleUploadedFile("l.xlsx", xlsx({"DAKAR": [HEAD, guard_row("SIM_01", l=300, d=datetime(2026, 12, 28))]}))
        with mock.patch.object(tasks.chaine_comptable_apres_import, "delay") as d, mock.patch.object(tasks.recompute_after_guard_import, "delay"), \
                self.captureOnCommitCallbacks(execute=True):
            r = client("admin").post("/api/fuel-tracking/stock/imports/", {"file": f, "source_type": "LOLIFORCE"}, format="multipart")
        self.assertEqual((r.status_code, r.json()["summary"]["chaine_comptable"]["statut"]), (201, "EN_ATTENTE"), r.content)
        d.assert_called_once_with([r.json()["id"]])

    def test_file_de_taches_indisponible(self):
        self.deposer("loliforce", "l.xlsx", 300)
        with mock.patch.object(tasks.chaine_comptable_apres_import, "delay", side_effect=OSError("redis")), self.captureOnCommitCallbacks(execute=True):
            b, = P.scan_incoming()
        self.assertEqual((b.status in ("ACCEPTED", "VALIDATION_REQUIRED"), self.chaine(b)["statut"]), (True, "NON_LANCE"))

    def test_calcul_fait_avec_son_heure(self):
        b = self.lot()
        b.summary = {"recalcul_bilans": {"statut": "EN_COURS"}}
        b.save()
        vus = []
        with mock.patch.object(CC, "calculer_mois", side_effect=lambda m, persister: vus.append((m, self.chaine(b)["statut"])) or {"sites": 1, "bloquant": False}):
            tasks.chaine_comptable_apres_import([b.pk])
        c = self.chaine(b)
        self.assertEqual((vus, c["statut"], c["mois"], c["motif"]), ([("2026-12", "EN_COURS")], "TERMINE", "2026-12", None))
        self.assertTrue(c["debut"] <= c["fin"])
        self.assertEqual(b.summary["recalcul_bilans"], {"statut": "EN_COURS"})        # l'autre avancement n'est pas effacé
        self.assertIsNone(cache.get(tasks.VERROU_CHAINE))

    def test_sources_non_lues_ou_erreur_jamais_annoncees_comme_un_calcul(self):
        b = self.lot()
        with mock.patch.object(CC, "calculer_mois", return_value={"sites": 1, "bloquant": False, "sources_non_lues": ["relevés de gardien ENOC non lus"]}):
            tasks.chaine_comptable_apres_import([b.pk])
            self.assertEqual(tasks.chaine_comptable_quotidienne()["statut"], "sources_non_lues")
        self.assertEqual((self.chaine(b)["statut"], self.chaine(b)["motif"]), ("INCOMPLET", "relevés de gardien ENOC non lus"))
        with mock.patch.object(CC, "calculer_mois", side_effect=CC.ChaineIndisponible("ENOC non lu : le calcul précédent est gardé")):
            tasks.chaine_comptable_apres_import([b.pk])
        self.assertEqual((self.chaine(b)["statut"], self.chaine(b)["motif"]), ("ECHEC", "ENOC non lu : le calcul précédent est gardé"))
        with mock.patch.object(CC, "calculer_mois", side_effect=RuntimeError("x")):
            tasks.chaine_comptable_apres_import([b.pk])
        self.assertEqual((self.chaine(b)["statut"], "RuntimeError" in self.chaine(b)["motif"]), ("ECHEC", True))

    def test_calcul_deja_en_cours_nouvel_essai_puis_abandon(self):
        b, t = self.lot(), tasks.chaine_comptable_apres_import
        cache.set(tasks.VERROU_CHAINE, "x", 60)
        with mock.patch.object(CC, "calculer_mois") as calcul:
            with self.assertRaises(Retry):
                t([b.pk])
            self.assertEqual(self.chaine(b)["statut"], "EN_ATTENTE")
            t.push_request(retries=t.max_retries)
            try:
                t.run([b.pk])
            finally:
                t.pop_request()
        calcul.assert_not_called()
        self.assertEqual(self.chaine(b)["statut"], "NON_LANCE")
        self.assertEqual(cache.get(tasks.VERROU_CHAINE), "x")            # le verrou de l'autre calcul reste
        self.assertGreater(tasks.CHAINE_ESSAIS * tasks.CHAINE_ATTENTE_S, tasks.VERROU_CHAINE_S)


class ConfigurationMoisEnerTrackTests(TestCase):
    """Défaut 9 (config-5)."""

    def closing(self, jour):
        with mock.patch.object(timezone, "localdate", return_value=jour):
            r = client("admin").get("/api/fuel-tracking/sources/").json()
        return r["closing"], next(x for x in r["sources"] if x["cle"] == "CLOSING")

    def test_decembre_et_janvier_ne_sont_plus_a_importer(self):
        demarrage("SIM_01")
        L.objects.create(mois="2026-12", site_id="SIM_01")
        c, s = self.closing(D(2027, 1, 2))
        self.assertEqual((list(c["mois"]), c["manquants"], bool(c["mois"]["2026-11"])), (["2026-11", "2026-12"], [], True))
        self.assertEqual({m: x["libelle"] for m, x in c["enertrack"].items()}, {"2026-12": "calculé dans EnerTrack"})
        self.assertEqual((s["alerte"], s["frequence"]), (False, "plus attendu : clôture calculée dans EnerTrack"))
        C.objects.create(mois="2026-12", envoye_le=timezone.make_aware(datetime(2027, 1, 6, 10)))
        C.objects.filter(mois="2026-12").update(envoye_le=timezone.make_aware(datetime(2027, 1, 6, 10)))
        c, _ = self.closing(D(2027, 2, 2))
        self.assertEqual((list(c["mois"]), c["manquants"]), (["2026-11", "2026-12", "2027-01"], []))
        self.assertEqual({m: x["libelle"] for m, x in c["enertrack"].items()},
                         {"2026-12": "envoyé à la Finance le 06/01/2027", "2027-01": "se calcule dans EnerTrack, pas encore calculé"})

    def test_sans_chaine_les_fichiers_restent_attendus(self):
        c, s = self.closing(D(2027, 1, 2))
        self.assertEqual((c["manquants"], c["enertrack"], s["alerte"]), (["2026-10", "2026-11", "2026-12"], {}, True))

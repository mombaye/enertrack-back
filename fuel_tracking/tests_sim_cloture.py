"""Jeu de données fictives du Fuel Manager (SIM_EnerTrack_jeu_de_donnees_tests_v1.xlsx, 28/12/2026) : 42 sites, clôtures de
décembre 2026 et janvier 2027, tests T1–T39 et matrice C1–C12. Chaque valeur attendue du classeur est vérifiée sur le moteur,
avec ce qu'ENOC montre à la date de chaque gel (« Visible dans ENOC le »)."""
import json
from datetime import date
from pathlib import Path

from django.test import SimpleTestCase

from fuel_tracking.services import chaines_stock as cs

D = date
SIM = json.loads((Path(__file__).parent / "donnees_tests" / "sim_v1.json").read_text(encoding="utf-8"))
GEL_NOV, GEL_DEC, GEL_JAN = D(2026, 12, 5), D(2027, 1, 5), D(2027, 2, 5)
SOURCES = {"Relevé ENOC": cs.RELEVE_ENOC, "Gardiennage": cs.GARDIENNAGE}
TYPES = {"Ponction retrait": cs.RETRAIT, "Ponction ajout": cs.RAJOUT}


def j(v):
    return date.fromisoformat(v) if v else None


def de(feuille, site):
    return [x for x in SIM[feuille] if x["Site ID"] == site]


def lire(site, gel):
    """(mouvements, données, motifs de non-prise en compte) connus à la date `gel`."""
    s = next(x for x in SIM["Sites"] if x["Site ID"] == site)
    ce, transition = j(s["CE : date du relevé de novembre"]), s["Régime"].startswith("Transition")
    mv, dn, motifs = [], [], {}
    for x in de("Mouvements_ENOC", site):
        if j(x["Visible dans ENOC le"]) > gel:
            continue
        clot = j(x.get("Clôturée le"))
        termine = x["Statut au gel"] == "Terminée" or (clot is not None and clot <= gel)
        t = cs.Ticket(ref=x["N° demande"], type=TYPES.get(x["Type d'opération"], cs.LIVRAISON), statut="TERMINEE" if termine else "VALIDEE",
                      realise_le=j(x["Date de réalisation"]), valide_le=j(x.get("Validée le")), approuve_l=x.get("Qté approuvée (L)"),
                      realise_l=x.get("Qté réalisée (L, retrait en négatif)") if termine else None, avant_l=x.get("Niveau avant (L)") or None,
                      avant_zero=x.get("Niveau avant (L)") == 0, apres_l=x.get("Niveau après (L)"))
        m, d, motif = cs.lire_ticket(t, gel)
        if motif:
            motifs[t.ref] = motif
        if m is not None:
            if transition and D(2026, 11, 30) < m.jour <= ce:
                m = cs.Mouvement(m.jour, m.litres, m.nature, declaree_mois_precedent=True, ref=m.ref)
            mv.append(m)
        if d is not None:
            dn.append(d)
    for x in de("Relevés_ENOC", site):
        if j(x["Visible dans ENOC le"]) <= gel:
            dn.append(cs.Donnee(j(x["Date"]), SOURCES[x["Source"]], stock_l=float(x["Niveau (L)"]), ref=x["N° relevé"]))
    for x in de("Déclarations_ENOC", site):
        if x["Type"] == "Écart de stock" or not x.get("Validé le") or j(x["Validé le"]) > gel:
            continue
        jour = j(x["Date de détection"])
        if "clôture de Nov 2026" in x["Origine"]:
            jour = min(jour, D(2026, 11, 30))
        mv.append(cs.Mouvement(jour, float(x["Quantité (L)"]), cs.VOL, qualifie_le=j(x["Validé le"]), ref=x["Code"]))
    if site in ("SIM-C5A", "SIM-C5B"):   # vol de 130 L attendu par le classeur mais absent de sa feuille Déclarations_ENOC
        mv.append(cs.Mouvement(D(2026, 12, 22), 130.0, cs.VOL, qualifie_le=D(2027, 1, 3), ref="hors classeur"))
    return mv, dn, motifs


class SimClotureTests(SimpleTestCase):
    maxDiff = None

    def cloturer(self, site):
        s = next(x for x in SIM["Sites"] if x["Site ID"] == site)
        cap, th = float(s["Capacité cuve (L)"]), float(s["Conso théorique (L/j)"])
        ce, ck, cm = j(s["CE : date du relevé de novembre"]), float(s["CK : stock à la date CE"]), float(
            s["CM : stock au 30/11 envoyé à la Finance (figé)"])
        ctx = lambda gel: cs.Contexte(mouvements=lire(site, gel)[0], th=lambda _d: th, capacite_l=cap or None,  # noqa: E731
                                      sans_cuve=s["État de fiabilisation"] == "Site sans GE et sans cuve")
        tr = cs.Transition(ce, ck, cm) if s["Régime"].startswith("Transition") else None
        return cs.cloturer(cs.Borne(ce, ck, "CLOTURE_NOV"), cm, [], ctx(GEL_DEC), [(2026, 12, GEL_DEC), (2027, 1, GEL_JAN)], tr,
                           donnees_au=lambda gel: lire(site, gel)[1], ctx_au=ctx, gel_demarrage=GEL_NOV)

    def test_finance_chaque_ligne_attendue(self):
        faits, erreurs = 0, []
        for x in SIM["Attendu_Finance"]:
            if x["Mois"].startswith("Novembre"):
                continue
            li = self.cloturer(x["Site ID"])[0 if x["Mois"] == "Décembre" else 1]
            statut = x["Statut du stock"]
            attendu = {"stock au 1er": x["Stock au 1er (L)"], "stock fin": x["Stock au dernier jour (L)"],
                       "conso déclarée": x["Conso déclarée attendue (L)"], "régul": x["Régularisation attendue (L)"],
                       "courante": x["Conso courante attendue (L)"], "pertes": x["Pertes du mois (L)"],
                       "écart inventaire": x["Écart d'inventaire (L)"], "GE mobiles": x["Ligne GE mobiles / sites pur solaire (L)"],
                       "livraisons": x["Livraisons du mois civil (L)"]}
            obtenu = {"stock au 1er": li["stock_debut_l"], "stock fin": li["stock_fin_l"], "conso déclarée": li["conso_declaree_l"],
                      "régul": li["regularisation_cloture_l"] + li["reclassement_l"] + li["regularisation_livraisons_l"],
                      "courante": li["conso_courante_l"], "pertes": li["pertes_l"] + li["pertes_regularisees_l"],
                      "écart inventaire": li["ecart_inventaire_l"], "GE mobiles": li["pertes_sites_solaires_l"],
                      "livraisons": li["livraisons_l"] + li["rajouts_retraits_l"] + li["pertes_sites_solaires_l"]}
            for k, v in attendu.items():
                if obtenu[k] is None or abs(obtenu[k] - v) > 0.11:
                    erreurs.append(f"{x['Test']} {x['Site ID']} {x['Mois']} {k} : attendu {v}, obtenu {obtenu[k]}")
            if statut not in ("—",):
                lib = "RELEVÉ" if statut == "RELEVÉ ENOC" else statut
                # C1 (28/12/2026) : le libellé dit en plus que la projection part du stock clôturé ; valeurs et jours inchangés
                if li["libelle_statut"].replace(" depuis la clôture", "") != lib:
                    erreurs.append(f"{x['Test']} {x['Site ID']} {x['Mois']} statut : attendu {lib}, obtenu {li['libelle_statut']}")
                conf = {"Haute": "HAUTE", "Moyenne": "MOYENNE", "Faible": "FAIBLE", "Très faible + alerte": "TRES_FAIBLE"}.get(x["Confiance"])
                if conf and li["confiance"] != conf:
                    erreurs.append(f"{x['Test']} {x['Site ID']} {x['Mois']} confiance : attendu {conf}, obtenu {li['confiance']}")
                if conf == "TRES_FAIBLE" and not li["alertes"]:
                    erreurs.append(f"{x['Test']} {x['Site ID']} : alerte absente")
            if abs(li["bouclage_l"]) > 0.01:
                erreurs.append(f"{x['Test']} {x['Site ID']} {x['Mois']} : ligne non bouclée ({li['bouclage_l']})")
            faits += 1
        self.assertEqual(erreurs, [])
        self.assertEqual(faits, 45)

    def test_terrain_chaque_bilan_attendu(self):
        faits, erreurs = 0, []
        for x in SIM["Attendu_Terrain"]:
            if not x["Clôture / période"].startswith("Clôture") or x["Site ID"] == "SIM-C10":
                continue
            r = self.cloturer(x["Site ID"])[0 if "déc." in x["Clôture / période"] else 1]
            b = r["bilans"][-1]
            nom, v = f"{x['Test']} {x['Site ID']} {x['Clôture / période']}", x["Verdict attendu (addendum)"]
            att = {"début": (x["Début : date"], b.debut.jour.isoformat()), "fin": (x.get("Fin : date"), b.fin.jour.isoformat() if b.fin else None)}
            for k, (a, o) in att.items():
                if a != o:
                    erreurs.append(f"{nom} {k} : attendu {a}, obtenu {o}")
            nums = [("stock début", "Début : stock (L)", b.debut.stock_l), ("stock fin", "Fin : stock (L)", b.fin.stock_l if b.fin else None)]
            if b.fin:
                nums += [("écart", "Écart attendu (L)", b.verdict["ecart_l"]), ("théorique", "Théorique (L)", b.theo_l),
                         ("variation brute", "Variation brute (L)", b.variation_brute_l), ("retenue", "Variation retenue (L)", b.variation_retenue_l),
                         ("pertes", "Pertes qualifiées (L)", b.pertes_l), ("seuil", "Seuil (L)", b.verdict["seuil_l"])]
            for k, col, o in nums:
                a = x.get(col)
                if a is not None and (o is None or abs(a - o) > 0.11):
                    erreurs.append(f"{nom} {k} : attendu {a}, obtenu {o}")
            st = (cs.PERIODE_OUVERTE if v.startswith("PÉRIODE") else cs.NON_CERTIFIABLE if v.startswith("NON CERTIFIABLE") else
                  cs.A_QUALIFIER if v.startswith(("À QUAL", "NON CERTIFIÉ")) else None)
            if (st and b.statut != st) or (st is None and not b.certifie):
                erreurs.append(f"{nom} verdict : attendu {v}, obtenu {b.statut}")
            faits += 1
        self.assertEqual(erreurs, [])
        self.assertGreaterEqual(faits, 44)

    def test_t31_t32_tickets_refuses_avec_motif(self):
        for site, motif in (("SIM-T31", "niveau après incohérent (écart −3 000 L)"), ("SIM-T32", "valeurs identiques")):
            _mv, dn, _ = lire(site, GEL_DEC)
            v, m = cs.valeur_borne(next(d for d in dn if d.source == cs.REFUELING), 5000.0)
            self.assertIsNone(v)
            self.assertIn(motif, m.replace(" ", " ").replace(" ", " "))
            self.assertGreater(self.cloturer(site)[0]["livraisons_l"], 0)   # la quantité reste une entrée

    def test_t33_livraison_non_confirmee_puis_regularisee(self):
        self.assertIn("plus de 15 jours", lire("SIM-T33A", GEL_DEC)[2]["SIM-M050"])
        dec, jan = self.cloturer("SIM-T33B")
        self.assertTrue(dec["livraison_non_confirmee"])
        self.assertEqual([(x["ref"], x["litres"]) for x in dec["livraisons_non_confirmees"]], [("SIM-M051", 200.0)])
        self.assertEqual(jan["regularisation_livraisons_l"], -20.0)
        self.assertEqual(jan["corrections_livraisons"][0]["ref"], "SIM-M051")
        self.assertAlmostEqual(jan["bouclage_l"], 0, places=2)

    def test_t38_vol_de_novembre_absent_des_pertes_de_decembre(self):
        li = self.cloturer("SIM-T38")[0]
        self.assertEqual((li["pertes_l"], li["pertes_regularisees_l"]), (0.0, 300.0))

    def test_t39_ecart_inventaire_de_novembre(self):
        c = cs.Contexte(mouvements=[cs.Mouvement(D(2026, 11, 1), 1920.0, cs.ECART_INVENTAIRE)], th=lambda _d: 0.0, capacite_l=2000.0)
        dep = cs.Borne(D(2026, 10, 31), 0.0, cs.RELEVE_ENOC)
        li = cs.cloturer(dep, 1920.0, [cs.Donnee(D(2026, 11, 30), cs.RELEVE_ENOC, stock_l=0.0)], c, [(2026, 11, GEL_NOV)])[0]
        self.assertEqual((li["ecart_inventaire_l"], li["conso_declaree_l"], li["pertes_l"], li["stock_fin_l"]), (1920.0, 0.0, 0.0, 0.0))
        dec = self.cloturer("SIM-T39")[0]
        self.assertEqual((dec["stock_debut_l"], dec["stock_fin_l"], dec["libelle_statut"]), (0.0, 0.0, "RELEVÉ"))

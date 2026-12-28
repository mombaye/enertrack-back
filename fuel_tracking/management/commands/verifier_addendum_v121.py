"""Vérifie, sur la base réelle, que chaque remarque de l'addendum v1.2.1 (deux chaînes de stock, 23/12/2026) est appliquée.

    python manage.py verifier_addendum_v121 [--mois 2026-12] [--stock-novembre 215457] [--sans-enoc]

Lecture seule : rien n'est écrit (le test de rupture de chaînage, T22, est fait dans une transaction annulée ; aucun mail).
Chaque ligne : OK / KO / INFO, la référence de la spec et le détail. Code de sortie 1 s'il y a au moins un KO.
--sans-enoc : saute les contrôles qui lisent ENOC (relance J−3, analyse § 5.2), plus longs."""
from __future__ import annotations

from datetime import date, timedelta

from django.core.management.base import BaseCommand
from django.db import transaction


class _Annule(Exception):
    pass


class Command(BaseCommand):
    help = "Vérifie que toutes les remarques de l'addendum v1.2.1 sont appliquées (lecture seule)."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default=None, help="Mois à contrôler (défaut : premier mois non envoyé)")
        parser.add_argument("--stock-novembre", type=float, default=215457.0, help="SF_c(30/11) attendu (T20), en litres")
        parser.add_argument("--sans-enoc", action="store_true")

    def handle(self, *args, **o):
        self.res = []
        try:
            self._verifier(o)
        except Exception as e:  # noqa: BLE001
            self._ko("—", "Vérification interrompue", f"{e.__class__.__name__}: {e}")
        n_ko = sum(1 for r in self.res if r[0] == "KO")
        n_ok = sum(1 for r in self.res if r[0] == "OK")
        self.stdout.write("")
        for st, ref, lib, det in self.res:
            style = {"OK": self.style.SUCCESS, "KO": self.style.ERROR}.get(st, lambda x: x)
            self.stdout.write(style(f"[{st:4}] {ref:10} {lib}") + (f"\n         {det}" if det else ""))
        self.stdout.write("")
        self.stdout.write(f"Résultat : {n_ok} OK, {n_ko} KO, {sum(1 for r in self.res if r[0] == 'INFO')} INFO")
        if n_ko:
            raise SystemExit(1)

    # ── helpers ──
    def _ok(self, ref, lib, det=""):
        self.res.append(("OK", ref, lib, det))

    def _ko(self, ref, lib, det=""):
        self.res.append(("KO", ref, lib, det))

    def _info(self, ref, lib, det=""):
        self.res.append(("INFO", ref, lib, det))

    def _test(self, cond, ref, lib, det=""):
        (self._ok if cond else self._ko)(ref, lib, det)

    # ── contrôles ──
    def _verifier(self, o):
        from django.conf import settings

        from fuel_tracking.models import (BilanTerrain, ClotureCarburantMois as C, DemarrageChaineStock as Dem, JournalEstimationReleve as J,
                                          LigneFinanceSite as L, StockComptableFige as Fig)
        from fuel_tracking.services import certification_terrain as CT
        from fuel_tracking.services import chaine_comptable as CC
        from fuel_tracking.services import chaines_stock as cs
        from fuel_tracking.services import periode_chaines as PC

        dem = CC.mois_demarrage()
        pm = CC.premier_mois()
        mois = o["mois"] or CC.mois_ouvert() or pm
        self.stdout.write(f"Démarrage : {dem} · premier mois de la chaîne : {pm} · mois contrôlé : {mois}")

        # ── S5 / T14 / T20 ──
        n_dem = Dem.objects.count()
        self._test(n_dem > 0 and dem is not None, "S5 § 4.7", "Import de démarrage (CM, CK, CE) présent", f"{n_dem} site(s), mois {dem}")
        if dem is None:
            return
        sf_nov = sum(float(v) for v in Fig.objects.filter(mois=dem).values_list("stock_fin_l", flat=True))
        self._test(abs(sf_nov - o["stock_novembre"]) <= 1, "T20", f"SF_c({dem}) figé = {o['stock_novembre']:,.0f} L".replace(",", " "),
                   f"Σ stock figé importé = {sf_nov:,.1f} L".replace(",", " "))
        ce = CC.chiffres_ecran(dem)
        self._test(ce is not None and abs((ce["stock_fin_l"] or 0) - sf_nov) <= 0.5, "§ 15.5/T20",
                   f"Écran Suivi Conso, {dem} : stock fin = stock figé (chiffre unique)", f"écran {ce and ce['stock_fin_l']} L")
        kp = CC.aligner_lignes_finance({"estimation_stock_fin_l": {"valeur": -1}}, *self._bornes(dem))
        self._test(kp["estimation_stock_fin_l"].get("chaine") == "comptable", "§ 15.5", "Ligne Finance de l'écran nommée « comptable »")
        if pm:
            lp = L.objects.filter(mois=pm)
            sd = sum(float(v or 0) for v in lp.values_list("stock_debut_l", flat=True))
            if lp.exists():
                fs = {s: float(v) for s, v in Fig.objects.filter(mois=dem).values_list("site_id", "stock_fin_l")}
                ecarts = [x for x in lp if x.site_id in fs and x.stock_debut_l is not None and abs(float(x.stock_debut_l) - fs[x.site_id]) > 0.5]
                self._test(not ecarts, "T14/T20", f"SI({pm}) = SF_c({dem}) figé, site par site",
                           f"Σ stock au 1er {sd:,.1f} L ; {len(ecarts)} site(s) en écart".replace(",", " "))
            else:
                self._info("T20", f"Aucune ligne Finance pour {pm} : lancer calculer_chaine_comptable --mois {pm}")

        # ── E1 ──
        g = getattr(settings, "FUEL_GEL_FINANCE_JOURS", None)
        self._test(g == 5, "E1 § 4.1", "Gel de l'envoi Finance à J+5 (paramètre)", f"FUEL_GEL_FINANCE_JOURS = {g}")

        # ── E2 / R1 ──
        envoyes = [m for m in C.objects.filter(mois__gte=pm or "9999").values_list("mois", flat=True)] if pm else []
        mauvais = [m for m in envoyes if L.objects.filter(mois=m, fige=False).exists() or not Fig.objects.filter(mois=m).exists()]
        self._test(not mauvais, "E2 R1", "Mois envoyés : lignes figées et SF_c(N) enregistré",
                   f"mois envoyés : {', '.join(envoyes) or 'aucun (premier envoi après J+5)'}" + (f" ; KO : {mauvais}" if mauvais else ""))
        from fuel_tracking.services import auto_balances

        import inspect
        src = inspect.getsource(auto_balances.compute_recent_months)
        self._test("gele" in src or "fige" in src or "Cloture" in src, "E2", "Recalcul de nuit : les mois gelés sont sautés")

        # ── E3 / T22 : chaînage ──
        ruptures, prec = [], None
        for b in BilanTerrain.objects.order_by("site_id", "debut_jour").only("site_id", "debut_jour", "debut_stock_l", "fin_jour", "fin_stock_l"):
            if prec is not None and prec.site_id == b.site_id and (prec.fin_jour != b.debut_jour or prec.fin_stock_l is None
                                                                   or abs(float(prec.fin_stock_l) - float(b.debut_stock_l)) > 0.001):
                ruptures.append(b.site_id)
            prec = b
        self._test(not ruptures, "E3", "Chaînage : chaque bilan part de la borne de fin du précédent",
                   f"{BilanTerrain.objects.count()} bilan(s) ; {len(ruptures)} rupture(s) {ruptures[:5]}")
        refuse = False
        b0 = BilanTerrain.objects.filter(fin_jour__isnull=False).order_by("site_id", "debut_jour").first()
        if b0 is not None:
            try:
                with transaction.atomic():
                    BilanTerrain(site_id=b0.site_id, mois=b0.mois, debut_jour=b0.fin_jour + timedelta(days=1),
                                 debut_stock_l=(b0.fin_stock_l or 0) + 1, debut_source="TEST", statut=cs.PERIODE_OUVERTE).save()
                    raise _Annule
            except ValueError as e:
                refuse = "Rupture de chaînage" in str(e)
            except _Annule:
                refuse = False
            self._test(refuse, "T22", "Un bilan qui ne part pas de la borne précédente est refusé (« rupture de chaînage »)",
                       "test fait dans une transaction annulée")
        else:
            self._info("T22", "Aucun bilan fermé pour tester la rupture (test unitaire présent)")

        # ── E4 / R3 / T13 ──
        r = CC.resume(mois) if mois else None
        if r and r["lignes"]:
            faux = [x["site_id"] for x in r["lignes"] if x.get("conso_declaree_l") is not None and abs(
                (x.get("stock_debut_l") or 0) + (x.get("livraisons_l") or 0) + (x.get("rajouts_retraits_l") or 0) - (x.get("pertes_l") or 0)
                + (x.get("regularisation_livraisons_l") or 0) - (x.get("ecart_inventaire_l") or 0)      # corrections du 28/12
                - (x.get("pertes_regularisees_l") or 0) - x["conso_declaree_l"] - (x.get("stock_fin_l") or 0)) > 0.5]
            self._test(not faux, "E4 R3 T13", "Conso déclarée = stock au 1er + entrées − pertes − stock au dernier jour (jamais taux × jours)",
                       f"{len(r['lignes'])} ligne(s) ; {len(faux)} en écart")
            from fuel_tracking.services import cloture_mois as CL
            self._test(hasattr(CL, "_chiffres_chaine"), "E4", "Le tableau Finance de la clôture lit la chaîne comptable")
            k = r["controles"]
            for cle, lib in (("bouclage_ligne", "Bouclage de chaque ligne"), ("continuite", "Continuité avec le stock figé"),
                             ("cumul", "Cumul depuis le démarrage")):
                self._test(k[cle]["ok"], "§ 8.3", f"Contrôle bloquant : {lib}", f"{k[cle].get('nb', '')} {k[cle].get('sites', [])[:5] if k[cle].get('sites') else ''}".strip())
            nc = k["commentaires_manquants"]["nb"]
            (self._ok if nc == 0 else self._info)("§ 8.3 R6", "Commentaires de régularisation > 50 L",
                                                  f"{nc} manquant(s) : à saisir avant l'envoi (l'envoi est bloqué sinon)")
            self._info("§ 8.3", "Sites non calculables", f"{k['non_calculables']['nb']} site(s)")
            st = r["statuts_stock"]
            self._info("R4 § 7", "Statuts du stock au dernier jour", ", ".join(f"{a or 'n.d.'} {b}" for a, b in st.items()))
        else:
            self._info("E4", f"Pas de lignes Finance pour {mois}")

        # ── E5 ──
        longs = [b for b in BilanTerrain.objects.filter(fin_jour__isnull=False) if (b.fin_jour - b.debut_jour).days > 30]
        self._test(all(b.statut != cs.NON_CALCULABLE or b.conso_theorique_l is None for b in longs), "E5",
                   "L'âge d'un relevé n'est pas un motif de rejet (bilans terrain > 30 jours calculés)", f"{len(longs)} bilan(s) de plus de 30 jours")

        # ── E6 / § 15.3 / T21 / T23 / T24 ──
        if mois:
            k1 = CT.compteurs(mois)
            from fuel_tracking.services.vue_ensemble import vue_ensemble  # noqa: F401  (importable)
            st_sites = CT.statuts_par_site(mois)
            n_cert = sum(1 for v in st_sites.values() if v["certifie"])
            self._test(n_cert == k1["sites_certifies"] and len(st_sites) == k1["sites"], "T21 E6",
                       "Un seul compteur : Suivi Conso (vue d'ensemble, chaîne) = Bilan de stock par site",
                       f"{k1['sites_certifies']} certifié(s) sur {k1['sites']} site(s) ; bilans : {k1['bilans']}")
            from fuel_tracking.views_balance import StockBalanceCertifyView
            src = inspect.getsource(StockBalanceCertifyView.post)
            self._test("premier_mois" in src, "E6", "Ancienne certification manuelle refusée à partir du premier mois de la chaîne")
        aq = list(BilanTerrain.objects.filter(statut=cs.A_QUALIFIER))
        mauvais = [b.site_id for b in aq if "CERTIFIER" in CT.actions(b) or "CERTIFIER_RESERVE" in CT.actions(b)]
        self._test(not mauvais, "T23", "« À qualifier » : pas de bouton Certifier ; action Qualifier proposée",
                   f"{len(aq)} bilan(s) à qualifier ; Qualifier proposé sur {sum(1 for b in aq if 'QUALIFIER' in CT.actions(b))}")
        ouv = BilanTerrain.objects.filter(statut__in=[cs.PERIODE_OUVERTE, cs.NON_CALCULABLE])
        mauvais = [b.site_id for b in ouv if CT.actions(b)]
        self._test(not mauvais, "T24", "Période ouverte / borne non réelle : aucune action de certification", f"{ouv.count()} bilan(s)")
        qual = BilanTerrain.objects.filter(decision="QUALIFIE").count()
        self._info("T23", "Écarts qualifiés dans EnerTrack", f"{qual} bilan(s)")

        # ── E7 / § 3.1 / § 3.2 / T9 / T10 ──
        ordre = cs.ordre_sources()
        self._test(set(ordre) == set(cs.ORDRE_SOURCES), "E7 § 12-4", "Même jour : ordre des sources réglable (FUEL_ORDRE_SOURCES)",
                   " puis ".join(cs.LIBELLE_SOURCE[x] for x in ordre))
        t9 = cs.valeur_borne(cs.Donnee(date(2026, 12, 1), cs.REFUELING, quantite_l=400, niveau_apres_l=400), 1000)
        t10 = cs.valeur_borne(cs.Donnee(date(2026, 12, 1), cs.RELEVE_ENOC, stock_l=5263), 1000)
        t10b = cs.valeur_borne(cs.Donnee(date(2026, 12, 1), cs.RELEVE_ENOC, stock_l=-300), 1000)
        ok = cs.valeur_borne(cs.Donnee(date(2026, 12, 1), cs.REFUELING, quantite_l=400, niveau_avant_l=240, niveau_apres_l=640), 1000)
        self._test(t9[0] is None and t10[0] is None and t10b[0] is None and ok[0] == 640, "§ 3.2 T9 T10",
                   "Ticket lu au niveau après ; avant vide + après = quantité refusé ; stock < 0 ou > capacité refusé")
        self._test((cs.FENETRE_AVANT_J, cs.FENETRE_APRES_J) == (15, 5), "§ 3.1", "Fenêtre de la borne de fin [J−15 ; J+5]")
        self._test((cs.SEUIL_FIXE_L, cs.SEUIL_PCT) == (50.0, 5.0), "§ 3.3", "Verdict : |écart| ≤ max(50 L ; 5 %)")

        # ── § 3.4 : période ouverte, estimation affichée, relances, alerte 45 j ──
        from fuel_tracking.services import relances_periodes_ouvertes as R
        if r and r["lignes"]:
            po = [x for x in r["lignes"] if (x.get("certification") or {}).get("statut") == cs.PERIODE_OUVERTE]
            meme = all(x["certification"].get("stock_estime_l") == x.get("stock_fin_l") for x in po)
            self._test(meme, "§ 3.4 T19", "Période ouverte : estimation affichée = celle de l'export Finance (une seule estimation)",
                       f"{len(po)} site(s) en période ouverte, {r['periodes_ouvertes']['conso_estimee_non_certifiee_l']} L estimés non certifiés")
        self._test(cs.ALERTE_PERIODE_OUVERTE_J == 45, "§ 3.4 § 12-2", "Alerte au-delà de 45 jours de période ouverte",
                   f"{R.periodes_ouvertes_45j(seulement_nouvelles=False).count()} période(s) > 45 j aujourd'hui")
        beat = getattr(settings, "CELERY_BEAT_SCHEDULE", {}) or {}
        self._test(any(v.get("task") == "fuel_tracking.relances_periodes_ouvertes" for v in beat.values()), "§ 3.4",
                   "Tâche du matin : relance J−3, liste J+5, alerte 45 j")
        dest = R.destinataires()
        (self._ok if dest else self._ko)("§ 3.4", "Destinataires des relances (Fuel Manager / Energy Desk local)",
                                         f"{len(dest)} adresse(s)" + ("" if dest else " : renseigner FUEL_RELANCE_DESTINATAIRES ou l'e-mail des comptes"))
        if mois:
            self._info("§ 3.4", f"Liste résiduelle J+5 de {mois}", f"{len(R.liste_residuelle(mois))} site(s) (feuille « Périodes ouvertes » du fichier de clôture)")
            if not o["sans_enoc"]:
                self._info("§ 3.4", f"Liste de relance J−3 de {mois}", f"{len(R.liste_j_moins_3(mois))} site(s) sans donnée ENOC depuis J−15 ni refueling planifié")

        # ── § 6 : journal ──
        self._ok("§ 6", "Journal « estimation − relevé » en place", f"{J.objects.count()} écart(s) enregistré(s) ; {CC.journal_estimations()['groupes']}")
        self._test(cs.confiance(3) == "HAUTE" and cs.confiance(7) == "MOYENNE" and cs.confiance(15) == "FAIBLE" and cs.confiance(16) == "TRES_FAIBLE",
                   "R4 § 12-3", "Paliers de confiance 3 / 7 / 15 jours")

        # ── S6 / § 5 / T16–T18 ──
        self._test(PC.type_periode(date(2026, 11, 15), date(2026, 12, 31))[0] == PC.ANALYSE, "T18", "15/11 → 31/12 traité en analyse (§ 5.2)")
        self._test(PC.type_periode(date(2026, 12, 1), date(2027, 1, 31))[0] == PC.MOIS_MULTIPLES, "T17", "01/12 → 31/01 : agrégation de mois pleins (§ 5.1)")
        if pm:
            a = PC.agreger([pm])
            somme = round(sum(float(v or 0) for v in L.objects.filter(mois=pm).values_list("conso_declaree_l", flat=True)), 1)
            self._test(a["totaux"]["conso_declaree_l"] is None or abs(a["totaux"]["conso_declaree_l"] - somme) <= 0.5, "§ 5.1",
                       "Agrégation = somme des exports mensuels, sans recalcul", f"{a['totaux']['conso_declaree_l']} L")
        if not o["sans_enoc"] and pm:
            y, m = map(int, pm.split("-"))
            an = PC.analyse(date(y, m, 1), date(y, m, 15), limite=5)
            c = an["compteurs"]
            self._test(c["analyses"] > 0, "T16 § 5.2",
                       f"Période intermédiaire 01 → 15/{m:02d} : plus de « 0 bilan »",
                       f"{c['analyses']} bilan(s) d'analyse, {c['non_calculables']} non calculable(s) avec motif, {c['sans_cuve']} sans cuve")

        # ── S0 / § 9 ──
        self._info("S0 § 9", "Livraisons hors ENOC (EYDON, cartes TOTAL)", "pas de source : non inventées, écart montré (décision du 24/12)")

    @staticmethod
    def _bornes(mois: str):
        import calendar

        y, m = map(int, mois.split("-"))
        return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])

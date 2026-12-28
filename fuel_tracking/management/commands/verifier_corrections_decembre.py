"""Vérifie sur la base réelle les corrections demandées le 28/12/2026 pour la clôture de décembre : P1-1 à P1-15, puis C1 à C6
et A1 à A7 (corrections restantes). Lecture seule.

    python manage.py verifier_corrections_decembre [--mois 2026-12] [--fin-analyse 2026-12-09] [--csv-ge-arret /tmp/ge_a_0h.csv]

Chaque ligne : OK / KO / INFO. Un KO « donnée » (import pas encore fait) dit quelle commande lancer."""
from __future__ import annotations

import re
from datetime import date, timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from fuel_tracking.services import chaines_stock as cs

FINANCE_NOV = {"estimation_conso_mois_l": 123054, "estimation_stock_fin_l": 215457, "estimation_stock_fin_prec_l": 221298,
               "estimation_livraison_l": 192625, "ecart_theorique_l": 31584, "vol_probable_l": 35403}


def _l(v) -> str:
    return "n.d." if v is None else f"{v:,.0f} L".replace(",", " ")


class Command(BaseCommand):
    help = "Vérifie P1-1 à P1-15, C1 à C6 et A1 à A7 sur la base réelle (lecture seule)."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-12")
        parser.add_argument("--fin-analyse", default="2026-12-09")
        parser.add_argument("--csv-ge-arret", default=None, help="Écrit la liste des GE à 0 L ce mois-ci alors que le site a consommé en novembre.")

    def dire(self, ok, ref, lib, det=""):
        st = "INFO" if ok is None else "OK" if ok else "KO"
        self.n[st] += 1
        style = {"OK": self.style.SUCCESS, "KO": self.style.ERROR}.get(st, lambda x: x)
        self.stdout.write(style(f"[{st:4}] {ref:6} {lib}") + (f"\n         {det}" if det else ""))

    def handle(self, *args, **o):
        self.n = {"OK": 0, "KO": 0, "INFO": 0}
        for f in (self.novembre, self.finance, self.tickets, self.vols, self.controle, self.moteur, self.points_p2, self.corrections_c, self.corrections_a):
            try:
                f(o)
            except Exception as e:  # noqa: BLE001 — un contrôle en erreur n'arrête pas les autres
                self.dire(False, "—", f"Contrôle interrompu ({f.__name__})", f"{e.__class__.__name__}: {e}")
        self.stdout.write(f"\nRésultat : {self.n['OK']} OK, {self.n['KO']} KO, {self.n['INFO']} INFO")
        if self.n["KO"]:
            raise SystemExit(1)

    def novembre(self, o):
        from fuel_tracking.models import DemarrageChaineStock as Dem, LigneFinanceSite as L, StockComptableFige as Fig
        from fuel_tracking.services import chaine_comptable as CC

        dem = CC.mois_demarrage()
        c = (CC.chiffres_ecran(dem) if dem else None) or {}
        noms = {"estimation_conso_mois_l": "conso_declaree_l", "estimation_stock_fin_l": "stock_fin_l", "estimation_stock_fin_prec_l": "stock_debut_l",
                "estimation_livraison_l": "livraisons_l", "ecart_theorique_l": "ecart_inventaire_l", "vol_probable_l": "vol_a_instruire_l"}
        faux = [f"{k} {_l(c.get(noms[k]))} au lieu de {_l(v)}" for k, v in FINANCE_NOV.items() if c.get(noms[k]) is None or abs(c[noms[k]] - v) > 1]
        self.dire(not faux, "P1-1 ", "Novembre clôturé : 6 lignes de la Finance, verrouillées",
                  " ; ".join(faux) + (" → importer Import_S5_cloture_novembre_2026.xlsx (version du 28/12)" if faux else ""))
        fb = [float(v) for v in Dem.objects.filter(mois_cloture=dem, conso_finance_l__isnull=False).values_list("conso_finance_l", flat=True)]
        bon = bool(fb) and abs(sum(fb) - FINANCE_NOV["estimation_conso_mois_l"]) <= 1
        self.dire(bon, "P1-1 ", "Conso de novembre par site (colonne K du fichier du 28/12)",
                  f"{len(fb)} site(s), {_l(sum(fb))}" if fb else "absente : l'ancien fichier du 24/12 a été importé → importer la version du 28/12 (3 432 lignes)")
        fig = {s: float(v) for s, v in Fig.objects.filter(mois=dem).values_list("site_id", "stock_fin_l")}
        lf = {x.site_id: x for x in L.objects.filter(mois=o["mois"])}
        ec = [s for s, x in lf.items() if x.stock_debut_l is not None and s in fig and abs(float(x.stock_debut_l) - fig[s]) > .5]
        absents = [s for s in fig if s not in lf]
        tot = sum(float(x.stock_debut_l or 0) for x in lf.values())
        self.dire(bool(lf) and not ec and not absents, "P1-1 ", f"Stock au 1er de {o['mois']} = stock figé de {dem}, site par site (T14, T20)",
                  f"{_l(tot)} ; {len(ec)} écart(s), {len(absents)} site(s) sans ligne" + (f" → calculer_chaine_comptable --mois {o['mois']}" if absents or not lf else ""))
        apres = Dem.objects.filter(releve_posterieur=True)
        r = CC.resume(o["mois"])
        x = r.get("demarrage") or {}
        self.dire(bool(lf) and bool(x), "P1-12 ", "Transition site par site : écart entre les deux chaînes, déclarées en novembre, alertes CK",
                  f"{apres.count()} site(s) relevés après le 30/11 ; synthèse : { {k: v for k, v in x.items() if not isinstance(v, list)} }")
        t = r["totaux"]
        self.dire(None, "P1-6 ", "Régularisations du mois", f"clôture de novembre {_l(t['regularisation_cloture_l'])} (attendu environ −9 400 L) ; livraisons "
                  f"{_l(t['regularisation_livraisons_l'])} ; commentaires manquants : {r['controles']['commentaires_manquants']['nb']} site(s)")

    def finance(self, o):
        from fuel_tracking.services import chaine_comptable as CC
        from fuel_tracking.services import cloture_mois as CL

        r = CC.resume(o["mois"])
        k, t = r["controles"], r["totaux"]
        ok = bool(r["lignes"]) and all(k[c]["ok"] for c in ("bouclage_ligne", "continuite", "cumul"))
        self.dire(ok, "P1-2 ", "Conso par le bilan de stock ; bouclage, continuité et cumul à 0 L",
                  f"{_l(t['stock_debut_l'])} + {_l(t['livraisons_l'])} → conso {_l(t['conso_declaree_l'])}, stock fin {_l(t['stock_fin_l'])} ; "
                  f"bouclage {k['bouclage_ligne']['nb']}, continuité {k['continuite']['nb']}, cumul {k['cumul']['ecart_l']} L")
        nc = k["non_calculables"]
        sans = [x["site_id"] for x in r["lignes"] if x.get("statut_stock") == "NON_CALCULABLE" and not (x.get("phrase") or "").strip()]
        cuves = [x for x in r["lignes"] if x.get("statut_stock") != "PAS_DE_BILAN"]
        meth = {}
        for x in cuves:
            k_ = "non calculable" if x.get("statut_stock") == "NON_CALCULABLE" else (x.get("conso_theorique_methode") or "n.d.")
            meth[k_] = meth.get(k_, 0) + 1
        self.dire(bool(cuves) and 2 * nc["nb"] <= len(cuves), "P1-3 ", "Le stock au dernier jour est calculé pour la majorité des sites avec cuve",
                  f"{len(cuves) - nc['nb']} sur {len(cuves)} ; méthode : {meth}" + ("" if 2 * nc["nb"] <= len(cuves) else
                  f" → diagnose_conso_theorique --mois {o['mois']} donne le maillon qui bloque"))
        from fuel_tracking.models import DemarrageChaineStock as Dem

        nov = {s: float(v) for s, v in Dem.objects.filter(conso_finance_l__gt=0).values_list("site_id", "conso_finance_l")}
        zero = sorted((x["site_id"] for x in cuves if x.get("conso_theorique_mois_l") == 0 and nov.get(x["site_id"], 0) > 50),
                      key=lambda s: -nov[s])
        self.ge_arret(o, zero, nov, {x["site_id"]: x for x in cuves})
        self.dire(bool(r["lignes"]) and not sans, "P1-3 ", "Stock au dernier jour : statut, confiance, et motif quand il n'est pas calculable",
                  f"{r['statuts_stock']} ; confiance {r['confiance']} ; non calculables {nc['nb']} {nc['sites'][:8]}")
        ok, motifs = CL.envoi_autorise(o["mois"])
        self.dire(None, "P1-7 ", "Bouton « Envoyer à la Finance »", "actif" if ok else "bloqué : " + " ; ".join(motifs))

    def ge_arret(self, o, zero, nov, lignes):
        """0 L théorique ce mois-ci malgré une conso en novembre : heures vues dans les deux mois (toutes sources FMS du GE).
        Mêmes jours et même seuil que le calcul : jours passés seulement, valeurs de 0 à 24 h, GE « en marche » à partir de 1 h."""
        from fuel_tracking.models import FuelSiteDailyFacts as F
        from fuel_tracking.services import chaine_comptable as CC

        # le contrôle porte sur tous les sites à 0 L ; la liste « à regarder », sur ceux qui ont consommé plus de 50 L en novembre
        tous = set(zero) | {s for s, x in lignes.items() if x.get("conso_theorique_mois_l") == 0}
        auj, sources = timezone.localdate(), (("alarme", "dg_on_runtime_h"), ("contrôleur", "dse_runtime_h"))
        jour_j: dict = {}      # heures du jour même : le jour n'est pas fini, le calcul ne le compte pas encore

        def heures(mois):
            out: dict = {}
            for s, j, *hs in (F.objects.filter(site_id__in=tous, date__year=int(mois[:4]), date__month=int(mois[5:7]))
                              .values_list("site_id", "date", *(c for _, c in sources))):
                for (nom, _), h in zip(sources, hs):
                    if h is None or not 0 <= h <= 24:
                        continue
                    if j >= auj:
                        jour_j[s] = max(jour_j.get(s, 0.0), float(h))
                    else:
                        d = out.setdefault(s, {})
                        d[nom] = d.get(nom, 0.0) + float(h)
            return out

        dn, dm = heures("2026-11"), heures(o["mois"])
        hn, hm = ({s: max(d.values()) for s, d in x.items()} for x in (dn, dm))

        faux = sorted(s for s in tous if (hm.get(s) or 0) >= CC.MARCHE_MIN_H)
        d = date(int(o["mois"][:4]), int(o["mois"][5:7]), 1)
        lus = CC._theo_ecran(set(faux), d, d, auj) if faux else {}
        arretes = {s for s in faux if isinstance(lus.get(s, {}).get((d.year, d.month)), CC.ArretConfirme)}
        faux = [s for s in faux if s not in arretes]

        def cas(s):
            if s in arretes:
                return "arrêt confirmé par le compteur lu sur site (alarme à vérifier)"
            if (hm.get(s) or 0) >= CC.MARCHE_MIN_H:
                return "GE en marche ce mois-ci mais 0 L compté"
            if (hm.get(s) or 0) > 0:
                return "moins de 1 h de marche ce mois-ci"
            if (jour_j.get(s) or 0) > 0:
                return "redémarré aujourd'hui (jour pas encore compté)"
            if hn.get(s) is None:
                return "aucune heure connue en novembre"
            return "déjà 0 h en novembre malgré la conso (alarme ou stock à vérifier)" if hn[s] == 0 else "0 h depuis ce mois-ci (GE arrêté ou alarme tombée)"

        par: dict = {}
        for s in zero:
            par.setdefault(cas(s), []).append(s)
        self.dire(not faux, "P1-3 ", "Aucun GE en marche n'est compté à 0 L", f"{len(faux)} site(s)" + "".join(
            f"\n         - {s} : " + ", ".join(f"{k} {h:.1f} h" for k, h in dm[s].items()) + f" ; {lignes[s].get('conso_theorique_methode') or 'méthode n.d.'}"
            for s in faux[:10]) + (f"\n         → relancer calculer_chaine_comptable --mois {o['mois']} : des heures ont pu arriver depuis le dernier calcul" if faux else ""))
        self.dire(None, "P1-3 ", "À regarder : GE à 0 h de marche ce mois-ci alors que le site a consommé plus de 50 L en novembre",
                  f"{len(zero)} site(s), {_l(sum(nov[s] for s in zero))} consommés en novembre"
                  + "".join(f"\n         - {k} : {len(v)} site(s), {_l(sum(nov[s] for s in v))} {[(s, round(nov[s])) for s in v[:8]]}" for k, v in par.items()))
        if o.get("csv_ge_arret"):
            import csv

            with open(o["csv_ge_arret"], "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(["Site", "Nom", "Région", "Conso novembre (L)", "Heures GE novembre", f"Heures GE {o['mois']}", f"Livraisons {o['mois']} (L)", "Constat"])
                for s in zero:
                    x = lignes[s]
                    w.writerow([s, x.get("site_name") or "", x.get("region") or "", round(nov[s], 1), "n.d." if hn.get(s) is None else round(hn[s], 1),
                                "n.d." if hm.get(s) is None else round(hm[s], 1), x.get("livraisons_l"), cas(s)])
            self.stdout.write(f"         liste écrite : {o['csv_ge_arret']}")

    def tickets(self, o):
        from fuel_tracking.services import chaine_comptable as CC
        from django.db.models import Q
        from fuel_tracking.models import BilanTerrain as B
        from fuel_tracking.services import certification_terrain as CT

        t31 = cs.valeur_borne(cs.Donnee(date(2026, 12, 10), cs.REFUELING, quantite_l=3020, niveau_apres_l=20, avant_zero=True), 5000)
        t32 = cs.valeur_borne(cs.Donnee(date(2026, 12, 10), cs.REFUELING, quantite_l=500, niveau_avant_l=500, niveau_apres_l=500), 5000)
        self.dire(t31[0] is None and t32[0] is None, "P1-4 ", "Tickets incohérents refusés comme borne (T31, T32)", f"{t31[1]} ; {t32[1]}")
        nc = CC.resume(o["mois"])["livraisons_non_confirmees"]
        self.dire(CC.age_max_ticket() == 15, "P1-5 ", "Tickets validés non clôturés : 15 jours au plus à la date de gel",
                  f"livraisons non confirmées comptées : {nc['sites']} site(s), {_l(nc['litres'])}")
        faux = [b.site_id for b in B.objects.filter(Q(debut_non_certifiable__gt="") | Q(fin_non_certifiable__gt="")) if CT.statut_effectif(b) in CT.CERTIFIES]
        self.dire(not faux, "P1-10 ", "Aucun bilan certifié sur une borne estimée ou non confirmée", f"{len(faux)} bilan(s) {faux[:5]}")

    def vols(self, o):
        from fuel_tracking.services import chaine_comptable as CC
        from fuel_tracking.services import declarations_cloture as DC

        r = DC.liste(CC.mois_demarrage())
        for f in r["familles"]:
            ref = "P1-8 " if f["famille"] == "ECART" else "P1-15 "
            det = f"ENOC {_l(f['litres'])} ({f['declarations']} déclarations), clôture Excel {_l(f['cloture_excel_l'])}, écart affiché {_l(f['ecart_l'])}"
            self.dire(f["declarations"] > 0, ref, f"{f['libelle']} rattachés à novembre",
                      det + ("" if f["declarations"] else " → sync_declarations_pertes_enoc"))
        d = DC.liste(o["mois"])
        intrus = [x["code"] for x in d["lignes"] if "nov" in str(x["fichier"] or "").lower()]
        self.dire(not intrus, "P1-15 ", f"Aucune déclaration de la clôture de novembre comptée en {o['mois']}", f"{len(intrus)} {intrus[:5]}")

    def controle(self, o):
        from fuel_tracking.services import controle_enoc as K

        r = K.liste(o["mois"], limite=1)
        self.dire(not r["avertissements"], "P1-9 ", "Onglet « Contrôle des données ENOC »",
                  " ; ".join(f"{x['libelle']} : {x['nombre']}" for x in r["par_type"]) + f" ; ponctions {r['ponctions']}" + " ".join(r["avertissements"]))

    def moteur(self, o):
        from fuel_tracking.services import chaine_comptable as CC
        from fuel_tracking.services import moteur_unique as MU
        from fuel_tracking.services import periode_chaines as PC
        from fuel_tracking.views_comparison import _cached_build, _cached_totals

        a, m = CC._am(o["mois"])
        d1, d2 = date(a, m, 1), date.fromisoformat(o["fin_analyse"])
        p = {"date_debut": d1.isoformat(), "date_fin": d2.isoformat()}
        _tot, kp = _cached_totals(d1, d2, p, _cached_build(d1, d2, p)["rows"])
        ind = {i["cle"]: i for i in kp["_vue"]["indicateurs"]}["conso_variation_l"]
        bloc = PC.analyse(d1, d2, limite=1)
        s = bloc["totaux"]["conso_l"]
        self.dire(ind["valeur"] is not None and s is not None and abs(ind["valeur"] - s) <= 1, "P1-11 ",
                  f"{d1:%d/%m} → {d2:%d/%m} : même variation en haut de page et dans « Chaînes de stock » (T15)", f"{_l(ind['valeur'])} / {_l(s)}")
        c = bloc["compteurs"]
        self.dire(c["analyses"] > 0, "P1-11 ", "Variation calculée pour les sites qui ont une borne de départ (T16)",
                  f"{c['analyses']} calculés, {c['non_calculables']} non calculables {c['motifs']}, {c['sans_cuve']} sans cuve")
        vals = MU.calcul(d1, d2)["sites"]
        est = [v for v in vals.values() if v.get("conso_estimee")]
        self.dire(all(v["ecart_l"] is None and not v["mesurable"] for v in est), "P1-14 ", "Fin estimée : écart non mesurable, jamais certifié (T37)",
                  f"{len(est)} site(s) estimés")
        sans = [(s_, y["nature"]) for s_, v in vals.items() for y in v.get("mouvements") or [] if not y["ref"]]
        self.dire(not sans, "P1-13 ", "Chaque mouvement porte son numéro de demande ENOC", f"{len(sans)} sans numéro {sans[:5]}")

    @staticmethod
    def base_projection(x, fin, debut):
        """C1 : d'où part la projection d'un site ; None si la ligne ne le dit pas, ou si elle part d'un relevé que la clôture a déjà corrigé."""
        lib, phrase, n = x.get("libelle_statut") or "", x.get("phrase") or "", x.get("jours_report")
        if cs.LIBELLE_SOURCE[cs.CLOTURE_FIGEE] in phrase or "depuis la clôture" in lib:
            return "la clôture figée"
        if n is None or fin + timedelta(days=n) <= debut:
            return None
        if n == 0:
            return "un relevé du dernier jour, estimé ou non confirmé"
        if "part du bilan" in phrase:
            return "un bilan mesuré, stock ramené à 0 (cuve vide probable)"
        if cs.LIBELLE_SOURCE[cs.CLOTURE_CM] in phrase:
            return f"la clôture, relevée après le {debut:%d/%m}"
        return next((f"un relevé du mois ({v})" for k, v in cs.LIBELLE_SOURCE.items() if v in phrase and k in (cs.RELEVE_ENOC, cs.GARDIENNAGE, cs.REFUELING)), None)

    def corrections_c(self, o):
        """C1 à C6 : base de projection, plancher à 0, bouclage affiché, régularisation, export Finance, conso jamais nulle."""
        from fuel_tracking.services import chaine_comptable as CC
        from fuel_tracking.services import cloture_mois as CL

        r = CC.resume(o["mois"])
        ls = {x["site_id"]: x for x in r["lignes"]}
        cle = lambda s: re.sub(r"[^A-Z0-9]+", "_", str(s or "").upper()).strip("_")  # noqa: E731
        noms = {cle(x.get("site_name")): x for x in r["lignes"]}      # la note du 28/12 cite les sites par leur nom
        k = r["controles"]
        fin = cs.dernier_jour(*CC._am(o["mois"]))
        debut = cs.dernier_jour(*cs.mois_precedent(*CC._am(o["mois"])))

        def dit(s):
            x = ls.get(s) or noms.get(cle(s))
            s = s if x is None or x["site_id"] == s else f"{x['site_id']} {s}"
            return f"{s} absent" if x is None else (f"{s} : stock 01/12 {_l(x.get('stock_debut_l'))}, fin {_l(x.get('stock_fin_l'))}, conso "
                                                    f"{_l(x.get('conso_declaree_l'))}, {x.get('libelle_statut') or x.get('phrase') or ''}")

        proj = [x for x in ls.values() if x.get("statut_stock") == "ESTIME_PROJETE"]
        bases: dict[str, list] = {}
        for x in proj:
            bases.setdefault(self.base_projection(x, fin, debut), []).append(x["site_id"])
        sans = bases.pop(None, [])
        self.dire(bool(proj) and not sans, "C1 ", "Stock projeté depuis la clôture figée, ou depuis un relevé réel plus récent",
                  f"{len(proj)} site(s) projetés : " + ", ".join(f"{len(v)} depuis {b}" for b, v in sorted(bases.items(), key=lambda z: -len(z[1])))
                  + f" ; {len(sans)} sans base {sans[:5]}\n         {dit('BOUNKILING')}\n         {dit('FATICK01')}")
        n = k["negatifs"]
        self.dire(n["ok"], "C2 ", "Aucun stock négatif, aucune conso déclarée négative (bloquant)",
                  f"{n['nb']} site(s) ; cuves probablement vides : {r['cuves_vides']}, relevés à faire : {r['releves_a_faire']}" + "".join(
                      f"\n         - {s} {ls[s].get('site_name') or ''} : {(ls[s].get('phrase') or 'motif n.d.').split('. ')[0]}" for s in n["sites"][:15] if s in ls))
        b = r["bilan"]
        self.dire(k["bilan"]["ok"], "C3 ", "Le bilan affiché boucle, sur les mêmes sites à chaque poste",
                  f"{r['sites_calcules']} site(s) calculés : " + " ".join(f"{x['signe']} {x['libelle']} {_l(x['valeur'])}" for x in b["lignes"])
                  + f" = {_l(b['somme_l'])} ; conso déclarée {_l(b['conso_declaree_l'])}, CHECK {_l(b['check_l'])} ; à part : {r['non_calculables']}")
        g = r["regularisations"]
        self.dire(abs(sum(x["litres"] for x in g.values()) - r["totaux"]["regularisation_cloture_l"]) <= 1, "C4 ",
                  "Régularisation de novembre : transition et relevé reporté (R6) séparés",
                  " ; ".join(f"{c} {_l(x['litres'])} sur {x['sites']} site(s)" for c, x in g.items()))
        try:
            nom, octets = CL.fichier_mois(o["mois"])
            ok, det = octets[:2] == b"PK", f"{nom}, {len(octets) // 1024} Ko"
        except CL.ClotureRefusee as e:
            ok, det = False, str(e)
        self.dire(ok, "C5 ", "Export Finance (les deux boutons donnent ce fichier)", det)
        z = k["conso_nulle"]
        self.dire(z["ok"], "C6 ", "Aucune conso estimée à 0 L sur un site ravitaillé",
                  f"{z['nb']} site(s) {z['sites'][:10]}" + "".join(f"\n         {dit(s)}" for s in ("FARARE", "NDIARAO", "SARE_SARA", "DIANE")))

    def corrections_a(self, o):
        """A1 à A7 : périmètre unique, non certifiables, trois natures, octobre, volumes du Contrôle, import S5, livraisons sans GE."""
        from fuel_tracking.services import chaine_comptable as CC
        from fuel_tracking.services import controle_enoc as K
        from fuel_tracking.services import declarations_cloture as DC
        from fuel_tracking.services import sources_fuel as SF
        from fuel_tracking.views_comparison import _cached_build, _cached_totals

        a, m = CC._am(o["mois"])
        dern = date(a + m // 12, m % 12 + 1, 1).toordinal() - 1

        def vue(d1, d2):
            p = {"date_debut": d1.isoformat(), "date_fin": d2.isoformat()}
            return _cached_totals(d1, d2, p, _cached_build(d1, d2, p)["rows"])[1]

        kp = vue(date(a, m, 1), date.fromordinal(dern))
        v = kp["_vue"]
        pe, ce = v["perimetre"], v["certification"]
        self.dire(pe["sites"] == ce["sites"], "A1 ", "Un seul périmètre : cascade, certification et sites à traiter",
                  f"{pe['sites']} sites, {pe['calcules']} calculés, {pe['hors_tableau']} hors tableau ; certification sur {ce['sites']} ; "
                  + " ; ".join(f"{x['sites']} {x['motif']}" + (f" {x['ids']}" if x["sites"] <= 5 else "") for x in pe["exclus"]))
        an = vue(date(a, m, 1), date.fromisoformat(o["fin_analyse"]))["_vue"]["certification"]
        self.dire(an["certifies"] is None and "non_certifiables" in (an.get("analyse") or {}), "A2 ",
                  "Période d'analyse : jamais certifiée, non certifiables hors des compteurs dans / hors seuil", f"{an.get('analyse')}")
        d = DC.liste(CC.mois_demarrage())
        zig = [f"{x['litres']:.0f} L {x['cle_nature']}" for x in d["lignes"] if x["site_id"] == "ZIG_0157"]
        nat = {x["nature"]: x for x in d["natures"]}
        vol = next(f for f in d["familles"] if f["famille"] == "VOL")
        self.dire(abs(nat["VOL"]["litres"] + nat["VIDANGE"]["litres"] - vol["litres"]) <= 1, "A3 ", "Trois natures, mêmes totaux que la vue Direction",
                  " ; ".join(f"{x['libelle']} {_l(x['litres'])} ({x['declarations']} déclarations, {x['sites']} sites)" for x in d["natures"])
                  + f" ; ZIG_0157 : {zig or 'aucune déclaration'} ; mode {d['mode']}")
        da, dm = CC._am(CC.mois_demarrage())
        nov = vue(date(da, dm, 1), date(a, m, 1).fromordinal(date(a, m, 1).toordinal() - 1)) if (da, dm) != (a, m) else {}
        prec = nov.get("estimation_conso_prec_l") or {}
        self.dire(prec.get("valeur") is not None or bool(prec.get("motif_nd")), "A4 ", "Novembre, conso du mois précédent : ligne Finance d'octobre, ou n.d. avec son motif",
                  f"{_l(prec.get('valeur'))} {prec.get('motif_nd') or ''} ; savings {_l((nov.get('savings_l') or {}).get('valeur'))}")
        c = K.liste(o["mois"], limite=1)
        nc = CC.resume(o["mois"])["livraisons_non_confirmees"]
        self.dire(None, "A5 ", "Contrôle ENOC : mêmes règles que la vue Direction, périmètre = Base GE",
                  " ; ".join(f"{x['libelle']} : {x['nombre']} ({_l(x['litres'])})" for x in c["par_type"])
                  + f" ; non confirmées, vue Direction : {nc} ; ponctions {c['ponctions']}" + "".join(f"\n         - {x}" for x in c.get("notes") or []))
        s = SF.cloture_s5()
        self.dire(bool(s) and s["complet"] and s["sites"] >= 3400, "A6 ", "Clôture de novembre importée : version du 28/12, colonne K remplie",
                  f"{s}" + ("" if s and s["sites"] >= 3400 else " → importer la version du 28/12 (3 432 sites)"))
        h = CC.resume(o["mois"])["sites_hors_ge"]
        n = next((x for x in c["par_type"] if x["type"] == K.HORS_GE), None)
        self.dire(n is not None, "A7 ", "Livraisons sur un site sans GE ni cuve (S5) : signalées, hors conso déclarée", f"{h} ; onglet Contrôle : {n}")

    def points_p2(self, o):
        """Points P2 du document et remarque A10 de l'audit (le chaînage, la certification et les relances : verifier_addendum_v121)."""
        from fuel_tracking.services import controle_enoc as K
        from fuel_tracking.services.sources_fuel import regles_en_vigueur

        r = regles_en_vigueur()
        self.dire(set(cs.ordre_sources()) == set(cs.ORDRE_SOURCES), "P2 E7 ", "Priorité des sources réglable (FUEL_ORDRE_SOURCES)",
                  " puis ".join(x["libelle"] for x in r["ordre_sources"]))
        self.dire("v1.2.1" in r["version"], "P2 Doc ", "La page Documentation lit les règles du calcul", r["version"])
        n = next(x for x in K.liste(o["mois"], limite=1)["par_type"] if x["type"] == K.CONTREDIT)
        self.dire(None, "A10 ", "Relevés à 0 L contredits par une hauteur en cm (jamais retenus à 0 L)", f"{n['nombre']} relevé(s), {n['sites']} site(s)")

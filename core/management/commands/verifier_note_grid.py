"""Vérifie que les remarques de la note grid (v2 du 22–23/12/2026, spécification v1.2.1) sont appliquées — LECTURE SEULE.

    python manage.py verifier_note_grid                                  # lots de juillet à novembre 2026
    python manage.py verifier_note_grid --de 2026-07 --a 2026-11 --absents /tmp/sites_absents.csv --rapide

Une ligne par point :
  OK       la remarque est appliquée et son critère est tenu ;
  KO       elle ne l'est pas (code non déployé, lot non rejoué, critère non tenu) : le message dit quoi faire ;
  A FAIRE  le code est prêt, il manque une donnée ou une décision (Grid Manager, Energy Desk, Finance) ;
  INFO     mesure de suivi, dont les critères de bascule.
Cas de recette de la note : estimation/data (174 sites absents ; 616 sites-mois A2, A3, A4 avec leur facture).
--absents écrit la liste des 174 sites annotée (existe ? scope ? dans quels lots ?), à renvoyer à l'Energy Desk (A1.1).
--rapide saute le chiffrage des factures (A6). Chaque bloc est isolé. Code de sortie 1 s'il reste au moins un KO."""
from __future__ import annotations

import csv
from collections import defaultdict
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand

MIGRATIONS = (("billing", "0018_seed_cosphi_estimation"), ("billing", "0019_pertes_transfo_ha03"),
              ("estimation", "0009_seed_parameters_corrections_v11"), ("estimation", "0010_cosphi_composantes_a6"),
              ("estimation", "0011_circuit_validation_a7"), ("estimation", "0012_seed_fiabilite"))
VERSION_ALGO, VERSION_MOTEUR = "1.1.1", "1.2.0"
KVA_CORRIGES = (275, 400)          # HA-03 : paliers dont αa a été corrigé


def pct(x, nd=1):
    return "n.d." if x is None else f"{x * 100:+.{nd}f} %".replace(".", ",")


class Command(BaseCommand):
    help = "Vérifie, remarque par remarque, l'application de la note grid du 22/12/2026 (lecture seule)."

    def add_arguments(self, parser):
        parser.add_argument("--de", default="2026-07")
        parser.add_argument("--a", default="2026-11")
        parser.add_argument("--absents", default=None, help="CSV annoté des 174 sites à écrire")
        parser.add_argument("--rapide", action="store_true", help="sans le chiffrage des factures (A6)")

    # ── affichage ────────────────────────────────────────────────────────────
    def _l(self, etat, texte):
        self.n[etat] += 1
        ligne = f"  {etat:8} {texte}"
        self.stdout.write({"KO": self.style.ERROR, "A FAIRE": self.style.WARNING}.get(etat, lambda t: t)(ligne))
        if etat in ("KO", "A FAIRE"):
            self.reste.append((etat, self.bloc, texte))

    def _si(self, cond, ok, ko, sinon="KO"):
        self._l("OK" if cond else sinon, ok if cond else ko)

    # ── orchestration ────────────────────────────────────────────────────────
    def handle(self, *args, **o):
        from estimation.models import EstimationBatch
        from estimation.services.rejeu import mois_entre

        self.n, self.reste, self.bloc = defaultdict(int), [], ""
        self.mois = mois_entre(o["de"], o["a"])
        self.lots = {(b.year, b.month): b for b in EstimationBatch.objects.filter(year__in={y for y, _ in self.mois})
                     if (b.year, b.month) in self.mois and b.status == EstimationBatch.Status.DONE}
        self.o = o
        with open(self._data("recette_a2_a3_a4.csv"), encoding="utf-8") as f:
            self.recette = [{**r, "facture_kwh": float(r["facture_kwh"] or 0)} for r in csv.DictReader(f)]
        for titre, f in (
            ("Déploiement", self._deploiement), ("A1 — Tous les sites du périmètre", self._a1),
            ("A2 — Historiques aberrants", self._a2), ("A3 — Coefficient saisonnier S", self._a3),
            ("A4 — K au plafond", self._a4), ("A5 — Facteur F et étape 4", self._a5), ("A6 — Valorisation", self._a6),
            ("A7 — Fiabilité et validation du Grid Manager", self._a7), ("A8 — Batch automatique", self._a8),
            ("A9 — Non-régression", self._a9), ("Critères de bascule (information)", self._bascule),
        ):
            self.bloc = titre.split(" — ")[0]
            self.stdout.write(self.style.MIGRATE_HEADING(f"\n{titre}"))
            try:
                f()
            except Exception as e:                              # un bloc en échec n'empêche pas les autres
                self._l("KO", f"vérification en échec : {type(e).__name__}: {e}")
        self.stdout.write(self.style.MIGRATE_HEADING("\nRésumé"))
        self.stdout.write(f"  {self.n['OK']} OK · {self.n['KO']} KO · {self.n['A FAIRE']} à faire · {self.n['INFO']} infos")
        for etat, bloc, t in self.reste:
            self.stdout.write(f"  - [{etat}] {bloc} : {t}")
        if self.n["KO"]:
            raise SystemExit(1)

    @staticmethod
    def _data(nom):
        return Path(settings.BASE_DIR) / "estimation" / "data" / nom

    def _params(self, b):
        from estimation.services.fiabilite import _params_lot
        return _params_lot(b)

    def _biais_recette(self, regle):
        """Estimation actuelle face à la facture, sur les cas de recette de la note. (biais, cas mesurés, total, détail)"""
        res = {}
        for (y, m), b in self.lots.items():
            for sid, kwh, etape in b.results.filter(site__isnull=False).values_list("site__site_id", "conso_estimee_kwh", "etape"):
                res[(f"{y}-{m:02d}", sid)] = (kwh, etape)
        cas = [r for r in self.recette if r["regle"] == regle and r["facture_kwh"] > 0]
        detail = [(r["mois"], r["site"], float(res[(r["mois"], r["site"])][0]), r["facture_kwh"], res[(r["mois"], r["site"])][1])
                  for r in cas if res.get((r["mois"], r["site"]), (None,))[0] is not None]
        f = sum(d[3] for d in detail)
        return (sum(d[2] for d in detail) / f - 1 if f else None), len(detail), len(cas), detail

    # ── blocs ────────────────────────────────────────────────────────────────
    def _deploiement(self):
        from billing.senelec_engine import ENGINE_VERSION
        from django.db.migrations.recorder import MigrationRecorder
        from estimation.algo_v1 import ALGO_VERSION

        faites = set(MigrationRecorder.Migration.objects.values_list("app", "name"))
        manq = [f"{a}.{n}" for a, n in MIGRATIONS if (a, n) not in faites]
        self._si(not manq, f"{len(MIGRATIONS)} migrations des corrections appliquées", "migrations à appliquer : " + ", ".join(manq))
        self._si((ALGO_VERSION, ENGINE_VERSION) == (VERSION_ALGO, VERSION_MOTEUR),
                 f"algorithme {ALGO_VERSION}, moteur tarifaire {ENGINE_VERSION}",
                 f"algorithme {ALGO_VERSION}, moteur {ENGINE_VERSION} (attendus {VERSION_ALGO} et {VERSION_MOTEUR})")
        for y, m in self.mois:
            b = self.lots.get((y, m))
            if b is None:
                self._l("KO", f"lot {y}-{m:02d} absent ou non terminé : le lancer")
                continue
            notes = b.results.exclude(etape="0").filter(score_fiabilite__isnull=False).exists()
            self._si(b.version_algo == VERSION_ALGO and b.version_moteur == VERSION_MOTEUR and notes,
                     f"lot {b.label} rejoué avec toutes les corrections ({b.total} sites)",
                     f"lot {b.label} calculé avant la dernière livraison (algorithme {b.version_algo or 'n.d.'}, moteur "
                     f"{b.version_moteur or 'n.d.'}, scores {'oui' if notes else 'non'}) : rejouer_batchs_grid")

    def _a1(self):
        from core.models import Site
        from estimation.services.validation import sites_absents

        for b in self.lots.values():
            abs_ = sites_absents(b)
            sans_motif = b.results.exclude(etape="0").filter(montant_estime__isnull=True, motif_nc__isnull=True,
                                                             conso_estimee_kwh__isnull=True).count()
            self._si(not abs_ and not sans_motif, f"{b.label} : aucun site attendu absent ou non estimé sans motif",
                     f"{b.label} : {len(abs_)} site(s) attendu(s) absent(s) ({', '.join(x['site_id'] for x in abs_[:5])}…), "
                     f"{sans_motif} non estimé(s) sans motif")
            r = b.rapport or {}
            self._si(r.get("attendus") is not None, f"{b.label} : rapport de complétude — {r.get('estimes')} estimés / "
                     f"{r.get('attendus')} attendus, non estimés {r.get('nc_par_motif') or {}}", f"{b.label} : rapport absent")
        with open(self._data("sites_absents_2212.csv"), encoding="utf-8") as f:
            liste = list(csv.DictReader(f))
        ids = [r["site"].strip().upper() for r in liste]
        connus = {s.site_id.upper(): s for s in Site.objects.filter(site_id__in=ids + [r["site"].strip() for r in liste])}
        dans = defaultdict(list)
        for b in self.lots.values():
            for sid, mt in b.results.filter(site__site_id__in=[s.site_id for s in connus.values()]).values_list(
                    "site__site_id", "montant_estime"):
                dans[sid.upper()].append((b.label, mt is not None))
        inconnus = [s for s in ids if s not in connus]
        dernier = max(self.lots.values(), key=lambda b: (b.year, b.month), default=None)
        chiffres = sum(1 for s in ids if dernier and (dernier.label, True) in dans.get(s, []))
        present = sum(1 for s in ids if dernier and any(x[0] == dernier.label for x in dans.get(s, [])))
        self._l("INFO", f"174 sites de la note : {len(ids) - len(inconnus)} au référentiel, {len(inconnus)} inconnus ; "
                f"dans le lot {dernier.label if dernier else 'n.d.'} : {present}, dont {chiffres} chiffrés")
        self._si(not inconnus, "les 174 sites existent dans Gestion des sites",
                 f"{len(inconnus)} site(s) à créer avec les données du Grid Manager (B1) : {', '.join(inconnus[:8])}…", "A FAIRE")
        if self.o["absents"]:
            with open(self.o["absents"], "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(["site", "sources_GM", "existe", "scope", "redevance_grid", "lots", "chiffre_dans"])
                for r, s in zip(liste, ids):
                    x = connus.get(s)
                    w.writerow([s, r["sources_gm"], "oui" if x else "non", getattr(x, "scope_status", "") if x else "",
                                ("oui" if x.grid_fee else "non") if x else "", ", ".join(sorted(l for l, _ in dans.get(s, []))),
                                ", ".join(sorted(l for l, c in dans.get(s, []) if c))])
            self._l("INFO", f"liste annotée écrite : {self.o['absents']}")

    def _a2(self):
        _, _, _, detail = self._biais_recette("A2")
        vus = {(m, s) for m, s, *_ in detail}
        for m, s, est, fac, etape in detail:
            if m in ("2026-07", "2026-08"):
                e = est / fac - 1
                self._si(abs(e) <= 0.5, f"{s} {m} : {est:,.0f} kWh pour {fac:,.0f} facturés ({pct(e)})".replace(",", " "),
                         f"{s} {m} : {est:,.0f} kWh pour {fac:,.0f} facturés, hors ±50 %".replace(",", " "))
        for m in ("2026-07", "2026-08"):
            for s in ("DBL_2408", "ORG_0863"):
                if (m, s) not in vus and tuple(int(x) for x in m.split("-")) in self.lots:
                    self._l("KO", f"{s} {m} : pas d'estimation dans le lot")
        for b in self.lots.values():
            ind = (b.rapport or {}).get("indicateurs") or {}
            self._si("HISTO_OUTLIER" in ind, f"{b.label} : HISTO_OUTLIER {ind.get('HISTO_OUTLIER')} · factures suspectes "
                     f"{ind.get('FACTURE_SUSPECTE')}", f"{b.label} : HISTO_OUTLIER absent du rapport")
        if self.lots:
            mode = self._params(max(self.lots.values(), key=lambda b: (b.year, b.month)))["HISTO_OUTLIER_MODE"]
            self._l("INFO", f"règle HISTO_OUTLIER en mode {mode} (la note demande ALERTE d'abord, puis REJET après calibrage)")

    def _a3(self):
        for b in self.lots.values():
            self._si(b.s_brut is not None and bool(b.s_periode),
                     f"{b.label} : S brut {b.s_brut} · retenu {b.s_saison} · {b.s_nb_sites} sites · {b.s_periode}",
                     f"{b.label} : S brut non calculé (moins de sites complets que le minimum ?)")
            if b.s_hors_bornes and not b.s_valide_le:
                self._l("A FAIRE", f"{b.label} : S brut {b.s_brut} hors [0,90 ; 1,10], à valider par l'Energy Desk")
        biais, n, tot, _ = self._biais_recette("A3")
        if biais is not None:
            self._si(abs(biais) <= 0.05, f"octobre, cas de l'étape 2a : biais {pct(biais)} sur {n}/{tot} sites (avant : +17,0 %)",
                     f"octobre, cas de l'étape 2a : biais {pct(biais)} sur {n}/{tot} sites, cible ±5 % (avant : +17,0 %)")

    def _a4(self):
        for b in self.lots.values():
            kmax = float(self._params(b)["K_SITE_MAX"])
            hors = b.results.filter(etape__in=("1", "3"), k_brut__gt=kmax).count()
            cap = b.results.filter(indicateurs__contains=["K_CAP"]).count()
            self._si(hors == 0, f"{b.label} : aucun K brut > {kmax} appliqué ; {cap} site(s) K_CAP repris sur l'historique",
                     f"{b.label} : {hors} site(s) encore estimés avec un K brut > {kmax}")
        biais, n, tot, _ = self._biais_recette("A4")
        if biais is not None:
            self._si(abs(biais) <= 0.05, f"cas « K au plafond » juillet–octobre : biais {pct(biais)} sur {n}/{tot} (avant : +13,3 %)",
                     f"cas « K au plafond » juillet–octobre : biais {pct(biais)} sur {n}/{tot}, cible ±5 % (avant : +13,3 %)")

    def _a5(self):
        for b in self.lots.values():
            pop = avec = 0
            for f, d in b.results.filter(histo_nb_mois__gte=3).exclude(load_source__isnull=True).exclude(load_source="") \
                    .values_list("f_utilise", "diagnostic"):
                pop += 1
                avec += f is not None or (d or {}).get("f_site") is not None
            e4 = b.results.filter(etape="4").count()
            part = avec / pop if pop else None
            self._si(part is not None and part >= 0.9, f"{b.label} : F renseigné sur {avec}/{pop} sites ({pct(part)[1:]}) · étape 4 : {e4} site(s)",
                     f"{b.label} : F renseigné sur {avec}/{pop} sites, cible ≥ 90 % · étape 4 : {e4} site(s)")

    def _a6(self):
        from billing import senelec_engine as eng
        from billing.models import TariffRate
        from datetime import date

        p = eng.get_params(date(2026, 7, 1))
        aa = str(p["PERTES_TRANSFO"].get("315", ["?"])[0])
        self._si(aa == "0.0124", "table des pertes : αa à 315 kVA = 0,0124 (HA-03)", f"table des pertes : αa à 315 kVA = {aa}, attendu 0,0124")
        red = p["REDEVANCE_MENSUELLE"]
        self._si((red.get("PPP"), red.get("PMP")) == (429, 1427), "redevance BT 429 / 1 427 F par mois, proratisée sur 30 jours (HA-01)",
                 f"redevance BT : {red.get('PPP')} / {red.get('PMP')}")
        for pol, champ, lib in (("MTCU", "energie_k1", "K1"), ("PPP", "energie_k3", "3e tranche")):
            t = TariffRate.objects.filter(category__iexact=pol, date_debut__lte=date(2026, 7, 1), date_fin__gte=date(2026, 7, 1))
            v = [str(getattr(x, champ)) for x in t]
            self._si(len(v) == 1, f"{pol} {lib} : une seule valeur, {v[0] if v else ''} F/kWh, lue par l'estimation et la certification (HA-04)",
                     f"{pol} {lib} : {len(v)} valeurs en vigueur {v}, il en faut une seule")
        self._l("A FAIRE", "table des pertes, redevances BT et grille : à confirmer par un document officiel SENELEC (DA-01 à DA-03)")
        for b in self.lots.values():
            qs = b.results.exclude(etape="0").filter(montant_estime__isnull=False)
            n, comp = qs.count(), qs.filter(montant_cosphi__isnull=False).exclude(decomposition={}).count()
            cos = qs.filter(indicateurs__contains=["COSPHI_FROM_INVOICES"]).count()
            self._si(n and n == comp, f"{b.label} : {n} montants décomposés poste par poste · cos φ repris des factures sur {cos} sites",
                     f"{b.label} : {comp}/{n} montants décomposés poste par poste")
        self._l("A FAIRE", f"règle cos φ {p['COSPHI_ESTIMATION_REGLE']} : à faire valider par la Finance (B5)")
        if self.o["rapide"]:
            self._l("INFO", "chiffrage des factures non fait (--rapide)")
            return
        from estimation.services.valorisation import controler
        r = controler("2026-07")
        t = r["total"]
        self._si(r["accepte"], f"juillet : {t and t['pct_dans_seuil']} % des {t and t['calculees']} factures retrouvées à ±2 % (cible 95 %)",
                 f"juillet : {t and t['pct_dans_seuil']} % des factures à ±2 %, cible 95 %")
        self._pertes()

    def _pertes(self):
        """HA-03 : la table corrigée retrouve-t-elle mieux les factures des transformateurs de 275 à 399 kVA ?"""
        from unittest import mock

        from billing import senelec_engine as eng
        from billing.models import GridParameter, SonatelInvoice
        from certification.services import billing_check as BC

        ancien = GridParameter.objects.filter(cle="PERTES_TRANSFO").order_by("date_debut").values_list("valeur", flat=True).first()
        qs = SonatelInvoice.objects.filter(puissance_transfo__gte=KVA_CORRIGES[0], puissance_transfo__lt=KVA_CORRIGES[1],
                                           montant_hors_tva__gt=0)[:500]
        reel, ecarts = eng.coefficients_pertes, {"corrigée": [], "ancienne": []}
        for inv in qs:
            ht = eng.d(inv.montant_hors_tva)
            for nom_, table in (("corrigée", None), ("ancienne", ancien)):
                f = reel if table is None else (lambda kva, p, t=table: reel(kva, {**p, "PERTES_TRANSFO": t}))
                with mock.patch.object(eng, "coefficients_pertes", f):
                    res = BC.compute_detail(inv)
                if res.ok:
                    ecarts[nom_].append(abs(float(res.htva / ht - 1)))
        if not ecarts["corrigée"] or not ecarts["ancienne"]:
            self._l("INFO", "aucune facture à transformateur de 275 à 399 kVA : correction du palier 315 kVA non vérifiable sur facture")
            return
        bons = {k: sum(x <= 0.02 for x in v) for k, v in ecarts.items()}
        n = len(ecarts["corrigée"])
        self._si(bons["corrigée"] >= bons["ancienne"],
                 f"pertes 275–399 kVA : {bons['corrigée']}/{n} factures à ±2 % avec la table corrigée, {bons['ancienne']} avec l'ancienne",
                 f"pertes 275–399 kVA : {bons['corrigée']}/{n} factures à ±2 % avec la table corrigée contre {bons['ancienne']} avec "
                 "l'ancienne : la correction HA-03 est démentie par les factures, à revoir")

    def _a7(self):
        from django.contrib.auth import get_user_model
        from estimation.services import fiabilite as F
        from estimation.services import validation as V
        from estimation.services.controle import controle_a_posteriori

        for b in self.lots.values():
            f = F.synthese(b)
            cl = " · ".join(f"{c['classe']} {c['sites']}" for c in f["classes"])
            fo = f["fourchette"]
            self._si(f["indice"] is not None, f"{b.label} : indice {f['indice']} / 100 · {cl} · fourchette " +
                     (f"{fo['bas'] / 1e6:.0f} → {fo['haut'] / 1e6:.0f} M" if fo else "n.d. (pas assez de factures certifiées)"),
                     f"{b.label} : indice non calculable")
            bl = [f"{g['titre']} ({g['sites']})" for g in V.garde_fous(b) if g["etat"] == "BLOQUANT"]
            self._l("INFO", f"{b.label} : provision {b.get_statut_provision_display()}" + (" · à lever avant validation : " + ", ".join(bl) if bl else ""))
        gm = get_user_model().objects.filter(is_active=True, role_esco="GRID_MANAGER").count()
        self._si(gm > 0, f"{gm} compte(s) Grid Manager", "aucun compte n'a le rôle ESCO Grid Manager : à attribuer dans Admin › Utilisateurs",
                 "A FAIRE")
        nov = self.lots.get((2026, 11))
        if nov:
            self._si(nov.verrouille, f"novembre validé dans EnerTrack : {float(nov.provision_validee or 0):,.0f} F HT".replace(",", " "),
                     "novembre : à revoir et valider dans EnerTrack par le Grid Manager (critère d'acceptation A7)", "A FAIRE")
        octo = self.lots.get((2026, 10))
        if octo:
            c = controle_a_posteriori(octo)
            self._si(c["c25"]["ecart"] is not None and c["provision_validee"]["ecart"] is not None,
                     f"contrôle a posteriori d'octobre : estimation {pct(c['c25']['ecart'])}, provision validée {pct(c['provision_validee']['ecart'])}",
                     "contrôle a posteriori d'octobre : pas de facture certifiée")

    def _a8(self):
        from estimation.services.batch_auto import destinataires, texte_rapport

        beat = getattr(settings, "CELERY_BEAT_SCHEDULE", {}) or {}
        for cle, lib in (("estimation-batch-mensuel", "lancement le 2 du mois"), ("estimation-surveillance-batch", "alerte échec / 24 heures")):
            self._si(cle in beat, f"tâche planifiée : {lib}", f"tâche planifiée absente : {lib}")
        n = len(destinataires())
        self._si(n > 0, f"rapport et alertes : {n} destinataire(s)",
                 "aucun destinataire : GRID_ESTIMATION_DESTINATAIRES (IT) ou rôles NRJ Desk / Grid Manager", "A FAIRE")
        if self.lots:
            b = max(self.lots.values(), key=lambda b: (b.year, b.month))
            t = texte_rapport(b)
            manq = [x for x in ("Complétude (A1)", "HISTO_OUTLIER (A2)", "S (A3)", "K_CAP (A4)", "Indice de fiabilité (A7)") if x not in t]
            ind = ((b.rapport or {}).get("fiabilite") or {}).get("indice")
            self._si(not manq and ind is not None, f"rapport de batch complet (A1, A2, A3, A4, A7), indice {ind}",
                     "rapport de batch sans indice de fiabilité : rejouer le lot" if not manq else "rapport incomplet : " + ", ".join(manq))

    def _a9(self):
        from estimation.services.validation import controle_formules

        libelles = {"etape_1_3": "étapes 1 et 3 = mesure × K", "etape_2": "étape 2 = historique × S", "montant": "montant = somme des postes",
                    "k_bornes": "K entre plancher et plafond", "c27": "alertes C27"}
        tot = defaultdict(lambda: [0, 0, []])
        for b in self.lots.values():
            for k, v in controle_formules(b).items():
                tot[k][0] += v["population"]
                tot[k][1] += v["ecarts"]
                tot[k][2] += [f"{b.label} {x}" for x in v["exemples"]]
        for k, (pop, ec, ex) in tot.items():
            self._si(pop and not ec, f"{libelles[k]} : 0 écart sur {pop}",
                     f"{libelles[k]} : {ec} écart(s) sur {pop} ({', '.join(ex[:4])})" if pop else f"{libelles[k]} : aucun site à contrôler")

    def _bascule(self):
        from estimation.services.controle import controle_a_posteriori

        for b in self.lots.values():
            c = controle_a_posteriori(b)
            g = c["global"]
            if not g["nb_sites"]:
                self._l("INFO", f"{b.label} : aucune facture certifiée pour l'instant")
                continue
            ind = ((b.rapport or {}).get("fiabilite") or {}).get("indice")
            self._l("INFO", f"{b.label} ({g['nb_sites']} sites certifiés) : à ±10 % {pct(g['part_10pct'])[1:]} (cible 80) · biais kWh "
                    f"{pct(g['biais'])} (±3) · C25 provision {pct(c['provision_validee']['ecart'])} (±2) · indice {ind if ind is not None else 'n.d.'} (80)")

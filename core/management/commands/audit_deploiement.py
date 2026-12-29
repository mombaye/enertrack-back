"""Audit après déploiement des corrections du 23–24/12/2026 — LECTURE SEULE (aucune écriture, aucun calcul lancé).

    python manage.py audit_deploiement
    python manage.py audit_deploiement --sans-esco     # sans le détail ESCO (audit_deploiement_esco)

Vérifie que chaque lot poussé est bien en place sur le serveur :
  1. migrations : toutes appliquées, dont celles des lots (users.0004, esco.0002, fuel_tracking.0079,
     estimation.0008 / 0009) ;
  2. Suivi Conso : simulation jusqu'à 366 jours, calcul en tâche de fond au-delà de 92 jours, worker Celery joignable ;
  3. Clôture carburant (envoi Finance / export ERP) : table, routes, prix du litre, destinataires et serveur mail,
     mois déjà gelés ;
  4. Estimation GRID (note Energy Desk du 22/12) : version de l'algorithme, paramètres GRID, planification du 2 du
     mois, destinataires, dernier batch (rapport présent ou non), provision du Grid Manager de M−1, périmètre attendu ;
  5. tâches planifiées : toutes bornées dans le temps ;
  6. lots ESCO (rôles, tickets, alertes, sources) : commande audit_deploiement_esco.
Aucune adresse ni aucun secret n'est affiché : seulement « renseigné oui / non » et des nombres.
Chaque bloc est isolé : une erreur dans l'un est affichée et n'arrête pas les autres. Code de sortie 0.
"""
from __future__ import annotations

from datetime import date, timedelta

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand

MIGRATIONS_LOTS = (
    ("users", "0004_customuser_role_esco", "rôles ESCO"),
    ("esco", "0002_ticket_sources_mvp1", "sources de tickets ESCO"),
    ("fuel_tracking", "0079_cloture_carburant_mois", "clôture carburant Finance / ERP"),
    ("estimation", "0008_corrections_v11_1222", "corrections estimation GRID (champs)"),
    ("estimation", "0009_seed_parameters_corrections_v11", "corrections estimation GRID (paramètres)"),
)
PARAMS_GRID = ("HISTO_SUSPECT_RATIO", "HISTO_SUSPECT_MIN_FACTURES", "HISTO_OUTLIER_RATIO", "HISTO_OUTLIER_MIN_KWH",
               "HISTO_OUTLIER_NB_FACTURES", "HISTO_OUTLIER_MODE", "K_SITE_STABILITE", "K_SITE_STABILITE_NB",
               "F_SITE_BORNES", "F_SITE_NB_PERIODES")


class Command(BaseCommand):
    help = "Audit lecture seule des corrections déployées depuis le 23/12/2026 (Suivi Conso, clôture, estimation GRID, ESCO)."

    def add_arguments(self, parser):
        parser.add_argument("--sans-esco", action="store_true", help="ne pas enchaîner audit_deploiement_esco")

    def handle(self, *args, **opts):
        self.alertes: list[str] = []
        blocs = [
            ("1. Migrations", self._migrations),
            ("2. Suivi Conso : simulation sur toute période", self._simulation),
            ("3. Clôture carburant : envoi Finance et export ERP", self._cloture),
            ("4. Estimation GRID : corrections du 22/12", self._estimation),
            ("5. Tâches planifiées", self._planification),
        ]
        for titre, f in blocs:
            self.stdout.write(self.style.MIGRATE_HEADING(f"\n{titre}"))
            try:
                f()
            except Exception as e:  # un bloc en échec n'empêche pas les autres
                self._ko(f"bloc en échec : {type(e).__name__}: {e}")
        if not opts["sans_esco"]:
            self.stdout.write(self.style.MIGRATE_HEADING("\n6. Lots ESCO (audit_deploiement_esco)"))
            try:
                call_command("audit_deploiement_esco", stdout=self.stdout)
            except Exception as e:
                self._ko(f"audit ESCO en échec : {type(e).__name__}: {e}")
        self.stdout.write(self.style.MIGRATE_HEADING("\nRésumé (corrections du 23–24/12)"))
        if self.alertes:
            for a in self.alertes:
                self.stdout.write(f"  - {a}")
        else:
            self.stdout.write(self.style.SUCCESS("  Tout est en place."))
        if not opts["sans_esco"]:
            self.stdout.write("  Points ESCO : voir le résumé du bloc 6 ci-dessus.")
        self.stdout.write("  L'interface (vue Direction, calendrier, rapport du batch) se vérifie à l'écran après le "
                          "déploiement du front.")

    # ── affichage ────────────────────────────────────────────────────────────
    def _ok(self, t):
        self.stdout.write(f"  OK   {t}")

    def _info(self, t):
        self.stdout.write(f"       {t}")

    def _ko(self, t):
        self.alertes.append(t)
        self.stdout.write(self.style.WARNING(f"  !!   {t}"))

    def _check(self, cond: bool, ok: str, ko: str):
        (self._ok(ok) if cond else self._ko(ko))

    def _mail_reel(self) -> bool:
        from core.mail import motif_mail_non_pret

        return motif_mail_non_pret() is None and "locmem" not in (getattr(settings, "EMAIL_BACKEND", "") or "")

    # ── blocs ────────────────────────────────────────────────────────────────
    def _migrations(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        from django.db.migrations.recorder import MigrationRecorder

        faites = set(MigrationRecorder.Migration.objects.values_list("app", "name"))
        for app, nom, lib in MIGRATIONS_LOTS:
            self._check((app, nom) in faites, f"{app}.{nom} ({lib})", f"{app}.{nom} NON appliquée ({lib}) : lancer migrate")
        executor = MigrationExecutor(connection)
        plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
        self._check(not plan, "aucune autre migration en attente",
                    f"{len(plan)} migration(s) en attente : " + ", ".join(f"{m.app_label}.{m.name}" for m, _ in plan[:8]))

    def _simulation(self):
        from fuel_tracking import views_comparison as V
        from fuel_tracking.services import cph_engine

        maxi = getattr(cph_engine, "MAX_PERIOD_DAYS_CONSO", None)
        self._check(maxi == 366, "période maximale : 366 jours", f"période maximale : {maxi} (attendu 366) — code non déployé ?")
        direct = getattr(V, "JOURS_CALCUL_DIRECT", None)
        self._check(direct == 92, "au-delà de 92 jours : calcul en tâche de fond",
                    f"seuil de calcul direct : {direct} (attendu 92) — code non déployé ?")
        from enertrack_backend.celery import app

        app.loader.import_default_modules()
        self._check("fuel_tracking.simulation_conso_periode" in app.tasks, "tâche fuel_tracking.simulation_conso_periode enregistrée",
                    "tâche fuel_tracking.simulation_conso_periode absente : redémarrer le worker Celery")
        try:
            rep = app.control.inspect(timeout=3).ping() or {}
        except Exception as e:
            rep, err = {}, e
        else:
            err = None
        if rep:
            self._ok(f"{len(rep)} worker(s) Celery joignable(s)")
        else:
            self._ko("aucun worker Celery ne répond : les simulations longues resteront « en cours »"
                     + (f" ({type(err).__name__})" if err else ""))

    def _cloture(self):
        from django.urls import reverse

        from fuel_tracking.models import ClotureCarburantMois
        from fuel_tracking.services import cloture_mois as C

        routes = ("fuel-cloture-etat", "fuel-cloture-envoyer", "fuel-cloture-export-finance", "fuel-cloture-export-erp", "fuel-cloture-renvoyer-mail")
        manquantes = []
        for r in routes:
            try:
                reverse(r)
            except Exception:
                manquantes.append(r)
        self._check(not manquantes, "5 routes clôture présentes (état, envoi, fichier Finance, export ERP, renvoi du mail)",
                    "routes absentes : " + ", ".join(manquantes))
        gelés = list(ClotureCarburantMois.objects.order_by("-mois").values_list("mois", "mail_statut")[:6])
        self._info(f"mois déjà gelés : {', '.join(f'{m} ({s})' for m, s in gelés) if gelés else 'aucun'}")
        prix = C.prix_litre()
        self._check(prix is not None, f"prix du litre pour l'export ERP : {prix} FCFA",
                    "prix du litre non renseigné (FUEL_PRIX_LITRE_FCFA) : export ERP sans valeur")
        n = len(C.destinataires())
        self._check(n > 0, f"destinataires Finance renseignés : {n} adresse(s)",
                    "FUEL_FINANCE_DESTINATAIRES vide : l'envoi gèle le mois sans mail (fichier à télécharger) — côté IT")
        self._check(self._mail_reel(), "serveur mail réel configuré",
                    "pas de serveur SMTP réel (EMAIL_*) : aucun mail ne part (Finance, alertes) — côté IT")
        self._check(bool(getattr(settings, "ENOC_MONGO_HOST", "")), "adresse ENOC réglée (relevés de gardien lus au calcul du mois)",
                    "adresse ENOC (ENOC_MONGO_HOST) non réglée : aucun relevé de gardien dans le stock, envoi Finance bloqué — côté IT")
        from fuel_tracking.services import chaine_comptable as CC

        dem, m = CC.mois_demarrage(), CC.mois_ouvert()
        if dem:
            self._info(f"clôture de départ : {dem}, déjà reçue par la Finance (fichier Excel importé), verrouillée")
            self._info(f"prochain mois à envoyer à la Finance : {m}, possible après le {CC.gel_de(m):%d/%m/%Y}")
        else:
            m = (date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
            self._info(f"mois à envoyer à la Finance : {m} — {'déjà gelé' if C.mois_gele(m) else 'pas encore envoyé'}")

    def _estimation(self):
        from billing.models import GridParameter
        from django.contrib.auth import get_user_model
        from estimation import algo_v1
        from estimation.models import EstimationBatch, ExternalEstimationUpload
        from estimation.services.batch_auto import mois_a_estimer
        from estimation.tasks import perimetre_batch

        self._check(algo_v1.ALGO_VERSION == "1.1.1", f"algorithme {algo_v1.ALGO_VERSION} (corrections A1–A5)",
                    f"algorithme {algo_v1.ALGO_VERSION} (attendu 1.1.1) — code non déployé ?")
        presents = set(GridParameter.objects.filter(cle__in=PARAMS_GRID).values_list("cle", flat=True))
        manquants = [p for p in PARAMS_GRID if p not in presents]
        self._check(not manquants, f"{len(PARAMS_GRID)} paramètres GRID des corrections présents",
                    "paramètres GRID absents (valeurs par défaut du code utilisées) : " + ", ".join(manquants))
        mode = GridParameter.objects.filter(cle="HISTO_OUTLIER_MODE").order_by("-date_debut").values_list("valeur", flat=True).first()
        self._info(f"HISTO_OUTLIER : mode {mode or 'ALERTE (défaut)'}")

        beat = getattr(settings, "CELERY_BEAT_SCHEDULE", {}) or {}
        for cle in ("estimation-batch-mensuel", "estimation-surveillance-batch"):
            self._check(cle in beat, f"tâche planifiée {cle} présente", f"tâche planifiée {cle} ABSENTE")
        U = get_user_model()
        roles = U.objects.filter(is_active=True, role_esco__in=("NRJ_DESK", "GRID_MANAGER")).exclude(email="").count()
        env = len(getattr(settings, "GRID_ESTIMATION_DESTINATAIRES", []) or [])
        self._check(roles + env > 0, f"destinataires du rapport de batch : {env} adresse(s) .env + {roles} compte(s) NRJ Desk / Grid Manager",
                    "aucun destinataire du rapport de batch ni des alertes (GRID_ESTIMATION_DESTINATAIRES ou rôles ESCO)")
        nrj = U.objects.filter(is_active=True, role_esco="NRJ_DESK").count()
        if not nrj:
            self._ko("aucun compte NRJ Desk : seul un admin pourra valider un coefficient S hors bornes")

        y, mth = mois_a_estimer()
        b = EstimationBatch.objects.filter(year=y, month=mth).first()
        if b is None:
            self._info(f"pas encore de batch pour {y}-{mth:02d} : il partira seul le 2 du mois à 06:00 (ou à lancer depuis la page)")
        else:
            self._info(f"batch {b.label} : {b.get_status_display()} · algorithme {b.version_algo or 'n.d.'} · {b.total} sites")
            if b.version_algo != algo_v1.ALGO_VERSION or not (b.rapport or {}).get("attendus"):
                self._ko(f"batch {b.label} calculé avant les corrections : le relancer pour appliquer A1–A5 et obtenir le rapport")
            else:
                r = b.rapport
                self._ok(f"batch {b.label} : {r.get('estimes')} estimés / {r.get('attendus')} attendus · "
                         f"HISTO_OUTLIER {r.get('indicateurs', {}).get('HISTO_OUTLIER', 0)} · K_CAP {r.get('indicateurs', {}).get('K_CAP', 0)}")
                if b.s_hors_bornes and not b.s_valide_le:
                    self._ko(f"batch {b.label} : S brut {b.s_brut} hors bornes, à valider par l'Energy Desk")
        py, pm = (y, mth - 1) if mth > 1 else (y - 1, 12)
        nprov = ExternalEstimationUpload.objects.filter(year=py, month=pm).count()
        self._check(nprov > 0, f"provision du Grid Manager {py}-{pm:02d} importée : {nprov} ligne(s)",
                    f"provision du Grid Manager {py}-{pm:02d} non importée : contrôle des sites absents impossible (A1)")
        p = perimetre_batch(y, mth)
        if nprov:
            ec = p.get("provision_gm_ecartees") or {}
            self._info(f"lignes retenues pour le périmètre : {p['provision_gm_nb']} · écartées (0 kWh ou hors périmètre) : "
                       f"{sum(ec.values())}" + (" — " + ", ".join(f"{k} {v}" for k, v in sorted(ec.items(), key=lambda x: -x[1])[:6]) if ec else ""))
        motifs = {}
        for _, motif in p["sites"].values():
            motifs[motif] = motifs.get(motif, 0) + 1
        self._info(f"périmètre attendu pour {y}-{mth:02d} : {len(p['sites'])} sites "
                   f"({', '.join(f'{k} {v}' for k, v in sorted(motifs.items()))}) · hors périmètre {len(p['hors'])}")
        if p["inconnus"]:
            self._ko(f"{len(p['inconnus'])} site(s) de la provision GM inconnus du référentiel (à créer, B1)")
        if p["hors_signales"]:
            self._info(f"{len(p['hors_signales'])} site(s) hors périmètre mais facturés ou provisionnés : à confirmer par le Grid Manager (B1)")

    def _planification(self):
        from enertrack_backend.celery import app

        app.loader.import_default_modules()
        beat = getattr(settings, "CELERY_BEAT_SCHEDULE", {}) or {}
        sans_limite = [n for n, e in beat.items() if not getattr(app.tasks.get(e["task"]), "time_limit", None)]
        self._check(not sans_limite, f"{len(beat)} tâches planifiées, toutes bornées dans le temps",
                    "tâches planifiées sans limite de temps : " + ", ".join(sans_limite))

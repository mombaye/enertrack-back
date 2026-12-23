"""Audit après déploiement des lots ESCO du 23/12/2026 — LECTURE SEULE (aucune écriture en base, aucun ticket créé).

    python manage.py audit_deploiement_esco

Vérifie, dans l'ordre :
  1. migrations appliquées (users.0004 role_esco, esco.0002 sources de tickets) ;
  2. rôles ESCO attribués (comptes actifs avec / sans rôle, sans e-mail) ;
  3. alertes mail : configuration présente (oui / non seulement, jamais de valeur affichée) et tâches planifiées ;
  4. sources & synchronisation (/admin/sources) : à jour, en retard, bloquées, jamais importées ;
  5. tickets existants par source et statut ;
  6. tickets MVP1 que la prochaine passe de nuit créerait (détection seule, à blanc) ;
  7. jeux Pilotage GRID lus par les pages réécrites (Non parvenues, Efficacité, Changements de tarif).
Chaque bloc est isolé : une erreur dans l'un est affichée et n'arrête pas les autres. Code de sortie 0 dans tous les cas.
"""
from __future__ import annotations

from collections import Counter
from datetime import date

from django.conf import settings
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Audit lecture seule des lots ESCO (rôles, tickets, alertes, sources, pages GRID réécrites)."

    def handle(self, *args, **opts):
        self.alertes: list[str] = []
        for titre, f in (
            ("1. Migrations", self._migrations),
            ("2. Rôles ESCO", self._roles),
            ("3. Alertes mail", self._mail),
            ("4. Sources & synchronisation", self._sources),
            ("5. Tickets en base", self._tickets),
            ("6. Tickets MVP1 détectés (à blanc, rien n'est créé)", self._detection),
            ("7. Jeux Pilotage GRID des pages réécrites", self._datasets),
        ):
            self.stdout.write(self.style.MIGRATE_HEADING(f"\n{titre}"))
            try:
                f()
            except Exception as e:  # un bloc en échec n'empêche pas les autres
                self._ko(f"bloc en échec : {type(e).__name__}: {e}")
        self.stdout.write(self.style.MIGRATE_HEADING("\nRésumé"))
        if self.alertes:
            for a in self.alertes:
                self.stdout.write(f"  - {a}")
        else:
            self.stdout.write(self.style.SUCCESS("  Rien à signaler."))

    # ── affichage ────────────────────────────────────────────────────────────
    def _ok(self, t):
        self.stdout.write(f"  OK   {t}")

    def _info(self, t):
        self.stdout.write(f"       {t}")

    def _ko(self, t):
        self.alertes.append(t)
        self.stdout.write(self.style.WARNING(f"  !!   {t}"))

    # ── blocs ────────────────────────────────────────────────────────────────
    def _migrations(self):
        from django.db.migrations.recorder import MigrationRecorder

        faites = set(MigrationRecorder.Migration.objects.values_list("app", "name"))
        for app, nom in (("users", "0004_customuser_role_esco"), ("esco", "0002_ticket_sources_mvp1")):
            (self._ok if (app, nom) in faites else self._ko)(f"{app}.{nom} {'appliquée' if (app, nom) in faites else 'NON appliquée (lancer migrate)'}")

    def _roles(self):
        from django.contrib.auth import get_user_model

        U = get_user_model()
        actifs = U.objects.filter(is_active=True)
        libelles = dict(U.ESCO_ROLE_CHOICES)
        par_role = Counter(actifs.exclude(role_esco="").values_list("role_esco", flat=True))
        self._info(f"{actifs.count()} compte(s) actif(s), {sum(par_role.values())} avec rôle ESCO")
        for r, lib in libelles.items():
            n = par_role.get(r, 0)
            self._info(f"{lib:<22} {n}")
        if not par_role:
            self._ko("aucun rôle ESCO attribué : tickets et alertes non distribués (Utilisateurs → rôle ESCO)")
        manquants = [r for r in ("NRJ_DESK", "GRID_MANAGER", "OM", "CARBURANT", "CERTIFICATION") if not par_role.get(r)]
        if par_role and manquants:
            self._ko("rôles sans titulaire (leurs tickets restent sans destinataire) : " + ", ".join(libelles[r] for r in manquants))
        sans_mail = actifs.exclude(role_esco="").filter(email="").count()
        if sans_mail:
            self._ko(f"{sans_mail} compte(s) avec rôle ESCO sans e-mail : pas d'alerte pour eux")

    def _mail(self):
        actif = getattr(settings, "ESCO_ALERTES_MAIL_ACTIF", True)
        hote = bool(getattr(settings, "EMAIL_HOST", "")) and getattr(settings, "EMAIL_HOST", "") != "localhost"
        backend = getattr(settings, "EMAIL_BACKEND", "")
        self._info(f"alertes activées : {'oui' if actif else 'non'} · serveur SMTP renseigné : {'oui' if hote else 'non'} · "
                   f"moteur : {backend.rsplit('.', 1)[-1] or 'n.d.'}")
        if actif and (not hote or "console" in backend or "locmem" in backend):
            self._ko("alertes mail actives mais pas de serveur SMTP réel : renseigner EMAIL_* dans .env (côté IT)")
        beat = getattr(settings, "CELERY_BEAT_SCHEDULE", {}) or {}
        for cle in ("esco-pilotage-nuit", "esco-alertes-mail"):
            (self._ok if cle in beat else self._ko)(f"tâche planifiée {cle} {'présente' if cle in beat else 'ABSENTE'}")

    def _sources(self):
        from esco.services.sources import page_sources

        p = page_sources()
        self._info(f"à jour {p.get('nb_a_jour')} · en retard {p.get('nb_en_retard')} · bloquées {p.get('nb_bloquees')} · "
                   f"jamais importées {p.get('nb_jamais')}")
        from esco.services.sources import A_JOUR

        for s in p.get("sources") or []:
            if s["etat"] != A_JOUR or s["en_echec"]:
                quand = s["derniere_date"]
                quand = quand.strftime("%d/%m/%Y") if hasattr(quand, "strftime") else (quand or "n.d.")
                self._info(f"- {s['libelle']} : {s['etat']}{' · EN ÉCHEC' if s['en_echec'] else ''} (dernière donnée {quand})")
        if p.get("nb_bloquees"):
            self._ko(f"{p['nb_bloquees']} source(s) bloquée(s) : voir Administration → Sources & synchronisation")

    def _tickets(self):
        from esco.models import Ticket

        total = Ticket.objects.count()
        self._info(f"{total} ticket(s) en base")
        for (src, st), n in sorted(Counter(Ticket.objects.values_list("source", "statut")).items()):
            self._info(f"{src:<20} {st:<10} {n}")
        nouvelles = {"NON_PARVENUE", "PENALITE_COSPHI", "PENALITE_PUISSANCE", "TARIF_OPTIMISABLE", "FUEL_RUPTURE", "FUEL_NON_CERTIFIE"}
        if total and not Ticket.objects.filter(source__in=nouvelles).exists():
            self._info("aucun ticket des 6 nouvelles sources : normal avant la première passe de nuit (5 h 20)")

    def _detection(self):
        from esco.services import tickets_mvp1 as M

        auj = date.today()
        for nom, f in (
            ("Non parvenues", lambda: M.anomalies_non_parvenues(auj)),
            ("Pénalités cos φ / puissance", lambda: (lambda c, p: {**c, **p})(*M.anomalies_penalites())),
            ("Tarif / puissance optimisable", M.anomalies_optimisation),
            ("Rupture carburant", M.anomalies_rupture),
            ("Carburant non certifié", lambda: M.anomalies_fuel_non_certifie(auj)),
        ):
            try:
                n = len(f())
                self._ok(f"{nom:<30} {n} anomalie(s)")
            except M.SourceIndisponible as e:
                self._ko(f"{nom} : source indisponible ({e}) — la passe de nuit l'ignorera sans rien clore")
            except Exception as e:
                self._ko(f"{nom} : erreur {type(e).__name__}: {e}")

    def _datasets(self):
        from pilotage_grid.models import PilotageDataset

        attendu = {"sites": ("months", "sites", "con", "gp", "pm", "srcs", "corr"),
                   "efficacite": ("months", "cats", "nanalyse", "sites"),
                   "tarifs": ("comp", "rows", "bands", "inv")}
        for cle, champs in attendu.items():
            d = PilotageDataset.objects.filter(key=cle, is_active=True).defer("data").order_by("-version").first()
            if d is None:
                self._ko(f"jeu « {cle} » absent : la page correspondante affichera « non disponible »")
                continue
            data = PilotageDataset.objects.filter(pk=d.pk).values_list("data", flat=True).first() or {}
            manquants = [c for c in champs if c not in data]
            if manquants:
                self._ko(f"jeu « {cle} » v{d.version} : champs manquants {', '.join(manquants)}")
            else:
                n = len(data.get("rows") or data.get("sites") or [])
                self._ok(f"jeu « {cle} » v{d.version} du {d.created_at:%d/%m/%Y} · {n} ligne(s) · structure conforme")

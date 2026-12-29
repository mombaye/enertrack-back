"""Alerte mail quotidienne par responsable (retours CG, validée le 23/12/2026).

Chaque personne active qui a un rôle ESCO (users.CustomUser.role_esco) et une adresse mail reçoit, s'il y en a, la liste
de SES tickets ouverts : ceux qui lui sont affectés, plus ceux de son rôle que personne n'a encore pris. Les tickets en
retard viennent en premier. Personne sans rôle ESCO = aucun mail (tous les comptes existants au départ).
Envoi par le serveur de mail configuré (EMAIL_* dans l'environnement) ; sans configuration, Django l'écrit dans les logs.
Un échec d'envoi n'interrompt pas les autres. Désactivable par ESCO_ALERTES_MAIL_ACTIF=0 dans .env.
"""
from __future__ import annotations

import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.db.models import Q
from django.utils import timezone

from esco.models import Ticket
from esco.services.tickets import _fmt

logger = logging.getLogger(__name__)
MAX_LIGNES = 25


def tickets_de(user) -> list[Ticket]:
    q = Q(responsable=user)
    if user.role_esco:
        q |= Q(responsable__isnull=True, responsable_role=user.role_esco)
    ouverts = Ticket.objects.exclude(statut=Ticket.Statut.CLOS).filter(q)
    auj = timezone.localdate()
    return sorted(ouverts, key=lambda t: (not (t.echeance and t.echeance < auj), t.echeance or auj, -(t.montant_en_jeu or 0)))


def corps(user, tickets: list[Ticket]) -> tuple[str, str]:
    auj = timezone.localdate()
    retard = [t for t in tickets if t.echeance and t.echeance < auj]
    url = getattr(settings, "FRONTEND_URL", "").rstrip("/") + "/pilotage-esco#tickets"
    sujet = f"EnerTrack · {len(tickets)} ticket(s) ouvert(s)" + (f", dont {len(retard)} en retard" if retard else "")
    lignes = [f"Bonjour {user.first_name or user.username},", "",
              f"Vous avez {len(tickets)} ticket(s) ouvert(s)" + (f", dont {len(retard)} en retard" if retard else "") + " :", ""]
    for t in tickets[:MAX_LIGNES]:
        ech = t.echeance.strftime("%d/%m") if t.echeance else "sans échéance"
        lignes.append(f"- {'EN RETARD · ' if t in retard else ''}{t.reference} · {t.site_code} · {t.get_source_display()} · "
                      f"{_fmt(t.montant_en_jeu)} · échéance {ech}{'' if t.responsable_id else ' (à prendre)'}")
        lignes.append(f"  {t.probleme}")
    if len(tickets) > MAX_LIGNES:
        lignes.append(f"… et {len(tickets) - MAX_LIGNES} autre(s).")
    lignes += ["", f"Voir et traiter les tickets : {url}", "", "Message automatique EnerTrack (Pilotage ESCO)."]
    return sujet, "\n".join(lignes)


def envoyer_alertes() -> dict:
    if not getattr(settings, "ESCO_ALERTES_MAIL_ACTIF", True):
        return {"actif": False}
    st = {"actif": True, "envoyes": 0, "sans_ticket": 0, "echecs": 0}
    for u in get_user_model().objects.filter(is_active=True).exclude(role_esco="").exclude(email=""):
        tickets = tickets_de(u)
        if not tickets:
            st["sans_ticket"] += 1
            continue
        sujet, texte = corps(u, tickets)
        try:
            send_mail(sujet, texte, getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@enertrack.local"), [u.email])
            st["envoyes"] += 1
        except Exception:
            logger.warning("[esco] alerte mail non envoyée à l'utilisateur %s", u.pk, exc_info=True)
            st["echecs"] += 1
    return st

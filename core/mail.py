# core/mail.py
"""Le serveur mail est-il réglé ? Une seule réponse pour toute la plateforme.

Sans réglage, Django écrit les messages dans le journal du serveur et l'envoi « réussit » : personne ne reçoit rien.
Les écrans et les relances doivent donc poser la question avant d'annoncer « Mail envoyé ». Lecture des réglages seulement :
aucun message envoyé, aucun identifiant rendu."""
from __future__ import annotations

from django.conf import settings

NON_REGLE = "Serveur mail non réglé : le message n'est pas parti. Réglage à faire par l'IT."
_SANS_ENVOI = ("console", "dummy", "filebased")


def motif_mail_non_pret() -> str | None:
    """None si un message peut partir, sinon le motif à afficher. (La boîte en mémoire des tests compte comme un serveur.)"""
    backend = (getattr(settings, "EMAIL_BACKEND", "") or "").lower()
    if not backend or any(x in backend for x in _SANS_ENVOI):
        return NON_REGLE
    if "smtp" in backend and (getattr(settings, "EMAIL_HOST", "") or "") in ("", "localhost"):
        return NON_REGLE
    return None

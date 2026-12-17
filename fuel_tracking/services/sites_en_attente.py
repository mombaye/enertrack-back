"""Lignes d'import à site inconnu MISES EN ATTENTE, jamais chargées (addendum PO-1, lot R2 § 2.3, 17/12/2026).

Avant : les fichiers Base GE et Fiabilité capteurs gardaient un site inconnu sous son identifiant brut (il entrait dans les
calculs). Désormais une ligne dont le site est absent de Gestion des sites ET de l'inventaire Snowflake (SiteResolver) passe
« En attente » (code SITE_INCONNU) et n'est lue par aucun calcul. À chaque recalcul du référentiel (après un import et chaque
jour), les lignes en attente des derniers fichiers sont re-rapprochées : un site créé entre-temps est chargé sans réimport.
Clôture et Base cuves ignoraient déjà les sites inconnus (comportement inchangé)."""
from __future__ import annotations

CODE = "SITE_INCONNU"
MESSAGE = ("Site absent de Gestion des sites : ligne en attente, non chargée. Elle sera reprise automatiquement dès que le "
           "site existera dans Gestion des sites.")
SOURCES = ("BASE_GE", "FIABILITE_CAPTEURS")


def cle(site_id_resolved) -> str:
    """Clé site d'une ligne d'import pour les calculs : site rapproché seulement (jamais l'identifiant brut)."""
    return str(site_id_resolved or "").strip().upper()


def reprendre() -> dict:
    """Re-rapproche les lignes en attente du dernier fichier de chaque source ; retourne {source: [sites repris]}."""
    from fuel_tracking.models import FuelImportBatch as B, FuelImportRow as Row
    from fuel_tracking.services.stock_registry import SiteResolver

    resolver = None
    out = {}
    for src in SOURCES:
        b = B.objects.filter(source_type=src).exclude(status__in=("REJECTED", "FAILED")).order_by("-received_at", "-pk").first()
        if b is None:
            continue
        rows = [r for r in Row.objects.filter(batch=b, site_id_resolved__isnull=True).exclude(validation_status="REJECTED")
                if any((m or {}).get("code") == CODE for m in (r.messages or []))]
        if not rows:
            continue
        resolver = resolver or SiteResolver()
        repris = []
        for r in rows:
            sid = resolver.resolve(r.site_id_raw)
            if not sid or resolver.empty:
                continue
            r.site_id_resolved = sid
            r.messages = [m for m in (r.messages or []) if (m or {}).get("code") != CODE]
            r.validation_status = Row.ValidationStatus.WARNING if r.messages else Row.ValidationStatus.ACCEPTED
            r.save(update_fields=["site_id_resolved", "messages", "validation_status"])
            repris.append(sid)
        if repris:
            out[src] = repris
    return out

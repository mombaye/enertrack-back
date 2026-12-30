# core/sync_freshness.py
"""Fraîcheur des synchronisations automatiques (Snowflake, ENOC) : une seule vue pour toute la plateforme.

Chaque synchronisation planifiée trace déjà ses exécutions dans son propre modèle « …SyncRun ». Ici, on lit
le dernier succès de chacune et on le compare au délai attendu : une donnée qui n'arrive plus à l'heure se
voit avant que les écrans n'affichent des chiffres périmés.

États :
  A_JOUR     dernier succès dans le délai attendu
  EN_RETARD  dernier succès trop ancien (la dernière exécution peut être en échec ou bloquée)
  JAMAIS     aucune exécution réussie enregistrée (jamais confondu avec « à jour »)

Lecture seule : rien n'est relancé ni corrigé ici.
"""
from __future__ import annotations

import re

from django.conf import settings
from django.utils import timezone

A_JOUR, EN_RETARD, JAMAIS = "A_JOUR", "EN_RETARD", "JAMAIS"

# (clé, libellé, application, modèle, planification, âge maximal du dernier succès en minutes)
# L'âge maximal laisse la place à une exécution complète plus une exécution manquée.
SOURCES = (
    ("fuel_conso", "Consommations carburant (Snowflake)", "fuel_tracking", "FuelConsommationSyncRun", "toutes les 5 min", 120),
    ("fuel_enoc", "Mouvements ENOC", "fuel_tracking", "FuelEnocSyncRun", "toutes les 5 min", 60),
    ("fuel_stock", "Stock carburant (Snowflake)", "fuel_tracking", "FuelStockSyncRun", "toutes les 5 min", 60),
    ("fuel_daily_facts", "Faits journaliers GE (Snowflake)", "fuel_tracking", "FuelDailyFactsSyncRun", "toutes les heures", 180),
    ("financial_conso", "Suivi Conso GRID / ACM / solaire (Snowflake)", "financial", "FinancialConsoSyncRun", "toutes les 30 min", 150),
)


def masquer_identifiants(texte: str | None) -> str | None:
    """Retire d'un message d'erreur le compte et l'utilisateur Snowflake (jamais affichés : CLAUDE.md §3)."""
    if not texte:
        return texte
    texte = re.sub(r"[\w.-]+\.snowflakecomputing\.com", "[compte Snowflake]", texte)
    for nom in ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER"):
        valeur = str(getattr(settings, nom, "") or "")
        if len(valeur) >= 3:
            texte = texte.replace(valeur, f"[{nom.split('_')[1].lower()} Snowflake]")
    return texte


def _max_age(cle: str, defaut: int) -> int:
    return int(getattr(settings, "SYNC_FRESHNESS_MAX_AGE_MIN", {}).get(cle, defaut))


def sync_freshness(now=None) -> dict:
    from django.apps import apps

    now = now or timezone.now()
    lignes = []
    for cle, libelle, app, modele, planification, defaut in SOURCES:
        Run = apps.get_model(app, modele)
        dernier = Run.objects.order_by("-started_at").first()
        succes = Run.objects.filter(status="SUCCESS").order_by("-started_at").first()
        # dernière exécution terminée : une source illisible (Snowflake injoignable) peut être notée sur une exécution « SUCCESS »
        fini = Run.objects.exclude(status="RUNNING").order_by("-started_at").first()
        illisible = " | ".join(x for x in (getattr(fini, "snowflake_error", None), getattr(fini, "solar_error", None)) if x)
        max_age = _max_age(cle, defaut)
        quand = (succes.finished_at or succes.started_at) if succes else None
        age = int((now - quand).total_seconds() // 60) if quand else None
        etat = JAMAIS if age is None else (A_JOUR if age <= max_age else EN_RETARD)
        lignes.append({
            "cle": cle, "libelle": libelle, "planification": planification, "etat": etat,
            "dernier_succes": quand, "age_minutes": age, "age_max_minutes": max_age,
            "connecte": etat == A_JOUR and fini.status != "FAILED" and not illisible,
            "erreur_source": (masquer_identifiants(illisible) or "")[:300] or None,
            "derniere_execution": {
                "statut": dernier.status, "debut": dernier.started_at, "fin": dernier.finished_at,
                "erreur": masquer_identifiants((getattr(dernier, "error_message", None) or "")[:300]) or None,
            } if dernier else None,
        })
    en_alerte = [l for l in lignes if l["etat"] != A_JOUR]
    return {"genere_le": now, "tout_a_jour": not en_alerte, "nb_en_alerte": len(en_alerte), "sources": lignes}

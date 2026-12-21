"""Fraîcheur des sources pour l'accueil Pilotage ESCO : les synchronisations automatiques (core.sync_freshness, inchangé)
+ les sources par import ou par calcul (factures Sénélec, eFMS, closing carburant, estimation, évaluation financière).

Lecture seule. L'alerte horaire existante (core.check_sync_freshness) n'est pas modifiée : ces sources-ci dépendent
d'imports humains et ne déclenchent pas d'alerte, elles sont seulement affichées.
États : A_JOUR / EN_RETARD / JAMAIS (aucune trace : jamais affiché comme « à jour »).
"""
from __future__ import annotations

from datetime import date

from django.conf import settings
from django.utils import timezone

A_JOUR, EN_RETARD, JAMAIS = "A_JOUR", "EN_RETARD", "JAMAIS"

# clé → âge maximal en jours (réglable par ESCO_FRAICHEUR_MAX_JOURS)
SEUILS_DEFAUT = {"factures_senelec": 35, "efms": 2, "closing_carburant": 45, "estimation": 40, "evaluation_financiere": 2}


def _seuil(cle):
    return int(getattr(settings, "ESCO_FRAICHEUR_MAX_JOURS", {}).get(cle, SEUILS_DEFAUT[cle]))


def _ligne(cle, libelle, quand, detail=None, periode=None, maintenant=None):
    maintenant = maintenant or timezone.now()
    age = (maintenant - quand).days if quand else None
    seuil = _seuil(cle)
    etat = JAMAIS if age is None else (A_JOUR if age <= seuil else EN_RETARD)
    return {"cle": cle, "libelle": libelle, "etat": etat, "derniere_date": quand, "age_jours": age,
            "age_max_jours": seuil, "periode": periode, "detail": detail, "type": "import"}


def _mois_libelle(d: date | None):
    return d.strftime("%Y-%m") if d else None


def sources_import(maintenant=None) -> list[dict]:
    from billing.models import ImportBatch
    from certification.models import EfmsConnectionLog
    from estimation.models import EstimationBatch
    from financial.models import FinancialEvaluation
    from fuel_tracking.models import FuelImportBatch
    from django.db.models import Max

    lignes = []
    b = (ImportBatch.objects.filter(kind=ImportBatch.Kind.SENELEC_INVOICE, task_status=ImportBatch.TaskStatus.SUCCESS)
         .order_by("-imported_at").first())
    lignes.append(_ligne("factures_senelec", "Factures Sénélec", b and (b.task_updated_at or b.imported_at),
                         b and b.source_filename, maintenant=maintenant))
    e = EfmsConnectionLog.objects.filter(status=EfmsConnectionLog.Status.SUCCESS).order_by("-attempted_at").first()
    lignes.append(_ligne("efms", "eFMS (mesures de certification)", e and e.attempted_at, maintenant=maintenant))
    c = (FuelImportBatch.objects.filter(source_type=FuelImportBatch.SourceType.CLOSING, status=FuelImportBatch.Status.ACCEPTED)
         .order_by("-declared_period_end", "-received_at").first())
    lignes.append(_ligne("closing_carburant", "Closing carburant", c and (c.processed_at or c.received_at),
                         c and c.file_name, periode=c and _mois_libelle(c.declared_period_end), maintenant=maintenant))
    eb = EstimationBatch.objects.filter(status=EstimationBatch.Status.DONE).order_by("-year", "-month", "-finished_at").first()
    lignes.append(_ligne("estimation", "Estimation des factures", eb and (eb.finished_at or eb.created_at),
                         periode=eb and f"{eb.year:04d}-{eb.month:02d}", maintenant=maintenant))
    fe = FinancialEvaluation.objects.aggregate(d=Max("computed_at"))["d"] if hasattr(FinancialEvaluation, "computed_at") else None
    lignes.append(_ligne("evaluation_financiere", "Évaluation financière (marge GRID)", fe, maintenant=maintenant))
    return lignes


def fraicheur_esco(maintenant=None) -> dict:
    from core.sync_freshness import sync_freshness

    auto = sync_freshness(maintenant)
    lignes = [{"cle": l["cle"], "libelle": l["libelle"], "etat": l["etat"], "derniere_date": l["dernier_succes"],
               "age_jours": None if l["age_minutes"] is None else l["age_minutes"] // 1440, "periode": None,
               "detail": l["planification"], "type": "synchro"} for l in auto["sources"]]
    lignes += sources_import(maintenant)
    en_alerte = [l for l in lignes if l["etat"] != A_JOUR]
    return {"sources": lignes, "nb_en_alerte": len(en_alerte), "tout_a_jour": not en_alerte}

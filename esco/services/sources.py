"""Page « Sources & synchronisation » (maquette ESCO, écran ADMIN) : chaque source avec son mode, sa fréquence, sa dernière
mise à jour et son statut, puis le journal des imports.

Lecture seule : rien n'est relancé, importé ni corrigé ici. Les états de fraîcheur viennent de esco.services.fraicheur
(accueil, inchangé) et de core.sync_freshness ; on y ajoute les jeux Pilotage GRID et l'optimisation de puissance.
États : A_JOUR / EN_RETARD / JAMAIS ; « en_echec » = la dernière exécution connue a échoué (statut « Bloquée » si la
source n'est pas à jour). Une source sans trace n'est jamais affichée « à jour ».
"""
from __future__ import annotations

from django.conf import settings
from django.utils import timezone

from esco.services.fraicheur import A_JOUR, EN_RETARD, JAMAIS, fraicheur_esco

# clé → (mode, fréquence attendue)
MODES = {
    "factures_senelec": ("Fichier", "Mensuelle"),
    "efms": ("Connecteur", "À chaque campagne de certification"),
    "closing_carburant": ("Fichier", "Mensuelle"),
    "estimation": ("Calcul", "Mensuelle"),
    "evaluation_financiere": ("Calcul", "Après import des factures"),
    "optimisation": ("Calcul", "Mensuelle"),
}
PILOTAGE_LIBELLES = {
    "paiements": "Paiements (BAP)", "sites": "Sites et séries mensuelles", "demandes": "Sites demandés",
    "efficacite": "Efficacité énergétique", "tarifs": "Changements de tarif", "cosphi": "cos φ par site",
    "redevance": "Redevance Aktivco",
}
SEUILS_DEFAUT = {"pilotage_grid": 35, "optimisation": 40}


def _seuil(cle: str) -> int:
    return int(getattr(settings, "ESCO_FRAICHEUR_MAX_JOURS", {}).get(cle, SEUILS_DEFAUT[cle]))


def _etat(quand, seuil: int, maintenant):
    age = (maintenant - quand).days if quand else None
    return (JAMAIS if age is None else (A_JOUR if age <= seuil else EN_RETARD)), age


def _echecs() -> dict[str, bool]:
    """Dernière exécution en échec, pour les sources où on le sait."""
    from billing.models import ImportBatch
    from estimation.models import EstimationBatch
    from optimization.models import OptimizationBatch

    f = ImportBatch.objects.filter(kind=ImportBatch.Kind.SENELEC_INVOICE).order_by("-imported_at").first()
    e = EstimationBatch.objects.order_by("-created_at").first()
    o = OptimizationBatch.objects.order_by("-launched_at").first()
    return {
        "factures_senelec": bool(f and f.task_status == ImportBatch.TaskStatus.FAILURE),
        "estimation": bool(e and e.status == EstimationBatch.Status.FAILED),
        "optimisation": bool(o and o.status == OptimizationBatch.Status.FAILED),
    }


def sources_synchronisation(maintenant=None) -> list[dict]:
    from core.sync_freshness import sync_freshness
    from optimization.models import OptimizationBatch
    from pilotage_grid.models import PilotageDataset

    maintenant = maintenant or timezone.now()
    echecs = _echecs()
    auto = {s["cle"]: s for s in sync_freshness(maintenant)["sources"]}
    lignes = []
    for s in fraicheur_esco(maintenant)["sources"]:
        if s["type"] == "synchro":
            der = (auto.get(s["cle"]) or {}).get("derniere_execution") or {}
            mode, freq = "Connecteur", s["detail"]
            en_echec = der.get("statut") == "FAILURE"
            detail = der.get("erreur") if en_echec else None
        else:
            mode, freq = MODES.get(s["cle"], ("Fichier", None))
            en_echec = echecs.get(s["cle"], False)
            detail = s["detail"]
        lignes.append({"cle": s["cle"], "libelle": s["libelle"], "mode": mode, "frequence": freq, "etat": s["etat"],
                       "derniere_date": s["derniere_date"], "age_jours": s["age_jours"], "periode": s["periode"],
                       "detail": detail, "en_echec": en_echec})

    seuil = _seuil("pilotage_grid")
    actifs = {d.key: d for d in PilotageDataset.objects.filter(is_active=True).defer("data")}
    for cle, libelle in PILOTAGE_LIBELLES.items():
        d = actifs.get(cle)
        etat, age = _etat(d and d.created_at, seuil, maintenant)
        lignes.append({"cle": f"pilotage_{cle}", "libelle": f"Pilotage GRID · {libelle}", "mode": "Fichier",
                       "frequence": "Mensuelle", "etat": etat, "derniere_date": d and d.created_at, "age_jours": age,
                       "periode": None, "detail": d and (d.source_file or f"version {d.version}"), "en_echec": False})

    o = OptimizationBatch.objects.filter(status=OptimizationBatch.Status.DONE).order_by("-finished_at").first()
    quand = o and (o.finished_at or o.launched_at)
    etat, age = _etat(quand, _seuil("optimisation"), maintenant)
    mode, freq = MODES["optimisation"]
    lignes.append({"cle": "optimisation", "libelle": "Optimisation de puissance", "mode": mode, "frequence": freq,
                   "etat": etat, "derniere_date": quand, "age_jours": age, "periode": None, "detail": None,
                   "en_echec": echecs["optimisation"]})
    return lignes


def _nom(u) -> str | None:
    return (u.get_full_name() or u.username) if u else None


def journal_imports(limite: int = 30) -> list[dict]:
    """Derniers imports de fichiers et calculs, toutes sources confondues, du plus récent au plus ancien."""
    from billing.models import ImportBatch
    from estimation.models import EstimationBatch
    from fuel_tracking.models import FuelImportBatch
    from pilotage_grid.models import PilotageDataset

    lignes = []
    for b in ImportBatch.objects.select_related("imported_by").order_by("-imported_at")[:limite]:
        lignes.append({"date": b.imported_at, "source": f"Facturation · {b.get_kind_display()}", "fichier": b.source_filename,
                       "statut": b.task_status, "statut_libelle": b.get_task_status_display(),
                       "lignes_acceptees": None, "lignes_rejetees": None,
                       "detail": (b.task_message or "")[:200] or None, "par": _nom(b.imported_by)})
    for b in FuelImportBatch.objects.select_related("received_by").order_by("-received_at")[:limite]:
        lignes.append({"date": b.processed_at or b.received_at, "source": f"Carburant · {b.source_type}",
                       "fichier": b.file_name, "statut": b.status, "statut_libelle": b.get_status_display(),
                       "lignes_acceptees": b.rows_accepted, "lignes_rejetees": b.rows_rejected,
                       "detail": (b.status_message or "")[:200] or None, "par": _nom(b.received_by)})
    for d in PilotageDataset.objects.defer("data").order_by("-created_at")[:limite]:
        lignes.append({"date": d.created_at, "source": f"Pilotage GRID · {PILOTAGE_LIBELLES.get(d.key, d.key)}",
                       "fichier": d.source_file or None, "statut": "ACTIF" if d.is_active else "REMPLACE",
                       "statut_libelle": "Actif" if d.is_active else "Remplacé", "lignes_acceptees": None,
                       "lignes_rejetees": None, "detail": f"version {d.version}" + (f" · {d.note}" if d.note else ""),
                       "par": d.imported_by_label or None})
    for e in EstimationBatch.objects.order_by("-created_at")[:limite]:
        lignes.append({"date": e.finished_at or e.created_at, "source": "Calcul · Estimation des factures",
                       "fichier": None, "statut": e.status, "statut_libelle": e.get_status_display(),
                       "lignes_acceptees": e.total, "lignes_rejetees": None,
                       "detail": f"période {e.year:04d}-{e.month:02d} · {e.count_nc} non calculables", "par": None})
    lignes.sort(key=lambda l: l["date"] or timezone.now().replace(year=1970), reverse=True)
    return lignes[:limite]


def page_sources(maintenant=None) -> dict:
    sources = sources_synchronisation(maintenant)
    journal = journal_imports()
    dernier_carbu = next((l for l in journal if l["lignes_rejetees"] is not None), None)
    return {
        "sources": sources,
        "nb_a_jour": sum(s["etat"] == A_JOUR for s in sources),
        "nb_en_retard": sum(s["etat"] == EN_RETARD and not s["en_echec"] for s in sources),
        "nb_bloquees": sum(s["etat"] != A_JOUR and s["en_echec"] for s in sources),
        "nb_jamais": sum(s["etat"] == JAMAIS and not s["en_echec"] for s in sources),
        "dernier_import_carburant": dernier_carbu,
        "journal": journal,
    }

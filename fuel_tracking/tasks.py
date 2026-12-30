# fuel_tracking/tasks.py
"""
Tâches Celery planifiées (voir CELERY_BEAT_SCHEDULE dans settings.py) pour
la synchronisation automatique du module Suivi Carburant — exécutées
périodiquement pour rattraper rapidement les nouvelles données Snowflake/
ENOC sans attendre une intervention manuelle. Chaque commande gère déjà sa
propre traçabilité (FuelConsommationSyncRun / FuelEnocSyncRun /
FuelDailyFactsSyncRun / FuelStockSyncRun) et n'écrase que les mois concernés
(upsert par site) ou l'état courant (Stock, pas de notion de mois).

Le calcul CPH lui-même n'est pas planifié : il est fait à la demande, sur
la plage exacte choisie, à partir des faits journaliers synchronisés ici
(voir services/cph_engine.py).

Chaque tâche mensuelle couvre M ET M-1 (from_month=M-1, to_month=M) :
les données Snowflake/ENOC du mois précédent peuvent encore arriver pendant
les premiers jours du mois suivant (finalisations tardives, retards réseau),
et les tâches ne tournaient qu'en "mois courant" — d'où les 0 visibles dès
le 1er du mois suivant sur le mois qui venait de se terminer.
"""
import logging
from datetime import date, datetime

from celery import shared_task
from django.utils import timezone

logger = logging.getLogger(__name__)


def _exclusive(lock_name: str, ttl_s: int):
    """
    Décorateur anti-chevauchement des tâches planifiées toutes les 5 min : si la précédente tourne encore
    (synchro Snowflake lente), la nouvelle est ignorée au lieu de s'empiler (file Celery saturée, synchros
    « RUNNING » jamais terminées, faits journaliers qui n'avancent plus). Le verrou expire seul (ttl) si le
    processus est tué. Cache indisponible → on exécute quand même (pas de blocage silencieux).
    """
    from functools import wraps

    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            from django.core.cache import cache

            key = f"fuel_tracking:lock:{lock_name}"
            try:
                acquired = cache.add(key, timezone.now().isoformat(), timeout=ttl_s)
            except Exception:
                acquired = None
            if acquired is False:
                logger.warning("[fuel_tracking] %s ignorée : l'exécution précédente n'est pas terminée", lock_name)
                return None
            try:
                return fn(*args, **kwargs)
            finally:
                if acquired:
                    try:
                        cache.delete(key)
                    except Exception:
                        pass
        return wrapper
    return deco


def _prev_month(month_str: str) -> str:
    """Retourne le mois précédent au format YYYY-MM."""
    year, month = int(month_str[:4]), int(month_str[5:7])
    if month == 1:
        return f"{year - 1}-12"
    return f"{year}-{month - 1:02d}"


# M-1 + M (Snowflake, ENOC, snapshot stock mensuel) : nettement plus de 15 min en prod. Constaté le 2026-11-11 :
# avec 10/15 min, chaque exécution était tuée avant la fin → aucun run SUCCESS, voyant Snowflake rouge. 40/45 min,
# verrou 50 min (une seule exécution à la fois ; la planification toutes les 5 min est ignorée pendant ce temps).
@shared_task(bind=True, name="fuel_tracking.sync_fuel_consommation_current_month", soft_time_limit=40 * 60, time_limit=45 * 60)
@_exclusive("sync_fuel_consommation", 50 * 60)
def sync_fuel_consommation_current_month(self):
    from django.core.management import call_command

    current = timezone.now().strftime("%Y-%m")
    prev = _prev_month(current)
    try:
        call_command("sync_fuel_consommation", from_month=prev, to_month=current)
    except Exception:
        logger.exception(
            "[fuel_tracking] Échec sync_fuel_consommation planifiée (%s → %s)", prev, current
        )


@shared_task(bind=True, name="fuel_tracking.sync_enoc_fuel_movements_current_month", soft_time_limit=600, time_limit=900)
@_exclusive("sync_enoc_fuel_movements", 1800)
def sync_enoc_fuel_movements_current_month(self):
    from django.core.management import call_command

    current = timezone.now().strftime("%Y-%m")
    prev = _prev_month(current)
    try:
        # sync_enoc_fuel_movements accepte --month (un seul mois) — on enchaîne
        # les deux appels pour couvrir M-1 puis M.
        call_command("sync_enoc_fuel_movements", month=prev)
        call_command("sync_enoc_fuel_movements", month=current)
    except Exception:
        # sync_enoc_fuel_movements enregistre déjà l'échec dans FuelEnocSyncRun
        # avant de relever l'exception — on l'attrape ici juste pour ne pas
        # faire échouer bruyamment la tâche planifiée toutes les 5 min.
        logger.exception(
            "[fuel_tracking] Échec sync_enoc_fuel_movements planifiée (%s → %s)", prev, current
        )
    # Registre stock : projection des mouvements ENOC déjà synchronisés (aucune connexion ENOC en plus).
    try:
        from fuel_tracking.services.stock_enoc import sync_enoc_to_registry

        sync_enoc_to_registry()
    except Exception:
        logger.exception("[fuel_tracking] Échec projection ENOC → registre stock")


@shared_task(bind=True, name="fuel_tracking.sync_releves_terrain_enoc", soft_time_limit=300, time_limit=420)
@_exclusive("sync_releves_terrain_enoc", 900)
def sync_releves_terrain_enoc(self):
    """Relevés de terrain ENOC (fuel_declarations, lecture seule) → registre des relevés de stock (source ENOC_TERRAIN)."""
    from fuel_tracking.services.releves_terrain_enoc import synchroniser

    try:
        return synchroniser()
    except Exception:
        logger.exception("[fuel_tracking] Échec synchro des relevés de terrain ENOC")


@shared_task(bind=True, name="fuel_tracking.sync_declarations_pertes_enoc", soft_time_limit=300, time_limit=420)
@_exclusive("sync_declarations_pertes_enoc", 900)
def sync_declarations_pertes_enoc(self):
    """Vols, pertes et écarts déclarés dans ENOC (fuel_declarations, lecture seule) → registre des mouvements."""
    from fuel_tracking.services.declarations_pertes_enoc import synchroniser

    try:
        return synchroniser()
    except Exception:
        logger.exception("[fuel_tracking] Échec synchro des vols et pertes déclarés ENOC")


DAILY_FACTS_LOCK = "fuel_tracking:daily_facts_sync_lock"


def _run_daily_facts_sync(days: int, label: str):
    """
    Synchronisation des faits journaliers sous verrou : la resynchro nocturne (35 j) et la
    synchro horaire (J-3) suppriment/réécrivent les mêmes fenêtres, elles ne doivent pas
    se chevaucher. Cache indisponible → on exécute quand même (pas de blocage silencieux).
    """
    from django.core.cache import cache
    from django.core.management import call_command

    try:
        acquired = cache.add(DAILY_FACTS_LOCK, label, timeout=3 * 3600)
    except Exception:
        acquired = None
    if acquired is False:
        logger.warning("[fuel_tracking] sync_fuel_daily_facts %s ignorée : une synchro est déjà en cours", label)
        return
    try:
        call_command("sync_fuel_daily_facts", days=days)
    except Exception:
        logger.exception("[fuel_tracking] Échec sync_fuel_daily_facts planifiée (%s)", label)
    finally:
        if acquired:
            try:
                cache.delete(DAILY_FACTS_LOCK)
            except Exception:
                pass


@shared_task(bind=True, name="fuel_tracking.sync_fuel_daily_facts_recent", soft_time_limit=2400, time_limit=3000)
def sync_fuel_daily_facts_recent(self):
    """Faits journaliers CPH (Snowflake, lecture seule) sur J-3 → aujourd'hui : les
    données GE/redresseur/AC_METER arrivent avec quelques jours de retard."""
    _run_daily_facts_sync(3, "J-3")


@shared_task(bind=True, name="fuel_tracking.resync_fuel_daily_facts_nightly", soft_time_limit=9900, time_limit=10800)
def resync_fuel_daily_facts_nightly(self):
    """Resynchro nocturne J-35 → aujourd'hui : rattrape les données arrivées en retard
    (dont la conso mesurée VW_FUEL_REPORT) sans aucune action manuelle."""
    _run_daily_facts_sync(35, "J-35")


@shared_task(bind=True, name="fuel_tracking.check_cph_health_daily", soft_time_limit=25 * 60, time_limit=30 * 60)
def check_cph_health_daily(self):
    """Contrôle quotidien : chaque anomalie est journalisée en ERROR (alerting sur les logs)."""
    from fuel_tracking.services.cph_health import cph_health

    try:
        h = cph_health()
    except Exception:
        logger.exception("[fuel_cph][SANTE] contrôle de santé impossible")
        return
    for i in h["issues"]:
        logger.error("[fuel_cph][SANTE][%s] %s : %s", i["niveau"], i["code"], i["message"])
    if h["ok"]:
        logger.info("[fuel_cph][SANTE] OK %s", h["metrics"])


@shared_task(bind=True, name="fuel_tracking.sync_fuel_stock_current", soft_time_limit=600, time_limit=900)
@_exclusive("sync_fuel_stock", 1800)
def sync_fuel_stock_current(self):
    from django.core.management import call_command

    try:
        call_command("sync_fuel_stock")
    except Exception:
        logger.exception("[fuel_tracking] Échec sync_fuel_stock planifiée")


# Toutes les 15 min : une seule exécution à la fois, arrêt forcé d'une exécution qui ne se termine pas
# (sinon elle garde un processus du worker indéfiniment — cf. synchro financière, 2026-11-09).
@shared_task(bind=True, name="fuel_tracking.auto_import_stan_periodic", soft_time_limit=55 * 60, time_limit=60 * 60)
@_exclusive("auto_import_stan", 65 * 60)
def auto_import_stan_periodic(self):
    """Détecte un nouveau fichier Stan dans data_imports/stan/ et l'importe.

    La commande est idempotente : même fichier + mois déjà couverts → skip immédiat.
    Nouveau fichier → import de tous les mois ; même fichier + mois manquants → backfill.
    """
    from django.core.management import call_command

    try:
        call_command("auto_import_stan")
    except Exception:
        logger.exception("[fuel_tracking] Échec auto_import_stan planifiée")


@shared_task(bind=True, name="fuel_tracking.process_fuel_import_incoming", soft_time_limit=55 * 60, time_limit=60 * 60)
@_exclusive("process_fuel_import_incoming", 65 * 60)
def process_fuel_import_incoming(self):
    """Registre stock : traite les fichiers déposés dans FUEL_IMPORT_ROOT/incoming/{loliforce,scss,closing,modeles_cuves}."""
    from fuel_tracking.services.stock_import_pipeline import root, scan_incoming

    if not root().exists():
        logger.warning("[fuel_tracking] FUEL_IMPORT_ROOT introuvable (%s) : répertoire partagé non monté", root())
        return
    try:
        for b in scan_incoming():
            logger.info("[fuel_tracking] import stock %s %s → %s (%s)", b.source_type, b.file_name, b.status, b.status_message)
    except Exception:
        logger.exception("[fuel_tracking] Échec traitement des fichiers du registre stock")


@shared_task(bind=True, name="fuel_tracking.process_closing_upload", soft_time_limit=110 * 60, time_limit=120 * 60, max_retries=30)
def process_closing_upload(self, path: str, user_id: int | None = None, mois: str | None = None):
    """
    Rubrique Configuration : traite le fichier de clôture envoyé depuis l'interface (déposé dans incoming/closing/) puis
    recalcule les bilans des mois couverts. Partage le verrou du traitement du dossier d'import : si celui-ci tourne,
    nouvel essai 2 min plus tard (le fichier n'est jamais traité deux fois — empreinte + déplacement du fichier).
    """
    from django.core.cache import cache

    from fuel_tracking.services.closing_upload import process_saved

    key = "fuel_tracking:lock:process_fuel_import_incoming"
    try:
        acquired = cache.add(key, timezone.now().isoformat(), timeout=65 * 60)
    except Exception:
        acquired = None
    if acquired is False:
        raise self.retry(countdown=120)
    try:
        return process_saved(path, user_id, mois)
    except Exception:
        logger.exception("[fuel_tracking] Échec du traitement du Closing envoyé (%s)", path)
        raise
    finally:
        if acquired:
            try:
                cache.delete(key)
            except Exception:
                pass


@shared_task(bind=True, name="fuel_tracking.recompute_after_closing_withdrawal", soft_time_limit=110 * 60, time_limit=120 * 60)
def recompute_after_closing_withdrawal(self, batch_id: int, months: list[str]):
    """Rubrique Configuration : après le retrait d'un fichier de clôture, recalcule les bilans des mois qu'il couvrait
    (avancement enregistré sur le lot retiré, visible à l'écran)."""
    from fuel_tracking.models import FuelImportBatch
    from fuel_tracking.services.closing_upload import _month_range, parse_month, recompute_months

    batch = FuelImportBatch.objects.filter(pk=batch_id).first()
    if batch is None:
        return None
    try:
        return recompute_months([_month_range(parse_month(m)) for m in months], track=[batch])
    except Exception:
        logger.exception("[fuel_tracking] Échec du recalcul après retrait du lot %s", batch_id)
        raise


@shared_task(bind=True, name="fuel_tracking.recompute_after_guard_import", soft_time_limit=110 * 60, time_limit=120 * 60)
def recompute_after_guard_import(self, batch_id: int):
    """Rubrique Configuration : après l'import d'un fichier des sociétés de gardiennage (Loliforce / SCSS), recalcule les
    bilans des mois sans fichier de clôture touchés par ses relevés (avancement enregistré sur le lot, visible à l'écran)."""
    from fuel_tracking.models import FuelImportBatch
    from fuel_tracking.services.closing_upload import _month_range, parse_month, recompute_months
    from fuel_tracking.services.stock_import_pipeline import guard_months_to_recompute

    batch = FuelImportBatch.objects.filter(pk=batch_id).first()
    months = guard_months_to_recompute(batch) if batch else []
    if not months:
        return None
    try:
        return recompute_months([_month_range(parse_month(m)) for m in months], track=[batch])
    except Exception:
        logger.exception("[fuel_tracking] Échec du recalcul après import gardiennage du lot %s", batch_id)
        raise


VERROU_CHAINE = "fuel_tracking:lock:chaine_comptable_quotidienne"      # un seul calcul de la chaîne à la fois
VERROU_CHAINE_S = 3600
CHAINE_ATTENTE_S = 5 * 60
REPRISE_S, REPRISES = 3600, 6      # source muette pendant le calcul de la nuit : nouvel essai chaque heure, 6 fois au plus
REPRISES_ERREUR = 3                # calcul en échec : relancé 3 fois au plus, puis le contrôle de 7 h 43 alerte l'IT
CHAINE_ESSAIS = 13           # 65 min d'attente : plus que le verrou, qui expire seul si le worker a été arrêté


def _calculer_chaine() -> dict:
    """Calcul du mois ouvert. Le statut dit « ok » seulement si le calcul a eu lieu avec toutes ses sources, sinon le motif."""
    from fuel_tracking.services import chaine_comptable as CC

    mois = CC.mois_ouvert()
    if mois is None:
        return {"statut": "sans_demarrage"}
    try:
        r = CC.calculer_mois(mois, persister=True)
    except CC.SourcesNonLues as e:
        return {"statut": "indisponible", "mois": mois, "motif": str(e), "reessayer": True}
    except CC.ChaineIndisponible as e:
        return {"statut": "indisponible", "mois": mois, "motif": str(e)}
    except Exception as e:
        logger.exception("[fuel_tracking] Échec du calcul de la chaîne comptable %s", mois)
        return {"statut": "erreur", "mois": mois, "motif": f"calcul interrompu ({type(e).__name__}) : prévenir l'IT si cela se répète",
                "reessayer": True, "reprises_max": REPRISES_ERREUR}
    manque = [str(x) for x in r.get("sources_non_lues") or []]
    if manque:
        logger.warning("[fuel_tracking] Chaîne comptable %s, sources non lues : %s", mois, " ; ".join(manque))
        return {"statut": "sources_non_lues", "mois": mois, "motif": " ; ".join(manque), "reessayer": bool(CC.sources_bloquantes(manque))}
    return {"statut": "ok", "mois": mois, "sites": r["sites"], "bloquant": r["bloquant"]}


@shared_task(bind=True, name="fuel_tracking.chaine_comptable_quotidienne", soft_time_limit=50 * 60, time_limit=55 * 60)
@_exclusive("chaine_comptable_quotidienne", VERROU_CHAINE_S)
def chaine_comptable_quotidienne(self, reprise: int = 0):
    """Addendum v1.2.1 : calcul provisoire des deux chaînes (bilans terrain, lignes Finance) du premier mois non envoyé à la
    Finance. Rien à faire tant que l'import de démarrage (S5) n'est pas fait. Un mois envoyé n'est jamais recalculé.
    Source muette ou calcul en échec : les chiffres de la veille sont gardés et le calcul est repris une heure plus tard, sans attendre la
    nuit suivante. Chaque passage laisse une trace, lue par le contrôle du matin et par « État du Fuel »."""
    from fuel_tracking.services.controle_quotidien import noter_calcul

    debut, r = timezone.now(), _calculer_chaine()
    if r.get("reessayer") and reprise < r.get("reprises_max", REPRISES):
        chaine_comptable_quotidienne.apply_async(kwargs={"reprise": reprise + 1}, countdown=REPRISE_S)
        r["reprise_dans_s"] = REPRISE_S
    if r.get("mois"):
        noter_calcul(r, debut, reprise, r.get("reprise_dans_s"))
    return r


@shared_task(bind=True, name="fuel_tracking.reprendre_tickets_enoc", soft_time_limit=20 * 60, time_limit=25 * 60)
@_exclusive("reprendre_tickets_enoc", 25 * 60)
def reprendre_tickets_enoc(self):
    """D9, D10 (version 6 du 30/12/2026) : tickets ENOC arrivés, clôturés ou corrigés depuis le calcul de la nuit. Seuls leurs sites sont
    recalculés, sans attendre la nuit suivante."""
    from fuel_tracking.services import reprise_tickets as RT

    try:
        r = RT.reprendre()
    except Exception:
        logger.exception("[fuel_tracking] Échec de la reprise des tickets ENOC")
        return {"statut": "erreur"}
    if r.get("sites"):
        logger.info("[fuel_tracking] Reprise des tickets ENOC %s : %s site(s), %s", r["mois"], len(r["sites"]), r["statut"])
    return r


@shared_task(bind=True, name="fuel_tracking.controle_quotidien", soft_time_limit=30 * 60, time_limit=40 * 60)
@_exclusive("controle_quotidien", 45 * 60)
def controle_quotidien(self):
    """Lot 2 (29/12/2026) : contrôle du matin, alertes par mail (une par problème, puis une quand il est réglé), relance d'un calcul oublié."""
    from fuel_tracking.services import controle_quotidien as CQ

    try:
        r = CQ.executer()
    except Exception as e:  # noqa: BLE001 — « État du Fuel » dit alors que le contrôle est en retard
        logger.error("[fuel_tracking] Échec du contrôle quotidien (%s)", type(e).__name__)
        return {"statut": "erreur", "motif": type(e).__name__}
    return {"statut": "ok", "mois": r["mois"], "problemes": len(r["problemes"]), "regles": len(r["regles"]), "duree_s": r["duree_s"],
            "mails": {g: m["statut"] for g, m in r["mails"].items()}}


@shared_task(bind=True, name="fuel_tracking.chaine_comptable_apres_import", soft_time_limit=50 * 60, time_limit=55 * 60, max_retries=CHAINE_ESSAIS)
def chaine_comptable_apres_import(self, batch_ids: list[int]):
    """Relevés de gardiennage importés : même calcul que la nuit, tout de suite. Si un calcul tourne déjà, il a pu lire les données avant
    l'import : nouvel essai toutes les 5 min, 13 fois au plus. Avancement écrit sur les lots, visible dans Configuration."""
    from django.core.cache import cache

    from fuel_tracking.models import FuelImportBatch
    from fuel_tracking.services import chaine_comptable as CC
    from fuel_tracking.services.closing_upload import CHAINE_KEY, _set_progress

    lots = list(FuelImportBatch.objects.filter(pk__in=batch_ids))

    def suivre(statut, **infos):
        _set_progress(lots, {"statut": statut, "mois": mois, **infos}, CHAINE_KEY)

    mois, debut = CC.mois_ouvert(), timezone.now().isoformat()
    try:
        acquis = cache.add(VERROU_CHAINE, debut, timeout=VERROU_CHAINE_S)
    except Exception:  # noqa: BLE001 — cache indisponible : on calcule quand même
        acquis = None
    if acquis is False:
        if self.request.retries >= self.max_retries:
            suivre("NON_LANCE", fin=debut, motif="un autre calcul est resté en cours, relevés repris au calcul de la nuit")
            return {"statut": "non_lance", "mois": mois}
        suivre("EN_ATTENTE", demande_le=debut, motif="un calcul est déjà en cours, nouvel essai dans 5 min")
        raise self.retry(countdown=CHAINE_ATTENTE_S)
    try:
        suivre("EN_COURS", debut=debut)
        r = _calculer_chaine()
        mois = r.get("mois") or mois
        if r.get("mois"):
            from fuel_tracking.services.controle_quotidien import noter_calcul

            noter_calcul(r, datetime.fromisoformat(debut))
        statut = {"ok": "TERMINE", "sources_non_lues": "INCOMPLET"}.get(r["statut"], "ECHEC")       # incomplet : chiffres écrits sans une source
        suivre(statut, debut=debut, fin=timezone.now().isoformat(), motif=r.get("motif"))
        return r
    finally:
        if acquis:
            try:
                cache.delete(VERROU_CHAINE)
            except Exception:  # noqa: BLE001 — le verrou expire seul
                pass


@shared_task(bind=True, name="fuel_tracking.relances_periodes_ouvertes", soft_time_limit=20 * 60, time_limit=25 * 60)
@_exclusive("relances_periodes_ouvertes", 1800)
def relances_periodes_ouvertes(self):
    """Addendum v1.2.1 § 3.4 : liste J − 3 (mois en cours), liste résiduelle J + 5 (mois précédent), alertes > 45 jours.
    Chaque envoi part au Fuel Manager et à l'Energy Desk local (mail + Excel) ; une alerte 45 j n'est envoyée qu'une fois."""
    from fuel_tracking.services import relances_periodes_ouvertes as R

    try:
        return R.tache_du_jour()
    except Exception:
        logger.exception("[fuel_tracking] Échec des relances de périodes ouvertes")
        return None


@shared_task(bind=True, name="fuel_tracking.auto_compute_stock_balances", soft_time_limit=170 * 60, time_limit=180 * 60)
@_exclusive("auto_compute_stock_balances", 3 * 3600)
def auto_compute_stock_balances(self):
    """
    Calcul AUTOMATIQUE des bilans de stock des deux derniers mois complets (pour les mois à venir : plus aucune commande manuelle).
    Les nouvelles données (Closing, gardiens cumulés, ENOC) sont prises en compte à chaque passage ; une certification existante dont les
    données changent passe à « À recertifier » (jamais écrasée en silence). Idempotent.
    """
    from fuel_tracking.services.auto_balances import compute_recent_months

    try:
        result = compute_recent_months(2)
    except Exception:
        logger.exception("[fuel_tracking] Échec du calcul automatique des bilans de stock")
        return None
    warm_conso_cache.delay()   # écran Suivi Conso prêt dès la fin du calcul (pas de latence au premier affichage)
    return result


# Lectures Snowflake de fond du Suivi Conso : délai réseau bien sous la limite Celery (soft 600 / 900 s) → erreur propre, pas de SIGKILL
BG_SNOWFLAKE_TIMEOUT_S = 240


@shared_task(bind=True, name="fuel_tracking.warm_stock_initial_sources", soft_time_limit=900, time_limit=960)
def warm_stock_initial_sources(self, pairs: list):
    """Lit en tâche de fond (lecture seule) les valeurs Snowflake FMS / ENOC gardien de paires [site, "AAAA-MM-JJ"] et les met en cache."""
    from fuel_tracking.services.fuel_consommation_snowflake import network_timeout
    from fuel_tracking.services.stock_initial_sources import release_pairs, warm_pairs

    todo = {(s, date.fromisoformat(d)) for s, d in pairs}
    with network_timeout(BG_SNOWFLAKE_TIMEOUT_S):
        n = warm_pairs(todo)
    release_pairs(todo)   # succès seulement : après un échec, les paires restent « en cours » 30 min (pas de relance en boucle)
    return n


@shared_task(bind=True, name="fuel_tracking.warm_conso_cache", soft_time_limit=25 * 60, time_limit=30 * 60)
@_exclusive("warm_conso_cache", 30 * 60)
def warm_conso_cache(self):
    """Préchauffe l'écran Suivi Conso (calcul + valeurs Snowflake / ENOC de tous les sites) : affichage sans attente."""
    from fuel_tracking.views_comparison import warm_cache

    try:
        return warm_cache()
    except Exception:
        logger.exception("[fuel_tracking] Échec du préchauffage du Suivi Conso")
        return None


@shared_task(bind=True, name="fuel_tracking.refresh_ge_info", soft_time_limit=600, time_limit=660)
def refresh_ge_info(self):
    """Fabricant et type de GE (Snowflake SITE_DG, puis historique, puis ENOC ; lecture seule) mis en cache pour le Suivi Conso."""
    from django.core.cache import cache

    from fuel_tracking.services.fuel_consommation_snowflake import network_timeout
    from fuel_tracking.services.ge_info import LOCK_KEY, refresh

    try:
        with network_timeout(BG_SNOWFLAKE_TIMEOUT_S):
            res = refresh()
    except Exception:
        logger.exception("[fuel_tracking] Échec de la lecture du fabricant / type de GE (nouvel essai dans 30 min au plus tôt)")
        return None
    try:
        cache.delete(LOCK_KEY)   # lecture réussie : une prochaine demande pourra relancer
    except Exception:  # noqa: BLE001
        pass
    return res


@shared_task(bind=True, name="fuel_tracking.referentiel_ge", soft_time_limit=1800, time_limit=1900)
def referentiel_ge(self, mois: str | None = None):
    """Lot R2 : recalcul quotidien du référentiel unique des sites et des GE (statut GE, GE, capteurs) et de la liste
    « À corriger » ; mois par défaut = mois précédent. Une source illisible est ignorée et signalée dans le résumé."""
    from fuel_tracking.services.referentiel_ge import calculer

    try:
        return calculer(mois, user="tâche quotidienne")
    except Exception:
        logger.exception("[fuel_tracking] Échec du recalcul du référentiel GE")
        return None


@shared_task(bind=True, name="fuel_tracking.sync_fact_days", soft_time_limit=3 * 3600, time_limit=3 * 3600 + 300)
@_exclusive("sync_fact_days", 3 * 3600)
def sync_fact_days(self, days: list):
    """Faits journaliers Snowflake (lecture seule) des jours de relevé encore absents (ex. relevés de fin septembre, hors de la
    fenêtre J-35 de la resynchro nocturne). Un jour à la fois ; un jour en échec n'empêche pas les autres."""
    from datetime import date

    from django.core.management import call_command

    from fuel_tracking.services.stock_initial_sources import missing_fact_days

    done = []
    for d in missing_fact_days({date.fromisoformat(x) for x in days}):
        try:
            call_command("sync_fuel_daily_facts", start=d, end=d)
            done.append(d.isoformat())
        except Exception:
            logger.exception("[fuel_tracking] Échec de la synchro des faits du %s", d)
    return done


VALIDATION_V12_LOCK = "fuel_tracking:lock:validation_v12:{mois}"   # pris par l'écran au lancement, libéré en fin de run
VALIDATION_V12_LOCK_TTL = 50 * 60                                      # > limite dure de la tâche : jamais bloqué au-delà


@shared_task(bind=True, name="fuel_tracking.validation_conso_v12_run", soft_time_limit=40 * 60, time_limit=45 * 60)
def validation_conso_v12_run(self, mois: str, username: str = "", sites=None):
    """Run de validation v1.2 lancé depuis l'écran (spec §4, G9 : ≤ 30 min)."""
    from django.core.cache import cache

    from fuel_tracking.services import validation_v12_run as R

    y, m = map(int, mois.split("-"))
    try:
        run = R.run_month(date(y, m, 1), username or "écran", sites or None)
    finally:
        try:
            cache.delete(VALIDATION_V12_LOCK.format(mois=f"{y:04d}-{m:02d}"))
        except Exception:
            pass
    return {"run_id": run.pk, "duree_s": run.duree_s}


@shared_task(name="fuel_tracking.commande_cycle_calculer", soft_time_limit=25 * 60, time_limit=30 * 60)
def commande_cycle_calculer(mois: str, user_id: int | None = None):
    """Commande Fuel : besoin d'un mois dont les mois de référence ne sont pas encore calculés (lecture seule sur les sources)."""
    from django.contrib.auth import get_user_model

    from fuel_tracking.services import commande_cycle as C

    try:
        cycle = C.calculer(mois, get_user_model().objects.filter(pk=user_id).first())
    except ValueError as e:   # commande gelée, calcul incohérent : le motif est montré à l'écran
        C.noter_calcul(mois, "ERREUR", str(e))
        raise
    except BaseException as e:
        C.noter_calcul(mois, "ERREUR", f"calcul interrompu ({type(e).__name__}) : relancer, ou prévenir l'IT si cela se répète")
        raise
    C.noter_calcul(mois, None)
    return {"mois": mois, "lignes": cycle.lignes.count()}


@shared_task(name="fuel_tracking.simulation_conso_periode", soft_time_limit=40 * 60, time_limit=45 * 60)
def simulation_conso_periode(date_debut: str, date_fin: str, params: dict):
    """Suivis Consommations, période de plus de 92 jours (simulation, 23/12/2026) : calcul hors du serveur web,
    résultat rangé dans le cache de l'écran. Lecture seule sur les sources."""
    from datetime import date

    from fuel_tracking.views_comparison import calculer_et_mettre_en_cache

    calculer_et_mettre_en_cache(date.fromisoformat(date_debut), date.fromisoformat(date_fin), params)

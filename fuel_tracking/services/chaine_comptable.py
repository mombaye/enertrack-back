"""Calcul mensuel des deux chaînes de stock sur les données EnerTrack (addendum v1.2.1, lots S1 à S4).

Le calcul lui-même est dans `chaines_stock` (fonctions pures, testées sur T1–T30 / C1–C12) ; ce module ne fait que :
* lire les données (lecture seule des sources) :
  - bornes terrain admises (§ 2) : relevés de terrain ENOC, relevés de gardiennage (ENOC « relevé de gardien », fichiers
    Loliforce / SCSS), tickets de refueling ENOC (niveau après, sinon niveau avant + quantité approuvée ; vide ≠ 0).
    Ni le fichier Excel ni le Fuel Sensor FMS ne sont admis ;
  - flux datés au jour près (R2), chacun rattaché à SA demande ENOC (P1-13) : livraisons et ponctions terminées (quantité et
    date de réalisation) ; demandes validées non clôturées depuis 15 jours au plus au gel (quantité approuvée, « livraison non
    confirmée », P1-5). Ponction ajout = entrée sur le site demandeur, ponction retrait = sortie sur le site demandeur : une
    demande ne crée jamais de sortie sur un autre site. Sans n° de demande : non compté, onglet Contrôle ;
  - vols, vidanges et écarts d'inventaire : déclarations ENOC. Un vol / une vidange ne compte que validé(e) par le Fuel Manager
    ou l'Energy Desk Manager local (« perte qualifiée ») ; un écart d'inventaire corrige le stock de départ (P1-8) ;
  - conso théorique journalière th(d) = heures GE × CPH (moteur CPH, jour par jour ; jour non calculé = absent, jamais 0) ;
  - capacité de cuve (référentiel site, à défaut Base cuves) ;
* enregistrer les bilans terrain (chaînés) et les lignes Finance du mois (provisoires, puis figées à l'envoi) ;
* figer SF_c(N) à l'envoi Finance (R1).

Départ : l'import S5 (DemarrageChaineStock, StockComptableFige du mois de démarrage). Le premier mois calculable est le mois
suivant le démarrage (décembre 2026) ; ensuite, un mois n'est calculable que si le précédent a été envoyé à la Finance."""
from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Min
from django.utils import timezone

from fuel_tracking.services import chaines_stock as cs

logger = logging.getLogger(__name__)

MOVE_NATURE = {"THEFT": cs.VOL, "DRAIN": cs.VIDANGE}
TICKET_TERMINE = {"done", "closed", "completed", "termine", "terminé", "terminee", "terminée"}
TICKET_VALIDE = {"validated", "approved", "valide", "validé", "validee", "validée", "approuve", "approuvé"}
PERTE_QUALIFIEE = {"validated", "done", "closed", "valide", "validé", "validee", "validée", "termine", "terminé", "terminee", "terminée"}


class ChaineIndisponible(Exception):
    pass


class SourcesNonLues(ChaineIndisponible):
    """Une source n'a pas répondu pendant le calcul du parc entier : les lignes déjà enregistrées sont gardées, rien n'est réécrit.
    Sous-classe de ChaineIndisponible : la tâche de nuit, le bouton et la commande disent déjà ce motif au lieu d'annoncer un calcul réussi."""

    def __init__(self, motifs: list[str]):
        super().__init__(f"{' ; '.join(motifs)} : le calcul précédent est gardé, rien n'a été réécrit. Réessayer dans quelques minutes")
        self.motifs = motifs


class CalculEnCours(ChaineIndisponible):
    """Un autre calcul, un envoi ou un import tient déjà la chaîne comptable."""


@contextmanager
def seul_sur_la_chaine():
    """Calcul du parc, envoi à la Finance, import d'une clôture : un seul à la fois, avec le verrou du calcul de la nuit."""
    from django.core.cache import cache

    from fuel_tracking.tasks import VERROU_CHAINE, VERROU_CHAINE_S

    try:
        acquis = cache.add(VERROU_CHAINE, timezone.now().isoformat(), VERROU_CHAINE_S)
    except Exception:  # noqa: BLE001 — cache en panne : pas de blocage ; `ecriture_permise` protège encore les mois envoyés
        acquis = None
    if acquis is False:
        raise CalculEnCours("Un calcul de la chaîne comptable est en cours : réessayer dans quelques minutes")
    try:
        yield
    finally:
        if acquis:
            try:
                cache.delete(VERROU_CHAINE)
            except Exception:  # noqa: BLE001 — le verrou expire seul
                pass


def verrouiller_ecritures() -> None:
    """À appeler dans une transaction : calcul, envoi et import de clôture écrivent l'un après l'autre."""
    from fuel_tracking.models import DemarrageChaineStock as Dem

    Dem.objects.select_for_update().order_by("pk").values_list("pk", flat=True).first()


def ecriture_permise(mois: str) -> None:
    """Relu au moment d'écrire : le mois a pu être envoyé, ou le départ remplacé, pendant que le calcul tournait."""
    from fuel_tracking.models import ClotureCarburantMois as C

    verrouiller_ecritures()
    if C.objects.filter(mois=mois).exists():
        raise ChaineIndisponible(f"{mois} a été envoyé à la Finance pendant ce calcul : rien n'a été réécrit")
    if mois < (premier_mois() or ""):
        raise ChaineIndisponible(f"la clôture de {mois} a été importée pendant ce calcul : rien n'a été réécrit")


class Lecture(dict):
    """Résultat d'une lecture ; `erreurs` : motifs des sources qui n'ont pas répondu. Un dict simple (données fixes des tests) n'en a pas."""

    def __init__(self, *a, erreurs=()):
        super().__init__(*a)
        self.erreurs: set[str] = set(erreurs)


class LectureListe(list):
    """Liste construite à partir d'une lecture ; `erreurs` : motifs des sources qui n'ont pas répondu."""

    def __init__(self, *a, erreurs=()):
        super().__init__(*a)
        self.erreurs: set[str] = set(erreurs)


GARDIENS_NON_LUS = "Relevés de gardien ENOC non lus"
THEORIQUE_NON_LUE = "Heures de marche et CPH non lus"
SOURCES_TTL = 7 * 24 * 3600      # motif du dernier calcul gardé en cache : le calcul de la nuit le renouvelle ou l'efface


def _motif_gardiens(err: str) -> str:
    from fuel_tracking.services.stock_initial_sources import ENOC_NON_REGLE

    return ENOC_NON_REGLE.rstrip(".") if err == ENOC_NON_REGLE else GARDIENS_NON_LUS


def sources_bloquantes(motifs) -> list[str]:
    """Motifs qui empêchent de réécrire le mois et de l'envoyer. Une adresse ENOC non réglée (poste local, tests) reste seulement dite :
    en production, c'est la synchro ENOC en échec qui bloque alors l'envoi."""
    from fuel_tracking.services.stock_initial_sources import ENOC_NON_REGLE

    return sorted(m for m in motifs if m != ENOC_NON_REGLE.rstrip("."))


def _cle_sources(mois: str) -> str:
    return f"fuel-chaine:sources-non-lues:{mois}"


def noter_sources(mois: str, motifs) -> None:
    """Garde les sources non lues du dernier calcul du mois ; aucune : le motif précédent est effacé."""
    from django.core.cache import cache

    try:
        if motifs:
            cache.set(_cle_sources(mois), sorted(motifs), SOURCES_TTL)
        else:
            cache.delete(_cle_sources(mois))
    except Exception:  # noqa: BLE001 — cache en panne : l'envoi relit de toute façon les sources
        logger.warning("Sources non lues du mois %s non gardées en mémoire", mois)


def dernieres_sources_non_lues(mois: str) -> list[str]:
    """Motifs du dernier calcul du mois ; vide si toutes les sources ont répondu. Aucune lecture d'ENOC."""
    from django.core.cache import cache

    try:
        return cache.get(_cle_sources(mois)) or []
    except Exception:  # noqa: BLE001
        return []


def _garder_si_non_lue(mois: str, motifs, sites) -> None:
    """Calcul enregistré avec une source muette : s'arrête si tous les sites demandés ont déjà leur ligne, elles valent mieux qu'un stock
    estimé à tort. Un premier calcul du parc, même après celui d'un site seul, est enregistré avec son motif."""
    from fuel_tracking.models import LigneFinanceSite as L

    bloquantes = sources_bloquantes(motifs)
    if bloquantes and L.objects.filter(mois=mois, site_id__in=sites).count() >= len(sites):
        noter_sources(mois, motifs)
        raise SourcesNonLues(bloquantes)


def _f(v) -> float | None:
    return None if v is None else float(v)


def _dec(v) -> Decimal | None:
    return None if v is None else Decimal(str(round(float(v), 3)))


def _mois(a: int, m: int) -> str:
    return f"{a:04d}-{m:02d}"


def _am(mois: str) -> tuple[int, int]:
    try:
        a, m = int(mois[:4]), int(mois[5:7])
        date(a, m, 1)
    except (TypeError, ValueError):
        raise ChaineIndisponible("Mois attendu au format AAAA-MM.")
    return a, m


def _jour(dt) -> date | None:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        return timezone.localtime(dt).date() if timezone.is_aware(dt) else dt.date()
    return dt


def mois_demarrage() -> str | None:
    from fuel_tracking.models import DemarrageChaineStock as Dem

    return Dem.objects.order_by("mois_cloture").values_list("mois_cloture", flat=True).first()


def premier_mois() -> str | None:
    d = mois_demarrage()
    return _mois(*cs.mois_suivant(*_am(d))) if d else None


def mois_calculable(mois: str) -> tuple[bool, str | None]:
    """Un mois est calculable s'il suit le démarrage et que le mois précédent est envoyé (ou est le démarrage)."""
    from fuel_tracking.models import ClotureCarburantMois as C

    p = premier_mois()
    if p is None:
        return False, "import de démarrage (clôture de novembre, lot S5) non fait"
    if mois < p:
        return False, f"chaîne comptable démarrée en {p} : mois antérieur hors chaîne"
    prec = _mois(*cs.mois_precedent(*_am(mois)))
    if mois > p and not C.objects.filter(mois=prec).exists():
        return False, f"le mois précédent ({prec}) n'est pas encore envoyé à la Finance"
    return True, None


# ─── Lecture des données ─────────────────────────────────────────────────────────────────────────────────────────────

def _jours(d0: date, d1: date) -> list[date]:
    return [d0 + timedelta(days=i) for i in range((d1 - d0).days + 1)]


def age_max_ticket() -> int:
    """P1-5 : âge maximal, à la date de gel, d'un ticket validé non clôturé (réglage FUEL_ENOC_VALIDEES_AGE_MAX_J, 15 jours)."""
    from django.conf import settings

    try:
        return max(0, int(getattr(settings, "FUEL_ENOC_VALIDEES_AGE_MAX_J", cs.TICKET_VALIDE_AGE_MAX_J)))
    except (TypeError, ValueError):
        return cs.TICKET_VALIDE_AGE_MAX_J


CHAMPS_TICKET = ("site_id_resolved", "enoc_reference", "enoc_request_id", "actual_operation_at", "accounting_at", "approved_at", "requested_at",
                 "actual_quantity_l", "approved_quantity_l", "integrated_quantity_l", "integration_status", "non_integration_cause",
                 "type_family", "raw_movement_type", "raw_status", "tank_level_before_l", "tank_level_before_cm", "tank_level_after_l",
                 "tank_level_after_cm", "technician_name", "zone", "site_name", "ponction_source_site_resolved")


def ticket_de(m: dict) -> cs.Ticket:
    """Demande ENOC (FuelEnocQualifiedMovement) → ticket du moteur."""
    brut = " ".join(str(m["raw_status"] or "").lower().split())
    ponction = m["type_family"] == "PONCTION"
    reel = _f(m["actual_quantity_l"])
    integre = m["integration_status"] == "INTEGRE"
    if ponction:
        typ = cs.RETRAIT if "RETRAIT" in str(m["raw_movement_type"] or "").upper() or (reel is not None and reel < 0) else cs.RAJOUT
        statut = "TERMINEE" if brut in TICKET_TERMINE or reel is not None else ("VALIDEE" if brut in TICKET_VALIDE else "AUTRE")
    else:
        typ = cs.LIVRAISON
        if reel is None and integre:
            reel = _f(m["integrated_quantity_l"])
        # terminé mais non intégré (unité, doublon, statut…) : non compté, listé dans l'onglet Contrôle avec sa cause
        statut = "TERMINEE" if integre else ("VALIDEE" if brut in TICKET_VALIDE and reel is None else "AUTRE")
    av, avcm, ap, apcm = (_f(m[k]) for k in ("tank_level_before_l", "tank_level_before_cm", "tank_level_after_l", "tank_level_after_cm"))
    avant_zero = av == 0 and not (avcm or 0) > 0       # « 0 L » sans hauteur en cm : non saisi (E7), gardé pour le contrôle
    q = reel if reel is not None else _f(m["approved_quantity_l"])
    if typ == cs.RETRAIT and q is not None:
        q = -abs(q)
    vide_ok = av is not None and q is not None and abs(av + q) <= cs.TICKET_TOLERANCE_L   # cuve réellement vidée
    apres = ap if ap is not None and (ap != 0 or (apcm or 0) > 0 or vide_ok) else None
    return cs.Ticket(ref=str(m["enoc_reference"] or m["enoc_request_id"] or ""), type=typ, statut=statut,
                     realise_le=_jour(m["actual_operation_at"] or (m["accounting_at"] if integre and not ponction else None)),
                     valide_le=_jour(m["approved_at"]), demande_le=_jour(m["requested_at"]), approuve_l=_f(m["approved_quantity_l"]),
                     realise_l=reel, avant_l=None if avant_zero else av, avant_zero=avant_zero, apres_l=apres)


def tickets_enoc(sites: set[str] | None = None):
    """(site, ligne ENOC, ticket du moteur) de chaque demande non rejetée."""
    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ

    qs = EQ.objects.exclude(execution_state="REJETEE").exclude(site_id_resolved__isnull=True)
    if sites is not None:
        qs = qs.filter(site_id_resolved__in=list(sites))
    for m in qs.order_by("pk").values(*CHAMPS_TICKET):
        yield (m["site_id_resolved"] or "").upper(), m, ticket_de(m)


def _donnees_terrain(sites: set[str], d0: date, d1: date, gel: date | None = None) -> dict[str, list[cs.Donnee]]:
    """Bornes terrain candidates. `gel` : date de référence des tickets validés non clôturés (défaut : d1).
    Le dict rendu porte `erreurs` : une panne d'ENOC ne passe pas pour une absence de relevé."""
    from fuel_tracking.services import releves_terrain_enoc as TE
    from fuel_tracking.services import stock_initial_sources as SI

    out: dict[str, list[cs.Donnee]] = Lecture({s: [] for s in sites})
    for (sid, j), r in TE.releves(sites, d0, d1).items():
        if sid in out and r.get("litres") is not None:
            out[sid].append(cs.Donnee(j, cs.RELEVE_ENOC, stock_l=r["litres"], ref=str(r.get("ref") or ""),
                                      conversion_incertaine=bool(r.get("estime")), estimee=bool(r.get("estimation"))))
    pairs = {(s, j) for s in sites for j in _jours(d0, d1)}
    try:
        guards, err = SI._guard_readings(pairs)
    except Exception as e:  # noqa: BLE001 — ENOC injoignable : relevés de gardien absents, jamais inventés
        logger.warning("Relevés de gardien ENOC non lus : %s", e)
        guards, err = {}, type(e).__name__
    if err:                      # un seul lot en erreur suffit : on ne sait pas quels relevés manquent
        out.erreurs.add(_motif_gardiens(err))
    for (sid, j), g in (guards or {}).items():
        s = str(sid).upper()
        if s in out and (g or {}).get("litres") is not None:
            out[s].append(cs.Donnee(j, cs.GARDIENNAGE, stock_l=float(g["litres"]), ref="ENOC relevé de gardien",
                                    estimee=bool(g.get("estimation"))))
    for (sid, j), lst in SI.guard_file_readings(pairs).items():
        s = str(sid).upper()
        for g in lst:
            if s in out and g.get("litres") is not None:
                out[s].append(cs.Donnee(j, cs.GARDIENNAGE, stock_l=float(g["litres"]), ref=str(g.get("ref") or ""),
                                        conversion_incertaine=str(g.get("type", "")).endswith("_estime")))
    for sid, _m, t in tickets_enoc(sites):
        _mv, do, _motif = cs.lire_ticket(t, gel or d1, age_max_ticket())
        if do is not None and t.ref and d0 <= do.jour <= d1 and sid in out:
            out[sid].append(do)
    return out


def _relire_gardiens(sites: set[str], au: date, depuis: date | None = None) -> set[str]:
    """Relevés de gardien saisis dans ENOC après la première lecture du jour : relus avant un calcul enregistré. Rend le motif si ENOC est muet."""
    from fuel_tracking.services import stock_initial_sources as SI

    try:
        err = SI.relire_gardiens_vides(sites, au, depuis=depuis)
    except Exception as e:  # noqa: BLE001 — l'appelant décide : lignes gardées, ou premier calcul du mois avec son motif
        err = f"relevés de gardien ENOC non relus ({type(e).__name__})"
    if err:
        logger.warning("Calcul du mois : %s", err)
    return {_motif_gardiens(err)} if err else set()


def doublon_de(mv: cs.Mouvement, livrees) -> cs.Mouvement | None:
    """Livraison clôturée dont ce ticket, validé mais pas clôturé, est probablement le doublon : même site, à ±N jours (réglage
    FUEL_ENOC_VALIDEES_DOUBLON_JOURS ; 0 : aucun ticket n'est écarté). La plus proche."""
    from fuel_tracking.services.stock_initial_sources import enoc_validees_doublon_jours

    n = enoc_validees_doublon_jours()
    if mv.confirmee or mv.nature != cs.LIVRAISON or not n:
        return None
    return min((x for x in livrees if x.ref != mv.ref and abs((mv.jour - x.jour).days) <= n), key=lambda x: (abs((mv.jour - x.jour).days), x.ref), default=None)


def _mouvements(sites: set[str], d0: date, d1: date, gel: date | None = None) -> dict[str, list[tuple[cs.Mouvement, int | None, bool]]]:
    """site → [(mouvement, id du mouvement registre pour une perte, perte validée ?)]. `gel` : voir _donnees_terrain."""
    from fuel_tracking.models import FuelMovement as MV
    from fuel_tracking.services import declarations_pertes_enoc as DP
    from fuel_tracking.services import stock_initial_sources as SI

    out: dict[str, list] = {s: [] for s in sites}
    livrees: dict[str, list[cs.Mouvement]] = {}
    attente: dict[str, list] = {}
    depuis = SI.enoc_validees_depuis()
    for sid, _m, t in tickets_enoc(sites):
        mv, _do, _motif = cs.lire_ticket(t, gel or d1, age_max_ticket())
        if mv is None or not t.ref or sid not in out or not (d0 <= mv.jour <= d1):
            continue
        if mv.confirmee:
            out[sid].append((mv, None, False))
            if mv.nature == cs.LIVRAISON:
                livrees.setdefault(sid, []).append(mv)
        elif depuis and mv.jour >= depuis:
            attente.setdefault(sid, []).append(mv)
    for sid, lst in attente.items():
        for mv in lst:
            if doublon_de(mv, livrees.get(sid, ())) is not None:
                continue     # probable doublon d'une livraison clôturée (option réglable)
            out[sid].append((mv, None, False))
    dem = mois_demarrage()
    jdem = cs.dernier_jour(*_am(dem)) if dem else None
    lo = timezone.make_aware(datetime.combine(d0, datetime.min.time()))
    if jdem:   # vols et vidanges de la clôture de démarrage : validés après son gel, ils sont régularisés (P1-8, P1-15)
        lo = min(lo, timezone.make_aware(datetime.combine(jdem.replace(day=1), datetime.min.time())))
    hi = timezone.make_aware(datetime.combine(d1 + timedelta(days=1), datetime.min.time()))
    for pk, sid, mtype, when, qty, st, statut, evt, tref, nature_enoc in (
            DP.filtrer(MV.objects).filter(source_type="ENOC", site_id__in=list(sites), movement_type__in=list(MOVE_NATURE), retained_in_stock=True,
                              movement_datetime__gte=lo, movement_datetime__lt=hi).exclude(status="REJECTED")
            .values_list("pk", "site_id", "movement_type", "movement_datetime", "quantity_l",
                         "source_status", "status", "source_event_id", "ticket_reference", "raw_operation_type")):
        nat, j, s = MOVE_NATURE[mtype], _jour(when), (sid or "").upper()
        if s not in out or j is None or qty is None:
            continue
        declaration = str(evt or "").startswith(DP.PREFIXE)
        ref = str(tref or evt or "")
        if declaration and nature_enoc == "ecart_stock":
            if jdem and j <= jdem:
                continue     # déjà corrigé dans la clôture de démarrage : aucun effet sur les mois suivants (T39)
            out[s].append((cs.Mouvement(j.replace(day=1), abs(float(qty)), cs.ECART_INVENTAIRE, ref=ref), pk, True))
            continue
        if jdem and j <= jdem and not declaration:
            continue         # perte antérieure à la chaîne : déjà dans le stock de clôture de démarrage
        valide = statut in ("VALIDATED", "CLOSED") or (not declaration and str(st or "").strip().lower() in PERTE_QUALIFIEE)
        out[s].append((cs.Mouvement(j, abs(float(qty)), nat, ref=ref), pk, valide))
    return out


class JoursTh(dict):
    """{jour: conso théorique} ; `marche` : jours où le GE a tourné sans que les litres soient calculables."""

    def __init__(self, *a):
        super().__init__(*a)
        self.marche: set[date] = set()
        self.vues: dict[date, float] = {}     # jour → heures de marche vues par une source, même si le jour n'est pas calculé
        self.heures: dict[date, float] = {}   # jour → heures de marche sûres, pour compléter un jour de marche sans litres
        self.douteux: set[date] = set()       # jours dont la seule source d'heures est écartée : complétés seulement si la relecture du bilan la retient
        self.contredits: set[date] = set()    # jours où une source lit 0 h et une seule autre voit le GE tourner : jamais complétés
        self.bornes: dict[date, tuple[float, float]] = {}     # jour → heures possibles d'après un compteur terrain discontinu


def _th(sites: set[str], d0: date, d1: date) -> dict[str, dict[date, float | None]]:
    """site → {jour: conso théorique du jour (heures GE × CPH)} ; jour non calculé : absent (None). Un 0 h contredit le même jour
    par une autre source qui voit le GE tourner (compteur figé) n'est pas 0 L : le jour est non calculé."""
    from fuel_tracking.services.cph_engine import RT_COMPTEUR, RT_DSE, RT_REDRESSEUR
    from fuel_tracking.services.cph_service import compute_period

    if not sites or d1 < d0:
        return {}
    out: dict[str, dict] = Lecture()
    try:
        rows = compute_period(d0, d1, site_ids=sorted(sites), include_out_of_scope=False, max_jours=400)
    except Exception as e:  # noqa: BLE001 — moteur CPH indisponible : th absente (cascade § 6)
        logger.warning("Conso théorique journalière indisponible : %s", e)
        rows = []       # les heures de marche restent lues : un GE en marche n'est pas compté à 0 L pendant la panne
        out.erreurs.add(THEORIQUE_NON_LUE)
    for r in rows:
        dd = out.setdefault(str(r.get("site_id") or "").upper(), JoursTh())
        for x in r.get("daily") or []:
            j = x.get("date")
            j = date.fromisoformat(j[:10]) if isinstance(j, str) else j
            v, h = _f(x.get("conso_l")), _f(x.get("runtime_h"))
            brut = {k: _f(z) for k, z in (x.get("raw") or {}).items() if z is not None}
            lues = list(brut.values())
            pos = [z for z in lues if z > 0]
            vues = max(pos, default=0)
            if vues > 0:
                dd.vues[j] = vues
            # une seule source en marche contre un 0 h lu : doute (le 0 h de l'alarme ne compte pas, il remplace souvent une valeur absente)
            if len(pos) == 1 and any(brut.get(k) == 0 for k in (RT_DSE, RT_REDRESSEUR, RT_COMPTEUR)):
                dd.contredits.add(j)
            if h == 0 and vues > 0:
                v, h = None, 1.0
                if j not in dd.contredits:      # deux sources voient le GE tourner : la plus basse
                    dd.heures[j] = min(pos)
            elif h and j not in dd.contredits:
                dd.heures[j] = h
            elif h is None and lues:            # seule une source écartée par le moteur CPH a parlé ce jour-là
                dd.douteux.add(j)
            dd[j] = v
            if v is None and (h or 0) > 0:
                dd.marche.add(j)
    _lectures_rejetees(out, d0, d1)
    _vues_hors_inventaire(out, sites, d0, d1)
    return out


def _lectures_rejetees(out: dict, d0: date, d1: date) -> None:
    """Jours sans heures retenues, alors qu'une source a envoyé une valeur refusée par ses propres contrôles : un compteur terrain discontinu dit
    tout de même les heures possibles ce jour-là (`bornes`) ; une valeur hors de 0 à 24 h laisse un doute."""
    from django.db.models import Q

    from fuel_tracking.models import FuelSiteDailyFacts as F
    from fuel_tracking.services.cph_engine import TRACKER_MIN_COVERAGE_MIN

    vides = {s: {j for j, v in dd.items() if v is None and j not in dd.heures and j not in dd.contredits and j not in dd.douteux}
             for s, dd in out.items()}
    hors = Q()
    for k in ("dse_runtime_h", "dg_on_runtime_h", "tracker_runtime_h"):
        hors |= Q(**{f"{k}__lt": 0}) | Q(**{f"{k}__gt": 24})
    for s, j, *hs, t, cov in (F.objects.filter(
            hors | Q(tracker_runtime_h__isnull=False) & (Q(tracker_covered_min__lt=TRACKER_MIN_COVERAGE_MIN) | Q(tracker_covered_min__isnull=True)),
            site_id__in=sorted(s for s, js in vides.items() if js), date__range=(d0, d1))
            .values_list("site_id", "date", "dse_runtime_h", "dg_on_runtime_h", "tracker_runtime_h", "tracker_covered_min")):
        if j not in vides[s]:
            continue
        dd = out[s]
        if any(z is not None and not 0 <= z <= 24 for z in (*hs, t)):
            dd.douteux.add(j)
        elif t is not None:
            bas, haut = float(t), min(24.0, float(t) + max(1440 - (cov or 0), 0) / 60)
            x = dd.bornes.get(j, (bas, haut))
            dd.bornes[j] = (min(x[0], bas), max(x[1], haut))


def _vues_hors_inventaire(out: dict, sites: set[str], d0: date, d1: date) -> None:
    """Sites sans heures jour par jour (absents de l'inventaire des GE, ou rattachés à plusieurs DATA_ID) : heures de marche vues par
    l'alarme ou le contrôleur, pour qu'un GE en marche n'y soit pas non plus compté à 0 L (P1-3). Aucun litre n'est calculé ici.
    Une seule source en marche contre un 0 h lu : jour contredit, comme dans `_th`."""
    from django.db.models import Q

    from fuel_tracking.models import FuelSiteDailyFacts as F
    from fuel_tracking.services.cph_engine import TRACKER_MIN_COVERAGE_MIN

    sans = sorted(s for s in sites if not getattr(out.get(s), "vues", None))
    for s, j, *hs, t, cov in (F.objects.filter(Q(dg_on_runtime_h__gt=0) | Q(dse_runtime_h__gt=0) | Q(tracker_runtime_h__gt=0), site_id__in=sans,
                                               date__range=(d0, d1))
                              .values_list("site_id", "date", "dg_on_runtime_h", "dse_runtime_h", "tracker_runtime_h", "tracker_covered_min")):
        dg, dse, tr = (float(z) if z is not None and 0 <= z <= 24 else None for z in (*hs, t if (cov or 0) >= TRACKER_MIN_COVERAGE_MIN else None))
        if sum(1 for z in (dg, dse, tr) if z) == 1 and 0 in (dse, tr):
            out.setdefault(s, JoursTh()).contredits.add(j)
        h = max(dg or 0.0, dse or 0.0)
        if h > 0:
            v = out.setdefault(s, JoursTh()).vues
            v[j] = max(v.get(j, 0.0), h)


PART_SITES_JOUR = 0.8       # jour d'heures « reçu » : au moins 80 % des sites d'un jour habituel, pour toutes les sources et pour le rapport
                            # des GE (contrôleur, alarme), qui n'arrive pas en même temps que les compteurs terrain
PART_NIVEAU_MIN = 0.5       # un jour habituel compte au moins la moitié des sites du meilleur jour : quelques sites encore reçus pendant un
                            # long retard de Snowflake ne deviennent pas l'habitude
RATTRAPAGE_J = 35           # la synchronisation de nuit relit les 35 derniers jours : au-delà, un jour absent ne viendra plus


def reception_heures(au: date) -> dict:
    """Heures de marche reçues de Snowflake, jour par jour, pour les sites suivis (avec cuve à la clôture de départ ou dans la Base GE).
    Jour habituel = médiane des 35 derniers jours, pas le meilleur jour : une baisse durable du nombre de sites (site sorti du suivi, capteurs
    arrêtés) ne fait pas passer tous les jours suivants pour « pas encore reçus » (constaté en production le 29/12/2026).
    {recus, jours : {jour: (sites toutes sources, sites du rapport des GE)}, seuils}."""
    from statistics import median

    from django.db.models import Count, Q

    from fuel_tracking.models import DemarrageChaineStock as Dem, FuelSiteDailyFacts as F
    from fuel_tracking.services.cph_engine import TRACKER_MIN_COVERAGE_MIN

    suivis = {d.site_id for d in Dem.objects.all() if not sans_cuve(d)} | set(sites_base_ge())
    rapport = Q(dse_runtime_h__range=(0, 24)) | Q(dg_on_runtime_h__range=(0, 24))
    q = F.objects.filter(rapport | Q(tracker_runtime_h__range=(0, 24), tracker_covered_min__gte=TRACKER_MIN_COVERAGE_MIN),
                         date__range=(au - timedelta(days=60), au - timedelta(days=1)))
    if suivis:
        q = q.filter(site_id__in=suivis)
    n = {j: tuple(x) for j, *x in q.order_by().values_list("date").annotate(n=Count("site_id", distinct=True),
                                                                           r=Count("site_id", distinct=True, filter=rapport))}
    recents = [x for j, x in n.items() if j >= au - timedelta(days=RATTRAPAGE_J)]
    seuils = tuple(PART_SITES_JOUR * max(median(r), PART_NIVEAU_MIN * max(x)) for r, x in zip(zip(*(recents or n.values())), zip(*n.values())))
    return {"recus": {j for j, x in n.items() if all(a >= b for a, b in zip(x, seuils))}, "jours": n, "seuils": seuils}


def jours_attendus(au: date) -> tuple[date | None, frozenset[date]]:
    """(dernier jour d'heures de marche reçu de Snowflake pour la plupart des sites, jours récents pas encore reçus). Compté sur tout le
    parc suivi, même pour le calcul d'un seul site, et seulement avec des heures utilisables par le moteur CPH."""
    recus = reception_heures(au)["recus"]
    if not recus:
        return None, frozenset()
    return max(recus), frozenset(j for j in _jours(au - timedelta(days=RATTRAPAGE_J), au - timedelta(days=1)) if j not in recus)


def th_par_bilan(th: dict[str, dict], periodes: dict[str, list[tuple[date, date, date]]]) -> dict[str, JoursTh]:
    """Jours que la lecture du parc n'a pas su calculer, relus sur la période du bilan seul. Le moteur CPH écarte une source d'heures présente
    moins de la moitié de la période lue ; or celle du parc part du plus ancien relevé de départ de tous les sites et s'allonge chaque mois.
    Un jour où deux sources se contredisent reste sans théorique, quelle que soit la source retenue sur la période du bilan.
    `periodes` : {site: [(début, fin de lecture, dernier jour du bilan)]}. Un jour déjà calculé ne change jamais."""
    groupes: dict[tuple[date, date], dict[str, date]] = {}
    for s, ps in periodes.items():
        for a, b, fin in ps:
            if any((th.get(s) or {}).get(j) is None for j in cs.jours(a, min(b, fin))):
                groupes.setdefault((a, b), {})[s] = min(b, fin)
    out: dict[str, JoursTh] = Lecture()
    for (a, b), sites in sorted(groupes.items()):
        lus = _th(set(sites), a + timedelta(days=1), b)
        out.erreurs |= getattr(lus, "erreurs", set())
        for s, fin in sites.items():
            x, y = out.get(s), lus.get(s) or {}
            if x is None:
                x = out[s] = JoursTh(th.get(s) or {})
                for k in ("marche", "vues", "heures", "douteux", "contredits", "bornes"):
                    setattr(x, k, type(getattr(x, k))(getattr(th.get(s), k, ())))
            for j in cs.jours(a, fin):
                if j in getattr(y, "contredits", ()):
                    continue
                if x.get(j) is None and y.get(j) is not None:
                    x[j] = y[j]
                    x.douteux.discard(j)
                    x.marche.discard(j)
                    if y[j] > 0 and getattr(y, "heures", {}).get(j):
                        x.heures[j] = y.heures[j]
                elif x.get(j) is None and j in getattr(y, "heures", {}):
                    x.heures[j] = y.heures[j]
                    x.douteux.discard(j)
    return out


class ArretConfirme(float):
    """0 L/j confirmé par le compteur horaire lu sur site aux deux dates (décision du 14/12/2026) : une alarme contraire ne le refuse pas."""


MARCHE_MIN_H = cs.MARCHE_MIN_H   # heures dans le mois à partir desquelles un GE est dit « en marche »
MOIS_JOURS_MIN = 5   # en dessous, un mois commencé ne donne pas de taux : celui du mois précédent est repris


def dernier_jour_recu() -> date | None:
    """Dernier jour de données Snowflake en base, tous sites confondus."""
    from django.db.models import Max

    from fuel_tracking.models import FuelSiteDailyFacts as F

    return F.objects.aggregate(d=Max("date"))["d"]


def theorique_mois(annee: int, mois: int, sites: set[str], au: date) -> dict[str, dict]:
    """C8 : conso théorique du mois civil, la même partout (écran, fiche, taux de projection) : {site: détail de `theorique_hcph`} du 1er au
    dernier jour reçu. Calculée une fois pour tout le parc et gardée en mémoire tant que ni les heures ni les fichiers ne changent."""
    from django.core.cache import cache
    from django.db.models import Max

    from fuel_tracking.models import DemarrageChaineStock as Dem, FuelDailyFactsSyncRun as Run, FuelImportBatch

    vus = dernier_jour_recu()
    if not sites or vus is None:
        return {}
    deb, j1 = date(annee, mois, 1), cs.dernier_jour(annee, mois)
    fin = min(j1, au - timedelta(days=1), vus)
    if fin < deb:
        return {}
    tous = {d.site_id for d in Dem.objects.all() if not sans_cuve(d)} | set(sites)
    lot = FuelImportBatch.objects.aggregate(i=Max("id"))["i"]
    # dernière lecture des heures qui touche ce mois : des heures arrivées depuis changent la clé du cache
    lu = Run.objects.filter(status=Run.Status.SUCCESS, date_from__lte=fin, date_to__gte=deb).aggregate(f=Max("finished_at"))["f"]
    cle = f"fuel-theo-ecran:v3:{annee}-{mois:02d}:{fin}:{au}:{lot}:{len(tous)}:{lu}".replace(" ", "T")
    try:
        vals = cache.get(cle)
    except Exception:  # noqa: BLE001 — cache en panne : calcul direct
        vals = None
    if vals is None or not set(sites) <= set(vals):
        try:
            vals = theorique_hcph({s: (deb, fin) for s in tous})
        except Exception:  # noqa: BLE001 — la théorique manquante laisse le site « non calculable », avec son motif
            logger.exception("Conso théorique de l'écran illisible (%s → %s)", deb, fin)
            return Lecture(erreurs=[THEORIQUE_NON_LUE])
        try:
            cache.set(cle, vals, 6 * 3600)
        except Exception:  # noqa: BLE001
            pass
    return {s: vals[s] for s in sites if s in vals}


def _theo_ecran(sites: set[str], lo: date, hi: date, au: date) -> dict[str, dict[tuple[int, int], float]]:
    """Conso théorique (temps de marche GE retenu × CPH) ramenée au mois civil : {site: {(année, mois): litres du mois entier}}, à partir de
    5 jours écoulés. Taux = litres ÷ jours réellement vus par la source d'heures ; rien n'est inventé : un site sans heures, sans puissance
    ou sans courbe reste absent. Lecture de la base seulement (ni Snowflake, ni ENOC)."""
    out: dict[str, dict] = {}
    x, m = lo.year, lo.month
    while (x, m) <= (hi.year, hi.month):
        for s, d in theorique_mois(x, m, sites, au).items():
            v = taux_theorique(d)
            if v is not None and d["jours"] >= MOIS_JOURS_MIN:
                out.setdefault(s, {})[(x, m)] = v if isinstance(v, ArretConfirme) else v * cs.dernier_jour(x, m).day
        x, m = cs.mois_suivant(x, m)
    return out


def taux_theorique(d: dict | None) -> float | None:
    """Taux L/j d'une conso théorique. None si elle est absente, ou donnée avec réserve : affichée, mais elle ne projette pas un stock."""
    if not d or d.get("litres") is None or d.get("reserve") or not d.get("jours_vus"):
        return None
    return ArretConfirme(0) if d.get("arret_confirme") else d["litres"] / d["jours_vus"]


def theorique_hcph(fenetres: dict[str, tuple[date, date]]) -> dict[str, dict]:
    """C8, version 5 du 29/12/2026 : LA conso théorique, heures de marche retenues × CPH, sur la fenêtre de chaque site (premier jour ; dernier
    jour, compris). Mêmes fonctions que le tableau, sans relancer le moteur unique (c'est lui qui appelle ce calcul). {site: {litres, heures,
    source, cph_l_h, jours, jours_vus, du, au, motif, reserve, arret_confirme}} ; litres None avec son motif si les heures ou le CPH manquent."""
    from fuel_tracking.services import conso_comparison as C
    from fuel_tracking.services import moteur_unique as MU
    from fuel_tracking.services import stock_initial_sources as S

    rows = []
    for s, (deb, fin) in sorted(fenetres.items()):
        if deb <= fin:
            r = C._row(None, None, deb, fin, (fin - deb).days + 1, None, {}, None, site_id=s)
            S.mark_custom_period([r], deb, fin)
            r["fenetre_exacte"] = True
            rows.append(r)
    if not rows:
        return {}
    with MU.sans_moteur():
        S.enrich(rows, fetch=False)
    vus = {k: f"{k}_jours" for k in ("tm_dg_on", "tm_rectifier", "tm_index_fms", "tm_controleur")}      # relevé de terrain : période entière
    out = {}
    for r in rows:
        s, e = str(r["site_id"]).upper(), r.get("estimation_theorique") or {}
        deb, fin = fenetres[s] if s in fenetres else fenetres[r["site_id"]]
        n = (fin - deb).days + 1
        v, h, terrain = e.get("conso_theorique_l"), e.get("tm_retenu_h"), e.get("tm_terrain_h")
        out[s] = {"litres": None if v is None else float(v), "heures": h, "source": e.get("tm_source"), "cph_l_h": e.get("cph_l_h"),
                  "jours": n, "jours_vus": min(e.get(vus.get(S.cle_source(e.get("tm_source")), "")) or n, n), "du": deb.isoformat(), "au": fin.isoformat(),
                  "motif": None if v is not None else (e.get("conso_theorique_motif") or ("temps de marche n.d." if h is None else "CPH n.d.")),
                  "reserve": e.get("tm_retenu_reserve_motif") if e.get("tm_retenu_reserve") else None, "alerte": e.get("tm_alerte_plafond"),
                  "arret_confirme": v == 0 and terrain is not None and terrain < MARCHE_MIN_H}      # le compteur lu sur site n'a pas avancé
    return out


def hcph_bilans(demandes: dict[str, set[tuple[date, date]]], th: dict[str, dict]) -> dict[str, dict[tuple[date, date], cs.HeuresCph]]:
    """C8 : heures retenues × CPH sur la période de chaque bilan sans calcul jour par jour (`Contexte.demandes`), avec les mêmes règles que
    l'analyse d'une période : des jours sans heures sont complétés au taux des jours vus, si la moitié du bilan au moins est vue. Des heures
    données avec réserve, ou un 0 L contredit par une source qui voit le GE tourner, ne certifient rien."""
    out: dict[str, dict] = Lecture()
    reste = {s: sorted(ps) for s, ps in demandes.items() if ps}
    while reste:
        tour = {s: ps.pop() for s, ps in reste.items()}
        reste = {s: ps for s, ps in reste.items() if ps}
        try:
            lus = theorique_hcph({s: (a + timedelta(days=1), b) for s, (a, b) in tour.items()})
        except Exception:  # noqa: BLE001 — bilan « non calculable » avec son motif ; un résultat déjà enregistré n'est pas remplacé
            logger.exception("Conso théorique (heures × CPH) des bilans illisible")
            out.erreurs.add(THEORIQUE_NON_LUE)
            return out
        for s, (a, b) in tour.items():
            out.setdefault(s, {})[(a, b)] = _hcph_bilan(lus.get(s), a, b, th.get(s))
    return out


def _hcph_bilan(d: dict | None, a: date, b: date, th: dict | None) -> cs.HeuresCph:
    if not d or d.get("litres") is None:
        return cs.HeuresCph(None, cs.TH_SANS_CPH if d and d.get("heures") is not None else "")
    n, vus, taux = (b - a).days, d.get("jours_vus") or 0, taux_theorique(d)
    if vus < min(cs.TH_JOURS_MIN, n) or 2 * vus < n:
        return cs.HeuresCph(None, cs.TH_PEU)
    if taux is None:                                       # heures données avec réserve
        return cs.HeuresCph(None, cs.TH_DOUTE)
    v = d["litres"] if vus >= n else taux * n
    if zero_contredit(taux, sum(h for j, h in getattr(th, "vues", {}).items() if a < j <= b)):
        return cs.HeuresCph(None, cs.TH_CONTREDIT)
    return cs.HeuresCph(float(v), heures=d.get("heures"))


def _theo_ecran_periode(sites: set[str], deb: date, fin: date) -> dict[str, float | None]:
    """{site: conso théorique en L/j sur [deb ; fin]}, None si l'écran ne peut pas la calculer."""
    d = theorique_hcph({s: (deb, fin) for s in sites})
    return {str(s).upper(): taux_theorique(d.get(str(s).upper())) for s in sites}


def cph_mois_sites(th: dict, sites: set[str], a: date, b: date, au: date) -> dict[str, dict]:
    """Méthode 2 du § 6 pour chaque site. Mois de la chaîne (décembre 2026 et après, C8) : heures retenues × CPH, la théorique de l'écran ; à
    défaut, jours calculés du mois. Mois d'avant, déjà clôturés : jours calculés d'abord, comme au moment de leur clôture."""
    manque, pm = set(), premier_mois()
    x, m = a.year, a.month
    while (x, m) <= (b.year, b.month):
        if (min(cs.dernier_jour(x, m), au - timedelta(days=1)) - date(x, m, 1)).days + 1 >= MOIS_JOURS_MIN:
            if pm and _mois(x, m) >= pm:
                manque = set(sites)
                break
            for s in sites:
                v = _mois_calcules(th.get(s), date(x, m, 1), date(x, m, 1), au).get((x, m))
                if v is None or zero_contredit(v, heures_vues(th.get(s), au).get((x, m), 0)):
                    manque.add(s)
        x, m = cs.mois_suivant(x, m)
    ecran = _theo_ecran(manque, a, b, au) if manque else {}
    dem = _am(pm) if pm else None
    return {s: cph_mois(th.get(s), a, b, au, ecran.get(s), dem) for s in sites}


def _mois_calcules(th: dict | None, a: date, b: date, au: date) -> dict:
    out: dict = {}
    if not th:
        return out
    x, m = a.year, a.month
    while (x, m) <= (b.year, b.month):
        j1 = cs.dernier_jour(x, m)
        fin = min(j1, au - timedelta(days=1))
        ecoules = (fin - date(x, m, 1)).days + 1
        vals = [v for v in (th.get(date(x, m, 1) + timedelta(days=i)) for i in range(max(ecoules, 0))) if v is not None]
        # jours de marche sans litres : la moyenne des autres jours (surtout des arrêts à 0 L) serait trop basse, elle n'est pas prise
        biais = any((j.year, j.month) == (x, m) and j <= fin for j in getattr(th, "marche", ()))
        if not biais and len(vals) >= MOIS_JOURS_MIN and 2 * len(vals) >= ecoules:
            out[(x, m)] = sum(vals) / len(vals) * j1.day
        x, m = cs.mois_suivant(x, m)
    return out


def cph_mois(th: dict | None, a: date, b: date, au: date, ecran: dict | None = None, depuis: tuple[int, int] | None = None) -> dict:
    """Cascade § 6, méthode 2 : CPH du mois = moyenne journalière des jours calculés du mois × jours du mois, quand quelques jours
    manquent (ou ne sont pas encore passés). Au moins 5 jours et la moitié des jours écoulés doivent être calculés ; sinon la conso
    théorique de l'écran sur le même mois (`ecran`) ; sinon rien. À partir du mois `depuis` (C8), c'est l'inverse : la théorique de l'écran
    d'abord, dite dans `hcph`, pour qu'un site n'ait qu'une conso théorique.
    P1-3 : un mois où une source voit le GE tourner n'est jamais à 0 L, ni par l'écran (qui a pu retenir une alarme restée à 0 h), ni
    en reprenant le taux nul du mois précédent (GE redémarré, sans CPH) : il reste sans valeur, et il est dit dans `contredits`."""
    vues, ecran = heures_vues(th, au), ecran or {}
    calc = {k: v for k, v in _mois_calcules(th, a, b, au).items() if k not in ecran or not zero_contredit(v, vues.get(k, 0))}
    premier = {k: v for k, v in ecran.items() if depuis and k >= depuis and not zero_contredit(v, vues.get(k, 0))
               and not (v <= 0 and calc.get(k, 0) > 0 and not isinstance(v, ArretConfirme))}
    out = cs.CphMois({**ecran, **calc, **premier})
    out.hcph = frozenset(premier)
    contredits = {k for k, v in out.items() if zero_contredit(v, vues.get(k, 0))}
    for k in contredits:
        del out[k]
    propres = set(out)
    # mois sans assez de jours calculés (ex. les premiers jours du mois suivant) : taux du mois précédent
    x, m = a.year, a.month
    while (x, m) <= (b.year, b.month):
        p = cs.mois_precedent(x, m)
        if (x, m) not in out and (x, m) not in contredits and p in out:      # un 0 L refusé n'est pas un mois sans donnée
            if out[p] <= 0 and vues.get((x, m), 0) >= MARCHE_MIN_H:
                contredits.add((x, m))
            else:
                out[(x, m)] = out[p] / cs.dernier_jour(*p).day * cs.dernier_jour(x, m).day
        x, m = cs.mois_suivant(x, m)
    out.repris = frozenset(set(out) - propres)
    out.arrets = frozenset(k for k, v in out.items() if isinstance(v, ArretConfirme))
    out.contredits = frozenset(contredits)
    out.en_marche = frozenset(k for k, h in vues.items() if h >= MARCHE_MIN_H)
    return out


MOIS_FR = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre")
TAUX_PRECEDENT = "taux du mois précédent"


def taux_mois_precedent(mois: str, sites: set[str]) -> dict[str, tuple[float, str]]:
    """Dernier rang de la cascade § 6 (C6, version 5 du 29/12/2026) : {site: (conso du mois précédent en L/j, libellé)}. Mois de démarrage : conso
    reçue par la Finance (colonne FB de S5) ; ensuite, conso courante du mois envoyé, sans ses régularisations. Un mois lui-même projeté avec
    ce taux, ou limité par une cuve vide, ne sert pas de référence : le mois d'avant est lu à sa place, et le libellé le dit."""
    from fuel_tracking.models import DemarrageChaineStock as Dem, LigneFinanceSite as L

    dem, vu, out, reste = mois_demarrage(), _am(mois), {}, set(sites)
    while dem and reste:
        vu = cs.mois_precedent(*vu)
        p, n = _mois(*vu), cs.dernier_jour(*vu).day
        if p < dem:
            break
        if p == dem:
            lus = [(s, v, None) for s, v in Dem.objects.filter(mois_cloture=p, site_id__in=reste).values_list("site_id", "conso_finance_l")]
        else:
            lus = list(L.objects.filter(mois=p, site_id__in=reste).values_list("site_id", "conso_courante_l", "detail"))
        for s, v, x in lus:
            x = x or {}
            if x.get("cuve_vide") or (str(x.get("taux_projection_source") or "").startswith(("taux du mois", "taux de ")) and not (x.get("passage") or {}).get("bilans")):
                continue
            if v is None and x:
                continue
            reste.discard(s)
            if v is not None and v > 0:
                nom = f"{MOIS_FR[vu[1] - 1]} {vu[0]}"
                det = f"{nom} : {float(v):.1f} L sur {n} j".replace(".", ",")
                out[s] = (float(v) / n, f"{TAUX_PRECEDENT} ({det})" if vu == cs.mois_precedent(*_am(mois)) else f"taux de {nom}, dernier mois mesuré ({det})")
    return out


def zero_contredit(litres: float, heures: float) -> bool:
    """0 L calculé alors qu'une source voit le GE tourner, sauf arrêt confirmé par le compteur lu sur site."""
    return litres <= 0 and heures >= MARCHE_MIN_H and not isinstance(litres, ArretConfirme)


def heures_vues(th: dict | None, au: date) -> dict[tuple[int, int], float]:
    """{(année, mois): heures de marche vues}, jours passés seulement ; le jour même, encore incomplet, n'est pas calculé."""
    out: dict = {}
    for j, h in getattr(th, "vues", {}).items():
        if j < au:
            out[(j.year, j.month)] = out.get((j.year, j.month), 0.0) + h
    return out


def _capacites(sites: set[str]) -> dict[str, float]:
    from core.models import Site
    from fuel_tracking.services.stock_initial_sources import tank_capacities

    out = {k.upper(): float(v) for k, v in Site.objects.filter(site_id__in=list(sites), capacite_cuves_l__gt=0)
           .values_list("site_id", "capacite_cuves_l")}
    try:
        for k, v in tank_capacities(sites).items():
            out.setdefault(str(k).upper(), float(v))
    except Exception:  # noqa: BLE001
        pass
    return out


def sans_cuve(dem) -> bool:
    """Site « sans GE et sans cuve » dans la clôture. S'il porte pourtant un stock (CM ou CK ≠ 0 : 21 sites, 3 935,6 L dans
    la clôture de novembre), il est calculé comme un site avec cuve : sinon son stock figé disparaîtrait de la chaîne
    (stock au 1er ≠ SF_c figé, contrôle de continuité KO)."""
    return bool(dem.sans_cuve) and not float(dem.stock_fige_l or 0) and not float(dem.stock_releve_l or 0)


# ─── Calcul d'un mois ────────────────────────────────────────────────────────────────────────────────────────────────

def _drapeaux(motif: str) -> dict:
    ouvert, cloture = "confirm" in (motif or ""), motif == cs.SANS_QUANTITE
    return {"estimee": bool(motif) and not ouvert and not cloture, "confirmee": not ouvert and not cloture, "cloturee": cloture}


def borne_depart(dem) -> cs.Borne:
    """Première borne terrain : CK à sa date CE, avant ou après le dernier jour du mois de démarrage (P1-12)."""
    from fuel_tracking.services.import_cloture_s5 import ck_estimee

    return cs.Borne(dem.date_releve, float(dem.stock_releve_l), "CLOTURE_NOV", "colonne CK", estimee=ck_estimee(dem))


def gel_de(mois: str) -> date:
    """Gel du mois : date d'envoi si le mois est envoyé, sinon date de gel prévue (J + 5)."""
    from fuel_tracking.models import ClotureCarburantMois as C
    from fuel_tracking.services.cloture_mois import date_gel_finance

    c = C.objects.filter(mois=mois).first()
    return _jour(c.envoye_le) if c else date_gel_finance(mois)


MOTIF_HORS_GE = "livraison sur un site sans GE ni cuve (S5)"


def sites_base_ge() -> set[str]:
    """A7 : sites pour lesquels la Base GE en vigueur déclare un GE."""
    from fuel_tracking.services.base_ge import latest_sites

    return {s.upper() for s in latest_sites()}


LIB_HORS_GE = "Livraisons sur sites sans GE ni cuve (hors conso ESCO)"


def hors_ge(dem, base_ge: set[str]) -> bool:
    """A7 : site « sans GE et sans cuve » dans la clôture de démarrage, que la Base GE en vigueur ne contredit pas."""
    return bool(dem.sans_cuve) and dem.site_id not in base_ge


MOTIF_GE_MOBILE = "Pure Solar sans GE ni cuve : carburant de GE mobile, hors conso ESCO"


def motif_ecarte(dem, base_ge: set[str], solaires: set[str], recu: float) -> str | None:
    """Pourquoi un site sans GE ni cuve sort de la conso ESCO ; None : il y reste. Livré dans la période : A7. Pas livré, mais avec un stock dans la
    clôture (NDM_1069 : 200 L) : son stock partait en conso ESCO par projection. Réponse du Fuel Manager du 31/12/2026 : la conso d'un Pure Solar
    boosté est sur la ligne GE mobiles, jamais dans la conso ESCO. `solaires` : `sites_boostes.pure_solar_sans_ge`."""
    if not hors_ge(dem, base_ge):
        return None
    if recu > 0:
        return f"{MOTIF_HORS_GE} : {cs._fmt(recu)} reçus"
    if dem.site_id in solaires and not sans_cuve(dem):
        return f"{MOTIF_GE_MOBILE} ; stock de {cs._fmt(float(dem.stock_fige_l or 0))} dans la clôture, compté à part"
    return None


def marquer_declarees(mo: cs.Mouvement, dem, jdem: date) -> cs.Mouvement:
    """§ 4.7, P1-12, C4 : entrée ou ponction du 1er du mois suivant à CE. Le stock de clôture (CM) est lu à CE, donc après elle :
    elle est déjà dans la clôture de démarrage et ne compte pas une seconde fois."""
    if dem.releve_posterieur and mo.nature in (cs.LIVRAISON, cs.RAJOUT, cs.RETRAIT) and jdem < mo.jour <= dem.date_releve:
        return cs.Mouvement(mo.jour, mo.litres, mo.nature, declaree_mois_precedent=True, ref=mo.ref, confirmee=mo.confirmee,
                            statut_enoc=mo.statut_enoc)
    return mo


def detail_mouvements(mvts, debut: date, fin: date) -> list[dict]:
    """P1-13 : chaque mouvement avec son n° de demande ENOC, sa date réelle, son signe et son statut."""
    out = []
    for m in sorted(mvts, key=lambda x: (x.jour, x.ref)):
        if debut < m.jour <= fin:
            out.append({"ref": m.ref or None, "jour": m.jour.isoformat(), "nature": m.nature,
                        "litres": cs._r(m.signe if m.signe else -m.litres),
                        "statut": "déclarée en novembre" if m.declaree_mois_precedent else m.reserve or "confirmé"})
    return out


def demarrage_site(dem, bilans, ctx, au: date) -> dict:
    """P1-12 : écart, au 1er jour de la chaîne, entre le stock terrain (CK ramené au dernier jour) et le stock comptable (CM)."""
    from fuel_tracking.services.import_cloture_s5 import ck_estimee

    jdem = cs.dernier_jour(*_am(dem.mois_cloture))
    dep, cm, ck = borne_depart(dem), float(dem.stock_fige_l), float(dem.stock_releve_l)
    if dep.jour > jdem:
        x = cs.stock_recalcule(jdem, bilans, ctx, au, cs.Transition(dep.jour, ck, cm))
        v = x["valeur_l"] if x else None
    else:
        v = cs.stock_dernier_jour(jdem, bilans, ctx, au, dep)["valeur_l"]
    age = abs((jdem - dep.jour).days)
    vieux = age > cs.CK_AGE_ALERTE_J
    return {"ce": dep.jour.isoformat(), "ck_l": cs._r(ck), "cm_l": cs._r(cm), "stock_terrain_l": cs._r(v),
            "ecart_chaines_l": None if v is None else cs._r(v - cm), "age_ck_j": age, "confiance": cs.confiance(age),
            "ck_estimee": ck_estimee(dem),
            "alerte": f"relevé de départ vieux de {age} jours au {jdem:%d/%m/%Y} : confiance très faible" if vieux else None}


def _bilan_engine(b) -> cs.Bilan:
    deb = cs.Borne(b.debut_jour, float(b.debut_stock_l), b.debut_source, b.debut_ref, b.reserve_conversion, **_drapeaux(b.debut_non_certifiable))
    fin = (cs.Borne(b.fin_jour, float(b.fin_stock_l), b.fin_source, b.fin_ref, b.reserve_conversion, **_drapeaux(b.fin_non_certifiable))
           if b.fin_jour is not None and b.fin_stock_l is not None else None)
    return cs.Bilan(deb, fin, 0.0, 0.0, None, None, None, {"statut": b.statut},
                   [{**x, "jour": date.fromisoformat(x["jour"])} for x in b.donnees_refusees or []], _am(b.mois),
                   fige=b.bornes_figees, theo_fige=_f(b.conso_theorique_l))


def calculer_mois(mois: str, site_ids=None, au: date | None = None, persister: bool = True) -> dict:
    """Calcule (et enregistre, si `persister`) les bilans terrain et les lignes Finance du mois. Un mois déjà figé n'est
    jamais réécrit : ses lignes sont relues telles quelles.
    Calcul enregistré du parc entier alors qu'une source ne répond pas : SourcesNonLues si le mois a déjà des lignes (gardées telles
    quelles) ; sinon le premier calcul est enregistré et `sources_non_lues` donne le motif."""
    from fuel_tracking.models import (BilanTerrain, ClotureCarburantMois as C, DemarrageChaineStock as Dem, LigneFinanceSite as L,
                                      StockComptableFige as Fig)

    a, m = _am(mois)
    if C.objects.filter(mois=mois).exists():
        return resume(mois)
    ok, motif = mois_calculable(mois)
    if not ok:
        raise ChaineIndisponible(motif)
    j = cs.dernier_jour(a, m)
    j0 = cs.dernier_jour(*cs.mois_precedent(a, m))
    prec = _mois(*cs.mois_precedent(a, m))
    au = au or timezone.localdate()
    prem = mois == premier_mois()
    filtre = {str(s).upper() for s in site_ids} if site_ids else None
    dems = {d.site_id: d for d in Dem.objects.all() if filtre is None or d.site_id in filtre}
    sites = set(dems)
    figes = {k.upper(): float(v) for k, v in Fig.objects.filter(mois=prec, site_id__in=sites).values_list("site_id", "stock_fin_l")}
    cl_prec = C.objects.filter(mois=prec).first()
    # 1er mois de la chaîne : le démarrage est figé à son gel prévu (J + 5) ; une perte validée ensuite est régularisée (P1-8)
    gel_prec = _jour(cl_prec.envoye_le) if cl_prec else (gel_de(prec) if prem else None)
    ref_gel = max(au, gel_de(mois))   # P1-5 : âge des tickets validés non clôturés, à la date de gel
    hist: dict[str, list] = {}
    for b in BilanTerrain.objects.filter(site_id__in=sites, bornes_figees=True).order_by("site_id", "debut_jour"):
        x = _bilan_engine(b)
        if b.mois > prec and x.ferme:       # période ouverte à l'envoi, fermée par un calcul de ce mois-ci, pas encore envoyé : elle se referme
            x = cs.Bilan(x.debut, None, 0.0, 0.0, None, None, None, {"statut": cs.PERIODE_OUVERTE}, x.refus, _am(prec))     # à chaque calcul
        hist.setdefault(b.site_id, []).append(x)
    d0 = min([d.date_releve for d in dems.values()] + [x[0].debut.jour for x in hist.values() if x] or [j0])
    d0 = max(min(d0, j0), j - timedelta(days=360))   # calcul d'un seul site relevé après le 1er : ses flux depuis le 1er comptent aussi
    d1 = min(j + timedelta(days=cs.FENETRE_APRES_J), au)
    from fuel_tracking.services.sites_boostes import pure_solar_sans_ge

    base_ge, solaires = sites_base_ge(), pure_solar_sans_ge()
    actifs = {s for s, d in dems.items() if not sans_cuve(d) or s in base_ge}
    entier = persister and site_ids is None        # calcul du parc entier ; une décision sur un site n'attend pas ENOC
    non_lues: set[str] = set()
    if entier and actifs:
        non_lues |= _relire_gardiens(actifs, au, d0)
        _garder_si_non_lue(mois, non_lues, sites)         # tout de suite : sans attendre ENOC lot par lot
    donnees = _donnees_terrain(actifs, d0, d1, ref_gel) if actifs else {}
    non_lues |= getattr(donnees, "erreurs", set())
    if persister:          # site seul compris : sa bonne ligne n'est pas remplacée par une estimation faute de relevé
        _garder_si_non_lue(mois, non_lues, sites)
    mvts = _mouvements(sites, d0, max(d1, j), ref_gel)
    for sid, pk, fj, nat, litres in (BilanTerrain.objects.filter(site_id__in=sites, decision="QUALIFIE", qualification_l__gt=0,
                                                                  fin_jour__isnull=False)
                                     .values_list("site_id", "pk", "fin_jour", "qualification_nature", "qualification_l")):
        # § 15.3-3 / T23 : écart qualifié par le validateur dans EnerTrack → perte qualifiée, datée de la fin du bilan
        mvts.setdefault(sid, []).append((cs.Mouvement(fj, float(litres), cs.VOL if nat == "VOL" else cs.VIDANGE,
                                                      ref=f"qualification bilan {pk}"), f"BT{pk}", True))
    # le moteur CPH choisit la source d'heures d'après la période lue : la même pour un site recalculé seul et pour le parc entier
    d0_th = max(min(Dem.objects.aggregate(d=Min("date_releve"))["d"] or d0, d0), j - timedelta(days=360))
    th = _th(actifs, min(d0_th, date(a, m, 1)), min(d1, au - timedelta(days=1)))
    cph = cph_mois_sites(th, actifs, min(d0_th, j0), d1, au)
    hier = au - timedelta(days=1)
    periodes = {}
    for s in actifs:
        h = hist.get(s, [])
        debut = (h[-1].fin or h[-1].debut).jour if h else borne_depart(dems[s]).jour
        periodes[s] = [(x.debut.jour, min(cs.dernier_jour(*x.mois) + timedelta(days=cs.FENETRE_APRES_J), hier), x.fin.jour) for x in h if x.ferme] + [
            (debut, min(d1, hier), d1)]
    th_lu = th_par_bilan(th, periodes)
    caps, taux_prec, theo_mois = _capacites(actifs), taux_mois_precedent(mois, actifs), theorique_mois(a, m, actifs, au)
    for lu in (th, th_lu, theo_mois):
        non_lues |= getattr(lu, "erreurs", set())
    if persister:          # site seul compris : sa bonne ligne n'est pas remplacée par une estimation faute de relevé
        _garder_si_non_lue(mois, non_lues, sites)
    recu_au, attendus = jours_attendus(au)
    fin_th = min(j, recu_au or au - timedelta(days=1))       # un bilan ouvert est contrôlé jusque-là (`etat_theorique`)
    deja = set()
    comptees: dict[str, dict[str, float]] = {}
    gelees: dict[str, list] = {}
    for sid, mo_f, x in L.objects.filter(fige=True, site_id__in=sites, mois__lt=mois).values_list("site_id", "mois", "detail"):
        deja.update((x or {}).get("pertes_ids") or [])
        if (x or {}).get("entrees_comptees") is not None:
            am_f = _am(mo_f)
            gelees.setdefault(sid, []).append((cs.dernier_jour(*cs.mois_precedent(*am_f)), cs.dernier_jour(*am_f)))
            for e in [*x["entrees_comptees"], *(x.get("corrections_livraisons") or [])]:
                d_ = comptees.setdefault(sid, {})
                d_[e["ref"]] = d_.get(e["ref"], 0.0) + float(e["litres"])
    jdem = cs.dernier_jour(*_am(mois_demarrage()))

    def chaine(sid: str, ctx: cs.Contexte, depart: cs.Borne) -> list:
        return cs.chaine_terrain(depart, donnees.get(sid, []), ctx, [(a, m)], au=au, historique=hist.get(sid, []))

    from fuel_tracking.services.regle_certification import lecteur

    regle = lecteur()      # D11 : règle de certification du mois de chaque bilan
    sites_prets = []
    for sid, dem in sorted(dems.items()):
        mv = []
        ids_pertes_mois = []
        for mo, pk, valide in mvts.get(sid, []):
            if mo.nature == cs.ECART_INVENTAIRE:
                if mo.jour <= j0 and pk not in deja:    # déclaré après le gel de son mois : premier mois ouvert (R6)
                    mo = cs.Mouvement(j0 + timedelta(days=1), mo.litres, mo.nature, ref=mo.ref)
                if j0 < mo.jour <= j:
                    ids_pertes_mois.append(pk)
            elif mo.nature in cs.PERTES:
                if not valide:
                    continue
                if pk in deja or mo.jour > j0 or gel_prec is None:
                    q = mo.jour
                else:
                    q = gel_prec + timedelta(days=1)   # perte d'un mois gelé, qualifiée après son gel : reclassement (R6)
                mo = cs.Mouvement(mo.jour, mo.litres, mo.nature, qualifie_le=q, ref=mo.ref or str(pk))
                if (j0 < mo.jour <= j) or (mo.jour <= j0 and q > (gel_prec or q)):
                    ids_pertes_mois.append(pk)
            else:
                mo = marquer_declarees(mo, dem, jdem)
            mv.append(mo)
        ctx = cs.Contexte(mouvements=mv, th=th.get(sid), th_lu=th_lu.get(sid), capacite_l=caps.get(sid), cph_mois=cph.get(sid, {}),
                          attendus=attendus, taux_prec=taux_prec.get(sid), regle=regle)
        livre = ctx.recu(j0, j)
        # A7 : site « sans GE et sans cuve » livré ; calculé seulement si la Base GE en vigueur confirme un GE
        ctx.sans_cuve = sans_cuve(dem) and not (livre > 0 and sid in base_ge)
        ecarte = motif_ecarte(dem, base_ge, solaires, livre)
        depart = borne_depart(dem)
        bilans = [] if ecarte else chaine(sid, ctx, depart)
        cs.etat_theorique(bilans, ctx, j0, fin_th)         # bilan encore ouvert : sa théorique est demandée aussi, pour l'audit
        sites_prets.append((sid, dem, mv, ids_pertes_mois, ctx, livre, ecarte, depart, bilans))
    # C8 : bilans sans calcul jour par jour, contrôlés avec heures retenues × CPH ; lus en une fois pour tout le parc
    # moteur jour par jour en panne : rien n'est complété, ses contrôles (sources contradictoires, valeurs écartées) n'ont pas été faits
    hcph = {} if THEORIQUE_NON_LUE in non_lues else hcph_bilans({x[0]: x[4].demandes for x in sites_prets if x[4].demandes}, th)
    non_lues |= getattr(hcph, "erreurs", set())
    if persister:
        _garder_si_non_lue(mois, non_lues, sites)

    lignes, bilans_out = [], {}
    for sid, dem, mv, ids_pertes_mois, ctx, livre, ecarte, depart, bilans in sites_prets:
        if sid in hcph:
            ctx.hcph = hcph[sid]
            bilans = chaine(sid, ctx, depart)
        sf_prec = figes.get(sid)
        if sf_prec is None:
            ligne = {"mois": mois, "statut_stock": cs.NON_CALCULABLE, "libelle_statut": "NON CALCULABLE",
                     "phrase": f"stock comptable au {j0:%d/%m/%Y} non figé pour ce site", "alertes": [], "verdicts": []}
        else:
            tr = cs.Transition(dem.date_releve, float(dem.stock_releve_l), float(dem.stock_fige_l)) if prem else None
            ligne = cs.ligne_finance(a, m, sf_prec, bilans, ctx, au, gel_prec, None, tr, depart,
                                     () if ctx.sans_cuve else cs.regul_livraisons(ctx, gelees.get(sid, ()), comptees.get(sid, {})),
                                     donnees.get(sid, ()))
        if ecarte:
            ligne = cs.ecarter(ligne, f"{ecarte}, non certifié, hors conso déclarée tant que la Base GE ne confirme pas un GE ou une cuve")
        motif_t = MOTIF_GE_MOBILE if ecarte and livre <= 0 else MOTIF_HORS_GE
        ligne["terrain"] = ({"initial": cs.bloc_vide(motif_t), "final": cs.bloc_vide(motif_t), "tickets_refuses": {"motif_nd": motif_t}}
                            if ecarte or ctx.sans_cuve else cs.vue_terrain(a, m, bilans, depart, donnees.get(sid, ()), caps.get(sid), au))
        ligne["certification"] = cs.vue_certification(a, m, bilans, ligne, au) if sf_prec is not None else {"statut": None}
        ligne.update(site_id=sid, site_name=dem.site_name, region=dem.region, pertes_ids=ids_pertes_mois)
        if not ctx.sans_cuve:
            # théorique du mois civil, même cascade que la projection (C6 : jamais 0 L/j quand ce taux vient d'être refusé)
            ce_ = cs.conso_estimee(j0, j, ctx, bilans, livre if ligne.get("zero_refuse") else 0.0, theorique=True)
            ligne["theorique_hcph"] = theo_mois.get(sid)      # heures × CPH, telles que l'écran les montre (C8)
            ligne["conso_theorique_mois_l"], ligne["conso_theorique_methode"] = cs._r(ce_["litres"]), ce_["libelle"]
            ligne["theorique"] = cs.etat_theorique(bilans, ctx, j0, fin_th)
            ligne["mouvements"] = detail_mouvements(mv, min(j0, dem.date_releve) if prem else j0, max(d1, j))
            ligne["mouvements"] += [{"ref": m.ref, "jour": m.jour.isoformat(), "nature": m.nature, "litres": cs._r(-m.litres),
                                     "statut": f"régularisée : clôture de {m.jour:%m/%Y}"}
                                    for m in mv if m.nature in cs.PERTES and m.jour <= (min(j0, dem.date_releve) if prem else j0)
                                    and gel_prec is not None and m.qualifie_le and m.qualifie_le > gel_prec]
            if prem:
                ligne["demarrage"] = demarrage_site(dem, bilans, ctx, au)
                if ligne["demarrage"]["alerte"]:
                    ligne["alertes"] = [*(ligne.get("alertes") or []), ligne["demarrage"]["alerte"]]
        elif ecarte:
            ligne["mouvements"] = detail_mouvements(mv, j0, j)
        lignes.append(ligne)
        bilans_out[sid] = bilans
    if persister:
        _persister(mois, lignes, bilans_out, entier)
        if entier or sources_bloquantes(non_lues):       # un site recalculé seul peut poser le motif, jamais le lever
            noter_sources(mois, non_lues)
        try:
            journaliser_estimations(mois, lignes, bilans_out)
        except Exception:  # noqa: BLE001 — le journal ne bloque jamais le calcul
            logger.exception("Journal des estimations (§ 6) impossible pour %s", mois)
        return resume(mois, sources=non_lues)          # relu en base : commentaires de régularisation compris
    coms = dict(L.objects.filter(mois=mois).values_list("site_id", "commentaire_regularisation"))
    for x in lignes:
        x["commentaire_regularisation"] = coms.get(x["site_id"], "")
    return resume(mois, lignes, sources=non_lues)


DRAPEAUX = ("nature_regularisation", "cuve_vide", "zero_refuse", "conso_negative_l", "releve_a_faire", "hors_ge",
            "taux_projection_l_j", "taux_projection_source", "taux_nul", "theorique_hcph", "terrain")


def _persister(mois: str, lignes: list[dict], bilans: dict, parc: bool = True) -> None:
    """`parc` : calcul de tout le parc ; sinon la ligne porte `partiel` (elle ne prouve pas que le calcul de la nuit a eu lieu)."""
    from fuel_tracking.models import BilanTerrain, LigneFinanceSite as L

    from fuel_tracking.services import regle_certification as RC

    quand, regle = timezone.now().isoformat(), RC.resume(RC.regle_du_mois(*_am(mois)))      # D11 : trace de la règle appliquée au mois
    champs = ("stock_debut_l", "livraisons_l", "rajouts_retraits_l", "pertes_l", "pertes_regularisees_l", "pertes_sites_solaires_l",
              "conso_courante_l", "regularisation_cloture_l", "reclassement_l", "regularisation_livraisons_l", "ecart_inventaire_l",
              "conso_declaree_l", "stock_fin_l", "bouclage_l")
    with transaction.atomic():
        ecriture_permise(mois)
        for sid, bl in bilans.items():
            # bornes disparues d'abord : un bilan provisoire parti d'une ancienne borne romprait le chaînage des nouveaux
            BilanTerrain.objects.filter(site_id=sid, bornes_figees=False).exclude(debut_jour__in={b.debut.jour for b in bl}).delete()
            for b in bl:
                v = b.as_dict()
                vals = {"mois": _mois(*b.mois) if b.mois else mois, "debut_stock_l": _dec(b.debut.stock_l), "debut_source": b.debut.source,
                        "debut_ref": b.debut.ref[:128], "fin_jour": b.fin.jour if b.fin else None,
                        "fin_stock_l": _dec(b.fin.stock_l) if b.fin else None, "fin_source": b.fin.source if b.fin else "",
                        "fin_ref": (b.fin.ref if b.fin else "")[:128],
                        "reserve_conversion": b.debut.conversion_incertaine or bool(b.fin and b.fin.conversion_incertaine),
                        "debut_non_certifiable": b.debut.motif_non_certifiable or "",
                        "fin_non_certifiable": (b.fin.motif_non_certifiable or "") if b.fin else "", "motif": (v.get("motif") or "")[:255],
                        "statut": b.statut, "entrees_l": _dec(b.entrees_l), "pertes_qualifiees_l": _dec(b.pertes_l),
                        "variation_brute_l": _dec(b.variation_brute_l), "variation_retenue_l": _dec(b.variation_retenue_l),
                        "conso_theorique_l": _dec(b.theo_l), "ecart_l": _dec(v.get("ecart_l")), "seuil_l": _dec(v.get("seuil_l")),
                        "donnees_refusees": v["donnees_refusees"]}
                obj = BilanTerrain.objects.filter(site_id=sid, debut_jour=b.debut.jour).first()
                if obj is None:
                    obj = BilanTerrain(site_id=sid, debut_jour=b.debut.jour)
                for k, x in vals.items():
                    setattr(obj, k, x)
                obj.save()
        for x in lignes:
            obj = L.objects.filter(mois=mois, site_id=x["site_id"]).first() or L(mois=mois, site_id=x["site_id"])
            if obj.fige:
                continue
            for k in champs:
                setattr(obj, k, _dec(x.get(k)))
            obj.site_name, obj.region = x.get("site_name", "")[:255], x.get("region", "")[:128]
            obj.statut_stock, obj.libelle_statut = x.get("statut_stock") or "", (x.get("libelle_statut") or "")[:40]
            obj.confiance = x.get("confiance") or ""
            obj.detail = {k: x.get(k) for k in ("phrase", "motif_regularisation", "stock_recalcule_prec_l", "jours_report",
                                                 "methode_estimation", "alertes", "verdicts", "commentaire_obligatoire",
                                                 "certification", "pertes_ids", "passage", "entrees_comptees", "livraisons_non_confirmees",
                                                 "livraison_non_confirmee", "corrections_livraisons", "mouvements", "demarrage",
                                                 "conso_theorique_mois_l", "conso_theorique_methode", "theorique", *DRAPEAUX)}
            obj.detail["calcule_a"], obj.detail["regle"] = quand, regle
            if not parc:
                obj.detail["partiel"] = True
            obj.save()


def journaliser_estimations(mois: str, lignes: list[dict], bilans: dict) -> int:
    """§ 6 « suivi de la fiabilité » : quand un vrai relevé permet de recalculer le stock du dernier jour du mois
    précédent (SF*_c), et que ce stock figé était une estimation (projeté, reporté, ou importé de la clôture Excel),
    l'écart estimation − recalculé est enregistré, avec la méthode, la confiance et le nombre de jours de projection."""
    from fuel_tracking.models import JournalEstimationReleve as J, LigneFinanceSite as L, StockComptableFige as Fig

    prec = _mois(*cs.mois_precedent(*_am(mois)))
    j0 = cs.dernier_jour(*_am(prec))
    figes = {f.site_id: f for f in Fig.objects.filter(mois=prec)}
    anciens = {o.site_id: o for o in L.objects.filter(mois=prec)}
    n = 0
    for x in lignes:
        sid, star = x["site_id"], x.get("stock_recalcule_prec_l")
        f = figes.get(sid)
        if star is None or f is None or f.statut == cs.RELEVE:
            continue
        ancien = (anciens[sid].detail or {}) if sid in anciens else {}
        releve = next((b.fin.jour for b in bilans.get(sid, []) if b.ferme and b.debut.jour < j0 <= b.fin.jour), None)
        J.objects.update_or_create(site_id=sid, mois=prec, defaults={
            "jour": j0, "statut_estimation": f.statut or f.origine, "methode": ancien.get("methode_estimation"),
            "confiance": f.confiance or "", "jours_projection": ancien.get("jours_report"),
            "estimation_l": f.stock_fin_l, "recalcule_l": _dec(star), "ecart_l": _dec(float(f.stock_fin_l) - star),
            "releve_jour": releve})
        n += 1
    return n


def journal_estimations(mois: str | None = None) -> dict:
    """Synthèse du journal par méthode et par confiance (écart moyen absolu, part dans le seuil max(50 L ; 5 %))."""
    from fuel_tracking.models import JournalEstimationReleve as J

    qs = J.objects.all() if mois is None else J.objects.filter(mois=mois)
    groupes: dict[str, dict] = {}
    for o in qs:
        for cle in (f"methode {o.methode or 'import'}", f"confiance {o.confiance or 'n.d.'}"):
            g = groupes.setdefault(cle, {"n": 0, "abs": 0.0, "dans_seuil": 0})
            e, est = abs(float(o.ecart_l)), abs(float(o.estimation_l))
            g["n"] += 1
            g["abs"] += e
            g["dans_seuil"] += e <= max(cs.SEUIL_FIXE_L, cs.SEUIL_PCT / 100 * est)
    return {"mois": mois, "lignes": qs.count(), "groupes": {k: {"n": g["n"], "ecart_moyen_abs_l": round(g["abs"] / g["n"], 1),
                                                                 "pct_dans_seuil": round(100 * g["dans_seuil"] / g["n"])}
                                                             for k, g in sorted(groupes.items())}}


def date_du_calcul(lignes: list[dict]) -> str | None:
    """« JJ/MM/AAAA HH:MM » du dernier calcul enregistré (heure de Dakar), jamais l'heure de l'export."""
    from django.utils.dateparse import parse_datetime

    quand = max((x["calcule_a"] for x in lignes if x.get("calcule_a")), default=None)
    d = parse_datetime(quand) if quand else None
    return timezone.localtime(d).strftime("%d/%m/%Y %H:%M") if d else None


def _ligne_db(o) -> dict:
    d = {k: _f(getattr(o, k)) for k in ("stock_debut_l", "livraisons_l", "rajouts_retraits_l", "pertes_l", "pertes_regularisees_l",
                                        "pertes_sites_solaires_l", "conso_courante_l", "regularisation_cloture_l", "reclassement_l",
                                        "regularisation_livraisons_l", "ecart_inventaire_l", "conso_declaree_l", "stock_fin_l", "bouclage_l")}
    return {**d, **(o.detail or {}), "mois": o.mois, "site_id": o.site_id, "site_name": o.site_name, "region": o.region,
            "statut_stock": o.statut_stock, "libelle_statut": o.libelle_statut, "confiance": o.confiance or None, "fige": o.fige,
            "calcule_a": (o.detail or {}).get("calcule_a") or (o.calcule_le.isoformat() if o.calcule_le else None),
            "commentaire_regularisation": o.commentaire_regularisation}


TOTAUX = ("stock_debut_l", "livraisons_l", "rajouts_retraits_l", "pertes_l", "pertes_regularisees_l", "pertes_sites_solaires_l",
          "conso_courante_l", "regularisation_cloture_l", "reclassement_l", "regularisation_livraisons_l", "ecart_inventaire_l",
          "conso_declaree_l", "stock_fin_l")


FLUX = ("stock_debut_l", "livraisons_l", "rajouts_retraits_l", "pertes_l", "pertes_regularisees_l", "regularisation_livraisons_l",
        "ecart_inventaire_l")

# C3 : les postes du bilan, dans cet ordre partout (bilan matière, carte de la chaîne comptable, export Finance). La régularisation de
# clôture N−1 fait partie de la conso déclarée (§ 4.3) : elle est détaillée sous la conso, jamais ajoutée une seconde fois.
POSTES = (("stock_debut_l", "Stock au 1er jour (figé)", 1), ("livraisons_l", "Livraisons", 1), ("rajouts_retraits_l", "Rajouts − retraits", 1),
          ("regularisation_livraisons_l", "Régularisation des livraisons N−1", 1), ("pertes_l", "Pertes qualifiées", -1),
          ("pertes_regularisees_l", "Pertes régularisées N−1", -1), ("ecart_inventaire_l", "Écart d'inventaire", -1),
          ("stock_fin_l", "Stock au dernier jour", -1))


def bilan_matiere(tot: dict) -> dict:
    """Lignes affichées, conso déclarée affichée et CHECK recalculé à partir de ces mêmes chiffres."""
    lignes = [{"cle": k, "libelle": lib, "signe": "" if i == 0 else "+" if s > 0 else "−", "valeur": tot[k]} for i, (k, lib, s) in enumerate(POSTES)]
    calc = round(sum(s * tot[k] for k, _l, s in POSTES), 1)
    return {"lignes": lignes, "somme_l": calc, "conso_declaree_l": tot["conso_declaree_l"], "check_l": round(calc - tot["conso_declaree_l"], 1)}


def attendu_conso(x: dict) -> float:
    """Entrées nettes − sorties hors conso d'une ligne : conso déclarée = stock au 1er + ce total − stock au dernier jour (R3)."""
    g = lambda k: x.get(k) or 0  # noqa: E731
    return (g("livraisons_l") + g("rajouts_retraits_l") + g("regularisation_livraisons_l") - g("pertes_l") - g("pertes_regularisees_l")
            - g("ecart_inventaire_l"))


def resume(mois: str, lignes: list[dict] | None = None, limite: int | None = 50, sources=None) -> dict:
    """Totaux, compteurs et contrôles bloquants (§ 8.3) du mois ; lignes relues en base si non fournies. `limite` : nombre de sites cités
    par contrôle (None : tous, pour l'audit) ; `nb` donne toujours le total. `sources` : sources non lues de ce calcul (défaut : celles du
    dernier calcul enregistré)."""
    from fuel_tracking.models import LigneFinanceSite as L, StockComptableFige as Fig

    if lignes is None:
        lignes = [_ligne_db(o) for o in L.objects.filter(mois=mois)]
    prec = _mois(*cs.mois_precedent(*_am(mois)))
    figes = {k: float(v) for k, v in Fig.objects.filter(mois=prec).values_list("site_id", "stock_fin_l")}
    # C3 : un seul périmètre pour le stock au 1er, les flux, la conso et le stock au dernier jour : les sites calculés. Les autres
    # sortent des deux bornes à la fois, et leurs litres sont donnés à part.
    calcules = [x for x in lignes if x.get("conso_declaree_l") is not None]
    ecartes = [x for x in lignes if x.get("conso_declaree_l") is None]
    som = lambda k, ls: round(sum(x.get(k) or 0 for x in ls), 1)  # noqa: E731
    tot = {k: som(k, calcules) for k in TOTAUX}
    a_part = {"sites": len(ecartes), **{k: som(k, ecartes) for k in FLUX}}
    bilan = bilan_matiere(tot)
    regs = {n: {"sites": sum(1 for x in calcules if x.get("nature_regularisation") == n),
                "litres": som("regularisation_cloture_l", [x for x in calcules if x.get("nature_regularisation") == n])}
            for n in (cs.REGUL_TRANSITION, cs.REGUL_R6)}
    negatifs = [x["site_id"] for x in lignes if x.get("conso_negative_l") is not None
                or any((x.get(k) or 0) < -cs.EPS_L for k in ("stock_debut_l", "stock_fin_l", "conso_declaree_l"))]
    # C6 : le taux projeté fait foi, pas la conso (0,1 L suffisait à passer) ; ligne d'un calcul plus ancien : conso à 0 L d'un site ravitaillé
    a_zero = [x["site_id"] for x in calcules if (x["taux_nul"] if "taux_nul" in x else x.get("statut_stock") == cs.ESTIME_PROJETE and not x.get("cuve_vide")
              and not x["conso_declaree_l"] and any(e["litres"] > 0 for e in x.get("entrees_comptees") or [])
              and not (x.get("passage") or {}).get("bilans"))]
    compte = lambda k: {v: sum(1 for x in lignes if (x.get(k) or "") == v) for v in sorted({x.get(k) or "" for x in lignes})}  # noqa: E731
    bouclage = [x["site_id"] for x in lignes if x.get("bouclage_l") is not None and abs(x["bouclage_l"]) > 0.5]
    continuite = [x["site_id"] for x in lignes if x.get("stock_debut_l") is not None and x["site_id"] in figes
                  and abs(x["stock_debut_l"] - figes[x["site_id"]]) > 0.5]
    non_calc = [x["site_id"] for x in lignes if x.get("conso_declaree_l") is None and x.get("statut_stock") != cs.PAS_DE_BILAN]
    sans_commentaire = [x["site_id"] for x in lignes if x.get("commentaire_obligatoire") and not (x.get("commentaire_regularisation") or "").strip()]
    cumul = cumul_depuis_demarrage(mois, lignes)
    cumul_ecart = round(sum((x.get("stock_debut_l") or 0) + attendu_conso(x) - (x.get("conso_declaree_l") or 0)
                            - (x.get("stock_fin_l") or 0) for x in lignes if x.get("conso_declaree_l") is not None), 1)
    from fuel_tracking.services.certification_terrain import compteurs

    certifs = compteurs(mois)   # compteur unique (§ 15.3, T21)
    ouvertes = [x for x in lignes if (x.get("certification") or {}).get("statut") == cs.PERIODE_OUVERTE]
    return {
        "sources_non_lues": sorted(sources if sources is not None else dernieres_sources_non_lues(mois)),
        "mois": mois, "sites": len(lignes), "totaux": tot, "sites_calcules": sum(1 for x in calcules if x.get("statut_stock") != cs.PAS_DE_BILAN), "non_calculables": a_part,
        "totaux_parc": {k: som(k, lignes) for k in FLUX}, "bilan": bilan, "regularisations": regs,
        "releves_a_faire": sum(1 for x in lignes if x.get("releve_a_faire")), "cuves_vides": sum(1 for x in lignes if x.get("cuve_vide")),
        "sites_hors_ge": synthese_hors_ge(lignes), "conso_estimee": synthese_conso_estimee(lignes),
        "livraisons_non_confirmees": synthese_non_confirmees(lignes),
        "demarrage": synthese_demarrage(lignes),
        "statuts_stock": compte("statut_stock"), "confiance": compte("confiance"), "certification": certifs,
        "periodes_ouvertes": {"sites": len(ouvertes), "conso_estimee_non_certifiee_l": round(sum(
            (x["certification"].get("conso_estimee_l") or 0) for x in ouvertes), 1),
            "alertes_45j": sum(1 for x in ouvertes if x["certification"].get("alerte"))},
        "controles": {
            "bouclage_ligne": {"ok": not bouclage, "sites": bouclage[:limite], "nb": len(bouclage)},
            "continuite": {"ok": not continuite, "sites": continuite[:limite], "nb": len(continuite)},
            "cumul": {"ok": abs(cumul_ecart) <= 0.5 and abs(cumul["ecart_l"]) <= 0.5, "ecart_l": cumul_ecart, **cumul},
            "negatifs": {"ok": not negatifs, "sites": negatifs[:limite], "nb": len(negatifs)},
            "conso_nulle": {"ok": not a_zero, "sites": a_zero[:limite], "nb": len(a_zero)},
            "bilan": {"ok": abs(bilan["check_l"]) <= 1, "ecart_l": bilan["check_l"]},
            "non_calculables": {"nb": len(non_calc), "sites": non_calc[:limite]},
            "commentaires_manquants": {"ok": not sans_commentaire, "sites": sans_commentaire[:limite], "nb": len(sans_commentaire)},
        },
        "bloquant": bool(negatifs or a_zero or abs(bilan["check_l"]) > 1 or bouclage or continuite or sans_commentaire or abs(cumul_ecart) > 0.5 or abs(cumul["ecart_l"]) > 0.5),
        "lignes": lignes,
    }


def non_confirmees(lignes: list[dict]) -> list[tuple[str, dict]]:
    """A5 : demandes validées, pas encore clôturées, comptées dans le mois. Une seule règle pour la vue Direction et l'onglet Contrôle."""
    return [(x["site_id"], m) for x in lignes for m in mouvements_du_mois(x) if m["statut"] == cs.NON_CONFIRMEE]


def mouvements_du_mois(x: dict) -> list[dict]:
    """A1, A8 : mouvements retenus dans le mois civil de la ligne. Ni ceux déjà compris dans la clôture de novembre, ni ceux lus autour du mois
    pour les bornes (avant le 1er, de J + 1 à J + 5), ni ceux d'un site sans bilan."""
    if x.get("statut_stock") == cs.PAS_DE_BILAN:
        return []
    return [m for m in x.get("mouvements") or [] if str(m["jour"])[:7] == x.get("mois", str(m["jour"])[:7]) and m["statut"] != "déclarée en novembre"]


def synthese_hors_ge(lignes: list[dict]) -> dict:
    """A7 : carburant livré sur des sites sans GE ni cuve, un seul chiffre sur tous les écrans. `litres_avec_stock` : part déjà comprise dans les
    livraisons du mois (sites qui portent un stock, non calculables)."""
    ls = [x for x in lignes if litres_hors_ge(x) > 0]      # un site mis à part sans livraison n'est pas un site livré
    a_stock = [x for x in ls if x.get("statut_stock") != cs.PAS_DE_BILAN]
    return {"sites": len(ls), "litres": round(sum(litres_hors_ge(x) for x in ls), 1), "avec_stock": len(a_stock),
            "litres_avec_stock": round(sum(litres_hors_ge(x) for x in a_stock), 1)}


def litres_hors_ge(x: dict) -> float:
    return ((x.get("pertes_sites_solaires_l") or 0) + sum(e["litres"] for e in (x.get("entrees_comptees") or []) if e["litres"] > 0)) if x.get("hors_ge") else 0.0


def livraisons_hors_ge(mois: list[str], site_ids: set[str] | None = None) -> dict:
    """A7 : la même synthèse, relue en base pour un ou plusieurs mois ; un site livré deux mois de suite compte une fois."""
    from fuel_tracking.models import LigneFinanceSite as L

    qs = L.objects.filter(mois__in=mois, detail__hors_ge=True)
    ls = [_ligne_db(o) for o in (qs if site_ids is None else qs.filter(site_id__in=site_ids))]
    r = synthese_hors_ge(ls)
    ls = [x for x in ls if litres_hors_ge(x) > 0]
    return {**r, "sites": len({x["site_id"] for x in ls}), "avec_stock": len({x["site_id"] for x in ls if x.get("statut_stock") != cs.PAS_DE_BILAN})}


def synthese_non_confirmees(lignes: list[dict]) -> dict:
    """D10 (30/12/2026) : « non confirmée » = pas encore clôturée dans ENOC. `sans_quantite` : clôturées sans quantité réalisée, comptées à part."""
    ms = non_confirmees(lignes)
    sq = [(x["site_id"], m) for x in lignes for m in mouvements_du_mois(x) if m["statut"] == cs.SANS_QUANTITE]
    return {"sans_quantite": {"demandes": len(sq), "sites": len({s for s, _ in sq}), "litres": round(sum(abs(m["litres"] or 0) for _, m in sq), 1)},
            "demandes": len(ms), "sites": len({s for s, _ in ms}), "litres": round(sum(abs(m["litres"] or 0) for _, m in ms), 1),
            "retraits_l": round(sum(-m["litres"] for _, m in ms if (m["litres"] or 0) < 0), 1),
            "livraisons_l": round(sum(m["litres"] or 0 for _, m in ms if m["nature"] == cs.LIVRAISON), 1),
            "rajouts_l": round(sum(m["litres"] or 0 for _, m in ms if m["nature"] == cs.RAJOUT), 1),
            "net_l": round(sum(m["litres"] or 0 for _, m in ms), 1)}


def texte_non_confirmees(r: dict) -> str:
    """A1 : la même phrase dans la vue Direction et dans l'export."""
    return (f"{r['demandes']} demande(s) sur {r['sites']} site(s) : {r['livraisons_l']:g} L de livraisons, {r['rajouts_l']:g} L de rajouts, "
            f"{r['retraits_l']:g} L de retraits, soit {r['net_l']:g} L net"
            + (f" ; et {sq['demandes']} demande(s) clôturée(s) sans quantité réalisée ({sq['litres']:g} L)" if (sq := r.get("sans_quantite") or {}).get("demandes") else ""))


def synthese_conso_estimee(lignes: list[dict]) -> dict:
    """A1 : part estimée de la conso déclarée du mois (colonne « Part estimée » du Tableau de passage), dont celle des sites en période ouverte."""
    ls = [x for x in lignes if x.get("conso_declaree_l") is not None and x.get("statut_stock") != cs.PAS_DE_BILAN and x.get("passage")]
    e = lambda xs: round(sum(x["passage"].get("estime_l") or 0 for x in xs), 1)  # noqa: E731
    return {"litres": e(ls), "sites": sum(1 for x in ls if abs(x["passage"].get("estime_l") or 0) > 0.05),
            "dont_periode_ouverte_l": e([x for x in ls if (x.get("certification") or {}).get("statut") == cs.PERIODE_OUVERTE]),
            "mesuree_l": round(sum(x["passage"].get("mesure_l") or 0 for x in ls), 1),
            "regularisations_l": round(sum(x["conso_declaree_l"] - (x["passage"].get("mesure_l") or 0) - (x["passage"].get("estime_l") or 0) for x in ls), 1)}


def synthese_demarrage(lignes: list[dict]) -> dict | None:
    """P1-12 : écart total entre les deux chaînes au 1er jour, relevés de départ anciens ou estimés (1er mois seulement)."""
    d = [x["demarrage"] for x in lignes if x.get("demarrage")]
    if not d:
        return None
    return {"sites": len(d), "ecart_chaines_l": round(sum(x["ecart_chaines_l"] or 0 for x in d), 1),
            "sites_avec_ecart": sum(1 for x in d if abs(x["ecart_chaines_l"] or 0) > 0.5),
            "ck_anciennes": sum(1 for x in d if x["alerte"]), "ck_estimees": sum(1 for x in d if x["ck_estimee"])}


def cumul_depuis_demarrage(mois: str, lignes: list[dict]) -> dict:
    """§ 8.3-3 : depuis le démarrage, Σ conso déclarée = SF_c(démarrage) + Σ entrées − Σ pertes − SF_c(N), sur les sites
    calculés ce mois-ci. L'écart avec la part mesurée (bilans fermés) vient des bornes encore estimées : affiché."""
    from fuel_tracking.models import LigneFinanceSite as L, StockComptableFige as Fig

    sites = {x["site_id"] for x in lignes if x.get("conso_declaree_l") is not None and x.get("statut_stock") != cs.PAS_DE_BILAN}
    dem = mois_demarrage()
    if not sites or not dem:
        return {"declare_l": 0.0, "attendu_l": 0.0, "ecart_l": 0.0, "mesure_l": 0.0, "estime_l": 0.0}
    sf0 = sum(float(v) for v in Fig.objects.filter(mois=dem, site_id__in=sites).values_list("stock_fin_l", flat=True))
    hist = [_ligne_db(o) for o in L.objects.filter(mois__lt=mois, mois__gt=dem, site_id__in=sites)]
    tout = hist + [x for x in lignes if x["site_id"] in sites]
    g = lambda x, k: x.get(k) or 0  # noqa: E731
    decl = sum(g(x, "conso_declaree_l") for x in tout)
    att = sf0 + sum(attendu_conso(x) for x in tout) \
        - sum(g(x, "stock_fin_l") for x in lignes if x["site_id"] in sites)
    mes = sum(((x.get("passage") or {}).get("mesure_l") or 0) for x in tout)
    return {"declare_l": round(decl, 1), "attendu_l": round(att, 1), "ecart_l": round(decl - att, 1), "mesure_l": round(mes, 1),
            "estime_l": round(decl - mes, 1)}


def figer(mois: str, user=None) -> None:
    """Envoi Finance (R1) : lignes et bornes des bilans figées, SF_c(N) enregistré (jamais modifié ensuite). Appelé par
    cloture_mois.envoyer, après le calcul final et les contrôles bloquants, dans sa transaction."""
    from fuel_tracking.models import BilanTerrain, LigneFinanceSite as L, StockComptableFige as Fig

    with transaction.atomic():
        L.objects.filter(mois=mois).update(fige=True)
        BilanTerrain.objects.filter(mois__lte=mois).update(bornes_figees=True)
        for o in L.objects.filter(mois=mois, stock_fin_l__isnull=False):
            Fig.objects.get_or_create(site_id=o.site_id, mois=mois, defaults={
                "stock_fin_l": o.stock_fin_l, "statut": o.statut_stock, "confiance": o.confiance,
                "phrase": (o.detail or {}).get("phrase") or "", "origine": Fig.Origine.CLOTURE, "fige_par": user})


def commenter(mois: str, site_id: str, texte: str) -> None:
    """Commentaire de régularisation (obligatoire au-delà de 50 L avant l'envoi, R6)."""
    from fuel_tracking.models import LigneFinanceSite as L

    o = L.objects.filter(mois=mois, site_id=site_id.upper()).first()
    if o is None:
        raise ChaineIndisponible("Ligne introuvable : lancer le calcul du mois.")
    if o.fige:
        raise ChaineIndisponible("Mois envoyé à la Finance : ligne figée.")
    o.commentaire_regularisation = (texte or "").strip()
    o.save(update_fields=["commentaire_regularisation", "calcule_le"])


def mois_ouvert() -> str | None:
    """Premier mois de la chaîne pas encore envoyé à la Finance (calcul quotidien provisoire)."""
    from fuel_tracking.models import ClotureCarburantMois as C

    m = premier_mois()
    if m is None:
        return None
    while C.objects.filter(mois=m).exists():
        m = _mois(*cs.mois_suivant(*_am(m)))
    return m


# ─── Chiffre unique sur les écrans (addendum v1.2.1 § 15.5, T20) ──────────────────────────────────────────────────────

def chiffres_ecran(mois: str, site_ids: set[str] | None = None) -> dict | None:
    """Stock au 1er, livraisons, conso déclarée et stock au dernier jour du mois selon la chaîne comptable, pour remplacer
    sur les écrans les estimations « taux × jours ». None si le mois est hors chaîne.

    * mois de démarrage (novembre 2026) : seul le stock au dernier jour est connu (CM figé, 215 457 L) ;
    * mois suivants : sommes des lignes Finance (provisoires, puis figées). Un total dont un site calculable n'a pas de valeur
      est n.d. (jamais une somme partielle présentée comme complète) ; le nombre de sites manquants est donné.
    `site_ids` : sites de l'écran quand un filtre est appliqué (None = tout le parc, comme l'export Finance)."""
    from fuel_tracking.models import LigneFinanceSite as L, StockComptableFige as Fig

    dem = mois_demarrage()
    # clôture importée puis remplacée comme départ par celle du mois suivant : ses chiffres figés restent lisibles
    remplace = bool(dem) and mois < dem and Fig.objects.filter(mois=mois, origine=Fig.Origine.IMPORT_CLOTURE).exists()
    if not dem or (mois < dem and not remplace):
        return None
    filtre = (lambda qs: qs.filter(site_id__in=site_ids)) if site_ids is not None else (lambda qs: qs)  # noqa: E731
    if mois == dem or remplace:
        from fuel_tracking.models import DemarrageChaineStock as Dem, LigneFinanceCloture as LC
        from fuel_tracking.services.import_cloture_s5 import conso_depart_remplace

        verrou = {x.cle: float(x.valeur_l) for x in LC.objects.filter(mois=mois)} if site_ids is None else {}
        if remplace:
            fb = [v for s, v in conso_depart_remplace(mois).items() if site_ids is None or s in site_ids]
        else:
            fb = list(filtre(Dem.objects.filter(mois_cloture=mois)).values_list("conso_finance_l", flat=True))
        fb = None if not fb or any(v is None for v in fb) else round(sum(float(v) for v in fb), 1)
        vals = list(filtre(Fig.objects.filter(mois=mois)).values_list("stock_fin_l", flat=True))
        if not vals:
            return None
        return {"mois": mois, "demarrage": True, "sites": len(vals), "stock_fin_l": round(sum(float(v) for v in vals), 1),
                "stock_debut_l": verrou.get("estimation_stock_fin_prec_l"), "livraisons_l": verrou.get("estimation_livraison_l"),
                "conso_declaree_l": verrou.get("estimation_conso_mois_l", fb), "conso_prec_l": None, "manquants": 0,
                "ecart_inventaire_l": verrou.get("ecart_theorique_l"), "vol_a_instruire_l": verrou.get("vol_probable_l"),
                "verrouille": bool(verrou),
                "gele": True, "source": f"clôture de {mois} importée (stock figé envoyé à la Finance)"}
    lignes = list(filtre(L.objects.filter(mois=mois)).values_list("stock_debut_l", "livraisons_l", "conso_declaree_l", "stock_fin_l",
                                                                  "statut_stock", "fige"))
    if not lignes:
        return None
    calc = [x for x in lignes if x[4] != cs.PAS_DE_BILAN]
    manquants = sum(1 for x in calc if x[2] is None or x[3] is None)
    s = lambda i: round(sum(float(x[i] or 0) for x in lignes), 1)  # noqa: E731
    prec = _mois(*cs.mois_precedent(*_am(mois)))
    lp = list(filtre(L.objects.filter(mois=prec)).values_list("conso_declaree_l", flat=True))
    if prec == dem:      # 1er mois : la conso reçue par la Finance pour le mois clôturé (colonne FB, verrouillée)
        d_ = chiffres_ecran(dem, site_ids)
        lp = [d_["conso_declaree_l"]] if d_ else []
    from django.db.models import Sum

    ei = filtre(L.objects.filter(mois=mois)).aggregate(s=Sum("ecart_inventaire_l"))["s"]
    return {"mois": mois, "demarrage": False, "sites": len(lignes), "manquants": manquants,
            "ecart_inventaire_l": round(float(ei or 0), 1), "vol_a_instruire_l": vols_a_instruire(mois, site_ids)["litres"] if not L_fige(mois) else
            _vols_transmis(mois) if site_ids is None else None,       # mois envoyé : chiffre connu pour tout le parc seulement
            "vol_motif": MOTIF_VOL_ENVOYE if site_ids is not None and L_fige(mois) else None, "stock_debut_l": s(0), "livraisons_l": s(1),
            "conso_declaree_l": None if manquants else s(2), "stock_fin_l": None if manquants else s(3),
            "conso_partielle_l": s(2) if manquants else None, "stock_fin_partiel_l": s(3) if manquants else None,
            "conso_prec_l": round(sum(float(v) for v in lp), 1) if lp and all(v is not None for v in lp) else None,
            "gele": all(x[5] for x in lignes),
            "source": "chaîne comptable : lignes Finance du mois" + (" (figées, envoyées à la Finance)" if all(x[5] for x in lignes) else " (provisoires)")}


MOTIF_VOL_ENVOYE = "chiffre envoyé à la Finance, connu seulement pour tout le parc (retirer le filtre)"


def L_fige(mois: str) -> bool:
    """Le mois a été envoyé à la Finance (lignes figées)."""
    from fuel_tracking.models import LigneFinanceSite as L

    return L.objects.filter(mois=mois, fige=True).exists()


def _vols_transmis(mois: str) -> float | None:
    """« Probable quantité volée » d'un mois envoyé : le chiffre reçu par la Finance. Une déclaration validée ou ajoutée ensuite dans
    ENOC passe en régularisation du mois suivant, elle ne change plus ce chiffre."""
    from fuel_tracking.models import ClotureCarburantMois as C

    ch = C.objects.filter(mois=mois).values_list("chiffres", flat=True).first()
    if ch is None or "vol_probable_l" not in ch:
        return vols_a_instruire(mois)["litres"]
    v = (ch["vol_probable_l"] or {}).get("valeur")
    return None if v is None else float(v)


def vols_a_instruire(mois: str, site_ids: set[str] | None = None) -> dict:
    """P1-8 : vols et vidanges déclarés dans ENOC pour le mois, pas encore validés par le Fuel Manager ou l'Energy Desk Manager
    local : « Probable quantité volée (investigations à mener) ». Ni perte, ni conso tant qu'ils ne sont pas validés."""
    a, m = _am(mois)
    return vols_declares(date(a, m, 1), cs.dernier_jour(a, m), site_ids)


def vols_declares(d1: date, d2: date, site_ids: set[str] | None = None) -> dict:
    """Vols et vidanges déclarés dans ENOC entre deux dates (comprises), pas encore validés : même règle pour un mois et une période."""
    from fuel_tracking.models import FuelMovement as MV
    from fuel_tracking.services import declarations_pertes_enoc as DP

    qs = (MV.objects.filter(source_type="ENOC", source_event_id__startswith=DP.PREFIXE, retained_in_stock=True,
                            movement_datetime__date__gte=d1, movement_datetime__date__lte=d2)
          .exclude(status__in=("REJECTED", "VALIDATED")).exclude(raw_operation_type="ecart_stock"))
    if site_ids is not None:
        qs = qs.filter(site_id__in=site_ids)
    v = [(s, float(x)) for s, x in qs.values_list("site_id", "quantity_l") if x is not None]
    par: dict[str, float] = {}
    for s, x in v:
        par[s] = round(par.get(s, 0.0) + x, 3)
    return {"declarations": len(v), "litres": round(sum(par.values()), 1), "par_site": par}


def chiffres_plusieurs_mois(mois: list[str], site_ids: set[str] | None = None) -> dict | None:
    """§ 5.1 : addition des mois pleins (lignes Finance telles qu'envoyées, ou provisoires), sans recalcul."""
    from fuel_tracking.services import periode_chaines as PC

    pm = premier_mois()
    if pm is None or mois[0] < pm:
        return None
    a = PC.agreger(mois, site_ids)
    if not a["sites"]:
        return None
    t = a["totaux"]
    prov = a["provisoires"]
    # vols à instruire : mois envoyé = chiffre transmis (connu pour tout le parc seulement), sinon déclarations pas encore validées
    vols = [(_vols_transmis(m) if site_ids is None else None) if L_fige(m) else vols_a_instruire(m, site_ids)["litres"] for m in mois]
    nd = None in vols
    noms = " → ".join(dict.fromkeys(f"{NOMS_MOIS[int(m[5:7]) - 1]} {m[:4]}" for m in (mois[0], mois[-1])))
    return {"mois": f"{mois[0]} → {mois[-1]}", "demarrage": False, "sites": a["sites"], "manquants": a["sites_incomplets"],
            "stock_debut_l": t["stock_debut_l"], "livraisons_l": t["livraisons_l"], "conso_declaree_l": t["conso_declaree_l"],
            "stock_fin_l": t["stock_fin_l"], "conso_prec_l": None, "gele": not prov, "periode": noms,
            "ecart_inventaire_l": t["ecart_inventaire_l"], "vol_a_instruire_l": None if nd else round(sum(vols), 1),
            "vol_motif": (MOTIF_VOL_ENVOYE if site_ids is not None else "chiffre envoyé à la Finance non retrouvé") if nd else None,
            "source": "chaîne comptable : somme des mois " + ", ".join(mois)
                      + (f" (PROVISOIRE : {', '.join(prov)} non envoyé(s))" if prov else " (tels qu'envoyés à la Finance)")}


def version_ecran() -> str:
    """Change dès qu'une ligne Finance ou un stock figé change (clé du cache des totaux de l'écran)."""
    from django.db.models import Count, Max

    from fuel_tracking.models import LigneFinanceSite as L, StockComptableFige as Fig

    a = L.objects.aggregate(n=Count("id"), m=Max("calcule_le"))
    b = Fig.objects.aggregate(n=Count("id"), m=Max("fige_le"))
    return f"{a['n']}-{a['m']}-{b['n']}-{b['m']}"


NOMS_MOIS = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre")


def _finance_mois_precedent(mois: str) -> float | None:
    """Conso du mois envoyée à la Finance, avant le démarrage de la chaîne : en-tête du fichier de clôture importé."""
    from fuel_tracking.models import LigneFinanceCloture as LC
    from fuel_tracking.services.closing_kpis import _file_kpis

    x = LC.objects.filter(mois=mois, cle="estimation_conso_mois_l").first()
    if x is not None:
        return float(x.valeur_l)
    v = (((_file_kpis(mois) or {}).get("kpis") or {}).get("estimation_conso_mois_l") or {}).get("valeur")
    return None if v is None else round(float(v), 1)


def _aligner_analyse(kp: dict, d1: date, d2: date, site_ids: set[str] | None) -> dict:
    """P1-11 : période intermédiaire après le démarrage → mêmes totaux que les bilans d'analyse (§ 5.2), plus de projection au mois."""
    from fuel_tracking.services import moteur_unique as MU

    if not MU.concerne(d2):
        return kp
    try:
        c = MU.chiffres_analyse(d1, d2, site_ids)
    except Exception:  # noqa: BLE001
        logger.exception("Totaux d'analyse indisponibles")
        c = dict.fromkeys(("conso_l", "livraisons_l", "stock_debut_l", "stock_fin_l")) | {"sites": 0, "non_calculables": 0, "estimes": 0}
    vols = vols_declares(d1, d2, site_ids)       # « à instruire » : déclarés, pas encore validés, comme pour un mois
    kp["vol_probable_l"] = {**(kp.get("vol_probable_l") or {}), "libelle": "Vols et vidanges déclarés, à instruire", "valeur": vols["litres"],
                            "chaine": "analyse", "detail": {**((kp.get("vol_probable_l") or {}).get("detail") or {}), "source": "ENOC, déclarations de pertes",
                                                            "operation": "Somme des vols et vidanges déclarés sur la période, pas encore validés.",
                                                            "composantes": [{"libelle": "Déclarations", "valeur": vols["declarations"]},
                                                                            {"libelle": "Total (L)", "valeur": vols["litres"]}]}}
    for k in ("nb_jours", "estimation_conso_prec_l", "savings_l", "ecart_theorique_l"):   # l'écart se lit dans l'analyse des écarts
        kp.pop(k, None)
    for k, v, lib in (("estimation_conso_mois_l", c["conso_l"], f"Conso de la période, {d1:%d/%m} → {d2:%d/%m/%Y} (analyse)"),
                      ("estimation_stock_fin_l", c["stock_fin_l"], f"Stock au {d2:%d/%m/%Y} (analyse)"),
                      ("estimation_stock_fin_prec_l", c["stock_debut_l"], f"Stock au {d1:%d/%m/%Y} (analyse)"),
                      ("estimation_livraison_l", c["livraisons_l"], "Livraisons de la période")):
        x = dict(kp.get(k) or {})
        x.update(libelle=lib, valeur=v, chaine="analyse")
        x["detail"] = {**(x.get("detail") or {}), "source": "Chaînes de stock, bilans d'analyse (§ 5.2) : jamais envoyés à la Finance",
                       "operation": "Somme des bilans d'analyse par site.",
                       "composantes": [{"libelle": "Sites suivis", "valeur": c["sites"]}, {"libelle": "dont estimés (sans relevé de fin)", "valeur": c["estimes"]},
                                       {"libelle": "dont non calculables", "valeur": c["non_calculables"]}, {"libelle": "Total (L)", "valeur": v}]}
        kp[k] = x
    return kp


def aligner_lignes_finance(kp: dict, d_from: date, d_to: date, site_ids: set[str] | None = None) -> dict:
    """§ 15.5 : sur un mois entier de la chaîne, les lignes « Estimation » de l'écran (stock fin, stock fin N−1, conso,
    livraisons) prennent la valeur de la chaîne comptable : un seul chiffre par grandeur, le même que l'export Finance.
    Chaque ligne porte le nom de sa chaîne (`chaine`). Les autres lignes ne changent pas."""
    from fuel_tracking.services import periode_chaines as PC

    try:
        t, liste = PC.type_periode(d_from, d_to)
    except ValueError:
        return kp
    if t == PC.ANALYSE:
        return _aligner_analyse(kp, d_from, d_to, site_ids)
    try:
        c = chiffres_ecran(liste[0], site_ids) if t == PC.MOIS else chiffres_plusieurs_mois(liste, site_ids)
    except Exception:  # noqa: BLE001 — chaîne indisponible : l'écran garde ses estimations
        logger.exception("Chiffres de la chaîne comptable indisponibles pour l'écran")
        return kp
    if c is None:
        return kp
    note = (f" ; {c['manquants']} site(s) sans stock au dernier jour (mois en cours ou donnée manquante) : total n.d."
            if c.get("manquants") else "")

    def poser(cle: str, valeur, operation: str):
        ligne = dict(kp.get(cle) or {})
        ancien = ligne.get("valeur")
        ligne.update(valeur=valeur, chaine="comptable")
        ligne["detail"] = {**(ligne.get("detail") or {}), "source": c["source"] + note, "operation": operation,
                           "composantes": [{"libelle": "Chaîne comptable (L)", "valeur": valeur},
                                           {"libelle": "Ancienne estimation de l'écran, non retenue (L)", "valeur": ancien},
                                           {"libelle": "Sites", "valeur": c["sites"]}]}
        kp[cle] = ligne

    # Plus aucune projection « taux × jours » de la conso (P1-2) : la base de projection disparaît du tableau
    kp.pop("nb_jours", None)
    nom = lambda m: f"{MOIS_FR[int(m[5:7]) - 1]} {m[:4]}"  # noqa: E731
    if c["demarrage"]:   # deux couches pour le mois clôturé (P1-1, 1 bis) : l'import figé, et le calcul de l'écran, à part
        kp["_calcul_enertrack"] = {"libelle": "Calcul EnerTrack (test)", "note": "Recalcul sans le fichier de clôture : mesure la "
                                   "fiabilité du moteur ; ne remplace jamais le mois clôturé ni le stock de départ du mois suivant.",
                                   "lignes": [{"cle": k, "libelle": (kp.get(k) or {}).get("libelle"), "calcul_l": (kp.get(k) or {}).get("valeur"),
                                               "cloture_l": c.get(cc)} for k, cc in (
                                       ("estimation_conso_mois_l", "conso_declaree_l"), ("estimation_stock_fin_l", "stock_fin_l"),
                                       ("estimation_stock_fin_prec_l", "stock_debut_l"), ("estimation_livraison_l", "livraisons_l"),
                                       ("ecart_theorique_l", "ecart_inventaire_l"), ("vol_probable_l", "vol_a_instruire_l"))]}
        src = f"valeur reçue par la Finance, verrouillée (clôture Excel de {nom(c['mois'])})."
        for cle, champ in (("estimation_conso_mois_l", "conso_declaree_l"), ("estimation_stock_fin_prec_l", "stock_debut_l"),
                           ("estimation_livraison_l", "livraisons_l"), ("ecart_theorique_l", "ecart_inventaire_l"),
                           ("vol_probable_l", "vol_a_instruire_l")):
            if c.get("verrouille") or c.get(champ) is not None:
                poser(cle, c.get(champ), "Mois clôturé : " + src)
        # A4 : ligne Finance du mois précédent si sa clôture est importée, sinon n.d. avec son motif (jamais une estimation de l'écran)
        prec = _mois(*cs.mois_precedent(*_am(c["mois"])))
        av = _finance_mois_precedent(prec) if site_ids is None else None
        lib_prec = f"{NOMS_MOIS[int(prec[5:7]) - 1]} {prec[:4]}"
        nd = (f"clôture {'d’' if lib_prec[0] in 'ao' else 'de '}{lib_prec} non importée (ligne Finance absente)" if site_ids is None
              else "la conso du mois précédent n'est connue que pour tout le parc")
        poser("estimation_conso_prec_l", av, "Conso reçue par la Finance pour le mois précédent (en-tête de sa clôture Excel).")
        cc = c.get("conso_declaree_l")
        poser("savings_l", None if av is None or cc is None else round(av - cc, 1), "Conso du mois précédent − conso du mois.")
        for cle in ("estimation_conso_prec_l", "savings_l"):
            if kp[cle]["valeur"] is None:
                kp[cle]["motif_nd"] = nd
    else:
        poser("ecart_theorique_l", c.get("ecart_inventaire_l"), "Σ écarts d'inventaire du mois (stock qui n'existait que dans les comptes) : "
              "ni conso, ni perte (P1-8).")
        poser("vol_probable_l", c.get("vol_a_instruire_l"), "Σ vols et vidanges déclarés, pas encore validés (à instruire). Validés, ils "
              "passent en pertes qualifiées.")
        if c.get("vol_motif"):
            kp["vol_probable_l"]["motif_nd"] = c["vol_motif"]
        for k_, lib_ in (("ecart_theorique_l", "Écart d'inventaire"),):
            kp[k_]["libelle"] = lib_
    poser("estimation_stock_fin_l", c["stock_fin_l"], "Σ stock comptable au dernier jour du mois, SF_c(N) (R4).")
    if not c["demarrage"]:
        poser("estimation_stock_fin_prec_l", c["stock_debut_l"], "Σ stock au 1er jour = SF_c(N−1) figé à l'envoi du mois précédent (R1).")
        poser("estimation_conso_mois_l", c["conso_declaree_l"], "Σ conso déclarée = stock au 1er + entrées − pertes − stock au dernier jour (R3).")
        poser("estimation_livraison_l", c["livraisons_l"], "Σ livraisons datées du mois civil (R2).")
        h = livraisons_hors_ge(liste, site_ids)       # A7 : du carburant livré ne disparaît jamais du tableau Finance
        poser("livraisons_sans_cuve_l", h["litres"], "Σ livraisons sur des sites sans GE ni cuve : hors bilan et hors conso.")
        kp["livraisons_sans_cuve_l"].update(libelle=LIB_HORS_GE, sites=h["sites"], avec_stock=h["avec_stock"], deja_comptees_l=h["litres_avec_stock"])
        if c.get("manquants"):   # P1-11 : un « n.d. » donne son motif et le nombre de sites ; la somme partielle est dite partielle
            for k_, p_ in (("estimation_conso_mois_l", "conso_partielle_l"), ("estimation_stock_fin_l", "stock_fin_partiel_l")):
                kp[k_].update(partiel_l=c.get(p_), sites_nd=c["manquants"],
                              motif_nd=f"{c['manquants']} site(s) sans stock au dernier jour : total n.d., somme partielle à titre indicatif")
        if c["conso_prec_l"] is not None:
            poser("estimation_conso_prec_l", c["conso_prec_l"], "Σ conso déclarée du mois précédent (chaîne comptable).")
        else:
            x_ = dict(kp.get("estimation_conso_prec_l") or {})
            x_.update(valeur=None, chaine="comptable", motif_nd="comparaison donnée pour un seul mois" if c.get("periode") else
                      "conso déclarée du mois précédent n.d. (sites non calculables)")
            kp["estimation_conso_prec_l"] = x_
        sav = kp.get("savings_l")
        if sav is not None:
            a, b = (kp.get("estimation_conso_prec_l") or {}), (kp.get("estimation_conso_mois_l") or {})
            ok = a.get("chaine") == "comptable" and a.get("valeur") is not None and b.get("valeur") is not None
            kp["savings_l"] = {**sav, "valeur": round(a["valeur"] - b["valeur"], 1) if ok else None,
                               "chaine": "comptable" if ok else "ecran"}
        if c.get("periode"):        # plusieurs mois : la période est nommée, jamais le seul dernier mois
            for k_, lib_ in (("estimation_conso_mois_l", "Conso déclarée"), ("estimation_livraison_l", "Livraisons"),
                             ("estimation_stock_fin_l", "Stock comptable au dernier jour"), ("estimation_stock_fin_prec_l", "Stock comptable au 1er jour")):
                kp[k_]["libelle"] = f"{lib_}, {c['periode']}"
    return kp

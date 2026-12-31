"""Lot R6 (addendum PO-1 § 6, 17/12/2026) — Sources & synchronisation du module Fuel (écran repris de la maquette du PO).

Pour chaque source : mode (automatique / fichier), fréquence, dernière mise à jour, statut, et alerte au-delà de 7 jours
sans mise à jour. Journal des imports avec les lignes rejetées et les sites inconnus (en attente).
Closing carburant : reste la source de référence des stocks de clôture tant que la couverture des relevés ENOC de moins de
30 jours est inférieure à 95 % des sites avec GE (cible de la maquette du PO). Lecture seule : rien n'est relancé ici.
"""
from __future__ import annotations

from datetime import date, timedelta

from django.utils import timezone

ALERTE_JOURS = 7
SEUIL_ENOC_PCT = 95.0
RELEVE_ENOC_MAX_J = 30
FREQUENCES = {"CLOSING": "mensuel", "BASE_GE": "à chaque mise à jour du parc", "BASE_CUVES": "à chaque mise à jour du parc",
              "FIABILITE_CAPTEURS": "mensuel", "TARGET_FUEL": "mensuel", "TERRAIN_MENSUEL": "mensuel", "LOLIFORCE": "mensuel",
              "SCSS": "mensuel", "TANK_MODELS": "ponctuel", "HISTORICAL_REFUELING": "ponctuel (historique)", "ENOC": "à la demande"}
PONCTUELS = ("TANK_MODELS", "HISTORICAL_REFUELING")   # pas d'alerte d'ancienneté : fichiers de référence


def _statut(age_j: float | None, ponctuel: bool = False) -> str:
    if age_j is None:
        return "JAMAIS"
    if ponctuel:
        return "A_JOUR"
    return "A_JOUR" if age_j <= ALERTE_JOURS else "EN_RETARD"


def _sites_inconnus(batch) -> int:
    from fuel_tracking.models import FuelImportRow
    from fuel_tracking.services.sites_en_attente import CODE

    n = 0
    for msgs in FuelImportRow.objects.filter(batch=batch, site_id_resolved__isnull=True).exclude(validation_status="REJECTED") \
            .values_list("messages", flat=True):
        if any((m or {}).get("code") == CODE for m in (msgs or [])):
            n += 1
    return n


def couverture_enoc(aujourd_hui: date | None = None) -> dict:
    """Part des sites avec GE (référentiel) qui ont un relevé ENOC de moins de 30 jours."""
    from fuel_tracking.models import FuelStockSnapshot
    from fuel_tracking.services.perimetre_ge import ensemble

    aujourd_hui = aujourd_hui or timezone.localdate()
    ref = ensemble()
    qs = FuelStockSnapshot.objects.filter(snapshot_year__isnull=True)
    if ref is None:
        qs = qs.filter(has_genset=True)
    snaps = {s.upper(): d for s, d in qs.values_list("site_id", "stock_enoc_date")}
    # A6 : la photo du stock ne suffit pas ; un relevé ou un niveau de cuve saisi dans ENOC compte à sa date
    for s, d in _releves_enoc_recents(aujourd_hui - timedelta(days=RELEVE_ENOC_MAX_J), aujourd_hui).items():
        if snaps.get(s) is None or snaps[s] < d:
            snaps[s] = d
    sites = ref if ref is not None else set(snaps)
    recents = sum(1 for s in sites if snaps.get(s) and (aujourd_hui - snaps[s]).days <= RELEVE_ENOC_MAX_J)
    pct = round(100 * recents / len(sites), 1) if sites else None
    return {"sites_avec_ge": len(sites), "sites_releve_enoc_recent": recents, "pct": pct, "seuil_pct": SEUIL_ENOC_PCT,
            "releve_max_j": RELEVE_ENOC_MAX_J, "closing_reference": pct is None or pct < SEUIL_ENOC_PCT,
            "regle": "le closing reste la référence des stocks de clôture tant que la couverture ENOC < 95 %"}


def _releves_enoc_recents(d0: date, d1: date) -> dict[str, date]:
    """site → dernier relevé de cuve saisi dans ENOC sur [d0 ; d1] : relevés de terrain et de gardien enregistrés, niveaux avant / après
    des demandes de refueling réalisées."""
    from django.db.models import Q

    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ, FuelStockObservation as Obs

    out: dict[str, date] = {}

    def garder(s, quand):
        j = timezone.localtime(quand).date() if timezone.is_aware(quand) else quand.date()
        s = (s or "").upper()
        if s and (s not in out or out[s] < j):
            out[s] = j

    for s, q in (Obs.objects.filter(source_type__in=("ENOC", "ENOC_TERRAIN"), observation_datetime__date__gte=d0, observation_datetime__date__lte=d1)
                 .exclude(validation_status="REJECTED").values_list("site_id", "observation_datetime")):
        garder(s, q)
    for s, q in (EQ.objects.filter(Q(tank_level_before_l__gt=0) | Q(tank_level_after_l__gt=0), actual_operation_at__date__gte=d0,
                                   actual_operation_at__date__lte=d1).exclude(execution_state="REJETEE")
                 .values_list("site_id_resolved", "actual_operation_at")):
        garder(s, q)
    return out


def cloture_s5() -> dict | None:
    """Import de la clôture de démarrage (S5), pour la liste des fichiers reçus et le journal."""
    from django.db.models import Count, Max

    from fuel_tracking.models import DemarrageChaineStock as Dem
    from fuel_tracking.services.chaine_comptable import mois_demarrage

    m = mois_demarrage()
    if not m:
        return None
    qs = Dem.objects.filter(mois_cloture=m)
    a = qs.aggregate(n=Count("pk"), fb=Count("conso_finance_l"), le=Max("mis_a_jour_le"))
    d = qs.select_related("importe_par").order_by("-mis_a_jour_le").first()
    return {"mois": m, "fichier": d.fichier or "clôture importée", "recu_le": a["le"], "par": getattr(d.importe_par, "username", None),
            "sites": a["n"], "sites_conso": a["fb"], "complet": a["fb"] == a["n"]}


def _cloture_importee():
    """(mois, fichier) de la clôture importée pour le démarrage de la chaîne comptable (import S5), sinon None."""
    from fuel_tracking.models import DemarrageChaineStock as Dem
    from fuel_tracking.services.chaine_comptable import mois_demarrage

    m = mois_demarrage()
    d = Dem.objects.filter(mois_cloture=m).order_by("-importe_le").first() if m else None
    return (m, {"fichier": d.fichier or "clôture importée", "recu_le": d.importe_le, "id": None}) if d else None


def closings_par_mois() -> dict[str, dict]:
    """Mois couverts par un closing accepté (période déclarée du fichier), avec le dernier fichier."""
    from fuel_tracking.models import FuelImportBatch as B

    out: dict[str, dict] = {}
    for b in B.objects.filter(source_type="CLOSING", status="ACCEPTED").order_by("received_at"):
        d = b.declared_period_end or b.declared_period_start
        mois = (b.summary or {}).get("mois_declare") or (d.strftime("%Y-%m") if d else None)   # mois déclaré à l'import
        if mois:
            out[str(mois)[:7]] = {"fichier": b.file_name, "recu_le": b.received_at, "id": b.id}
    return out


def mois_attendus(aujourd_hui: date, n: int = 3) -> list[str]:
    a = aujourd_hui.replace(day=1)
    out = []
    for _ in range(n):
        a = (a - timedelta(days=1)).replace(day=1)
        out.append(a.strftime("%Y-%m"))
    return sorted(out)


def mois_enertrack(mois: list[str]) -> dict[str, dict]:
    """Mois clôturés dans EnerTrack (à partir du premier mois de la chaîne comptable) : aucun fichier n'est attendu pour eux."""
    from fuel_tracking.models import ClotureCarburantMois as C, LigneFinanceSite as L
    from fuel_tracking.services.chaine_comptable import premier_mois

    premier = premier_mois()
    mois = [m for m in mois if premier and m >= premier]
    envoyes = dict(C.objects.filter(mois__in=mois).values_list("mois", "envoye_le"))
    calcules = set(L.objects.filter(mois__in=mois).order_by().values_list("mois", flat=True).distinct())
    out = {}
    for m in mois:
        if m in envoyes:
            out[m] = {"statut": "ENVOYE", "libelle": f"envoyé à la Finance le {timezone.localtime(envoyes[m]):%d/%m/%Y}", "envoye_le": envoyes[m]}
        elif m in calcules:
            out[m] = {"statut": "CALCULE", "libelle": "calculé dans EnerTrack", "envoye_le": None}
        else:       # ex. janvier tant que décembre n'est pas envoyé : dire « calculé » serait faux
            out[m] = {"statut": "A_CALCULER", "libelle": "se calcule dans EnerTrack, pas encore calculé", "envoye_le": None}
    return out


VERSION_REGLES = "Addendum v1.2.1, corrections du 28/12/2026"


def regles_en_vigueur() -> dict:
    """Règles réellement appliquées par le calcul, lues dans le moteur : la page Documentation ne peut plus être en retard."""
    from fuel_tracking.services import chaine_comptable as CC
    from fuel_tracking.services import chaines_stock as cs

    from fuel_tracking.services import regle_certification as RC

    dem, auj = CC.mois_demarrage(), timezone.localdate()
    rg = RC.regle_du_mois(auj.year, auj.month)      # D11 : le seuil appliqué, pas une constante
    return {"version": VERSION_REGLES, "mois_cloture_importe": dem, "moteur_depuis": CC.premier_mois(),
            "ordre_sources": [{"code": s, "libelle": cs.LIBELLE_SOURCE[s]} for s in cs.ordre_sources()],
            "fenetre_avant_j": cs.FENETRE_AVANT_J, "fenetre_apres_j": cs.FENETRE_APRES_J,
            "seuil_fixe_l": rg["seuil_fixe_l"], "seuil_pct": rg["seuil_pct"], "seuil_formule": RC.formule_seuil(rg), "regle_version": rg["version"],
            "regle_du": rg["en_vigueur_du"], "regle_auteur": rg["auteur"], "regle_suivante": RC.suivante(auj), "ticket_valide_age_max_j": CC.age_max_ticket(),
            "ticket_tolerance_l": cs.TICKET_TOLERANCE_L, "ticket_tolerance_pct": cs.TICKET_TOLERANCE_PCT,
            "commentaire_regularisation_l": cs.SEUIL_COMMENTAIRE_REGUL_L, "alerte_periode_ouverte_j": cs.ALERTE_PERIODE_OUVERTE_J}


def sources(journal: int = 30) -> dict:
    from core.sync_freshness import sync_freshness
    from fuel_tracking.models import FuelImportBatch as B

    now, today = timezone.now(), timezone.localdate()
    cl = closings_par_mois()
    s5 = _cloture_importee()       # P1-1 : un mois clôturé importé (fichier S5) n'est plus « à importer »
    if s5:
        cl.setdefault(*s5)
    attendus = mois_attendus(today)
    if s5:        # la chaîne démarre à cette clôture : les mois d'avant ne sont plus attendus
        attendus = [m for m in attendus if m >= s5[0]]
    enertrack = mois_enertrack(attendus)
    manquants = [m for m in attendus if m not in cl and m not in enertrack]
    lignes = []
    for s in sync_freshness(now)["sources"]:
        if not s["cle"].startswith("fuel_"):
            continue
        age_j = None if s["age_minutes"] is None else round(s["age_minutes"] / 1440, 1)
        lignes.append({"cle": s["cle"], "libelle": s["libelle"], "mode": "Automatique", "frequence": s["planification"],
                       "derniere_mise_a_jour": s["dernier_succes"], "age_jours": age_j,
                       # le retard au sens de la synchro (minutes) reste visible ; l'alerte de la maquette est à 7 jours
                       "statut": s["etat"], "alerte": age_j is None or age_j > ALERTE_JOURS,
                       "detail": (s.get("derniere_execution") or {}).get("erreur")})
    for code, libelle in B.SourceType.choices:
        if code == "ENOC":
            continue
        b = B.objects.filter(source_type=code, status="ACCEPTED").order_by("-received_at").first()
        age_j = None if b is None else round((now - b.received_at).total_seconds() / 86400, 1)
        plus_attendu = code == "CLOSING" and s5 is not None and not manquants      # clôtures faites dans EnerTrack : fichier jamais « en retard »
        st = _statut(age_j, code in PONCTUELS or plus_attendu)
        lignes.append({"cle": code, "libelle": libelle, "mode": "Fichier",
                       "frequence": "plus attendu : clôture calculée dans EnerTrack" if plus_attendu else FREQUENCES.get(code, "—"),
                       "derniere_mise_a_jour": b.received_at if b else None, "age_jours": age_j, "statut": st,
                       "alerte": st != "A_JOUR" and not plus_attendu, "detail": b.file_name if b else "aucun fichier accepté"})
    j = []
    for b in B.objects.select_related("received_by").order_by("-received_at")[:journal]:
        j.append({"id": b.id, "type": b.source_type, "type_libelle": b.get_source_type_display(), "fichier": b.file_name,
                  "recu_le": b.received_at, "par": getattr(b.received_by, "username", None), "statut": b.status,
                  "statut_libelle": b.get_status_display(), "lignes": b.rows_total, "acceptees": b.rows_accepted,
                  "rejetees": b.rows_rejected, "en_attente": b.rows_pending, "sites_inconnus": _sites_inconnus(b),
                  "message": (b.status_message or "")[:300] or None})
    s5b = cloture_s5()
    if s5b:       # A6 : l'import de la clôture de novembre est un fichier reçu comme les autres
        j.append({"id": None, "type": "CLOTURE_S5", "type_libelle": "Clôture de démarrage (S5)", "fichier": s5b["fichier"], "recu_le": s5b["recu_le"],
                  "par": s5b["par"], "statut": "ACCEPTED", "statut_libelle": "Accepté", "lignes": s5b["sites"], "acceptees": s5b["sites"],
                  "rejetees": 0, "en_attente": 0, "sites_inconnus": 0,
                  "message": f"{s5b['sites']} sites, conso par site (colonne K) sur {s5b['sites_conso']}"})
        j.sort(key=lambda x: x["recu_le"], reverse=True)
    return {"genere_le": now, "alerte_jours": ALERTE_JOURS, "sources": lignes, "regles": regles_en_vigueur(),
            "nb_alertes": sum(1 for x in lignes if x["alerte"]), "journal": j,
            "closing": {"mois": {m: cl.get(m) for m in attendus}, "manquants": manquants, "enertrack": enertrack,
                        "couverture_enoc": couverture_enoc(today)}}

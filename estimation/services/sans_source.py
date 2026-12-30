# estimation/services/sans_source.py
"""
Sites « Aucune source disponible » d'un lot terminé (étape NC) : bouton « Calculer les sites sans source » (30/12/2026).

1. Les données du mois sont relues pour ces sites seulement (Snowflake en lecture seule, factures, loads, cible) et les règles en
   vigueur sont rejouées avec le K, le S et les F du lot : une facture ou un load arrivé depuis suffit → statut CALCULE.
2. Toujours rien : une valeur est PROPOSÉE à partir des données propres au site, dans cet ordre (``proposer``) :
     COMPTEUR_NON_CONFIRME  compteur Grid du mois (≥ 20 jours) que rien ne confirme (ni facture, ni compteur AC) × K réseau
     GRID_PARTIEL           compteur Grid lu 3 à 19 jours, ramené au mois × K réseau
     ACM_PARTIEL            compteur AC lu 3 à 19 jours, index jamais revenu en arrière, ramené au mois
     MOIS_PRECEDENT         dernière conso mesurée des 3 mois d'avant (Suivi Conso), par jour × jours du mois
     CIBLE_DERNIER_LOAD     cible Aktivco avec le dernier load connu
   La proposition reste dans ``diagnostic["sans_source"]`` : étape NC, conso et montant vides, provision inchangée. Seul le Grid
   Manager la fait entrer, par la décision « Ajuster » du circuit de validation.
3. Aucune donnée du site : SANS_DONNEE, avec ce qui manque. Rien n'est repris d'un autre site.

Les autres sites du lot ne sont ni relus ni recalculés, un site déjà tranché par le Grid Manager non plus.
"""
from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from ..models import EstimationBatch, EstimationResult

logger = logging.getLogger(__name__)

D0, Q3 = Decimal("0"), Decimal("0.001")
JOURS_MIN = 3                       # comme Suivi Conso : en dessous, la mesure est absente
NB_MOIS_AVANT = 3
DELAI_BLOQUE = timedelta(minutes=15)
CLE = "sans_source"


class Refus(Exception):
    """Calcul refusé ; ``str(e)`` est le message affiché."""


def concernes(batch):
    return batch.results.filter(source_utilisee=EstimationResult.Source.NC, decision_gm="").exclude(etape="0")


def _empechement(batch) -> str | None:
    if batch.status != EstimationBatch.Status.DONE:
        return "L'estimation du mois n'est pas terminée."
    if batch.verrouille:
        return "La provision est validée par le Grid Manager : rouvrez-la avant de calculer ces sites."
    if not batch.version_algo:
        return "Ce mois a été estimé avec l'ancien calcul : relancez d'abord son estimation complète."
    return None


def _en_cours(suivi: dict) -> bool:
    return suivi.get("etat") == "EN_COURS" and timezone.now() - datetime.fromisoformat(suivi["lance_le"]) < DELAI_BLOQUE


@transaction.atomic
def demander(batch_id: int, user) -> EstimationBatch:
    """Marque le calcul comme lancé (le calcul lui-même est une tâche de fond)."""
    from .validation import nom

    b = EstimationBatch.objects.select_for_update().get(pk=batch_id)
    motif = _empechement(b)
    if motif:
        raise Refus(motif)
    if _en_cours((b.rapport or {}).get(CLE) or {}):
        raise Refus("Le calcul de ces sites est déjà en cours.")
    if not concernes(b).exists():
        raise Refus("Aucun site sans source à calculer pour ce mois.")
    b.rapport = {**(b.rapport or {}), CLE: {"etat": "EN_COURS", "lance_le": timezone.now().isoformat(), "par": nom(user)}}
    b.save(update_fields=["rapport"])
    return b


def echec(batch_id: int, message: str) -> None:
    with transaction.atomic():
        b = EstimationBatch.objects.select_for_update().filter(pk=batch_id).first()
        if b and (b.rapport or {}).get(CLE):              # lot relancé entre-temps : plus de suivi à tenir
            b.rapport = {**b.rapport, CLE: {**b.rapport[CLE], "etat": "ECHEC", "message": message, "fini_le": timezone.now().isoformat()}}
            b.save(update_fields=["rapport"])


# ── Proposition ──────────────────────────────────────────────────────────────

def _mois_avant(sites, year: int, month: int) -> dict:
    """{pk: (kWh par jour, "GRID" / "ACM", "AAAA-MM")} : dernier mois mesuré parmi les NB_MOIS_AVANT mois d'avant."""
    import calendar

    from django.db.models import Q
    from financial.models import FinancialConsoMonthly

    mois, y, m = [], year, month
    for _ in range(NB_MOIS_AVANT):
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
        mois.append((y, m))
    filtre = Q()
    for y, m in mois:
        filtre |= Q(year=y, month=m)
    out: dict = {}
    for r in FinancialConsoMonthly.objects.filter(filtre, site__in=sites).order_by("-year", "-month"):
        if r.site_id in out:
            continue
        for v, compteur in ((r.fms_grid_kwh, "GRID"), (r.fms_acm_kwh, "ACM")):
            if v and v > D0:
                out[r.site_id] = (v / calendar.monthrange(r.year, r.month)[1], compteur, f"{r.year}-{r.month:02d}")
                break
    return out


def proposer(r: EstimationResult, mesure: dict, avant: tuple | None, k: Decimal) -> dict | None:
    """Valeur proposée pour un site resté NC, avec tout ce qui l'explique. None : le site n'a aucune donnée. Fonction pure."""
    jours_mois = r.nb_jours_mois
    grid, gj = mesure.get("grid_kwh"), mesure.get("grid_jours") or 0
    acm, aj = mesure.get("acm_kwh"), mesure.get("acm_jours") or 0
    if r.grid_conso_kwh and r.grid_conso_kwh > D0:
        return {"source": "COMPTEUR_NON_CONFIRME", "kwh": r.grid_conso_kwh * k, "mesure": grid, "jours": gj, "k": k}
    if r.grid_conso_kwh is None and grid and grid > D0 and gj >= JOURS_MIN:
        return {"source": "GRID_PARTIEL", "kwh": grid * jours_mois / gj * k, "mesure": grid, "jours": gj, "k": k}
    if r.acm_conso_kwh is None and acm and acm > D0 and aj >= JOURS_MIN and mesure.get("acm_reculs") == 0:
        return {"source": "ACM_PARTIEL", "kwh": acm * jours_mois / aj, "mesure": acm, "jours": aj}
    if avant:
        par_jour, compteur, mois = avant
        kc = k if compteur == "GRID" else None
        return {"source": "MOIS_PRECEDENT", "kwh": par_jour * jours_mois * (kc or 1), "mois": mois, "compteur": compteur, "k": kc}
    cible = (r.diagnostic or {}).get("cible") or {}
    if cible.get("kwh") and cible.get("origine") in ("MESURE", "DERNIER_CONNU", "FACTURE"):
        return {"source": "CIBLE_DERNIER_LOAD", "kwh": Decimal(str(cible["kwh"])), "mois": cible.get("load_mois"), "load_w": cible.get("load_w"),
                "load_origine": cible["origine"]}
    return None


def _manque(r: EstimationResult) -> list[str]:
    """Ce qu'il faut compléter pour que le site se calcule : FACTURE, COMPTEUR, puis le motif de la cible absente."""
    out = [] if r.histo_disponible else ["FACTURE"]
    if not r.mesure_brute_kwh:
        out.append("COMPTEUR")
    motif = ((r.diagnostic or {}).get("cible") or {}).get("motif")
    return out + ([motif] if motif else [])


# ── Calcul ───────────────────────────────────────────────────────────────────

def calculer(batch_id: int, user=None) -> dict:
    """Tâche de fond. Lecture Snowflake d'abord, hors transaction ; puis tout s'écrit ensemble, ou rien."""
    from django.db.models import Count

    from .. import tasks as T
    from .validation import _journal

    batch = EstimationBatch.objects.get(pk=batch_id)
    debut, _fin = T._periode_mois(batch.year, batch.month)
    params = T._params(debut)
    sites = [r.site for r in concernes(batch).filter(site__isnull=False).select_related("site")]
    data = T.lire_groupe(sites, batch.year, batch.month, params)
    if data["erreur"]:
        logger.warning("[estimation] sites sans source %s : %s", batch.label, data["erreur"])
        echec(batch_id, "Snowflake n'a pas répondu : rien n'a été changé. Réessayez dans quelques minutes.")
        return {"batch_id": batch_id, "etat": "ECHEC"}
    avant = _mois_avant(sites, batch.year, batch.month)

    with transaction.atomic():
        b = EstimationBatch.objects.select_for_update().get(pk=batch_id)
        motif = _empechement(b)
        if motif or not (b.rapport or {}).get(CLE):           # validé ou relancé pendant la lecture
            if motif:
                echec(batch_id, motif)
            return {"batch_id": batch_id, "etat": "ANNULE"}
        k, bilan = b.k_reseau if b.k_reseau is not None else Decimal("1.00"), Counter()
        for r in concernes(b).filter(site__in=sites).select_related("site").select_for_update(of=("self",)):
            r.batch = b
            T.estimer_site(r, data)
            note = {"statut": "CALCULE"}
            if r.conso_estimee_kwh is None:
                p = proposer(r, data["mesures"].get(r.site.site_id) or {}, avant.get(r.site_id), k)
                note = {"statut": "PROPOSE", **_chiffrer(r, p, debut, params)} if p else {"statut": "SANS_DONNEE", "manque": _manque(r)}
            r.diagnostic = {**r.diagnostic, CLE: note}
            r.save()
            bilan[note["statut"]] += 1

        b.refresh_counters()
        b.repartition_etapes = {(x["etape"] or "NC"): x["n"] for x in b.results.values("etape").annotate(n=Count("id"))}
        absents = b.rapport.get("provision_gm_absents_sans_motif")
        rapport = T.rapport_batch(b)
        if absents is not None:                                # se compte au lancement du lot seulement
            rapport["provision_gm_absents_sans_motif"] = absents
        resume = {"traites": sum(bilan.values()), "calcules": bilan["CALCULE"], "proposes": bilan["PROPOSE"], "sans_donnee": bilan["SANS_DONNEE"]}
        rapport[CLE] = {**b.rapport[CLE], "etat": "TERMINE", "fini_le": timezone.now().isoformat(), "bilan": resume}
        b.rapport = rapport
        b.save(update_fields=["rapport", "repartition_etapes", "total", "count_acm", "count_grid", "count_senelec", "count_target",
                              "count_theorique", "count_histo", "count_nc", "count_hors_scope"])
        _journal(b, "SANS_SOURCE", user, f"{resume['traites']} site(s) sans source : {resume['calcules']} calculé(s), "
                                         f"{resume['proposes']} proposition(s), {resume['sans_donnee']} sans donnée")
    logger.info("[estimation] sites sans source %s : %s", batch.label, resume)
    return {"batch_id": batch_id, "etat": "TERMINE", **resume}


def _chiffrer(r: EstimationResult, p: dict, debut, params: dict) -> dict:
    """Proposition prête à enregistrer : nombres en JSON, et montant par le même moteur (ou le motif de son absence)."""
    from .. import tasks as T

    kwh = p["kwh"].quantize(Q3)
    m = T._compute_montant_from_conso(r.site, kwh, r.nb_jours_mois, debut, part_k2=T._part_k2(T._factures_site(r.site, debut), params))
    out = {c: float(v) if isinstance(v, Decimal) else v for c, v in p.items() if v is not None}
    return {**out, "kwh": float(kwh), "montant": None if m.get("error") else float(m["montant_estime"]),
            "motif_montant": (m.get("motif") or "TARIF_INCONNU") if m.get("error") else None}


# ── Lecture : fenêtre du bouton ──────────────────────────────────────────────

def etat(batch) -> dict:
    suivi = (batch.rapport or {}).get(CLE) or {}
    en_cours, etat_ = _en_cours(suivi), suivi.get("etat")
    if etat_ == "EN_COURS" and not en_cours:
        etat_, suivi = "ECHEC", {**suivi, "message": "Le calcul s'est interrompu : relancez-le."}
    ordre = {"CALCULE": 0, "PROPOSE": 1, "SANS_DONNEE": 2}
    lignes = []
    for r in batch.results.filter(diagnostic__has_key=CLE).select_related("site"):
        n = r.diagnostic[CLE]
        ligne = {"id": r.id, "site_id": r.site.site_id if r.site else None, "site_name": r.site.name if r.site else None, **n,
                 "decision_gm": r.decision_gm, "valeur_validee_kwh": None if r.valeur_validee_kwh is None else float(r.valeur_validee_kwh)}
        if n["statut"] == "CALCULE":
            ligne.update(etape=r.etape, kwh=None if r.conso_estimee_kwh is None else float(r.conso_estimee_kwh), load_source=r.load_source,
                         montant=None if r.montant_estime is None else float(r.montant_estime), motif_montant=r.motif_nc)
        lignes.append(ligne)
    return {"sites": concernes(batch).count(), "empechement": _empechement(batch), "etat": etat_, "message": suivi.get("message"),
            "par": suivi.get("par"), "fini_le": suivi.get("fini_le"), "bilan": suivi.get("bilan"),
            "lignes": sorted(lignes, key=lambda x: (ordre[x["statut"]], x["site_id"] or ""))}

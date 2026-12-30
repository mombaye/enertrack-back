"""Reprise des tickets ENOC arrivés ou modifiés depuis le calcul du mois (version 6 du 30/12/2026, D9 et D10).

Le calcul de la nuit lit ENOC à 4 h 23. Un ticket saisi, clôturé ou corrigé ensuite attendait la nuit suivante : la période du site restait
ouverte alors qu'un niveau valable existait (BKL_1173), et le tableau gardait l'ancienne date et l'ancien statut du ticket (ZIG_1292). Toutes les
15 minutes, les sites dont les tickets ne sont plus ceux du dernier calcul sont recalculés, eux seuls, avec le même calcul que la nuit.

Aucune règle ici : les tickets lus maintenant passent par `chaine_comptable._mouvements`, comme dans le calcul, puis sont comparés à la liste
enregistrée avec la ligne du site."""
from __future__ import annotations

import hashlib
from datetime import date, timedelta

from django.utils import timezone

from fuel_tracking.services import chaines_stock as cs

TICKETS = (cs.LIVRAISON, cs.RAJOUT, cs.RETRAIT)
MAX_SITES = 150              # par passage ; le reste au passage suivant
ESSAI_TTL = 20 * 3600        # mêmes tickets déjà repris : pas de second essai avant le calcul de la nuit


def _tickets(mouvements) -> set[tuple]:
    return {(m["ref"], m["jour"], round(m["litres"] or 0, 1), m["statut"]) for m in mouvements or [] if m.get("ref") and m["nature"] in TICKETS}


def sites_a_reprendre(mois: str, au: date | None = None) -> dict[str, str]:
    """{site: empreinte de ses tickets actuels} pour les sites dont les tickets ENOC ont changé depuis leur dernier calcul."""
    from fuel_tracking.models import DemarrageChaineStock as Dem, LigneFinanceSite as L
    from fuel_tracking.services import chaine_comptable as CC

    au = au or timezone.localdate()
    a, m = CC._am(mois)
    j, j0 = cs.dernier_jour(a, m), cs.dernier_jour(*cs.mois_precedent(a, m))
    d1 = max(min(j + timedelta(days=cs.FENETRE_APRES_J), au), j)
    prem, jdem = mois == CC.premier_mois(), cs.dernier_jour(*CC._am(CC.mois_demarrage()))
    dems = {d.site_id: d for d in Dem.objects.all()}
    lus = {s: d for s, d in L.objects.filter(mois=mois, fige=False, site_id__in=list(dems)).values_list("site_id", "detail")}
    if not lus:
        return {}
    depuis = {s: min(j0, dems[s].date_releve) if prem else j0 for s in lus}
    mvts = CC._mouvements(set(lus), min(depuis.values()), d1, max(au, CC.gel_de(mois)))
    out = {}
    for s, detail in lus.items():
        actuels = _tickets(CC.detail_mouvements([CC.marquer_declarees(mo, dems[s], jdem) for mo, _pk, _v in mvts.get(s, ()) if mo.nature in TICKETS],
                                                depuis[s], d1))
        if actuels != _tickets((detail or {}).get("mouvements")):
            out[s] = hashlib.sha256(repr(sorted(actuels)).encode()).hexdigest()
    return out


def reprendre(mois: str | None = None, au: date | None = None) -> dict:
    """Recalcule les sites dont les tickets ont changé. Un calcul déjà en cours, ou une source muette : nouvel essai au passage suivant."""
    from django.core.cache import cache

    from fuel_tracking.services import chaine_comptable as CC

    mois = mois or CC.mois_ouvert()
    if mois is None:
        return {"statut": "sans_demarrage", "mois": None, "sites": []}
    cle = lambda s: f"fuel-chaine:reprise:{mois}:{s}"  # noqa: E731
    trouves = sites_a_reprendre(mois, au)
    try:
        faits = cache.get_many([cle(s) for s in trouves])
    except Exception:  # noqa: BLE001 — cache en panne : la nuit suivante reprendra
        return {"statut": "cache_indisponible", "mois": mois, "sites": []}
    sites = sorted(s for s, e in trouves.items() if faits.get(cle(s)) != e)[:MAX_SITES]
    if not sites:
        return {"statut": "a_jour", "mois": mois, "sites": []}
    try:
        with CC.seul_sur_la_chaine():
            CC.calculer_mois(mois, set(sites), au=au, persister=True)
    except CC.CalculEnCours:
        return {"statut": "calcul_en_cours", "mois": mois, "sites": sites}
    except CC.ChaineIndisponible as e:
        return {"statut": "indisponible", "mois": mois, "sites": sites, "motif": str(e)}
    cache.set_many({cle(s): trouves[s] for s in sites}, ESSAI_TTL)
    return {"statut": "ok", "mois": mois, "sites": sites}

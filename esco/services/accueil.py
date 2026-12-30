"""Accueil « Pilotage ESCO » (MVP0, lot 1 des retours CG) : agrège des chiffres DÉJÀ calculés par la plateforme.

Aucun nouveau calcul métier. Chaque bloc porte sa source ; un chiffre sans source est rendu `disponible: False` avec la
raison (affiché « non disponible » par l'interface), jamais 0.

Décisions du 21/12/2026 :
  - Marge ESCO nette = marge GRID seule (Évaluation financière : redevance grille « Redevance et Cible Akt » − facture
    Sénélec HT payée, sinon non payée) ; carburant et O&M « non disponible » ;
  - coût carburant estimé (litres mesurés × prix du litre) montré à part, jamais soustrait de la marge ;
  - « Récupéré / économisé » = gains validés des tickets clos.
"""
from __future__ import annotations

from decimal import Decimal

from django.conf import settings
from django.db.models import Count, F, Q, Sum
from django.utils import timezone

from esco.models import Ticket


def _f(v):
    return None if v is None else float(v)


def _nd(raison: str) -> dict:
    return {"disponible": False, "raison": raison}


def periode_marge():
    """Dernier mois dont l'Évaluation financière repose sur des factures réelles (même règle que le Dashboard Marge)."""
    from financial.models import FinancialEvaluation as FE

    reels = (FE.CalculationSource.PAID_INVOICE, FE.CalculationSource.RAW_UNPAID_INVOICE)
    return FE.objects.filter(calculation_source__in=reels).values_list("year", "month").order_by("-year", "-month").first()


def bloc_marge(year: int, month: int) -> dict:
    from financial.models import FinancialEvaluation as FE
    from financial.services.loads import PROVISOIRES

    reels = (FE.CalculationSource.PAID_INVOICE, FE.CalculationSource.RAW_UNPAID_INVOICE)
    qs = FE.objects.filter(year=year, month=month, calculation_source__in=reels, marge__isnull=False)
    a = qs.aggregate(redevance=Sum("redevance"), facture=Sum("montant_base_calcul"), total_marge=Sum("marge"),
                     n=Count("id"), nok=Count("id", filter=Q(marge_statut=FE.MargeStatut.NOK)),
                     perte=Sum("marge", filter=Q(marge_statut=FE.MargeStatut.NOK)),
                     provisoires=Count("id", filter=Q(is_provisional=True)),
                     load_provisoire=Count("id", filter=Q(load_origine__in=PROVISOIRES)),
                     critiques=Count("id", filter=Q(marge_statut=FE.MargeStatut.NOK, recurrence_type="critique")))
    exclus = FE.objects.filter(year=year, month=month).exclude(id__in=qs.values("id")).count()
    return {
        "disponible": a["n"] > 0, "periode": f"{year:04d}-{month:02d}",
        "redevance_grid": _f(a["redevance"]), "cout_grid_ht": _f(a["facture"]), "marge_grid": _f(a["total_marge"]),
        "nb_sites": a["n"], "nb_sites_nok": a["nok"], "perte_sites_nok": _f(a["perte"]),
        "nb_provisoires": a["provisoires"], "nb_load_provisoire": a["load_provisoire"], "nb_nok_critiques": a["critiques"], "nb_sites_sans_marge_reelle": exclus,
        "formule": "Redevance ESCO GRID (grille « Redevance et Cible Akt ») − facture Sénélec HT (payée, sinon non payée)",
        "carburant": _nd("Pas de redevance carburant en FCFA dans la plateforme : la marge carburant n'est pas calculable."),
        "om": _nd("Aucun coût O&M n'est enregistré dans la plateforme."),
        "source": "Évaluation financière (Dashboard Marge)",
    }


def bloc_cout_carburant(year: int, month: int) -> dict:
    from fuel_tracking.models import FuelConsommationMonthly

    prix = getattr(settings, "FUEL_PRIX_LITRE_FCFA", None)
    try:
        prix = Decimal(str(prix)) if prix not in (None, "") else None
    except Exception:
        prix = None
    a = FuelConsommationMonthly.objects.filter(month_year=f"{year:04d}-{month:02d}", conso_snowflake_l__isnull=False) \
        .aggregate(l=Sum("conso_snowflake_l"), n=Count("id"))
    if not a["n"]:
        return _nd(f"Aucune consommation carburant mesurée pour {year:04d}-{month:02d}.")
    if prix is None:
        return _nd("Prix du litre non configuré (FUEL_PRIX_LITRE_FCFA).")
    return {"disponible": True, "periode": f"{year:04d}-{month:02d}", "litres_mesures": _f(a["l"]), "nb_sites": a["n"],
            "prix_litre": _f(prix), "montant_estime": _f(Decimal(a["l"]) * prix),
            "note": "Estimation indicative (litres mesurés par capteur × prix du litre) ; non soustraite de la marge.",
            "source": "Suivis Consommation (Snowflake) × FUEL_PRIX_LITRE_FCFA"}


def bloc_certification() -> dict:
    """Taux de factures certifiées par mesure (FMS ou ACM) sur la dernière campagne terminée — sans la règle historique."""
    from certification.models import CertificationBatch as CB

    b = CB.objects.filter(status=CB.Status.DONE).order_by("-launched_at").first()
    if not b or not b.total:
        return _nd("Aucune campagne de certification terminée.")
    return {"disponible": True, "taux_mesure": round(100 * (b.certified_fms or 0) / b.total, 1),
            "taux_historique": round(100 * (b.certified_senelec or 0) / b.total, 1), "nb_factures": b.total,
            "campagne": b.pk, "date": b.finished_at or b.launched_at,
            "note": "Par facture, sur la dernière campagne terminée ; « mesure » = FMS ou ACM.",
            "source": "Certification"}


def bloc_tickets(annee: int) -> dict:
    ouverts = Ticket.objects.exclude(statut=Ticket.Statut.CLOS)
    par_source = {s: {"nb": 0, "montant": None} for s in Ticket.Source.values}
    for r in ouverts.values("source").annotate(nb=Count("id"), montant=Sum("montant_en_jeu")):
        par_source[r["source"]] = {"nb": r["nb"], "montant": _f(r["montant"])}
    clos = Ticket.objects.filter(statut=Ticket.Statut.CLOS, clos_le__year=annee)
    g = clos.aggregate(gain=Sum("gain_valide"), n=Count("id", filter=Q(gain_valide__isnull=False)), total=Count("id"))
    en_retard = ouverts.filter(echeance__lt=timezone.localdate()).count()
    return {
        "en_jeu": {"montant": _f(ouverts.aggregate(m=Sum("montant_en_jeu"))["m"]), "nb": ouverts.count(),
                   "nb_en_retard": en_retard, "par_source": par_source,
                   "note": "Somme des tickets ouverts, toutes sources (montant propre à chaque source ; tickets non chiffrés exclus)."},
        "recupere": ({"disponible": True, "montant": _f(g["gain"]), "nb_tickets": g["n"], "annee": annee}
                     if g["n"] else _nd(f"Aucun gain validé sur un ticket clos en {annee}.")),
        "nb_clos_annee": g["total"],
    }


def bloc_leviers() -> list[dict]:
    from optimization.models import OptimizationBatch as OB
    from pilotage_grid.models import PilotageDataset

    out = []
    ds = PilotageDataset.objects.filter(key="efficacite", is_active=True).first()
    try:
        eff = [r for r in (ds.data.get("sites") or []) if r[10] == 0] if ds else []
        out.append({"cle": "efficacite", "libelle": "Efficacité énergétique", "disponible": bool(ds),
                    "montant": float(sum(r[16] or 0 for r in eff)) if ds else None, "nb_sites": len(eff) if ds else None,
                    "unite": "FCFA HTVA économisés par an", "lien": "/pilotage-grid/efficacite-energetique",
                    **({} if ds else {"raison": "Jeu « Efficacité énergétique » non importé."})})
    except (AttributeError, IndexError, TypeError):
        out.append({"cle": "efficacite", "libelle": "Efficacité énergétique", **_nd("Jeu de données illisible.")})
    ds = PilotageDataset.objects.filter(key="sites", is_active=True).first()
    try:
        gps = [s for s in (ds.data.get("gp") or [])] if ds else []
        tots = [sum(g[3]) for g in (gps.values() if isinstance(gps, dict) else gps) if g]
        out.append({"cle": "non_parvenues", "libelle": "Factures non parvenues", "disponible": bool(ds),
                    "montant": float(sum(tots)) if ds else None, "nb_sites": sum(1 for t in tots if t > 0) if ds else None,
                    "unite": "FCFA HTVA estimés non parvenus", "lien": "/pilotage-grid/non-parvenues",
                    **({} if ds else {"raison": "Jeu « Sites et séries mensuelles » non importé."})})
    except (AttributeError, IndexError, TypeError):
        out.append({"cle": "non_parvenues", "libelle": "Factures non parvenues", **_nd("Jeu de données illisible.")})
    b = OB.objects.filter(status=OB.Status.DONE).order_by("-finished_at", "-launched_at").first()
    out.append({"cle": "bascule_tarif", "libelle": "Optimisation tarifaire (bascule de tarif)", "disponible": bool(b),
                "montant": _f(b.total_tariff_gain) if b else None, "nb_sites": b.optimizable_tariff_count if b else None,
                "unite": "FCFA de gain annuel estimé", "lien": "/modules/optimisation",
                **({} if b else {"raison": "Aucune simulation d'optimisation terminée."})})
    return out + leviers_penalites()


def leviers_penalites() -> list[dict]:
    """Cos φ et prime fixe : montants de l'écran Pénalités sur les 12 derniers mois facturés."""
    from esco.services.ecrans import penalites_synthese

    p = penalites_synthese(limite=1)
    sortie = []
    for cle, lib, champ, nb in (("cosphi", "Malus cos φ évitable", "malus_cosphi", "nb_sites_malus"),
                                ("prime_fixe", "Dépassement de puissance (prime fixe)", "prime_fixe", "nb_sites_prime")):
        ok = p["disponible"]
        sortie.append({"cle": cle, "libelle": lib, "disponible": ok, "montant": float(p[champ]) if ok else None,
                       "nb_sites": p[nb] if ok else None, "lien": "/modules/suivi-penalites",
                       "unite": f"FCFA payés de {p['de']} à {p['a']}" if ok else None, **({} if ok else {"raison": p["raison"]})})
    return sortie


def periodes_marge(nb: int = 18) -> list[str]:
    """Mois sélectionnables dans l'en-tête : ceux dont l'évaluation repose sur des factures réelles."""
    from financial.models import FinancialEvaluation as FE

    reels = (FE.CalculationSource.PAID_INVOICE, FE.CalculationSource.RAW_UNPAID_INVOICE)
    return [f"{y:04d}-{m:02d}" for y, m in FE.objects.filter(calculation_source__in=reels).values_list("year", "month")
            .distinct().order_by("-year", "-month")[:nb]]


def avec_region(lignes: list[dict]) -> list[dict]:
    """Ajoute la région du site (référentiel) à une page de tickets, en une seule lecture ; None si le site n'y est pas."""
    from core.models import Site
    from esco.services.ecrans import REGIONS

    zones = dict(Site.objects.filter(site_id__in={l["site_code"] for l in lignes}).values_list("site_id", "zone"))
    for l in lignes:
        l["region"] = REGIONS.get(zones.get(l["site_code"]), zones.get(l["site_code"])) or None
    return lignes


def accueil(periode: tuple[int, int] | None = None, pays: str | None = None) -> dict:
    """periode : mois choisi pour la marge et le coût carburant ; les tickets et la certification restent à aujourd'hui."""
    from core.models import Site
    from esco.services.colonnes import annoter
    from esco.services.fraicheur import fraicheur_esco

    per = periode or periode_marge()
    maintenant = timezone.localdate()
    return {
        "genere_le": timezone.now(),
        "periodes": periodes_marge(),
        "perimetre_sites": (Site.objects.filter(country=pays) if pays else Site.objects).count(),
        "marge": bloc_marge(*per) if per else _nd("Aucune évaluation financière sur factures réelles."),
        "cout_carburant": bloc_cout_carburant(*per) if per else _nd("Aucune période de marge."),
        "certification": bloc_certification(),
        **bloc_tickets(maintenant.year),
        "leviers": bloc_leviers(),
        "actions": avec_region([ticket_json(t) for t in annoter(Ticket.objects.exclude(statut=Ticket.Statut.CLOS))
                              .select_related("responsable").order_by(F("montant_en_jeu").desc(nulls_last=True), "echeance")[:10]]),
        "fraicheur": fraicheur_esco(),
    }


def ticket_json(t: Ticket) -> dict:
    return {
        "id": t.pk, "reference": t.reference, "source": t.source, "source_libelle": t.get_source_display(),
        "site_code": t.site_code, "site_nom": t.site_nom, "periode": t.periode, "probleme": t.probleme,
        "montant_en_jeu": _f(t.montant_en_jeu), "montant_libelle": t.montant_libelle,
        "responsable_role": t.responsable_role, "responsable_role_libelle": t.get_responsable_role_display(),
        "responsable": ({"id": t.responsable_id, "nom": t.responsable.get_full_name() or t.responsable.username}
                        if t.responsable_id else None),
        "echeance": t.echeance, "en_retard": bool(t.echeance and t.statut != Ticket.Statut.CLOS
                                                  and t.echeance < timezone.localdate()),
        "statut": t.statut, "statut_libelle": t.get_statut_display(), "cloture": t.cloture or None,
        "cloture_libelle": t.get_cloture_display() if t.cloture else None,
        "gain_valide": _f(t.gain_valide), "gain_valide_le": t.gain_valide_le, "cree_le": t.cree_le, "clos_le": t.clos_le,
        "donnees": t.donnees, "manuel": t.cle_source.startswith("manuel:"),
        **({"reclame": t.reclame} if hasattr(t, "reclame") else {}),
    }

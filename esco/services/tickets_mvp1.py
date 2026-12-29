"""Sources de tickets ajoutées le 23/12/2026 (retours du Grid Manager, seuils validés par le user).

| Source                     | Règle                                                             | Responsable          | Échéance |
|----------------------------|-------------------------------------------------------------------|----------------------|----------|
| Facture non parvenue       | dernière facture > 60 j et montant estimé non parvenu > 0         | NRJ Desk             | 15 j     |
| Pénalité cos φ             | 3 derniers mois facturés, cos φ cumulé ≥ 5 000 F                  | O&M                  | 30 j     |
| Pénalité de puissance      | 3 derniers mois facturés, pénalité d'abonnement cumulée ≥ 5 000 F | Grid Manager         | 30 j     |
| Tarif / puissance optimis. | dernière simulation, gain annuel ≥ 50 000 F                       | Grid Manager         | 30 j     |
| Carburant : rupture        | Stocks projetés, priorité « 1 · IMMÉDIAT »                        | Carburant            | 3 j      |
| Carburant : non certifié   | Contrôle CPH du dernier mois complet, verdict « non certifié »    | Carburant            | 10 j     |

Montants : ceux des sources, jamais inventés (null = non chiffré). Lecture seule sur les sources.
Garde-fou : si une source ne peut pas être lue (jeu absent, calcul en erreur), elle est sautée ENTIÈREMENT : ses tickets
ouverts ne sont pas fermés faute de preuve.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Sum
from django.utils import timezone

from esco.models import Ticket
from esco.services.tickets import _f, _fmt, synchroniser_source

logger = logging.getLogger(__name__)
R, S = Ticket.Role, Ticket.Source

SEUILS_DEFAUT = {"non_parvenue_jours": 60, "penalite_fcfa": 5000, "gain_optimisation_fcfa": 50000, "penalite_mois": 3}
DELAIS_MVP1 = {S.NON_PARVENUE: 15, S.PENALITE_COSPHI: 30, S.PENALITE_PUISSANCE: 30, S.TARIF_OPTIMISABLE: 30,
               S.FUEL_RUPTURE: 3, S.FUEL_NON_CERTIFIE: 10}


def seuil(cle: str):
    return getattr(settings, "ESCO_TICKET_SEUILS", {}).get(cle, SEUILS_DEFAUT[cle])


class SourceIndisponible(Exception):
    """La source ne peut pas être lue : on ne crée ni ne ferme rien."""


def _sites(codes) -> dict:
    from core.models import Site

    return {s.site_id.upper(): s for s in Site.objects.filter(site_id__in=list(codes))}


def _aucune(cles):   # la détection est complète : une anomalie absente de la passe est résolue
    return set()


# ── Factures non parvenues (jeu Pilotage GRID « sites ») ─────────────────────────────────────────────────────────────

def anomalies_non_parvenues(aujourd_hui: date) -> dict[str, dict]:
    from pilotage_grid.models import PilotageDataset

    ds = PilotageDataset.objects.filter(key="sites", is_active=True).first()
    if ds is None:
        raise SourceIndisponible("Jeu « Sites et séries mensuelles » non importé.")
    try:
        sites, gps = ds.data["sites"], ds.data["gp"]
    except (KeyError, TypeError):
        raise SourceIndisponible("Jeu « sites » illisible.")
    limite = aujourd_hui - timedelta(days=int(seuil("non_parvenue_jours")))
    brut = {}
    for s, g in zip(sites, gps):
        if not g:
            continue
        code, nom = str(s[0]), str(s[1] or "")
        if code.startswith("SANS_ID") or code.startswith("SONATEL"):
            continue
        derniere = g[0] or None
        try:
            if derniere and date.fromisoformat(derniere[:10]) > limite:
                continue
        except ValueError:
            continue
        total = sum(e or 0 for e in g[3])
        if total <= 0:
            continue
        brut[code.upper()] = (nom, derniere, total, sum(1 for e in g[3] if e))
    refs = _sites(brut)
    out = {}
    for code, (nom, derniere, total, nb) in brut.items():
        out[code] = {
            "site": refs.get(code), "site_code": code, "site_nom": nom, "periode": (derniere or "")[:7],
            "probleme": (f"Aucune facture Sénélec depuis le {derniere[:10]}" if derniere else "Aucune facture Sénélec reçue")
                        + f" : {nb} mois estimés non parvenus",
            "montant_en_jeu": Decimal(total), "montant_libelle": "HTVA estimé non parvenu (Pilotage GRID)",
            "responsable_role": R.NRJ_DESK,
            "donnees": {"derniere_facture": derniere, "mois_manquants": nb, "montant_estime": total, "jeu_version": ds.version},
        }
    return out


# ── Pénalités cos φ et puissance (synthèses mensuelles des factures) ─────────────────────────────────────────────────

def anomalies_penalites() -> tuple[dict[str, dict], dict[str, dict]]:
    from billing.models import MonthlySynthesis as MS

    mois = list(MS.objects.values_list("year", "month").distinct().order_by("-year", "-month")[:int(seuil("penalite_mois"))])
    if not mois:
        raise SourceIndisponible("Aucune facture répartie par mois.")
    from django.db.models import Q

    filtre = Q()
    for y, m in mois:
        filtre |= Q(year=y, month=m)
    lignes = (MS.objects.filter(filtre, source__site__isnull=False)
              .values("source__site__site_id", "source__site__name")
              .annotate(cos=Sum("montant_cosinus_phi"), pui=Sum("penalite_abonnement_calculee")))
    per = f"{mois[-1][0]:04d}-{mois[-1][1]:02d} → {mois[0][0]:04d}-{mois[0][1]:02d}"
    mini = Decimal(seuil("penalite_fcfa"))
    codes = {l["source__site__site_id"].upper() for l in lignes}
    refs = _sites(codes)
    cos, pui = {}, {}
    for l in lignes:
        code = l["source__site__site_id"].upper()
        base = {"site": refs.get(code), "site_code": code, "site_nom": l["source__site__name"] or "",
                "periode": f"{mois[0][0]:04d}-{mois[0][1]:02d}"}
        if l["cos"] is not None and l["cos"] >= mini:
            cos[code] = {**base, "probleme": f"Malus cos φ {_fmt(l['cos'])} sur {per} : vérifier / poser des condensateurs",
                         "montant_en_jeu": l["cos"], "montant_libelle": f"Pénalités cos φ cumulées ({len(mois)} mois)",
                         "responsable_role": R.OM, "donnees": {"periode": per, "montant": _f(l["cos"])}}
        if l["pui"] is not None and l["pui"] >= mini:
            pui[code] = {**base, "probleme": f"Pénalité d'abonnement (dépassement de puissance) {_fmt(l['pui'])} sur {per}",
                         "montant_en_jeu": l["pui"], "montant_libelle": f"Pénalités de puissance cumulées ({len(mois)} mois)",
                         "responsable_role": R.GRID_MANAGER, "donnees": {"periode": per, "montant": _f(l["pui"])}}
    return cos, pui


# ── Tarif / puissance optimisable (dernière simulation d'optimisation) ───────────────────────────────────────────────

def anomalies_optimisation() -> dict[str, dict]:
    from optimization.models import OptimizationBatch as OB, OptimizationResult as OR

    b = OB.objects.filter(status=OB.Status.DONE).order_by("-finished_at", "-launched_at").first()
    if b is None:
        raise SourceIndisponible("Aucune simulation d'optimisation terminée.")
    out = {}
    for r in OR.objects.select_related("site").filter(batch=b, status=OR.Status.OK, best_gain__gte=seuil("gain_optimisation_fcfa")):
        code = (r.site_code or (r.site.site_id if r.site else "") or "").upper()
        quoi = {"POWER": f"puissance souscrite {r.ps_current} → {r.ps_optimized} kVA",
                "TARIFF": f"tarif {r.tariff_current} → {r.tariff_optimized}"}.get(r.best_optimization_type or "", r.best_optimization_type or "")
        out[f"contrat:{r.numero_compte_contrat}"] = {
            "site": r.site, "site_code": code or f"Contrat {r.numero_compte_contrat}", "site_nom": r.site_name or "",
            "periode": r.period_end.strftime("%Y-%m") if r.period_end else "",
            "probleme": f"Contrat {r.numero_compte_contrat} optimisable : {quoi}, gain {_fmt(r.best_gain)} / an",
            "montant_en_jeu": r.best_gain, "montant_libelle": "Gain annuel estimé (simulation d'optimisation)",
            "responsable_role": R.GRID_MANAGER,
            "donnees": {"batch": b.pk, "type": r.best_optimization_type, "gain_puissance": _f(r.gain_power),
                        "gain_tarif": _f(r.gain_tariff), "contrat": r.numero_compte_contrat},
        }
    return out


# ── Carburant : rupture imminente et conso non certifiée ─────────────────────────────────────────────────────────────

def anomalies_rupture() -> dict[str, dict]:
    from fuel_tracking.services.stock_projection import PRIORITES, calculer_cache, prix_litre

    res = calculer_cache()
    lignes = [l for l in res.get("lignes") or [] if l.get("priorite") == PRIORITES[0]]
    prix = prix_litre()
    refs = _sites({l["site_id"].upper() for l in lignes})
    out = {}
    for l in lignes:
        code = l["site_id"].upper()
        q = l.get("quantite_a_commander_l")
        stock = l.get("stock_l")
        out[f"{code}:rupture"] = {
            "site": refs.get(code), "site_code": code, "site_nom": l.get("site_name") or "",
            "periode": str(res.get("date_donnees") or "")[:7],
            "probleme": (f"Rupture de carburant imminente : stock {'n.d.' if stock is None else f'{stock:,.0f} L'.replace(',', ' ')}"
                         + (f", {q:,.0f} L à commander".replace(",", " ") if q else "")),
            "montant_en_jeu": Decimal(str(round(q * prix))) if (q and prix) else None,
            "montant_libelle": "Valeur du carburant à commander (litres × prix du litre)" if (q and prix) else "Non chiffré",
            "responsable_role": R.CARBURANT,
            "donnees": {"stock_l": stock, "quantite_a_commander_l": q, "date_rupture": str(l.get("date_rupture") or ""),
                        "date_donnees": str(res.get("date_donnees") or "")},
        }
    return out


def _mois_complet(aujourd_hui: date) -> tuple[date, date]:
    fin = aujourd_hui.replace(day=1) - timedelta(days=1)
    return fin.replace(day=1), fin


def anomalies_fuel_non_certifie(aujourd_hui: date) -> dict[str, dict]:
    from fuel_tracking.services import cph_engine as E
    from fuel_tracking.services.cph_service import compute_period_summary
    from fuel_tracking.services.stock_projection import prix_litre

    debut, fin = _mois_complet(aujourd_hui)
    rows = compute_period_summary(debut, fin)
    from fuel_tracking.services import certification_terrain as CT

    if CT.mois_regle_unique(fin):        # à partir de décembre 2026 : même statut que Contrôle CPH et Suivi Conso Fuel (§ 15.3)
        from fuel_tracking.services import cph_conso_retenue as CR
        from fuel_tracking.services import moteur_unique as MU

        # le tableau montre « n.d. » quand le calcul des stocks est en panne : lu ici, l'erreur remonte et aucun ticket n'est fermé
        if not any(v.get("certification") for v in MU.calcul(debut, fin)["sites"].values()):
            raise SourceIndisponible(f"certification de {fin:%m/%Y} pas encore calculée")
        r_ = CR.appliquer(rows, debut, fin)
        if r_["source"] != CR.SOURCE_RETENUE:
            raise SourceIndisponible("Suivi Conso Fuel illisible : certification du mois non disponible")
    rows = [r for r in rows if r.get("rapprochement_statut") == E.R_NON_CERTIFIE]
    prix = prix_litre()
    per = debut.strftime("%Y-%m")
    refs = _sites({r["site_id"].upper() for r in rows})
    out = {}
    for r in rows:
        code = r["site_id"].upper()
        rap = r.get("rapprochement") or {}
        ecart = rap.get("ecart_l", r.get("ecart_l"))
        ecart = float(ecart) if ecart is not None else None
        out[f"{code}:{per}"] = {
            "site": refs.get(code), "site_code": code, "site_nom": r.get("site_name") or "", "periode": per,
            "probleme": f"Consommation carburant non certifiée sur {per}"
                        + (f" : écart {ecart:+,.0f} L entre cuve et théorique".replace(",", " ") if ecart is not None else ""),
            "montant_en_jeu": Decimal(str(round(ecart * prix))) if (ecart and ecart > 0 and prix) else None,
            "montant_libelle": "Surconsommation × prix du litre" if (ecart and ecart > 0 and prix) else "Non chiffré",
            "responsable_role": R.CARBURANT,
            "donnees": {"ecart_l": ecart, "periode": per},
        }
    return out


def generer_tickets_mvp1(aujourd_hui: date | None = None) -> dict:
    aujourd_hui = aujourd_hui or timezone.localdate()
    out = {}

    def passe(nom, source, fabrique):
        try:
            anomalies = fabrique()
        except SourceIndisponible as e:
            out[nom] = {"ignoree": str(e)}
            return
        except Exception:   # une source en panne ne bloque pas les autres et ne ferme rien
            logger.exception("[esco] source de tickets %s en erreur", nom)
            out[nom] = {"ignoree": "erreur de calcul (voir les logs)"}
            return
        out[nom] = synchroniser_source(source, anomalies, _aucune, aujourd_hui)

    passe("non_parvenues", S.NON_PARVENUE, lambda: anomalies_non_parvenues(aujourd_hui))
    try:
        cos, pui = anomalies_penalites()
        out["penalite_cosphi"] = synchroniser_source(S.PENALITE_COSPHI, cos, _aucune, aujourd_hui)
        out["penalite_puissance"] = synchroniser_source(S.PENALITE_PUISSANCE, pui, _aucune, aujourd_hui)
    except SourceIndisponible as e:
        out["penalites"] = {"ignoree": str(e)}
    except Exception:
        logger.exception("[esco] source de tickets pénalités en erreur")
        out["penalites"] = {"ignoree": "erreur de calcul (voir les logs)"}
    passe("optimisation", S.TARIF_OPTIMISABLE, anomalies_optimisation)
    passe("fuel_rupture", S.FUEL_RUPTURE, anomalies_rupture)
    passe("fuel_non_certifie", S.FUEL_NON_CERTIFIE, lambda: anomalies_fuel_non_certifie(aujourd_hui))
    return out

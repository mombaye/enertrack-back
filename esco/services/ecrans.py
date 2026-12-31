"""Blocs des écrans GRID de la maquette cible (retours CG, 28/12/2026) : synthèse des tickets, qualité des données, contrôles
de paiement, conso & estimation, pénalités, écarts du référentiel, activité des comptes.

Lecture seule. Aucune règle de calcul nouvelle : on agrège des chiffres déjà produits par la plateforme (synthèses mensuelles
des factures, Suivi Conso, Pilotage GRID, certification). Un chiffre sans source vaut None, avec sa raison, jamais 0.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from types import SimpleNamespace

from django.db.models import Count, Q, Sum
from django.utils import timezone

from esco.models import Ticket, TicketEvenement
from esco.services.tickets import _f

SITES_FACTURES = {"source__site__isnull": False, "source__site__invoice_payment__iexact": "Aktivco", "source__site__grid_fee": True}


def _pct(a, b):
    return round(100 * a / b, 1) if b else None


def _mois_moins(y: int, m: int, n: int) -> tuple[int, int]:
    k = y * 12 + m - 1 - n
    return k // 12, k % 12 + 1


def _per(y: int, m: int) -> str:
    return f"{y:04d}-{m:02d}"


def lire_periode(txt: str | None) -> tuple[int, int] | None:
    """« AAAA-MM » → (année, mois) ; None si vide ; ValueError si mal formé."""
    if not txt:
        return None
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", txt):
        raise ValueError("Période attendue au format AAAA-MM.")
    return int(txt[:4]), int(txt[5:])


# ── Tickets : indicateurs du tableau (colonnes et filtres : esco/services/colonnes.py) ─────────

CIBLE_CLOTURE_JOURS = 7   # cible affichée par la maquette


def synthese_tickets(qs, aujourd_hui: date | None = None) -> dict:
    """Indicateurs de la page « Anomalies & tickets » sur les tickets filtrés (type, responsable, recherche)."""
    from esco.services.colonnes import COLONNES, par_colonne

    auj = aujourd_hui or timezone.localdate()
    ouverts = qs.exclude(statut=Ticket.Statut.CLOS)
    clos = qs.filter(statut=Ticket.Statut.CLOS, clos_le__isnull=False)
    recents = list(clos.filter(clos_le__gte=timezone.now() - timedelta(days=90)).values_list("cree_le", "clos_le"))
    gain = qs.filter(gain_valide__isnull=False, gain_valide_le__year=auj.year, gain_valide_le__month=auj.month) \
        .aggregate(m=Sum("gain_valide"), n=Count("id"))
    return {
        "nb_ouverts": ouverts.count(), "nb_en_retard": ouverts.filter(echeance__lt=auj).count(),
        "montant_en_jeu": _f(ouverts.aggregate(m=Sum("montant_en_jeu"))["m"]),
        "nb_non_chiffres": ouverts.filter(montant_en_jeu__isnull=True).count(),
        "delai_cloture_j": round(sum((b - a).total_seconds() for a, b in recents) / 86400 / len(recents), 1) if recents else None,
        "nb_clos_90j": len(recents), "cible_cloture_j": CIBLE_CLOTURE_JOURS,
        "recupere_mois": _f(gain["m"]) if gain["n"] else None, "nb_gains_mois": gain["n"],
        "colonnes": [{"cle": c, "libelle": l, **par_colonne(qs, c).aggregate(nb=Count("id"), montant=Sum("montant_en_jeu"))}
                     for c, l in COLONNES],
    }


# ── Qualité des données (Pilotage ESCO) ──────────────────────────────────────────────────────

def _q(cle, libelle, nb, total, detail, raison=None) -> dict:
    return {"cle": cle, "libelle": libelle, "nb": nb if total else None, "total": total or None, "pct": _pct(nb, total),
            "detail": detail, "raison": None if total else (raison or "Aucune donnée.")}


def qualite_donnees(year: int, month: int) -> list[dict]:
    from bo_analysis.models import BOAnalysis, BOMarginSnapshot
    from core.models import Site
    from financial.models import FinancialEvaluation as FE
    from fuel_tracking.models import FuelConsommationMonthly, FuelGenset

    per = _per(year, month)
    ge = FuelGenset.objects.filter(actif=True)
    out = [_q("modele_ge", "Modèle GE validé", ge.filter(statut_validation=FuelGenset.StatutValidation.VALIDE).count(), ge.count(),
              "groupes actifs dont le modèle est validé", "Aucun groupe dans la Configuration.")]
    try:
        from fuel_tracking.services.stock_projection import calculer_cache
        avec_ge = [l for l in calculer_cache().get("lignes") or [] if not l.get("sans_ge")]
        out.append(_q("stock", "Stock carburant connu", sum(1 for l in avec_ge if l.get("stock_l") is not None), len(avec_ge),
                      "sites avec GE dont le stock est connu"))
    except Exception:   # le calcul carburant ne doit pas casser l'accueil
        out.append(_q("stock", "Stock carburant connu", 0, 0, "", "Stocks projetés indisponibles."))
    sites_ge = set(Site.objects.filter(statut_ge__in=("GE_FIXE", "GE_MOBILE")).values_list("site_id", flat=True))
    mesures = set(FuelConsommationMonthly.objects.filter(month_year=per, conso_snowflake_l__isnull=False).values_list("site_id", flat=True))
    out.append(_q("conso_mesuree", "Conso carburant mesurée (capteur)", len(mesures & sites_ge), len(sites_ge),
                  f"sites avec GE mesurés sur {per}", "Aucun site avec groupe dans le référentiel."))
    ev = FE.objects.filter(year=year, month=month)
    avec = ev.filter(Q(fee_rule__cible_kwh_j__isnull=False) | Q(fee_rule__cible_kwh__isnull=False)).count()
    out.append(_q("target", "Target de consommation définie", avec, ev.count(), f"sites évalués sur {per}",
                  f"Aucune évaluation financière sur {per}."))
    nok = set(ev.filter(marge_statut=FE.MargeStatut.NOK).values_list("site__site_id", flat=True))
    causes = set(BOAnalysis.objects.exclude(categorie_bo="").values_list("request__site__site_id", flat=True)) \
        | set(BOMarginSnapshot.objects.exclude(categorie_bo="").values_list("site__site_id", flat=True))
    out.append(_q("cause_bo", "Cause BO renseignée", len(nok & causes), len(nok), f"sites en marge négative sur {per}",
                  f"Aucun site en marge négative sur {per}."))
    return out


# ── Paiements : contrôles de cohérence et factures les plus anciennes ────────────────────────

def controles_paiements(limite: int = 15, aujourd_hui: date | None = None) -> dict:
    from billing.models import SonatelInvoice
    from certification.models import CertificationResult as CR
    from certification.services.suivi import CATEGORIES
    from pilotage_grid.models import PgInvoice, PgInvoiceFact

    auj = aujourd_hui or timezone.localdate()
    facts = PgInvoiceFact.objects
    base = SonatelInvoice.objects.filter(payment_status="PAID").count()
    bap = facts.filter(statut=0).aggregate(n=Sum("nb"))["n"]
    out = [{
        "cle": "payees", "libelle": "Payées dans la base = payées au fichier de paiement (BAP)", "nb": None if bap is None else base - bap,
        "detail": f"{base} dans la base EnerTrack" + ("" if bap is None else f" · {bap} au fichier"),
        "etat": "ND" if bap is None or not base else "OK" if base == bap else "ECART",
    }]
    annulees = list(PgInvoice.objects.filter(statut=1).values("contrat").annotate(net=Sum("ttc"), n=Count("id")))
    seules = sum(1 for a in annulees if a["net"])
    out.append({"cle": "annulees", "libelle": "Annulées = paires de lignes + / −", "nb": seules if annulees else None,
                "detail": (f"{sum(a['n'] for a in annulees)} lignes annulées · {seules} contrat(s) dont le total n'est pas nul"
                           if annulees else "Aucune ligne annulée dans le détail importé"),
                "etat": "ND" if not annulees else "ECART" if seules else "OK"})
    sp = facts.filter(porteur__iexact="Sans porteur").aggregate(n=Sum("nb"), t=Sum("ttc"))
    existe = facts.exists()
    out.append({"cle": "sans_porteur", "libelle": "Factures sans porteur, à affecter", "nb": (sp["n"] or 0) if existe else None,
                "detail": f"{sp['t'] or 0} FCFA TTC" if existe else "Fichier de paiement non importé",
                "montant": _f(sp["t"]), "etat": "ND" if not existe else "ECART" if sp["n"] else "OK"})
    # Dernier résultat de certification de chaque facture payée (une facture jamais passée en certification n'est pas comptée ici).
    vus: dict[int, str] = {}
    for inv, st in (CR.objects.filter(invoice__payment_status="PAID").order_by("invoice_id", "-cert_batch_id")
                    .values_list("invoice_id", "status").iterator()):
        vus.setdefault(inv, st)
    non = sum(1 for st in vus.values() if st not in CATEGORIES["CERTIFIE"])
    out.append({"cle": "payees_non_certifiees", "libelle": "Payées sans être certifiées", "nb": non if vus else None,
                "detail": (f"sur {len(vus)} factures payées passées en certification · doit être 0" if vus
                           else "Aucune facture payée n'est passée en certification"),
                "etat": "ND" if not vus else "ECART" if non else "OK"})
    lignes = []
    for r in PgInvoice.objects.filter(statut__in=(2, 4)).exclude(date_comptable="").order_by("date_comptable", "-ttc")[:limite]:
        try:
            age = (auj - date.fromisoformat(r.date_comptable[:10])).days
        except ValueError:
            age = None
        lignes.append({"numero": r.numero, "contrat": r.contrat, "site_id": r.site_id, "site_name": r.site_name, "date": r.date_comptable,
                       "ttc": r.ttc, "age_jours": age, "porteur": r.porteur, "statut": "Impayée" if r.statut == 2 else "Sans statut"})
    return {"controles": out, "plus_anciennes": lignes}


# ── Conso & estimation ───────────────────────────────────────────────────────────────────────

TOLERANCE_TARGET = 10   # ± 10 % (maquette)


def lots_estimation(aujourd_hui: date | None = None, nb: int = 6) -> list[dict]:
    from estimation.models import EstimationBatch as B

    auj = aujourd_hui or timezone.localdate()
    mois = [_mois_moins(auj.year, auj.month, i) for i in range(nb, 0, -1)]
    out = []
    for y, m in mois:
        b = B.objects.filter(year=y, month=m).order_by("-created_at").first()
        out.append({"periode": _per(y, m), "statut": b.status if b else None, "libelle": b.get_status_display() if b else "Non lancé",
                    "total": b.total if b else None, "non_calculables": b.count_nc if b else None,
                    "termine_le": b.finished_at if b else None})
    return out


def _num(v):
    return None if v in (None, "") else float(v)


def _diagnostic(fac, fms, target) -> str:
    """Piste de lecture à partir des seuls chiffres affichés ; à vérifier par une personne."""
    if fac is None:
        return "Facture non reçue"
    if fms is None:
        return "Pas de mesure Snowflake"
    if fms == 0 and fac > 0:
        return "Compteur muet"
    if fac == 0:
        return "Facture à 0 kWh"
    if fms < fac / 2:
        return "Mesure partielle ?"
    if fms > fac * 1.5:
        return "Facture estimée ou en retard ?"
    if target and abs(fac / target - 1) * 100 > TOLERANCE_TARGET:
        return "Consommation hors target"
    return "Écart mesure / facture"


def _lignes_conso(y: int, m: int, zone: str = "", site: str = "", depuis: tuple[int, int] | None = None) -> list[dict]:
    """Les lignes mêmes de l'écran Suivi Conso, d'un mois (ou de `depuis` à ce mois), pour les sites ayant une donnée."""
    from financial.views import SuiviConsoView

    y0, m0 = depuis or (y, m)
    p = {"year_start": y0, "year_end": y, "month_start": m0, "month_end": m, "avec_sites_sans_donnees": "0", "page_size": 20000}
    if zone:
        p["zone"] = zone
    if site:
        p["search"] = site
    return SuiviConsoView().get(SimpleNamespace(query_params=p)).data["results"]


def _efms(r: dict):
    """Mesure Snowflake d'une ligne : Grid, sinon ACM (même règle que l'écran Suivi Conso)."""
    grid, acm = _num(r["fms_grid_kwh"]), _num(r["fms_acm_kwh"])
    return (grid or acm) if (grid or acm) else (grid if grid is not None else acm)


def historique_site(site_id: str, nb: int = 6, aujourd_hui: date | None = None) -> dict:
    """Historique énergie d'un site (fiche 360) : facturé, mesuré et réseau (Snowflake), solaire, litres du groupe, coût du kWh et
    certification, par mois. Les clés « efms_* » gardent leur nom dans l'API ; la donnée vient de Snowflake."""
    from billing.models import MonthlySynthesis as MS
    from certification.models import CertificationResult as CR
    from fuel_tracking.models import FuelConsommationMonthly

    auj = aujourd_hui or timezone.localdate()
    fin = _mois_moins(auj.year, auj.month, 1)
    # Les mois sans rien du tout en fin de période (facture pas encore reçue) ne mangent pas la fenêtre : 12 mois lus, nb affichés.
    debut = _mois_moins(*fin, 11)
    par = {r["period"]: r for r in _lignes_conso(*fin, site=site_id, depuis=debut) if r["site_id"].upper() == site_id.upper()}
    mois = [_per(*_mois_moins(*fin, i)) for i in range(12)]
    litres = {p: float(v) for p, v in FuelConsommationMonthly.objects.filter(
        site_id__iexact=site_id, month_year__in=mois, conso_snowflake_l__isnull=False).values_list("month_year", "conso_snowflake_l")}
    certif: dict[str, str] = {}
    factures = dict()
    for y, m, inv in MS.objects.filter(source__site__site_id__iexact=site_id).values_list("year", "month", "source_id").distinct():
        factures.setdefault(inv, []).append(_per(y, m))
    vus: set[int] = set()
    for r in CR.objects.filter(invoice_id__in=factures).order_by("invoice_id", "-cert_batch_id"):
        if r.invoice_id not in vus:
            vus.add(r.invoice_id)
            for p in factures[r.invoice_id]:
                certif[p] = r.get_status_display() if p not in certif or certif[p] == r.get_status_display() else "Plusieurs statuts"
    lignes = []
    for p in mois:
        r = par.get(p) or {}
        fac, sol, cible = (_num(r.get(k)) for k in ("conso_facturee_kwh", "solar_kwh", "solar_target"))
        fms = _efms(r) if r else None
        if fac is None and fms is None and sol is None and p not in litres:
            continue
        lignes.append({"periode": p, "facturee_kwh": fac, "efms_kwh": fms,
                       "mesure_source": None if fms is None else "Grid" if fms == _num(r["fms_grid_kwh"]) else "ACM",
                       "mesure_motif": r.get("fms_acm_motif") if fms is None else None,
                       **{c: r.get(c) for c in ("grid_dispo_h_jour", "grid_coupures", "grid_motif")},
                       "ecart_pct": round((fms / fac - 1) * 100, 1) if fac and fms is not None else None,
                       "solaire_kwh": sol, "solaire_motif": r.get("solar_motif"), "solaire_cible_kwh": cible, "litres_ge": litres.get(p), "cout_kwh": _num(r.get("cout_moyen_kwh")),
                       "part_solaire_pct": round(100 * sol / (sol + fac), 1) if sol is not None and fac is not None and sol + fac > 0 else None,
                       "certification": certif.get(p)})
    return {"site_id": site_id, "lignes": lignes[:nb]}


def candidats_efficacite(limite: int = 15) -> dict:
    """Prochaine vague d'efficacité (maquette) : sites sans baisse déjà détectée, classés par écart à la référence de leur
    typologie (target du catalogue) sur le dernier mois facturé. Gain annuel = écart du mois × 12 × coût moyen du kWh : indicatif."""
    from billing.models import MonthlySynthesis as MS
    from pilotage_grid.models import PilotageDataset

    ds = PilotageDataset.objects.filter(key="efficacite", is_active=True).first()
    dernier = (MS.objects.filter(**SITES_FACTURES, source__payment_status__in=("PAID", "UNPAID"))
               .order_by("-year", "-month").values_list("year", "month").first())
    if ds is None or not dernier:
        return {"disponible": False, "raison": "Jeu « Efficacité énergétique » non importé." if ds is None else "Aucune facture répartie par mois."}
    traites = {str(r[0]).strip().upper() for r in (ds.data.get("sites") or []) if r[10] == 0}
    out = []
    for r in _lignes_conso(*dernier):
        fac, target, cout = _num(r["conso_facturee_kwh"]), _num(r["conso_target"]), _num(r["cout_moyen_kwh"])
        if fac is None or not target or fac <= target or r["site_id"].upper() in traites or r["target_origine"] != "EVALUATION":
            continue                                             # gain en FCFA : jamais sur une target calculée avec un ancien load
        out.append({"site_id": r["site_id"], "site_name": r["site_name"], "zone": r["zone"], "typologie": r["typology"], "conso_kwh": fac,
                    "reference_kwh": target, "ecart_pct": round((fac / target - 1) * 100, 1),
                    "gain_an": None if cout is None else round((fac - target) * 12 * cout)})
    out.sort(key=lambda x: (-(x["conso_kwh"] - x["reference_kwh"]), x["site_id"]))
    return {"disponible": True, "periode": _per(*dernier), "nb": len(out), "lignes": out[:limite]}


def conso_synthese(periode: tuple[int, int] | None, zone: str = "", limite: int = 30) -> dict:
    """Indicateurs et exceptions du mois, calculés sur les lignes mêmes de l'écran Suivi Conso (aucun second calcul)."""
    from billing.models import MonthlySynthesis as MS
    from financial.services.loads import PROVISOIRES

    periodes = [_per(y, m) for y, m in MS.objects.filter(**SITES_FACTURES, source__payment_status__in=("PAID", "UNPAID"))
                .values_list("year", "month").distinct()   # mêmes factures que le Suivi Conso
                .order_by("-year", "-month")[:24]]
    if periode is None and periodes:
        periode = lire_periode(periodes[0])
    base = {"periodes": periodes, "lots": lots_estimation(), "tolerance_pct": TOLERANCE_TARGET}
    if periode is None:
        return {**base, "periode": None, "kpis": None, "exceptions": [], "nb_exceptions": 0}
    y, m = periode
    rows = _lignes_conso(y, m, zone)
    tot = {k: [0.0, 0] for k in ("fac", "fms", "sol", "sol_cible")}
    hors = dessus = sans = evalues = 0
    exc = []
    for r in rows:
        fac, target = _num(r["conso_facturee_kwh"]), _num(r["conso_target"])
        fms = _efms(r)
        sol, cible = _num(r["solar_kwh"]), _num(r["solar_target"])
        for k, v in (("fac", fac), ("fms", fms), ("sol", sol), ("sol_cible", cible if sol is not None else None)):
            if v is not None:
                tot[k][0] += v
                tot[k][1] += 1
        d_target = None
        if not target:
            sans += 1
        elif fac is not None:
            evalues += 1
            d_target = (fac / target - 1) * 100
            if abs(d_target) > TOLERANCE_TARGET:
                hors += 1
                dessus += d_target > 0
        d_fms = (fms / fac - 1) * 100 if (fms is not None and fac) else None
        pire = max((abs(x) for x in (d_fms, d_target) if x is not None), default=0)
        if pire > TOLERANCE_TARGET:
            exc.append({"site_id": r["site_id"], "site_name": r["site_name"], "zone": r["zone"], "facturee_kwh": fac, "efms_kwh": fms,
                        "ecart_efms_pct": None if d_fms is None else round(d_fms, 1), "solaire_kwh": sol, "solaire_cible_kwh": cible,
                        "target_kwh": target, "ecart_target_pct": None if d_target is None else round(d_target, 1),
                        "diagnostic": _diagnostic(fac, fms, target), "_tri": pire})
    exc.sort(key=lambda e: (-e["_tri"], e["site_id"]))
    for e in exc:
        del e["_tri"]
    v = lambda k: round(tot[k][0], 1) if tot[k][1] else None  # noqa: E731
    return {**base, "periode": _per(y, m), "kpis": {
        "nb_sites": len(rows), "facturee_kwh": v("fac"), "nb_facturee": tot["fac"][1], "efms_kwh": v("fms"), "nb_efms": tot["fms"][1],
        "solaire_kwh": v("sol"), "nb_solaire": tot["sol"][1], "solaire_cible_kwh": v("sol_cible"),
        "hors_target": hors if evalues else None, "au_dessus": dessus, "evalues_target": evalues,
        "sans_target": sans, "sans_target_pct": _pct(sans, len(rows)), "target_load_repris": sum(1 for r in rows if r["conso_target"] and r["load_origine"] in PROVISOIRES)},
        "exceptions": exc[:limite], "nb_exceptions": len(exc)}


# ── Tarifs, puissance & pénalités ────────────────────────────────────────────────────────────

def penalites_synthese(nb_mois: int = 12, limite: int = 10) -> dict:
    """Mêmes montants et même périmètre que l'écran Pénalités (synthèses mensuelles, sites Aktivco avec redevance GRID)."""
    from billing.models import MonthlySynthesis as MS
    from optimization.models import OptimizationBatch as OB

    b = OB.objects.filter(status=OB.Status.DONE).order_by("-finished_at", "-launched_at").first()
    opt = {"nb": b.optimizable_total_count, "gain": _f(b.total_best_gain), "date": b.finished_at or b.launched_at} if b else None
    base = MS.objects.filter(**SITES_FACTURES)
    dernier = base.order_by("-year", "-month").values_list("year", "month").first()
    if not dernier:
        return {"disponible": False, "raison": "Aucune facture répartie par mois.", "opportunites": opt}
    y0, m0 = _mois_moins(*dernier, nb_mois - 1)
    qs = base.filter(Q(year__gt=y0) | Q(year=y0, month__gte=m0))
    par = defaultdict(list)   # (site, contrat) → mois
    bonus = malus = prime = 0.0
    for r in (qs.values("source__site__site_id", "source__site__name", "numero_compte_contrat", "year", "month")
              .annotate(cos=Sum("montant_cosinus_phi"), pen=Sum("penalite_abonnement_calculee"), ht=Sum("montant_hors_tva"))):
        cos, pen, ht = (float(r[k] or 0) for k in ("cos", "pen", "ht"))
        bonus += -cos if cos < 0 else 0
        malus += cos if cos > 0 else 0
        prime += pen if pen > 0 else 0
        par[(r["source__site__site_id"], r["source__site__name"] or "", r["numero_compte_contrat"])].append((_per(r["year"], r["month"]), cos, pen, ht))

    def tableau(i):
        out = []
        for (sid, nom, contrat), l in par.items():
            t = sorted((x for x in l if x[i] > 0), key=lambda x: x[0])
            if not t:
                continue
            total, ht = sum(x[i] for x in t), sum(x[3] for x in t)
            out.append({"site_id": sid, "site_name": nom, "contrat": contrat, "nb_mois": len(t), "dernier_mois": t[-1][0],
                        "total": round(total), "par_mois": round(total / len(t)), "pct_ht": _pct(total, ht) if ht > 0 else None})
        return sorted(out, key=lambda x: (-x["total"], x["site_id"]))

    cos, pui = tableau(1), tableau(2)
    return {"disponible": True, "de": _per(y0, m0), "a": _per(*dernier), "nb_mois": nb_mois,
            "bonus_cosphi": round(bonus), "malus_cosphi": round(malus), "prime_fixe": round(prime),
            "nb_sites_malus": len({x["site_id"] for x in cos}), "nb_sites_prime": len({x["site_id"] for x in pui}),
            "malus": cos[:limite], "prime": pui[:limite], "opportunites": opt}


# ── Référentiel sites : un site, un comptage ─────────────────────────────────────────────────

REGIONS = {"BKL": "Bakel", "DBL": "Diourbel", "DKR": "Dakar", "KDG": "Kédougou", "KLD": "Kolda", "KLK": "Kaolack",
           "MBR": "Thiès (Mbour)", "NDM": "Ndioum", "STL": "Saint-Louis", "TMB": "Tambacounda", "THS": "Thiès", "ZIG": "Ziguinchor"}
CODE = re.compile(r"^([A-Z]{3})_\d+$")


def ecarts_referentiel() -> dict:
    from billing.models import ContractSiteLink
    from core.models import Site
    from core.services.referentiel_sites import _sid
    from fuel_tracking.models import FuelGenset, FuelSiteInventory, FuelSiteScope
    from pilotage_grid.models import PgSite

    ref = {_sid(s): (z or "").strip().upper() for s, z in Site.objects.values_list("site_id", "zone")}
    contrats = {_sid(s) for s in ContractSiteLink.objects.values_list("site__site_id", flat=True)} \
        | {_sid(s) for s in Site.objects.exclude(contract_number__isnull=True).exclude(contract_number="").values_list("site_id", flat=True)}
    pg_tous = [_sid(s) for s in PgSite.objects.values_list("site_key", flat=True)]
    sources = [
        ("Contrats Sénélec", contrats),
        ("Inventaire Snowflake", {_sid(s) for s in FuelSiteInventory.objects.values_list("site_id", flat=True)}),
        ("Pilotage GRID", {s for s in pg_tous if CODE.match(s)}),
        ("Périmètre GE (Fuel)", {_sid(s) for s in FuelSiteScope.objects.values_list("site_id", flat=True)}),
        ("Base GE (Fuel)", {_sid(s) for s in FuelGenset.objects.filter(actif=True).values_list("site_id", flat=True)}),
    ]
    lignes = [{"source": "Gestion des sites (référentiel)", "nb": len(ref), "inconnus": 0, "absents": 0, "exemples": [], "etat": "REFERENCE"}]
    for nom, s in sources:
        inconnus = sorted(s - ref.keys())
        lignes.append({"source": nom, "nb": len(s) if s else None, "inconnus": len(inconnus) if s else None,
                       "absents": len(ref.keys() - s) if s else None, "exemples": inconnus[:10],
                       "etat": "ND" if not s else "ECART" if inconnus else "OK"})
    prefixes: dict = defaultdict(Counter)
    for sid, zone in ref.items():
        m = CODE.match(sid)
        if m and zone:
            prefixes[m.group(1)][zone] += 1
    regions = []
    for code, nom in sorted(REGIONS.items()):
        autres = {z: n for z, n in prefixes[code].most_common() if z not in (code, nom.upper())}
        regions.append({"code": code, "region": nom, "nb_sites": sum(prefixes[code].values()),
                        "autres_zones": [{"zone": z, "nb": n} for z, n in autres.items()]})
    fusion = []
    for champ, lib in (("raccordement_grid", "Raccordement"), ("porteur_facture", "Porteur de la facture"), ("installed_typology", "Typologie installée"),
                       ("billing_typology", "Typologie facturée"), ("ordered_typology", "Typologie commandée"), ("load_band", "Bande de load")):
        groupes: dict = defaultdict(dict)
        for v, n in (Site.objects.exclude(**{f"{champ}__isnull": True}).exclude(**{champ: ""}).order_by()
                     .values_list(champ).annotate(n=Count("id"))):
            cle = re.sub(r"[\s_\-./]+", "", v).upper()
            if cle:
                groupes[cle][v] = n
        for g in groupes.values():
            if len(g) > 1:
                vals = sorted(g.items(), key=lambda x: (-x[1], x[0]))
                fusion.append({"champ": lib, "valeurs": [{"valeur": v, "nb": n} for v, n in vals], "proposee": vals[0][0],
                               "nb_sites": sum(g.values())})
    fusion.sort(key=lambda f: -f["nb_sites"])
    typ = Site.objects.exclude(installed_typology__isnull=True).exclude(installed_typology="").count()
    return {"nb_sites": len(ref), "contrats_sans_site": sum(1 for s in pg_tous if s.startswith("SANS_ID")) if pg_tous else None,
            "typologie_renseignee_pct": _pct(typ, len(ref)), "lignes": lignes, "regions": regions, "a_fusionner": fusion}


# ── Utilisateurs & rôles ─────────────────────────────────────────────────────────────────────

def activite_comptes() -> dict:
    from certification.models import CertificationResult as CR
    from django.contrib.auth import get_user_model

    actifs = get_user_model().objects.filter(is_active=True)
    connus = actifs.filter(last_login__isnull=False)
    mois = timezone.localdate().replace(day=1)
    A = TicketEvenement.Action
    return {
        "actifs_30j": connus.filter(last_login__gte=timezone.now() - timedelta(days=30)).count() if connus.exists() else None,
        "validations_mois": (TicketEvenement.objects.filter(par__isnull=False, action=A.CLOTURE, cree_le__date__gte=mois).count()
                             + CR.objects.filter(decision_by__isnull=False, date_decision__date__gte=mois).count()),
    }

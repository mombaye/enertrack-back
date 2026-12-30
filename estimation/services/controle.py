# estimation/services/controle.py
"""
ES-11 — contrôle a posteriori de la provision, et C25 (rapprochement provision / certifié).

À réception des factures, chaque provision du mois M est comparée aux factures
certifiées du site attribuées à M (milieu de période dans M), ramenées au mois
(conso / jours facturés × jours du mois). Indicateurs : biais (Σ estimé / Σ facturé − 1),
écart médian (médiane des |estimé / facturé − 1|), part des sites à ±10 %, globalement,
par étape et par confiance. Montants : Σ provision HTVA face à Σ HTVA certifié ramené
au mois, tolérance ±1 % (C25).

Lecture seule : rien n'est enregistré, le calcul est refait à chaque appel.
"""
from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date
from decimal import Decimal
from statistics import median

D0 = Decimal("0")
TOLERANCE_SITE = Decimal("0.10")
TOLERANCE_CORRESPONDANCE = Decimal("0.05")   # seuil « correspondance » de l'onglet Comparaison
TOLERANCE_C25 = Decimal("0.01")
STATUTS_CERTIFIES = ("CERTIFIED_FMS", "CERTIFIED_SENELEC", "CERTIFIED_WITH_GAP")


def _r(x, n=4):
    return None if x is None else float(round(x, n))


def agreger(lignes: list[dict]) -> dict:
    """``lignes`` = [{"estime": kWh, "facture": kWh}] (facture > 0). Indicateurs ES-11."""
    lignes = [l for l in lignes if l["estime"] is not None and l["facture"] and l["facture"] > D0]
    if not lignes:
        return {"nb_sites": 0, "biais": None, "ecart_median": None, "part_10pct": None, "part_5pct": None}
    se = sum(l["estime"] for l in lignes)
    sf = sum(l["facture"] for l in lignes)
    ecarts = [abs(l["estime"] / l["facture"] - 1) for l in lignes]
    return {
        "nb_sites": len(lignes),
        "estime_kwh": _r(se, 1),
        "facture_kwh": _r(sf, 1),
        "biais": _r(se / sf - 1),
        "ecart_median": _r(Decimal(str(median(ecarts)))),
        "part_10pct": _r(Decimal(sum(1 for e in ecarts if e <= TOLERANCE_SITE)) / Decimal(len(ecarts))),
        "part_5pct": _r(Decimal(sum(1 for e in ecarts if e <= TOLERANCE_CORRESPONDANCE)) / Decimal(len(ecarts))),
    }


def _factures_du_mois(sites, year: int, month: int, certifiees_seulement: bool = True) -> dict:
    """
    {site_id interne: {"kwh", "htva", "nb", "non_certifiees"}} des factures attribuées au mois.
    ``certifiees_seulement`` = False : toutes les factures non annulées comptent (commande comparer_nouveau_calcul).
    """
    from billing.models import SonatelInvoice
    from certification.models import CertificationResult

    nb_j = calendar.monthrange(year, month)[1]
    # Le milieu de la période est dans le mois (contrôlé plus bas) : la période touche donc le mois.
    d_min, d_max = date(year, month, 1), date(year, month, nb_j)
    certifiees = set(
        CertificationResult.objects.filter(invoice__site__in=sites, status__in=STATUTS_CERTIFIES,
                                           invoice__date_debut_periode__lte=d_max, invoice__date_fin_periode__gte=d_min)
        .values_list("invoice_id", flat=True)
    )
    out: dict = defaultdict(lambda: {"kwh": D0, "htva": D0, "htva_complet": True, "nb": 0, "non_certifiees": 0})
    vus = set()
    for inv in (SonatelInvoice.objects
                .filter(site__in=sites, date_debut_periode__lte=d_max, date_fin_periode__gte=d_min,
                        conso_facturee__gt=0)
                .exclude(payment_status=SonatelInvoice.PaymentStatus.CANCELLED)
                .values("id", "site_id", "numero_facture", "date_debut_periode", "date_fin_periode",
                        "conso_facturee", "montant_hors_tva")):
        d1, d2 = inv["date_debut_periode"], inv["date_fin_periode"]
        milieu = d1 + (d2 - d1) / 2
        if (milieu.year, milieu.month) != (year, month) or inv["numero_facture"] in vus:
            continue
        vus.add(inv["numero_facture"])
        o = out[inv["site_id"]]
        if inv["id"] not in certifiees:
            o["non_certifiees"] += 1
            if certifiees_seulement:
                continue
        jours = (d2 - d1).days + 1
        o["kwh"] += Decimal(str(inv["conso_facturee"])) * nb_j / jours
        if inv["montant_hors_tva"] is None:
            o["htva_complet"] = False
        else:
            o["htva"] += Decimal(str(inv["montant_hors_tva"])) * nb_j / jours
        o["nb"] += 1
    return out


def controle_a_posteriori(batch) -> dict:
    resultats = list(batch.results.exclude(etape="0").select_related("site"))
    factures = _factures_du_mois([r.site for r in resultats], batch.year, batch.month)

    lignes, par_etape, par_confiance, sites = [], defaultdict(list), defaultdict(list), []
    prov_htva = cert_htva = val_htva = cert_val_htva = D0
    lignes_validees = []
    non_certifiees = sans_facture = 0
    for r in resultats:
        f = factures.get(r.site_id)
        if f:
            non_certifiees += f["non_certifiees"]
        if not f or not f["nb"]:
            sans_facture += 1
            continue
        ligne = {"estime": r.conso_estimee_kwh, "facture": f["kwh"]}
        lignes.append(ligne)
        par_etape[r.etape or "NC"].append(ligne)
        par_confiance[r.confiance or "-"].append(ligne)
        if r.montant_estime is not None and f["htva_complet"]:
            prov_htva += r.montant_estime
            cert_htva += f["htva"]
        if r.montant_provision is not None and f["htva_complet"]:
            val_htva += r.montant_provision
            cert_val_htva += f["htva"]
        kwh_valide = r.valeur_validee_kwh if r.valeur_validee_kwh is not None else r.conso_estimee_kwh
        lignes_validees.append({"estime": kwh_valide, "facture": f["kwh"]})
        ecart = (r.conso_estimee_kwh / f["kwh"] - 1) if r.conso_estimee_kwh is not None and f["kwh"] else None
        sites.append({
            "site_id": r.site.site_id, "etape": r.etape, "confiance": r.confiance,
            "estime_kwh": _r(r.conso_estimee_kwh, 1), "facture_kwh": _r(f["kwh"], 1), "ecart": _r(ecart),
            "valide_kwh": _r(r.valeur_validee_kwh, 1), "decision_gm": r.decision_gm or None,
        })

    ecart_c25 = (prov_htva / cert_htva - 1) if cert_htva > D0 else None
    sites.sort(key=lambda x: -abs(x["ecart"] or 0))
    comparaison = _comparaison_fichier_externe(batch, resultats, factures, sites)
    return {
        "batch_id": batch.id, "label": batch.label,
        "global": agreger(lignes),
        "par_etape": {k: agreger(v) for k, v in sorted(par_etape.items())},
        "par_confiance": {k: agreger(v) for k, v in sorted(par_confiance.items())},
        "c25": {
            "provision_htva": _r(prov_htva, 0), "certifie_htva": _r(cert_htva, 0), "ecart": _r(ecart_c25),
            "tolerance": float(TOLERANCE_C25),
            "conforme": None if ecart_c25 is None else abs(ecart_c25) <= TOLERANCE_C25,
        },
        "provision_validee": _ecart_valide(batch, val_htva, cert_val_htva, lignes_validees),
        "sites_sans_facture_certifiee": sans_facture,
        "factures_non_certifiees": non_certifiees,
        "sites": sites,
        "comparaison_facture": comparaison,
    }


def _ecart_valide(batch, validee, certifie, lignes) -> dict:
    """
    A7.6 : second écart, provision du Grid Manager (calcul + ajustements) face au facturé certifié. ``validee`` = False :
    le lot n'a pas encore été validé dans EnerTrack, l'écart porte sur la provision en l'état (égale à l'estimation
    sans ajustement).
    """
    ecart = (validee / certifie - 1) if certifie > D0 else None
    return {"validee": batch.verrouille, "statut": batch.statut_provision, "provision_htva": _r(validee, 0),
            "certifie_htva": _r(certifie, 0), "ecart": _r(ecart),
            "conforme": None if ecart is None else abs(ecart) <= TOLERANCE_C25,
            "nb_ajustes": batch.results.filter(decision_gm="AJUSTE").count(), "kwh": agreger(lignes)}


def _montants(paires: list[tuple]) -> dict:
    """Σ estimé HTVA face à Σ HTVA certifié ramené au mois, sur les sites où les deux sont connus."""
    est = sum((e for e, _ in paires), D0)
    cert = sum((c for _, c in paires), D0)
    return {"nb_sites": len(paires), "estime_htva": _r(est, 0), "certifie_htva": _r(cert, 0),
            "ecart": _r(est / cert - 1) if cert > D0 else None}


def _comparaison_fichier_externe(batch, resultats, factures, sites) -> dict:
    """
    Deux comparaisons face aux factures certifiées du mois : provision EnerTrack et fichier estimé importé
    (ExternalEstimationUpload). « Sites communs » = sites ayant une facture certifiée, une conso EnerTrack
    et une conso du fichier : seule base où les deux pourcentages se comparent à périmètre égal.
    Chaque source est aussi mesurée sur tous ses sites facturés. Lecture seule.
    """
    from estimation.models import ExternalEstimationUpload

    ext_par_site, ext_par_code = {}, {}
    for e in ExternalEstimationUpload.objects.filter(year=batch.year, month=batch.month):
        if e.site_id:
            ext_par_site[e.site_id] = e
        ext_par_code[(e.site_id_raw or "").strip().upper()] = e
    if not ext_par_code:
        return {"fichier_importe": False}

    l_et, l_ext, c_et, c_ext = [], [], [], []
    m_et, m_ext, m_et_c, m_ext_c = [], [], [], []
    detail = {}
    for r in resultats:
        f = factures.get(r.site_id)
        if not f or not f["nb"]:
            continue
        e = ext_par_site.get(r.site_id) or ext_par_code.get((r.site.site_id or "").strip().upper())
        ext_kwh = e.conso_kwh if e is not None and e.conso_kwh is not None else None
        ext_htva = e.montant if e is not None and e.montant is not None and e.montant > D0 else None
        et_kwh = r.conso_estimee_kwh
        if et_kwh is not None:
            l_et.append({"estime": et_kwh, "facture": f["kwh"]})
        if ext_kwh is not None:
            l_ext.append({"estime": ext_kwh, "facture": f["kwh"]})
        commun = et_kwh is not None and ext_kwh is not None
        if commun:
            c_et.append({"estime": et_kwh, "facture": f["kwh"]})
            c_ext.append({"estime": ext_kwh, "facture": f["kwh"]})
        if f["htva_complet"] and f["htva"] > D0:
            if r.montant_estime is not None:
                m_et.append((r.montant_estime, f["htva"]))
            if ext_htva is not None:
                m_ext.append((ext_htva, f["htva"]))
            if r.montant_estime is not None and ext_htva is not None:
                m_et_c.append((r.montant_estime, f["htva"]))
                m_ext_c.append((ext_htva, f["htva"]))
        detail[r.site.site_id] = (ext_kwh, (ext_kwh / f["kwh"] - 1) if ext_kwh is not None and f["kwh"] else None)

    for s in sites:
        ext_kwh, ecart = detail.get(s["site_id"], (None, None))
        s["externe_kwh"], s["ecart_externe"] = _r(ext_kwh, 1), _r(ecart)

    return {
        "fichier_importe": True,
        "seuil_correspondance": float(TOLERANCE_CORRESPONDANCE),
        "sites_communs": {"enertrack": agreger(c_et), "externe": agreger(c_ext),
                          "montants": {"enertrack": _montants(m_et_c), "externe": _montants(m_ext_c)}},
        "par_source": {"enertrack": agreger(l_et), "externe": agreger(l_ext),
                       "montants": {"enertrack": _montants(m_et), "externe": _montants(m_ext)}},
        "sites_fichier": len(ext_par_code),
    }

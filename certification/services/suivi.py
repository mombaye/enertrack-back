"""Module de suivi des statuts (cahier des charges Certification GRID v4, parties 2 à 4).

- catégories de statut et filtres de l'interface (§3.3) ;
- workflow de validation Approuver / Rejeter (§2.5, §3.2) ;
- monitoring des sites : sites monitorés, sans facture, dernière facture (§2.4) ;
- indicateurs de pilotage (§3.1, partie 4) ;
- export CSV / Excel (§3.4).

Absent ≠ 0 : un indicateur sans base de calcul vaut None (affiché « — »), jamais 0.
"""
import csv
import io
from datetime import date, datetime

from django.db import transaction
from django.db.models import Avg, Count, DurationField, ExpressionWrapper, F, Max, Q
from django.db.models.functions import Abs
from django.utils import timezone

from billing.params import date_param, int_param
from certification.models import CertificationBatch, CertificationResult, CertificationStatusHistory

S = CertificationResult.Status

CATEGORIES = {
    "CERTIFIE": (S.CERTIFIED_FMS, S.CERTIFIED_SENELEC, S.CERTIFIED_WITH_GAP),
    "ANOMALIE": (S.NEEDS_REVIEW, S.ANALYSES_SENELEC, S.MONTANT_NON_COHERENT, S.FMS_UNAVAILABLE),
    "ALERTE_MESURE": (S.MESURE_A_VERIFIER,),
    "REJET": (S.UNKNOWN_CONTRACT, S.PERIODE_DEJA_FACTUREE, S.PERIODE_IMPAYEE, S.REJECTED),
    "INITIAL": (S.PENDING_CERTIFICATION,),
}
AUTO_REJECTS = (S.UNKNOWN_CONTRACT, S.PERIODE_DEJA_FACTUREE, S.PERIODE_IMPAYEE)

# Transitions manuelles (§2.5) : statut d'origine → statut après « Approuver ». « Rejeter » → Rejeté.
APPROVE_TO = {
    S.MESURE_A_VERIFIER:    S.CERTIFIED_FMS,
    S.NEEDS_REVIEW:         S.CERTIFIED_FMS,
    S.ANALYSES_SENELEC:     S.CERTIFIED_SENELEC,
    S.MONTANT_NON_COHERENT: S.CERTIFIED_WITH_GAP,
}
DECIDABLE = tuple(APPROVE_TO)


# Ordre de la liste : dernier calcul d'abord, par défaut ; « montant » = plus gros TTC d'abord (maquette ESCO, 28/12/2026).
TRIS = {"": ("-computed_at", "-id"), "montant": (F("invoice__montant_ttc").desc(nulls_last=True), "id")}


class DecisionError(Exception):
    pass


# ─── Filtres (§3.3) ──────────────────────────────────────────────────────────

def _bool(v):
    return None if v in (None, "") else str(v).lower() in ("1", "true", "oui", "yes")


def _float(v):
    try:
        return float(str(v).replace(",", ".")) if v not in (None, "") else None
    except ValueError:
        return None


def apply_filters(qs, p):
    if p.get("cert_batch"):
        qs = qs.filter(cert_batch_id=int_param(p["cert_batch"], "cert_batch"))
    statuses = [s.strip().upper() for s in (p.get("status") or "").split(",") if s.strip()]
    if statuses:
        qs = qs.filter(status__in=statuses)
    cat = (p.get("category") or "").upper()
    if cat in CATEGORIES:
        qs = qs.filter(status__in=CATEGORIES[cat])
    if p.get("site"):
        qs = qs.filter(site__site_id=p["site"])
    if p.get("site_q"):
        q = p["site_q"].strip()
        qs = qs.filter(Q(site__site_id__icontains=q) | Q(site__name__icontains=q))
    if p.get("invoice"):
        qs = qs.filter(invoice__numero_facture__icontains=p["invoice"])
    if p.get("date_from"):
        qs = qs.filter(invoice__date_debut_periode__gte=date_param(p["date_from"], "date_from"))
    if p.get("date_to"):
        qs = qs.filter(invoice__date_fin_periode__lte=date_param(p["date_to"], "date_to"))
    decision = (p.get("decision") or "").upper()
    if decision in ("APPROVED", "REJECTED"):
        qs = qs.filter(decision_validation=decision)
    elif decision == "PENDING":   # en attente de décision = anomalie / alerte non encore traitée
        qs = qs.filter(decision_validation__isnull=True, status__in=DECIDABLE)
    vmin, vmax = _float(p.get("variation_min")), _float(p.get("variation_max"))
    if vmin is not None or vmax is not None:
        qs = qs.annotate(_var_abs=Abs("variation_montant_pct")).exclude(variation_montant_pct__isnull=True)
        if vmin is not None:
            qs = qs.filter(_var_abs__gte=vmin)
        if vmax is not None:
            qs = qs.filter(_var_abs__lte=vmax)
    for key, field in (("fms_available", "fms_available"), ("flag_mesure_alert", "flag_mesure_alert"),
                       ("flag_index_incoherent", "flag_index_incoherent")):
        b = _bool(p.get(key))
        if b is not None:
            qs = qs.filter(**{field: b})
    return qs


# ─── Workflow Approuver / Rejeter (§3.2) ─────────────────────────────────────

def decide(result_id: int, decision: str, user, comment: str | None = None) -> CertificationResult:
    decision = (decision or "").upper()
    if decision not in ("APPROVE", "REJECT"):
        raise DecisionError("Décision attendue : APPROVE ou REJECT.")
    with transaction.atomic():
        r = CertificationResult.objects.select_for_update().get(pk=result_id)
        if r.status not in DECIDABLE or r.decision_validation:
            raise DecisionError(f"Statut « {r.get_status_display()} » : aucune validation manuelle possible.")
        before = r.status
        now = timezone.now()
        r.status_avant_decision = before
        r.status = APPROVE_TO[before] if decision == "APPROVE" else S.REJECTED
        r.decision_validation = (CertificationResult.Decision.APPROVED if decision == "APPROVE"
                                 else CertificationResult.Decision.REJECTED)
        r.decision_by = user if getattr(user, "is_authenticated", False) else None
        r.decision_comment = (comment or "").strip() or None
        r.date_decision = r.date_statut = r.date_cloture = now
        r.save(update_fields=["status", "status_avant_decision", "decision_validation", "decision_by",
                              "decision_comment", "date_decision", "date_statut", "date_cloture"])
        CertificationStatusHistory.objects.create(
            result=r, from_status=before, to_status=r.status, source=CertificationStatusHistory.Source.DECISION,
            changed_by=r.decision_by, comment=r.decision_comment)
        CertificationBatch.objects.get(pk=r.cert_batch_id).refresh_counters()
    return r


# ─── Monitoring des sites (§2.4) ─────────────────────────────────────────────

def _monitored_sites():
    """Référentiel des sites suivis : sites rattachés à un contrat Senelec (table contrat → site, fiche site,
    Pilotage Grid) — les mêmes sources que le rattachement des factures."""
    from billing.models import ContractSiteLink
    from core.models import Site
    from pilotage_grid.models import PgSite

    ids = set(ContractSiteLink.objects.values_list("site_id", flat=True))
    ids |= set(Site.objects.exclude(contract_number__isnull=True).exclude(contract_number="")
               .values_list("id", flat=True))
    pg_keys = set(PgSite.objects.exclude(contrat__isnull=True).values_list("site_key", flat=True))
    ids |= set(Site.objects.filter(site_id__in=pg_keys).values_list("id", flat=True))
    return Site.objects.filter(id__in=ids)


def _echeance_ref(cert_batch) -> date | None:
    if cert_batch.echeance_year and cert_batch.echeance_month:
        return date(cert_batch.echeance_year, cert_batch.echeance_month, 1)
    return None


def site_monitoring(cert_batch, only_missing=False) -> dict:
    from billing.models import SonatelInvoice

    sites = list(_monitored_sites().values("id", "site_id", "name"))
    monitored_ids = {s["id"] for s in sites}

    with_invoice = set(cert_batch.results.exclude(site__isnull=True).values_list("site_id", flat=True))
    ref = _echeance_ref(cert_batch)
    if ref:
        with_invoice |= set(SonatelInvoice.objects.filter(echeance__year=ref.year, echeance__month=ref.month)
                            .exclude(site__isnull=True).values_list("site_id", flat=True))

    # Dernière facture reçue : fin de la dernière période facturée, que la facture soit rattachée à l'import
    # (périmètre facturation) ou par la certification (tous les sites ayant un contrat).
    last = dict(SonatelInvoice.objects.exclude(site__isnull=True).values("site_id")
                .annotate(d=Max("date_fin_periode")).values_list("site_id", "d"))
    for sid, d in (CertificationResult.objects.exclude(site__isnull=True).values("site_id")
                   .annotate(d=Max("invoice__date_fin_periode")).values_list("site_id", "d")):
        if d and (last.get(sid) is None or d > last[sid]):
            last[sid] = d

    from billing.senelec_engine import get_params
    seuil_jours = int(get_params(ref)["JOURS_DERNIERE_FACTURE_ANCIENNE"])   # CE-19, paramètre daté

    rows = []
    for s in sites:
        d = last.get(s["id"])
        jours = (ref - d).days if (ref and d) else None
        has = s["id"] in with_invoice
        if only_missing and has:
            continue
        rows.append({
            "site_id": s["site_id"], "site_name": s["name"], "has_facture_echeance": has,
            "last_invoice_date": d, "jours_depuis_derniere": jours,
            "alerte_derniere_ancienne": jours is not None and jours > seuil_jours,
        })
    rows.sort(key=lambda r: (r["has_facture_echeance"], -(r["jours_depuis_derniere"] or 10**6), r["site_id"]))
    avec = len(with_invoice & monitored_ids)
    return {
        "echeance": cert_batch.echeance_label,
        "nb_sites_monitores": len(monitored_ids),
        "nb_sites_avec_facture": avec,
        "nb_sites_sans_facture": len(monitored_ids) - avec,
        "nb_derniere_facture_ancienne": sum(1 for r in rows if r["alerte_derniere_ancienne"]),
        "seuil_jours_derniere_facture": seuil_jours,
        "sites": rows,
    }


def last_invoice_dates(site_pks) -> dict:
    from billing.models import SonatelInvoice

    out = dict(SonatelInvoice.objects.filter(site_id__in=site_pks).values("site_id")
               .annotate(d=Max("date_fin_periode")).values_list("site_id", "d"))
    for sid, d in (CertificationResult.objects.filter(site_id__in=site_pks).values("site_id")
                   .annotate(d=Max("invoice__date_fin_periode")).values_list("site_id", "d")):
        if d and (out.get(sid) is None or d > out[sid]):
            out[sid] = d
    return out


# ─── Indicateurs de pilotage (§3.1, partie 4) ────────────────────────────────

def _pct(n, total):
    return round(100.0 * n / total, 1) if total else None


def kpis(cert_batch) -> dict:
    qs = CertificationResult.objects.filter(cert_batch=cert_batch)
    total = qs.count()
    by = dict(qs.values("status").annotate(n=Count("id")).values_list("status", "n"))
    n = lambda *st: sum(by.get(s, 0) for s in st)  # noqa: E731
    traite = total - n(S.PENDING_CERTIFICATION)

    certif_auto = qs.filter(status__in=(S.CERTIFIED_FMS, S.CERTIFIED_SENELEC), decision_validation__isnull=True).count()
    anomalies_ouvertes = n(*CATEGORIES["ANOMALIE"])
    decided = qs.exclude(decision_validation__isnull=True)
    approved = decided.filter(decision_validation=CertificationResult.Decision.APPROVED).count()
    signalees = n(*DECIDABLE) + decided.count()

    hist = CertificationStatusHistory.objects.filter(result__cert_batch=cert_batch)
    auto = hist.filter(source=CertificationStatusHistory.Source.AUTO).aggregate(d=Avg(ExpressionWrapper(
        F("changed_at") - F("result__cert_batch__import_batch__imported_at"), output_field=DurationField())))["d"]

    # Délai de validation : décision − signalement (dernier statut automatique avant la décision).
    delays = []
    signal = dict(hist.filter(source=CertificationStatusHistory.Source.AUTO, result__in=decided)
                  .values("result_id").annotate(t=Max("changed_at")).values_list("result_id", "t"))
    for rid, d in decided.values_list("id", "date_decision"):
        if d and signal.get(rid):
            delays.append((d - signal[rid]).total_seconds() / 86400)

    ecart = qs.exclude(variation_montant_pct__isnull=True).aggregate(m=Avg(Abs("variation_montant_pct")))["m"]
    return {
        "total": total,
        "total_traite": traite,
        "taux_certification_auto": _pct(certif_auto, traite),
        "taux_anomalie": _pct(anomalies_ouvertes, traite),
        "taux_alerte_mesure": _pct(qs.filter(flag_mesure_alert=True).count(), traite),
        "taux_rejet_auto": _pct(n(*AUTO_REJECTS), traite),
        "mesures_a_verifier": qs.filter(flag_mesure_alert=True).count(),
        "en_attente_decision": qs.filter(status__in=DECIDABLE, decision_validation__isnull=True).count(),
        "incoherences_index": qs.filter(flag_index_incoherent=True).count(),
        "delai_traitement_auto_h": round(auto.total_seconds() / 3600, 2) if auto is not None else None,
        "delai_validation_j": round(sum(delays) / len(delays), 2) if delays else None,
        "taux_approbation_manuelle": _pct(approved, signalees),
        "ecart_montant_moyen_pct": round(float(ecart), 2) if ecart is not None else None,
        "cibles": {"taux_certification_auto": 80, "taux_anomalie": 15, "taux_alerte_mesure": 5,
                   "taux_rejet_auto": 5, "delai_traitement_auto_h": 2, "delai_validation_j": 3,
                   "ecart_montant_moyen_pct": 3},
    }


# ─── Export (§3.4) ───────────────────────────────────────────────────────────

def _d(v):
    return float(v) if v is not None else None


EXPORT_COLUMNS = [
    ("facture_id", lambda r, x: r.invoice.numero_facture),
    ("site_id", lambda r, x: r.site.site_id if r.site_id else None),
    ("site_name", lambda r, x: r.site.name if r.site_id else None),
    ("num_contrat", lambda r, x: r.invoice.numero_compte_contrat),
    ("echeance_mois", lambda r, x: r.cert_batch.echeance_month),
    ("echeance_annee", lambda r, x: r.cert_batch.echeance_year),
    ("date_debut", lambda r, x: r.invoice.date_debut_periode),
    ("date_fin", lambda r, x: r.invoice.date_fin_periode),
    ("nb_jours", lambda r, x: r.nb_jours_facturation),
    ("montant_htva_sene", lambda r, x: _d(r.invoice.montant_hors_tva)),
    ("montant_htva_akt", lambda r, x: _d(r.montant_htva_calcule)),
    ("variation_pct", lambda r, x: _d(r.variation_montant_pct)),
    ("montant_ttc", lambda r, x: _d(r.invoice.montant_ttc)),
    ("conso_facturee_periode", lambda r, x: _d(r.conso_facturee_periode)),
    ("conso_facturee_30j", lambda r, x: _d(r.conso_facturee_30j)),
    ("conso_fms_periode", lambda r, x: _d(r.conso_fms_periode)),
    ("conso_fms_30j", lambda r, x: _d(r.conso_fms_30j)),
    ("histo_3mois", lambda r, x: _d(r.histo_3mois_avg)),
    ("ratio_fms", lambda r, x: _d(r.ratio_fms_periode)),
    ("ratio_fms_30j", lambda r, x: _d(r.ratio_fms_30j)),
    ("ratio_histo", lambda r, x: _d(r.ratio_histo_3mois)),
    ("flag_mesure_alert", lambda r, x: r.flag_mesure_alert),
    ("ancien_index_k1", lambda r, x: _d(r.invoice.ancien_index_k1)),
    ("nouvel_index_k1", lambda r, x: _d(r.invoice.nouvel_index_k1)),
    ("ancien_index_k2", lambda r, x: _d(r.invoice.ancien_index_k2)),
    ("nouvel_index_k2", lambda r, x: _d(r.invoice.nouvel_index_k2)),
    ("puissance_souscrite", lambda r, x: _d(r.invoice.puissance_souscrite)),
    ("puissance_max_relevee", lambda r, x: _d(r.invoice.puissance_max_relevee)),
    ("type_de_tarif", lambda r, x: r.invoice.type_de_tarif),
    ("statut_courant", lambda r, x: r.get_status_display()),
    ("regle_certification", lambda r, x: r.get_certified_by_rule_display() if r.certified_by_rule else None),
    ("date_statut", lambda r, x: r.date_statut),
    ("decision_validation", lambda r, x: r.get_decision_validation_display() if r.decision_validation else None),
    ("date_decision", lambda r, x: r.date_decision),
    ("date_cloture", lambda r, x: r.date_cloture),
    ("doublon_facture", lambda r, x: r.doublon_facture),
    ("observations", lambda r, x: r.observations),
    ("last_invoice_date", lambda r, x: x.get(r.site_id) if r.site_id else None),
]


def _label_for_name(p) -> str:
    statuses = [s.strip().upper() for s in (p.get("status") or "").split(",") if s.strip()]
    if len(statuses) == 1:
        return statuses[0]
    if statuses:
        return "MULTI"
    return (p.get("category") or "TOUS").upper()


def export_filename(cert_batch, p, ext: str) -> str:
    mois = f"{cert_batch.echeance_month:02d}" if cert_batch.echeance_month else "NA"
    annee = str(cert_batch.echeance_year) if cert_batch.echeance_year else "NA"
    ts = timezone.localtime().strftime("%Y%m%d_%H%M%S")
    return f"CERTIFICATION_GRID_{mois}_{annee}_{_label_for_name(p)}_{ts}.{ext}"


def _cell(v):
    if isinstance(v, datetime):
        return timezone.localtime(v).replace(tzinfo=None) if timezone.is_aware(v) else v
    if isinstance(v, bool):
        return "OUI" if v else "NON"
    return v


def build_export(qs, fmt: str) -> bytes:
    qs = qs.select_related("invoice", "site", "cert_batch").order_by("invoice__numero_facture", "id")
    last = last_invoice_dates(set(qs.exclude(site__isnull=True).values_list("site_id", flat=True)))
    headers = [c for c, _ in EXPORT_COLUMNS]
    rows = ([_cell(fn(r, last)) for _, fn in EXPORT_COLUMNS] for r in qs.iterator(chunk_size=1000))
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(headers)
        for row in rows:   # Excel en français : séparateur « ; » et virgule décimale
            w.writerow(["" if v is None else str(v).replace(".", ",") if isinstance(v, float) else v for v in row])
        return ("﻿" + buf.getvalue()).encode("utf-8")   # BOM : accents corrects à l'ouverture dans Excel
    from openpyxl import Workbook

    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Certification")
    ws.append(headers)
    for row in rows:
        ws.append(row)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()

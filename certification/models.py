# certification/models.py
# PATCH v4 — Grid primaire, ACM fallback
#   + statut MESURE_A_VERIFIER (alerte 50%)
#   + flag_mesure_alert sur CertificationResult
#   + compteur mesure_alert sur CertificationBatch

from django.db import models
from django.conf import settings
from billing.models import ImportBatch, SonatelInvoice

DEC = dict(max_digits=18, decimal_places=3, null=True, blank=True)


class CertificationBatch(models.Model):

    class Status(models.TextChoices):
        PENDING = "PENDING", "En attente"
        RUNNING = "RUNNING", "En cours"
        DONE    = "DONE",    "Terminé"
        FAILED  = "FAILED",  "Échoué"

    import_batch = models.OneToOneField(
        ImportBatch,
        on_delete=models.CASCADE,
        related_name="certification_batch",
    )
    echeance_year  = models.IntegerField(null=True, blank=True)
    echeance_month = models.IntegerField(null=True, blank=True)
    launched_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name="certification_batches",
    )
    launched_at    = models.DateTimeField(auto_now_add=True)
    finished_at    = models.DateTimeField(null=True, blank=True)
    status         = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    celery_task_id = models.CharField(max_length=128, null=True, blank=True)

    total             = models.IntegerField(default=0)
    certified_fms     = models.IntegerField(default=0)
    certified_senelec = models.IntegerField(default=0)
    needs_review      = models.IntegerField(default=0)
    unknown_contract  = models.IntegerField(default=0)
    fms_unavailable   = models.IntegerField(default=0)
    # ✅ v4 — compteur alerte mesure
    mesure_alert      = models.IntegerField(default=0)
    # Cahier des charges v4 — statuts complémentaires (grille des 11 statuts + décisions)
    analyses_senelec      = models.IntegerField(default=0)
    montant_incoherent    = models.IntegerField(default=0)
    periode_deja_facturee = models.IntegerField(default=0)
    periode_impayee       = models.IntegerField(default=0)
    certified_with_gap    = models.IntegerField(default=0)
    rejected              = models.IntegerField(default=0)

    class Meta:
        ordering = ["-launched_at"]
        indexes = [
            models.Index(fields=["status"]),
            models.Index(fields=["echeance_year", "echeance_month"]),
        ]

    def __str__(self):
        return (
            f"CertBatch #{self.id} | "
            f"{self.echeance_year}-{str(self.echeance_month or '').zfill(2)} | "
            f"{self.status}"
        )

    @property
    def echeance_label(self) -> str:
        if self.echeance_year and self.echeance_month:
            return f"{self.echeance_year}-{str(self.echeance_month).zfill(2)}"
        return "N/A"

    def refresh_counters(self):
        from django.db.models import Count
        agg = self.results.values("status").annotate(n=Count("id"))
        mapping = {r["status"]: r["n"] for r in agg}
        self.total = self.results.count()
        for status, field in STATUS_COUNTER_FIELDS.items():
            setattr(self, field, mapping.get(status, 0))
        self.save(update_fields=["total", *STATUS_COUNTER_FIELDS.values()])

    def reset_counters(self):
        self.total = 0
        for field in STATUS_COUNTER_FIELDS.values():
            setattr(self, field, 0)


class CertificationResult(models.Model):

    class Status(models.TextChoices):
        # Grille des statuts du cahier des charges v4 (§2.1) + décisions manuelles (§2.5)
        PENDING_CERTIFICATION = "PENDING_CERTIFICATION", "En attente certification"
        UNKNOWN_CONTRACT      = "UNKNOWN_CONTRACT",      "Contrat inconnu"
        PERIODE_DEJA_FACTUREE = "PERIODE_DEJA_FACTUREE", "Période déjà facturée"
        PERIODE_IMPAYEE       = "PERIODE_IMPAYEE",       "Période facturée Impayée"
        FMS_UNAVAILABLE       = "FMS_UNAVAILABLE",       "FMS indisponible"
        CERTIFIED_FMS         = "CERTIFIED_FMS",         "Certifié FMS"
        CERTIFIED_SENELEC     = "CERTIFIED_SENELEC",     "Certifié Senelec"
        NEEDS_REVIEW          = "NEEDS_REVIEW",          "Analyses FMS à faire"
        ANALYSES_SENELEC      = "ANALYSES_SENELEC",      "Analyses Senelec à faire"
        # ✅ v4 — alerte mesure (prioritaire sur Analyses FMS/Senelec)
        MESURE_A_VERIFIER     = "MESURE_A_VERIFIER",     "Mesure à vérifier"
        MONTANT_NON_COHERENT  = "MONTANT_NON_COHERENT",  "Montant non cohérent"
        CERTIFIED_WITH_GAP    = "CERTIFIED_WITH_GAP",    "Certifié avec écart"
        REJECTED              = "REJECTED",              "Rejeté"

    class Decision(models.TextChoices):
        APPROVED = "APPROVED", "Approuvé"
        REJECTED = "REJECTED", "Rejeté"

    class CertifiedByRule(models.TextChoices):
        FMS_PERIODE  = "FMS_PERIODE",  "Ratio Grid / période"   # Grid primaire
        FMS_30J      = "FMS_30J",      "Ratio Grid / 30 jours"  # Grid primaire
        ACM_PERIODE  = "ACM_PERIODE",  "Ratio ACM / période"    # ACM fallback
        ACM_30J      = "ACM_30J",      "Ratio ACM / 30 jours"   # ACM fallback
        HISTO_3MOIS  = "HISTO_3MOIS",  "Historique 3 mois"

    # ── Relations ────────────────────────────
    cert_batch = models.ForeignKey(
        CertificationBatch,
        on_delete=models.CASCADE,
        related_name="results",
    )
    invoice = models.ForeignKey(
        SonatelInvoice,
        on_delete=models.CASCADE,
        related_name="certifications",
    )
    site = models.ForeignKey(
        "core.Site",
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name="certification_results",
    )

    # ── Statut & audit ───────────────────────
    status      = models.CharField(
        max_length=32, choices=Status.choices,
        default=Status.PENDING_CERTIFICATION, db_index=True,
    )
    computed_at = models.DateTimeField(auto_now=True)

    # ── Étape 4 : données facture normalisées ─
    conso_facturee_periode = models.DecimalField(**DEC)
    nb_jours_facturation   = models.IntegerField(null=True, blank=True)
    conso_facturee_30j     = models.DecimalField(**DEC)

    # ── Étape 5 : données FMS (Grid primaire) ─
    fms_available           = models.BooleanField(default=False)
    conso_fms_periode       = models.DecimalField(**DEC)
    conso_fms_30j           = models.DecimalField(**DEC)
    fms_last_complete_month = models.DateField(null=True, blank=True)
    fms_error               = models.TextField(null=True, blank=True)

    # ── Étape 6 : historique Senelec interne ─
    histo_last_conso = models.DecimalField(**DEC)
    histo_3mois_avg  = models.DecimalField(**DEC)

    # ── Étape 7A : ratios FMS ────────────────
    ratio_fms_periode = models.DecimalField(**DEC)
    ratio_fms_30j     = models.DecimalField(**DEC)
    ratio_histo_3mois = models.DecimalField(**DEC)

    # ── Étape 7B : double-check ACM (fallback) ──
    acm_available           = models.BooleanField(default=False)
    estim_conso_acm_periode = models.DecimalField(**DEC)
    estim_conso_acm_30j     = models.DecimalField(**DEC)
    ratio_acm_periode       = models.DecimalField(**DEC)
    ratio_acm_30j           = models.DecimalField(**DEC)
    acm_error               = models.TextField(null=True, blank=True)

    # ── Étape 9 — Alerte mesure v4 ────────────
    # TRUE si Conso_Facturée < 50% de Conso_FMS OU Conso_Histo
    flag_mesure_alert = models.BooleanField(default=False, db_index=True)

    # ── Étape 10 : cohérence montant facture ──
    montant_htva_calcule  = models.DecimalField(**DEC)
    variation_montant_pct = models.DecimalField(**DEC)
    montant_coherent      = models.BooleanField(null=True, blank=True)
    montant_check_error   = models.TextField(null=True, blank=True)

    certified_by_rule = models.CharField(
        max_length=16,
        choices=CertifiedByRule.choices,
        null=True, blank=True,
    )

    # ── Étape 4 : doublon de période / Étape 5 : continuité des index (observations) ──
    doublon_facture       = models.CharField(max_length=128, null=True, blank=True)
    flag_index_incoherent = models.BooleanField(default=False)
    flag_facture_estimee  = models.BooleanField(default=False)
    observations          = models.TextField(null=True, blank=True)
    # Contrôles du dossier v1.1 (C01, C03, C04, C08, C15, C16, C22, C27) : [{code, resultat, message, …}]
    controles             = models.JSONField(default=list, blank=True)

    # ── Suivi (§2.3) et workflow de validation Approuver / Rejeter (§3.2) ──
    date_statut         = models.DateTimeField(null=True, blank=True)
    status_avant_decision = models.CharField(max_length=32, null=True, blank=True)
    decision_validation = models.CharField(max_length=16, choices=Decision.choices, null=True, blank=True, db_index=True)
    decision_by         = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                            on_delete=models.SET_NULL, related_name="certification_decisions")
    decision_comment    = models.TextField(null=True, blank=True)
    date_decision       = models.DateTimeField(null=True, blank=True)
    date_cloture        = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-computed_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["cert_batch", "invoice"],
                name="uniq_certresult_batch_invoice",
            )
        ]
        indexes = [
            models.Index(fields=["cert_batch", "status"]),
            models.Index(fields=["site", "status"]),
            models.Index(fields=["status"]),
            models.Index(fields=["flag_mesure_alert"]),  # ✅ v4
        ]

    def __str__(self):
        return (
            f"CertResult | {self.invoice.numero_facture} | "
            f"site={self.site.site_id if self.site else 'N/A'} | "
            f"{self.status}"
        )

    @property
    def is_terminal(self) -> bool:
        return self.status not in (self.Status.PENDING_CERTIFICATION,)

    @property
    def is_certified(self) -> bool:
        return self.status in (
            self.Status.CERTIFIED_FMS,
            self.Status.CERTIFIED_SENELEC,
            self.Status.CERTIFIED_WITH_GAP,
        )


# Statut → compteur de la campagne (segments exclusifs de la barre de progression).
STATUS_COUNTER_FIELDS = {
    CertificationResult.Status.CERTIFIED_FMS:         "certified_fms",
    CertificationResult.Status.CERTIFIED_SENELEC:     "certified_senelec",
    CertificationResult.Status.NEEDS_REVIEW:          "needs_review",
    CertificationResult.Status.UNKNOWN_CONTRACT:      "unknown_contract",
    CertificationResult.Status.FMS_UNAVAILABLE:       "fms_unavailable",
    CertificationResult.Status.MESURE_A_VERIFIER:     "mesure_alert",
    CertificationResult.Status.ANALYSES_SENELEC:      "analyses_senelec",
    CertificationResult.Status.MONTANT_NON_COHERENT:  "montant_incoherent",
    CertificationResult.Status.PERIODE_DEJA_FACTUREE: "periode_deja_facturee",
    CertificationResult.Status.PERIODE_IMPAYEE:       "periode_impayee",
    CertificationResult.Status.CERTIFIED_WITH_GAP:    "certified_with_gap",
    CertificationResult.Status.REJECTED:              "rejected",
}


class CertificationStatusHistory(models.Model):
    """Historique horodaté des statuts d'une facture (étape 11 et décisions Approuver / Rejeter)."""

    class Source(models.TextChoices):
        AUTO     = "AUTO",     "Automatique"
        DECISION = "DECISION", "Décision manuelle"
        RELANCE  = "RELANCE",  "Relance"

    result      = models.ForeignKey(CertificationResult, on_delete=models.CASCADE, related_name="history")
    from_status = models.CharField(max_length=32, null=True, blank=True)
    to_status   = models.CharField(max_length=32)
    source      = models.CharField(max_length=16, choices=Source.choices, default=Source.AUTO)
    changed_at  = models.DateTimeField(auto_now_add=True, db_index=True)
    changed_by  = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")
    comment     = models.TextField(null=True, blank=True)

    class Meta:
        ordering = ["changed_at", "id"]
        indexes = [models.Index(fields=["result", "changed_at"])]


class EfmsConnectionLog(models.Model):

    class Status(models.TextChoices):
        SUCCESS    = "SUCCESS",    "Succès"
        TIMEOUT    = "TIMEOUT",    "Timeout"
        VPN_DOWN   = "VPN_DOWN",   "VPN indisponible"
        AUTH_ERROR = "AUTH_ERROR", "Erreur auth"
        SQL_ERROR  = "SQL_ERROR",  "Erreur SQL"

    cert_batch = models.ForeignKey(
        CertificationBatch,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name="efms_logs",
    )
    attempted_at = models.DateTimeField(auto_now_add=True)
    status       = models.CharField(max_length=16, choices=Status.choices, db_index=True)
    duration_ms  = models.IntegerField(null=True, blank=True)
    host         = models.CharField(max_length=64, default="172.30.0.149")
    query        = models.CharField(max_length=512, null=True, blank=True)
    error        = models.TextField(null=True, blank=True)

    class Meta:
        ordering = ["-attempted_at"]
        indexes = [
            models.Index(fields=["status", "attempted_at"]),
            models.Index(fields=["cert_batch"]),
        ]

    def __str__(self):
        return f"eFMS [{self.status}] {self.attempted_at:%Y-%m-%d %H:%M:%S} ({self.duration_ms}ms)"
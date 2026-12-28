# estimation/models.py

from django.db import models
from django.conf import settings
from django.utils import timezone
from core.models import Site


class EstimationBatch(models.Model):
    """
    Un batch d'estimation = une exécution mensuelle pour tous les sites actifs.
    Créé manuellement ou automatiquement en début de mois.
    """

    class Status(models.TextChoices):
        PENDING  = "PENDING",  "En attente"
        RUNNING  = "RUNNING",  "En cours"
        DONE     = "DONE",     "Terminé"
        FAILED   = "FAILED",   "Échoué"

    # ── Identité du batch ─────────────────────────────────────────────────────
    year  = models.IntegerField("Année")
    month = models.IntegerField("Mois")

    status     = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="estimation_batches",
    )
    created_at  = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    celery_task_id = models.CharField(max_length=255, null=True, blank=True)

    # ── Compteurs ─────────────────────────────────────────────────────────────
    total         = models.IntegerField(default=0)
    count_acm     = models.IntegerField(default=0)  # estimés via ACM
    count_grid    = models.IntegerField(default=0)  # estimés via Grid
    count_histo   = models.IntegerField(default=0)  # estimés via historique Sénélec
    count_nc      = models.IntegerField(default=0)  # non calculables
    count_hors_scope = models.IntegerField(default=0)  # sites hors scope (pas de redevance Grid)
    count_senelec = models.IntegerField(default=0)
    count_target = models.IntegerField(default=0)
    count_theorique = models.IntegerField(default=0)

    # ── Algorithme v1.0 (dossier Améliorations v1.1) : calibrage et traçabilité ──
    version_algo   = models.CharField(max_length=16, blank=True, default="")
    version_moteur = models.CharField(max_length=16, blank=True, default="")
    k_reseau       = models.DecimalField(max_digits=8, decimal_places=6, null=True, blank=True,
                                         help_text="K = médiane facture N−1 / mesure FMS (ES-06)")
    k_nb_sites     = models.IntegerField(null=True, blank=True)
    k_origine      = models.CharField(max_length=8, blank=True, default="", help_text="CALCULE / FORCE / DEFAUT")
    s_saison       = models.DecimalField(max_digits=8, decimal_places=6, null=True, blank=True,
                                         help_text="Coefficient saisonnier S (ES-07)")
    s_nb_sites     = models.IntegerField(null=True, blank=True)
    s_origine      = models.CharField(max_length=8, blank=True, default="")
    fms_erreur     = models.TextField(blank=True, default="",
                                      help_text="Lecture FMS en échec : les sites passent sur l'historique")
    repartition_etapes = models.JSONField(default=dict, blank=True)
    f_facteurs     = models.JSONField(default=dict, blank=True,
                                      help_text="ES-14 : F par « source|typologie » → [F, nb sites]")
    # ── Corrections v1.1 (note Energy Desk du 22/12/2026) ────────────────────
    s_brut         = models.DecimalField(max_digits=8, decimal_places=6, null=True, blank=True,
                                         help_text="A3 : S avant bornage")
    s_periode      = models.CharField(max_length=32, blank=True, default="",
                                      help_text="A3 : mois N−1 et 3 mois précédents ayant produit S")
    s_hors_bornes  = models.BooleanField(default=False, help_text="A3 : S brut hors [0,90 ; 1,10] → à valider")
    s_valide_par   = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                       related_name="estimation_s_validees")
    s_valide_le    = models.DateTimeField(null=True, blank=True)
    rapport        = models.JSONField(default=dict, blank=True,
                                      help_text="A1/A8 : complétude, indicateurs (HISTO_OUTLIER, K_CAP…), S brut")
    lance_auto     = models.BooleanField(default=False, help_text="A8 : lancé par la planification du 2 du mois")
    alerte_envoyee_le = models.DateTimeField(null=True, blank=True, help_text="A8 : alerte échec / retard envoyée")

    # ── A7 (note v2 et spécification v1.2.1 du 23/12/2026) : circuit de validation du Grid Manager ──
    class Provision(models.TextChoices):
        CALCULE         = "CALCULE",         "Calculé"
        A_VALIDER       = "A_VALIDER",       "S à valider (Energy Desk)"
        EN_REVUE_GM     = "EN_REVUE_GM",     "En revue Grid Manager"
        VALIDE          = "VALIDE",          "Validé"
        TRANSMIS_COMPTA = "TRANSMIS_COMPTA", "Transmis en comptabilité"

    statut_provision = models.CharField(max_length=16, choices=Provision.choices, default=Provision.CALCULE, db_index=True)
    provision_validee = models.DecimalField(max_digits=18, decimal_places=3, null=True, blank=True,
                                            help_text="Provision HTVA figée à la validation = calculée + ajustements")
    valide_par      = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                        related_name="estimation_lots_valides")
    valide_le       = models.DateTimeField(null=True, blank=True)
    transmis_par    = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                        related_name="estimation_lots_transmis")
    transmis_le     = models.DateTimeField(null=True, blank=True)
    derogations     = models.JSONField(default=dict, blank=True,
                                       help_text="Garde-fous levés : {code: {motif, auteur, date}}")


    class Meta:
        unique_together = ("year", "month")
        ordering = ["-year", "-month"]
        verbose_name = "Batch d'estimation"
        verbose_name_plural = "Batchs d'estimation"

    def __str__(self):
        return f"EstimationBatch {self.year}-{self.month:02d} [{self.status}]"

    @property
    def label(self):
        return f"{self.year}-{self.month:02d}"

    @property
    def verrouille(self) -> bool:
        """Provision validée ou transmise : le lot ne se recalcule plus et ses décisions ne changent plus."""
        return self.statut_provision in (self.Provision.VALIDE, self.Provision.TRANSMIS_COMPTA)

    def refresh_counters(self):
        from django.db.models import Count

        # Reset avant recalcul pour éviter les anciens compteurs qui restent
        self.count_acm = 0
        self.count_grid = 0
        self.count_senelec = 0
        self.count_target = 0
        self.count_theorique = 0
        self.count_histo = 0
        self.count_nc = 0
        self.count_hors_scope = 0

        agg = self.results.values("source_utilisee").annotate(n=Count("id"))

        mapping = {
            "ACM": "count_acm",
            "GRID": "count_grid",
            "SENELEC": "count_senelec",
            "TARGET": "count_target",
            "THEORIQUE": "count_theorique",
            "HISTO": "count_histo",
            "NC": "count_nc",
            "HORS_SCOPE": "count_hors_scope",
        }

        for row in agg:
            field = mapping.get(row["source_utilisee"])
            if field:
                setattr(self, field, row["n"])

        self.total = self.results.count()


class EstimationResult(models.Model):
    """
    Résultat d'estimation pour un site donné sur un mois donné.
    Une ligne = un site = une provision estimée.
    """

    class Source(models.TextChoices):
        ACM        = "ACM",        "ACM (act_energy_p)"
        GRID       = "GRID",       "Grid Report"
        SENELEC    = "SENELEC",    "Estimation Sénélec"
        HISTO      = "HISTO",      "Historique Sénélec"
        THEORIQUE  = "THEORIQUE",  "Estimation théorique"
        TARGET     = "TARGET",     "Données Target"
        NC         = "NC",         "Non calculable"
        HORS_SCOPE = "HORS_SCOPE", "Hors scope"

    class FiabiliteGrid(models.TextChoices):
        """Résultat des 4 règles de fiabilité CDC Module 2 Étape 3."""
        CORRECT      = "CORRECT",      "Grid Measurement Correct"
        NOT_CORRECT  = "NOT_CORRECT",  "Grid Measurement Not Correct"
        MISSING      = "MISSING",      "Données manquantes"
        NA           = "NA",           "Non applicable (ACM utilisé)"

    # ── Relations ─────────────────────────────────────────────────────────────
    batch = models.ForeignKey(
        EstimationBatch, on_delete=models.CASCADE, related_name="results"
    )
    site = models.ForeignKey(
        Site, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="estimation_results",
    )
    numero_compte_contrat = models.CharField(max_length=64, null=True, blank=True)

    # ── Décision ──────────────────────────────────────────────────────────────
    source_utilisee = models.CharField(
        max_length=16, choices=Source.choices, default=Source.NC,
        verbose_name="Source d'estimation",
    )

    # ── Données FMS brutes (ACM) ──────────────────────────────────────────────
    acm_disponible        = models.BooleanField(default=False)
    acm_conso_kwh         = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)
    acm_nb_points         = models.IntegerField(null=True, blank=True)

    # ── Données FMS brutes (Grid) ─────────────────────────────────────────────
    grid_disponible       = models.BooleanField(default=False)
    grid_conso_kwh        = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)
    grid_conso_kvah       = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)
    grid_conso_kvarh      = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)
    grid_estimated_kwh    = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True,
                                                help_text="Estimated Energy = Pavg * 24 * NbrJrs / 1000 (formule U×I)")
    grid_nb_points        = models.IntegerField(null=True, blank=True)

    # ── Fiabilité Grid (règles CDC étape 3) ───────────────────────────────────
    fiabilite_grid        = models.CharField(
        max_length=16, choices=FiabiliteGrid.choices,
        default=FiabiliteGrid.NA,
    )
    fiabilite_ratio       = models.DecimalField(
        max_digits=8, decimal_places=4, null=True, blank=True,
        help_text="Grid kWh / Grid kVAh — facteur de puissance mesuré",
    )

    # ── Données historique Sénélec ────────────────────────────────────────────
    histo_disponible      = models.BooleanField(default=False)
    histo_conso_30j       = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True,
                                                help_text="Moyenne des 3 dernières consos facturées normalisée sur 30j")
    histo_nb_mois         = models.IntegerField(null=True, blank=True)

    # ── Résultat final ────────────────────────────────────────────────────────
    nb_jours_mois         = models.IntegerField(null=True, blank=True)
    conso_estimee_kwh     = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True,
                                                help_text="Consommation retenue pour le calcul du montant")
    montant_estime        = models.DecimalField(max_digits=16, decimal_places=3, null=True, blank=True,
                                                help_text="Montant HTVA estimé recalculé via billing_check")

    # ── Décomposition du montant (traçabilité) ────────────────────────────────
    montant_nrj           = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)
    montant_abonnement    = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)
    montant_redevance     = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)
    montant_tco           = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)
    # A6 (note grid du 22/12/2026) : poste cos φ du montant estimé, taux appliqué (%) et sa source (règle B5).
    # Depuis le moteur 1.2.0, montant_nrj = énergie seule et montant_abonnement = prime fixe + pénalité : la somme
    # énergie + abonnement + cos φ + redevance + TCO = montant_estime. montant_cosphi NULL = résultat d'un batch antérieur.
    montant_cosphi        = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)
    taux_cosphi           = models.DecimalField(max_digits=7, decimal_places=4, null=True, blank=True)
    cosphi_source         = models.CharField(max_length=24, blank=True, default="")

    # ── Champs réservés pour Target / Théorique (null pour l'instant) ─────────
    target_conso_kwh      = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)
    theorique_conso_kwh   = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)

    # ── Algorithme v1.0 : étape de la cascade, confiance, indicateurs (ES-05, ES-10) ──
    etape        = models.CharField(max_length=4, null=True, blank=True, db_index=True,
                                    help_text="0, 1, 2a, 2b, 3, 4 ou NC")
    confiance    = models.CharField(max_length=1, null=True, blank=True, help_text="A, B ou C")
    indicateurs  = models.JSONField(default=list, blank=True)
    mesure_brute_kwh = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True,
                                           help_text="Énergie FMS relevée sur la fenêtre (avant mise au mois)")
    mesure_jours = models.IntegerField(null=True, blank=True, help_text="Jours couverts par la fenêtre FMS")
    histo_kwh    = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True,
                                       help_text="Historique H = moyenne journalière 3 factures × D × S (ES-04)")
    k_utilise    = models.DecimalField(max_digits=8, decimal_places=6, null=True, blank=True)
    s_utilise    = models.DecimalField(max_digits=8, decimal_places=6, null=True, blank=True)
    part_k2      = models.DecimalField(max_digits=6, decimal_places=4, null=True, blank=True,
                                       help_text="Part de pointe K2 retenue (ES-09)")
    # v1.1 : K du site (ES-13), conso théorique (ES-14), concordance compteurs (C27)
    k_source     = models.CharField(max_length=8, null=True, blank=True, help_text="SITE / RESEAU")
    k_periodes   = models.IntegerField(null=True, blank=True)
    load_rang    = models.IntegerField(null=True, blank=True, help_text="Rang de la source théorique (1 à 6)")
    load_source  = models.CharField(max_length=16, null=True, blank=True,
                                    help_text="ACM, PWC, PWM, ANALYSIS_LOAD, LOAD_M1, TARGET")
    load_w       = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    f_utilise    = models.DecimalField(max_digits=8, decimal_places=4, null=True, blank=True)
    c27_ecart    = models.DecimalField(max_digits=8, decimal_places=4, null=True, blank=True,
                                       help_text="1 − FMS / SENELEC sur la dernière période facturée")
    # Corrections v1.1 (note Energy Desk du 22/12/2026)
    k_brut       = models.DecimalField(max_digits=8, decimal_places=6, null=True, blank=True,
                                       help_text="A4 : médiane facture / FMS du site avant plancher et plafond")
    f_source     = models.CharField(max_length=10, null=True, blank=True,
                                    help_text="A5 : SITE, TYPOLOGIE, SOURCE ou DEFAUT")
    perimetre    = models.CharField(max_length=16, null=True, blank=True,
                                    help_text="A1 : IN_SCOPE, FACTURE_6M, LOT_M1, PROVISION_GM ou HORS_SCOPE")
    motif_nc     = models.CharField(max_length=24, null=True, blank=True,
                                    help_text="A1 : motif d'un site sans conso ou sans montant")
    diagnostic   = models.JSONField(default=dict, blank=True,
                                    help_text="A2/A4/A5 : R, factures suspectes, K brut et F du site avec leurs périodes")

    # ── A6 : décomposition composante par composante (tranches, prix, pertes, TTC) ──
    decomposition = models.JSONField(default=dict, blank=True, help_text="Spécification v1.2.1 § 4.1, moteur ≥ 1.2.0")

    # ── A7 : fiabilité ────────────────────────────────────────────────────────
    score_fiabilite  = models.PositiveSmallIntegerField(null=True, blank=True, help_text="0 à 100")
    classe_fiabilite = models.CharField(max_length=2, blank=True, default="", db_index=True, help_text="A, B, C, D ou NC")
    motifs_fiabilite = models.JSONField(default=list, blank=True, help_text="[[code, points], …]")

    # ── A7 : décision du Grid Manager (la dernière ; l'historique est dans JournalProvision) ──
    class Decision(models.TextChoices):
        VALIDE        = "VALIDE",        "Estimation gardée"
        AJUSTE        = "AJUSTE",        "Valeur ajustée"
        REVUE_TERRAIN = "REVUE_TERRAIN", "Revue terrain demandée"

    decision_gm          = models.CharField(max_length=16, choices=Decision.choices, blank=True, default="", db_index=True)
    valeur_validee_kwh   = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)
    montant_valide       = models.DecimalField(max_digits=16, decimal_places=3, null=True, blank=True)
    decision_auteur      = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                             related_name="estimation_decisions")
    decision_date        = models.DateTimeField(null=True, blank=True)
    decision_commentaire = models.TextField(blank=True, default="")

    # ── Erreur / raison NC ────────────────────────────────────────────────────
    error_message         = models.TextField(null=True, blank=True)

    # ── Méta ──────────────────────────────────────────────────────────────────
    computed_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("batch", "site")
        ordering = ["batch", "site__site_id"]
        verbose_name = "Résultat d'estimation"
        verbose_name_plural = "Résultats d'estimation"

    @property
    def montant_provision(self):
        """Montant de la provision du site : la valeur du Grid Manager si elle existe, sinon l'estimation calculée."""
        return self.montant_valide if self.montant_valide is not None else self.montant_estime

    def __str__(self):
        return f"{self.batch.label} | {self.site_id} → {self.source_utilisee} | {self.conso_estimee_kwh} kWh"


class ExternalEstimationUpload(models.Model):
    """
    Résultats d'estimation importés depuis un fichier externe (BO/client).
    Remplacés intégralement à chaque import pour la même (year, month).
    """
    year  = models.IntegerField("Année")
    month = models.IntegerField("Mois")

    site        = models.ForeignKey(Site, null=True, blank=True, on_delete=models.SET_NULL)
    site_id_raw = models.CharField(max_length=50, db_index=True)
    site_name_raw = models.CharField(max_length=255, blank=True)

    conso_kwh = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)
    montant   = models.DecimalField(max_digits=16, decimal_places=3, null=True, blank=True)
    source_raw = models.CharField(max_length=100, blank=True)

    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("year", "month", "site")
        ordering = ["year", "month", "site__site_id"]
        verbose_name = "Estimation externe"
        verbose_name_plural = "Estimations externes"

    def __str__(self):
        return f"Ext {self.year}-{self.month:02d} | {self.site_id_raw}"


class JournalProvision(models.Model):
    """
    A7 : historique du circuit de validation, en ajout seul. Une ligne par décision de site (``site`` renseigné) ou par
    événement du lot (ouverture, dérogation, validation, transmission, recalcul). Survit au recalcul du lot, qui
    remplace les résultats.
    """
    batch       = models.ForeignKey(EstimationBatch, on_delete=models.CASCADE, related_name="journal")
    site        = models.ForeignKey(Site, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    action      = models.CharField(max_length=32, db_index=True)
    auteur      = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    auteur_nom  = models.CharField(max_length=255, blank=True, default="")
    date        = models.DateTimeField(auto_now_add=True)
    commentaire = models.TextField(blank=True, default="")
    valeur_avant = models.JSONField(default=dict, blank=True, help_text="{kwh, montant} ou {statut}")
    valeur_apres = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-date", "-id"]
        verbose_name = "Journal de la provision"
        verbose_name_plural = "Journal de la provision"

    def __str__(self):
        return f"{self.batch.label} · {self.action} · {self.date:%d/%m/%Y %H:%M}"

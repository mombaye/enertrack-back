from django.conf import settings
from django.db import models


class Site(models.Model):
    ZONE_CHOICES = [
        ('DKR', 'Dakar'),
        ('THS', 'Thiès'),
        ('NDM', 'Ndian'),
        ('KDG', 'Kédougou'),
        ('DBL', 'Diourbel'),
        ('KLK', 'Kolda'),
        ('MBR', 'Matam'),
        ('ZIG', 'Ziguinchor'),
        ('BKL', 'Bakel'),
        ('STL', 'Saint-Louis'),
        ('TMB', 'Tambacounda'),
        ('KLD', 'Kaolack'),
        ('ORG', 'Oriental'),
    ]

    COUNTRY_CHOICES = [
        ('sen', 'Sénégal'),
        ('civ', 'Côte d’Ivoire'),
        ('gin', 'Guinée'),
        ('mli', 'Mali'),
        ('bfa', 'Burkina Faso'),
        ('tgo', 'Togo'),
        ('ben', 'Bénin'),
        ('nga', 'Nigeria'),
        ('gha', 'Ghana'),
        ('cmr', 'Cameroun'),
        ('cog', 'Congo'),
        ('gab', 'Gabon'),
        ('cod', 'Congo Démocratique'),
        ('tcd', 'Tchad'),
        ('mar', 'Maroc'),
        ('tun', 'Tunisie'),
        ('dji', 'Djibouti'),
        ('eth', 'Ethiopie'),
        ('ken', 'Kenya'),
        ('uga', 'Ouganda'),
        ('rwa', 'Rwanda'),
        ('zmb', 'Zambie'),
        ('zaf', 'Afrique du Sud'),
        ('moz', 'Mozambique'),
        ('ang', 'Angola'),
        ('nam', 'Namibie'),
        ('zwi', 'Zimbabwe'),
        ('tza', 'Tanzanie'),
    ]

    SCOPE_STATUS = [
        ("IN_SCOPE", "In scope"),
        ("OUT_OF_SCOPE", "Out of scope"),
        ("UNKNOWN", "Unknown"),
    ]

    SITE_KIND = [
        ("INDOOR", "Indoor"),
        ("OUTDOOR", "Outdoor"),
    ]

    # Identité
    site_id = models.CharField(max_length=50, unique=True, db_index=True)
    name = models.CharField(max_length=255, null=True)

    # Référentiel client / master data
    modernized = models.BooleanField(null=True, blank=True)
    ordered_typology = models.CharField(max_length=255, null=True, blank=True)
    installed_typology = models.CharField(max_length=255, null=True, blank=True)
    billing_typology = models.CharField(max_length=255, null=True, blank=True)

    contract_number = models.CharField(max_length=255, null=True, blank=True, db_index=True)
    meter_number = models.CharField(max_length=255, null=True, blank=True, db_index=True)

    analysis_load = models.IntegerField(null=True, blank=True)
    load_band = models.CharField(max_length=100, null=True, blank=True)

    site_type = models.CharField(max_length=50, choices=SITE_KIND, null=True, blank=True)
    ordered_site_type = models.CharField(max_length=50, choices=SITE_KIND, null=True, blank=True)
    installed_site_type = models.CharField(max_length=50, choices=SITE_KIND, null=True, blank=True)

    configuration = models.CharField(max_length=255, null=True, blank=True)
    target_mapping_key = models.CharField(max_length=255, null=True, blank=True, db_index=True)

    transformer_capacity = models.IntegerField(null=True, blank=True)

    indoor_billed_outdoor = models.BooleanField(null=True, blank=True)
    not_yet_solarized = models.BooleanField(null=True, blank=True)
    solarization_date = models.DateField(null=True, blank=True)

    energy_desk_comment = models.TextField(null=True, blank=True)
    load_comment_category = models.CharField(max_length=100, null=True, blank=True)

    invoice_payment = models.CharField(max_length=100, null=True, blank=True)
    grid_fee = models.BooleanField(null=True, blank=True)
    batch_operational = models.CharField(max_length=100, null=True, blank=True)

    scope_status = models.CharField(
        max_length=20,
        choices=SCOPE_STATUS,
        default="UNKNOWN",
        blank=True,
    )

    meter_status = models.CharField(max_length=50, null=True, blank=True)

    # Référentiel unique GE (addendum PO-1, lot R2, 17/12/2026) : statut GE du site, calculé par
    # fuel_tracking.services.referentiel_ge (Stan → Base GE / Snowflake → clôture → sites boostés) ; une correction manuelle
    # (statut_ge_manuel=True) l'emporte sur les fichiers et n'est jamais écrasée. NULL = non renseigné (jamais « sans GE »).
    STATUT_GE = [
        ("GE_FIXE", "GE fixe"),
        ("SANS_GE", "Sans GE"),
        ("GE_MOBILE", "GE mobile ponctuel"),
    ]
    statut_ge = models.CharField(max_length=12, choices=STATUT_GE, null=True, blank=True, db_index=True)
    nb_ge = models.IntegerField(null=True, blank=True)
    statut_ge_source = models.CharField(max_length=120, blank=True, default="")
    statut_ge_motif = models.TextField(blank=True, default="")
    statut_ge_manuel = models.BooleanField(default=False)
    statut_ge_mois = models.CharField(max_length=7, blank=True, default="", help_text="Mois (AAAA-MM) du dernier calcul.")
    statut_ge_maj_le = models.DateTimeField(null=True, blank=True)
    statut_ge_maj_par = models.CharField(max_length=150, blank=True, default="")

    # Base de sites unique GRID + Carburant (21/12/2026) : champs recopiés par core.services.referentiel_sites depuis les autres
    # parties (Pilotage GRID, Configuration Fuel). Lecture seule dans l'API : la synchro les tient à jour. Vide/NULL = non connu.
    tarif_senelec = models.CharField(max_length=32, blank=True, default="", help_text="Tarif Senelec (Pilotage GRID).")
    tension = models.CharField(max_length=8, blank=True, default="", help_text="BT / MT (Pilotage GRID).")
    puissance_souscrite_kw = models.FloatField(null=True, blank=True, help_text="Puissance souscrite (Pilotage GRID).")
    porteur_facture = models.CharField(max_length=64, blank=True, default="", help_text="Porteur de la facture (Pilotage GRID).")
    raccordement_grid = models.CharField(max_length=64, blank=True, default="", help_text="Raccordement réseau (Snowflake SITE_ESCO_CURRENT).")
    nb_cuves = models.IntegerField(null=True, blank=True, help_text="Cuves actives (Base cuves Fuel).")
    capacite_cuves_l = models.DecimalField(max_digits=12, decimal_places=1, null=True, blank=True, help_text="Capacité totale des cuves (L).")
    fuel_sensor = models.CharField(max_length=14, blank=True, default="", help_text="OUI / NON / NON_INSTALLE (Base cuves Fuel).")
    gardiennage = models.CharField(max_length=32, blank=True, default="", help_text="Société de gardiennage active (Configuration Fuel).")
    referentiel_sources = models.JSONField(default=dict, blank=True, help_text="{champ: {source, date}} : d'où vient chaque valeur.")
    referentiel_champs_manuels = models.JSONField(default=list, blank=True, help_text="Champs corrigés à la main : jamais écrasés par la synchro.")
    referentiel_origine = models.CharField(max_length=20, blank=True, default="", help_text="Vide = créé dans Gestion des sites ; FUEL / PILOTAGE_GRID = créé par la synchro.")
    referentiel_a_valider = models.BooleanField(default=False, help_text="Site créé par la synchro : à valider dans Gestion des sites.")
    referentiel_maj_le = models.DateTimeField(null=True, blank=True)

    # Métadonnées
    zone = models.CharField(max_length=3, choices=ZONE_CHOICES, null=True, blank=True)
    country = models.CharField(max_length=3, choices=COUNTRY_CHOICES, default='sen')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["site_id"]),
            models.Index(fields=["contract_number"]),
            models.Index(fields=["meter_number"]),
            models.Index(fields=["scope_status"]),
            models.Index(fields=["target_mapping_key"]),
            models.Index(fields=["invoice_payment", "grid_fee"]),
        ]

    def __str__(self):
        return f"{self.site_id} - {self.name}"


class SiteReferentielChange(models.Model):
    """Journal de la base de sites unique : chaque valeur écrite par la synchro (ancienne → nouvelle, source)."""
    lot = models.CharField(max_length=32, db_index=True, help_text="Identifiant de l'exécution.")
    site_id = models.CharField(max_length=50, db_index=True)
    champ = models.CharField(max_length=64)
    ancien = models.TextField(blank=True, default="")
    nouveau = models.TextField(blank=True, default="")
    source = models.CharField(max_length=64, blank=True, default="")
    cree_le = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-cree_le", "site_id"]

    def __str__(self):
        return f"{self.site_id}.{self.champ} : {self.ancien} → {self.nouveau}"


class GridTargetRule(models.Model):
    """
    Règles de référence client pour déterminer :
    - la cible énergie grid
    - la cible/jour
    - la redevance attendue
    à partir de la configuration + type + bande de charge
    """

    configuration = models.CharField(max_length=255, db_index=True)
    site_type = models.CharField(max_length=50, null=True, blank=True, db_index=True)   # INDOOR / OUTDOOR
    load_band = models.CharField(max_length=100, null=True, blank=True, db_index=True)

    target_kwh = models.DecimalField(max_digits=18, decimal_places=3, null=True, blank=True)
    target_kwh_per_day = models.DecimalField(max_digits=18, decimal_places=3, null=True, blank=True)
    grid_fee_amount = models.DecimalField(max_digits=18, decimal_places=3, null=True, blank=True)

    active = models.BooleanField(default=True)
    source_sheet = models.CharField(max_length=100, null=True, blank=True)
    source_row = models.IntegerField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["configuration", "site_type", "load_band"],
                name="uniq_grid_target_rule"
            )
        ]
        indexes = [
            models.Index(fields=["configuration", "site_type", "load_band"]),
        ]

    def __str__(self):
        return f"{self.configuration} | {self.site_type} | {self.load_band}"


class Notification(models.Model):
    """
    Notification in-app générique (pas liée exclusivement au module financier/BO).
    Référence "à plat" plutôt qu'une GenericForeignKey — un seul producteur pour l'instant,
    à revisiter si un deuxième module génère des notifications.
    """

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notifications"
    )
    verb    = models.CharField(max_length=50)
    message = models.CharField(max_length=500)

    related_app   = models.CharField(max_length=50, blank=True)
    related_model = models.CharField(max_length=50, blank=True)
    related_id    = models.IntegerField(null=True, blank=True)
    site_id_ref   = models.CharField(max_length=50, blank=True)
    year          = models.IntegerField(null=True, blank=True)
    month         = models.IntegerField(null=True, blank=True)

    is_read    = models.BooleanField(default=False, db_index=True)
    email_sent = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["recipient", "is_read", "-created_at"])]
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.verb} → {self.recipient} ({'lu' if self.is_read else 'non lu'})"
from pathlib import Path
import json
import os
from datetime import timedelta


# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
# 14/12/2026 : clé lue dans l'environnement (DJANGO_SECRET_KEY) ; la valeur historique ne reste qu'en repli,
# pour ne pas couper la prod tant que la variable n'est pas posée. Elle signe aussi les jetons de connexion (JWT).
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY") or 'django-insecure-4z%jl$rp-=z8swn1&9lhej9gd!suod(@fwga(ozd%*8lh%#7+m'

# SECURITY WARNING: don't run with debug turned on in production!
# 14/12/2026 : DEBUG désactivé par défaut (les pages d'erreur exposaient pile, SQL et configuration).
# En développement local : DJANGO_DEBUG=True.
DEBUG = os.environ.get("DJANGO_DEBUG", "False").strip().lower() == "true"

ALLOWED_HOSTS = [
    "localhost",
    "127.0.0.1",
    "192.168.1.29",
     "api-enertrack.camusatsn.com",
]

CORS_ALLOWED_ORIGINS = [
    "http://localhost:5173",
    "http://192.168.1.29",       # ← ajoute ceci
    "http://192.168.1.29:80",
    "http://192.168.1.29:8000",
    "http://192.168.1.29:8080",
    "https://api-enertrack.camusatsn.com",
    "https://egrid.camusatsn.com",
]

# (optionnel mais recommandé si tu fais des POST depuis ces origines)
CSRF_TRUSTED_ORIGINS = [
    "http://localhost:5173",
    "http://192.168.1.29",
    "http://192.168.1.29:80",
    "http://192.168.1.29:8000",
    "http://192.168.1.29:8080",
    "https://api-enertrack.camusatsn.com",
    "https://egrid.camusatsn.com",
]
# Application definition

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'core',
    'users',
    'fms',
    'target',
    'invoices',
    'energy',
    'rectifiers',  # ✅ nouveau
    'billing',    # ✅ nouveau
    'certification',
    'powerquality',  # ✅ nouveau
    'pwmreport',           # ✅ nouveau
    'corsheaders',
    'gridoutages',  # ✅ nouveau
    'dashboard',
    'estimation',
    'financial',
    'prediction',
    'ml',
    'optimization',
    "fuel_tracking",
    "bo_analysis",
    "pilotage_grid",
    "esco",   # Pilotage ESCO (MVP0, 21/12/2026) : accueil orienté décision + tickets

]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    # Réponses JSON compressées (listes, tableaux de bord, exports) : 5 à 10 fois moins de données sur le réseau.
    # L'API s'authentifie par jeton dans l'en-tête (pas de secret dans le corps) : pas d'exposition de type BREACH.
    'django.middleware.gzip.GZipMiddleware',
    # CORS avant CommonMiddleware (documentation django-cors-headers) : les réponses produites par CommonMiddleware
    # (redirections, 404) portent aussi les en-têtes CORS.
    'corsheaders.middleware.CorsMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]



ROOT_URLCONF = 'enertrack_backend.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'enertrack_backend.wsgi.application'


# Database
# https://docs.djangoproject.com/en/5.2/ref/settings/#databases

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.environ.get("POSTGRES_DB"),
        'USER': os.environ.get("POSTGRES_USER"),
        'PASSWORD': os.environ.get("POSTGRES_PASSWORD"),
        'HOST': os.environ.get("POSTGRES_HOST"),
        'PORT': os.environ.get("POSTGRES_PORT"),
        # Connexions réutilisées d'une requête à l'autre (au lieu d'en ouvrir une par requête) ; vérifiées avant
        # réutilisation pour ne jamais servir une connexion coupée par un redémarrage de Postgres.
        'CONN_MAX_AGE': int(os.environ.get("POSTGRES_CONN_MAX_AGE", "60")),
        'CONN_HEALTH_CHECKS': True,
    }
}


# Password validation
# https://docs.djangoproject.com/en/5.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/5.2/topics/i18n/

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'UTC'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/5.2/howto/static-files/

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Répertoire des fichiers uploadés (partagé entre le container web et le worker Celery
# via le volume Docker "media_data" monté sur /code/media dans les deux services).
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Default primary key field type
# https://docs.djangoproject.com/en/5.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

AUTH_USER_MODEL = 'users.CustomUser'


REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework_simplejwt.authentication.JWTAuthentication',
    ),
    # 14/12/2026 : connexion exigée par défaut (sans cela DRF ouvrait à tous les vues sans permission_classes :
    # imports energy / pq / rectifiers / pwm / grid outages, création de sites, factures…). Restent publics :
    # connexion et rafraîchissement du jeton (simplejwt), et /api/core/ping/.
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 20,
}




SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(hours=4),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=1),
    "ROTATE_REFRESH_TOKENS": False,
    "BLACKLIST_AFTER_ROTATION": False,
    "AUTH_HEADER_TYPES": ("Bearer",),
    "UPDATE_LAST_LOGIN": True,   # « utilisateurs actifs sur 30 jours » (Utilisateurs & rôles)
}


CELERY_BROKER_URL = 'redis://redis:6379/0'  # nom du service Docker
CELERY_RESULT_BACKEND = 'redis://redis:6379/0'
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'

# Recyclage des process worker — sans ça, un worker tourne indéfiniment et
# toute croissance mémoire graduelle (pandas/openpyxl sur les gros fichiers,
# connexions Snowflake, imports lourds type lightgbm/scikit-learn/shap
# chargés une fois par process) s'accumule pour de bon au lieu d'être
# purgée. Valeurs de départ prudentes — à ajuster selon la RAM réellement
# observée en prod (docker stats), pas des chiffres mesurés ici.
# Une tâche en attente ne doit jamais rester bloquée derrière des synchros longues :
#  - prefetch 1 : un processus ne « réserve » pas des tâches qu'il ne traitera qu'après la synchro en cours ;
#  - les actions déclenchées par un utilisateur (import facturation, certification) passent par une file dédiée « interactive »,
#    consommée par le worker principal ET par un worker dédié (service celery-interactive) — jamais derrière les synchros Snowflake/ENOC.
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
# Organisation des files (11/12/2026) — un worker par usage, pour qu'aucune plateforme ne bloque l'autre :
#   celery             (service celery, 4)          certification / estimation GRID (sous-tâches), autres modules ;
#   interactive        (celery + celery-interactive) actions utilisateur facturation / certification / estimation GRID ;
#   fuel               (celery-fuel, 2)             carburant lancé depuis l'écran : Suivi Conso, Configuration, recalculs ;
#   fuel_sync          (celery-fuel-sync, 3)        carburant planifié : synchros Snowflake / ENOC, nuit, imports du partage.
# Les ~1 800 sous-tâches d'une campagne de certification (une par facture) partent sur la file par défaut :
# dans « interactive », elles passaient devant les imports suivants, restés « En file d'attente… ».
# (Les noms exacts priment sur les motifs « * ».)
CELERY_TASK_ROUTES = {
    "certification.certify_single_invoice": {"queue": "celery"},
    "certification.finalize_certification_batch": {"queue": "celery"},
    # File « fuel » (11/12/2026), consommée par le seul worker celery-fuel : les tâches carburant déclenchées par l'écran ou la
    # rubrique Configuration (lectures Snowflake / ENOC longues, recalculs de bilans) ne prennent plus les places de la file
    # « interactive », réservée à la facturation et à la certification GRID (constaté le 10/12 : deux tâches carburant
    # bloquées suffisaient à occuper celery-interactive).
    "fuel_tracking.process_closing_upload": {"queue": "fuel"},             # envoi du Closing depuis la rubrique Configuration
    "fuel_tracking.recompute_after_closing_withdrawal": {"queue": "fuel"},  # retrait d'un fichier (Configuration)
    "fuel_tracking.recompute_after_guard_import": {"queue": "fuel"},       # import Loliforce / SCSS (Configuration)
    "fuel_tracking.warm_stock_initial_sources": {"queue": "fuel"},         # valeurs FMS / ENOC d'une page du Suivi Conso
    "fuel_tracking.warm_conso_cache": {"queue": "fuel"},                   # préchauffage de l'écran Suivi Conso
    "fuel_tracking.refresh_ge_info": {"queue": "fuel"},                    # fabricant / type de GE (Suivi Conso)
    "fuel_tracking.validation_conso_v12_run": {"queue": "fuel"},           # contrôle conso v1.2 lancé depuis l'écran
    "fuel_tracking.commande_cycle_calculer": {"queue": "fuel"},            # Commande Fuel calculée depuis l'écran
    # Toutes les autres tâches carburant (synchros Snowflake / ENOC planifiées, rattrapages nocturnes, bilans de la nuit, imports du
    # répertoire partagé, faits des jours manquants) : file « fuel_sync », worker celery-fuel-sync. Elles ne passent plus dans la
    # file « celery », qui reste à la certification et à l'estimation GRID (sous-tâches par facture / par site) et aux autres modules.
    "fuel_tracking.*": {"queue": "fuel_sync"},
    # GRID : lancement d'une campagne = action utilisateur (file interactive) ; sous-tâches par site et clôture sur la file « celery »
    # 14/12/2026 : la préparation d'un lot lit Snowflake jusqu'à 30 min — hors de la file « interactive »,
    # pour ne jamais retarder une certification ou un import lancés depuis l'écran.
    "estimation.launch_estimation_batch": {"queue": "celery"},
    "estimation.estimate_single_site": {"queue": "celery"},
    "estimation.finalize_estimation_batch": {"queue": "celery"},
    "billing.*": {"queue": "interactive"},
    "invoices.*": {"queue": "interactive"},            # import de factures (ancien écran) lancé par un utilisateur
    "certification.*": {"queue": "interactive"},
}
CELERY_WORKER_MAX_TASKS_PER_CHILD = 100
# 14/12/2026 — filet de sécurité : aucune tâche ne garde un processus plus de 2 h (imports, notifications,
# sous-tâches de certification… n'avaient aucune limite). Les tâches qui ont leur propre limite la gardent.
CELERY_TASK_SOFT_TIME_LIMIT = 110 * 60
CELERY_TASK_TIME_LIMIT = 120 * 60
CELERY_WORKER_MAX_MEMORY_PER_CHILD = 500_000  # Ko (≈500 Mo)

# Planification (nécessite le service "beat" — voir docker-compose.yml) :
# suivi-carburant Consommation, toutes les 5 min sur le mois en cours, pour
# rattraper rapidement les nouvelles données Snowflake/ENOC. CPH (Running
# Time/Type de GE/Énergie site télémétrie) et Stock étaient absentes d'ici
# jusqu'au 2026-08 — jamais synchronisées automatiquement en prod, d'où ces
# colonnes vides malgré Consommation/ENOC qui tournaient bien. CPH est plus
# coûteuse (télémétrie 5 min sur tous les sites) et n'a pas besoin d'une
# fraîcheur à la minute (agrégat mensuel) : toutes les 30 min suffit.
from celery.schedules import crontab  # noqa: E402

CELERY_BEAT_SCHEDULE = {
    # A8 (note Energy Desk du 22/12/2026) : batch d'estimation grid de M−1 le 2 du mois à 06:00 (Dakar = UTC),
    # surveillance horaire (alerte si échec ou non terminé sous 24 h).
    'estimation-batch-mensuel': {
        'task': 'estimation.lancer_batch_mensuel',
        'schedule': crontab(day_of_month=2, hour=6, minute=0),
    },
    'estimation-surveillance-batch': {
        'task': 'estimation.surveiller_batchs_auto',
        'schedule': crontab(minute=40),
    },
    'fuel-consommation-sync-5min': {
        'task': 'fuel_tracking.sync_fuel_consommation_current_month',
        'schedule': crontab(minute='*/5'),
    },
    'fuel-enoc-sync-5min': {
        'task': 'fuel_tracking.sync_enoc_fuel_movements_current_month',
        'schedule': crontab(minute='*/5'),
    },
    # Relevés de terrain ENOC (collection fuel_declarations, lecture seule) → registre des relevés de stock (21/12/2026)
    'fuel-enoc-releves-terrain-15min': {
        'task': 'fuel_tracking.sync_releves_terrain_enoc',
        'schedule': crontab(minute='*/15'),
    },
    # Vols, pertes et écarts de stock déclarés dans ENOC (même collection, lecture seule) → registre des mouvements (28/12/2026)
    'fuel-enoc-declarations-pertes-15min': {
        'task': 'fuel_tracking.sync_declarations_pertes_enoc',
        'schedule': crontab(minute='7-59/15'),
    },
    # Tickets ENOC arrivés ou clôturés depuis le calcul de la nuit : seuls leurs sites sont recalculés (30/12/2026)
    'fuel-reprise-tickets-enoc-15min': {
        'task': 'fuel_tracking.reprendre_tickets_enoc',
        'schedule': crontab(minute='13-59/15'),
    },
    'fuel-daily-facts-sync-hourly': {
        'task': 'fuel_tracking.sync_fuel_daily_facts_recent',
        'schedule': crontab(minute=17),
    },
    # Rattrapage nocturne J-35 (données arrivées en retard, conso mesurée) — Africa/Dakar = UTC.
    'fuel-daily-facts-resync-nightly': {
        'task': 'fuel_tracking.resync_fuel_daily_facts_nightly',
        'schedule': crontab(hour=2, minute=41),
    },
    # Lot R2 : référentiel unique des sites et des GE + liste « À corriger » (après la relecture nocturne des GE)
    # Base de sites unique GRID + Carburant (21/12/2026) : avant le référentiel GE, pour que les sites créés aient leur statut GE
    # Pilotage ESCO (MVP0, 21/12/2026) : recalcul de la marge GRID (M-1 et M) puis tickets automatiques
    'esco-pilotage-nuit': {
        'task': 'esco.pilotage_nuit',
        'schedule': crontab(hour=5, minute=20),
    },
    # Alerte mail quotidienne par responsable (23/12/2026), jours ouvrés, après les tickets de la nuit
    'esco-alertes-mail': {
        'task': 'esco.alertes_mail',
        'schedule': crontab(hour=7, minute=30, day_of_week='mon-fri'),
    },
    'core-referentiel-sites-daily': {
        'task': 'core.sync_referentiel_sites',
        'schedule': crontab(hour=6, minute=5),
    },
    'fuel-referentiel-ge-daily': {
        'task': 'fuel_tracking.referentiel_ge',
        'schedule': crontab(hour=6, minute=23),
    },
    'fuel-cph-health-daily': {
        'task': 'fuel_tracking.check_cph_health_daily',
        'schedule': crontab(hour=6, minute=53),
    },
    # Bilans de stock des 2 derniers mois complets : recalculés chaque nuit (nouvelles données Closing / gardiens / ENOC prises en compte seules).
    # Certification : campagne « RUNNING » sans activité depuis 45 min (tâche perdue au redémarrage d'un worker) → reprise auto.
    'certification-watchdog-10min': {
        'task': 'certification.watchdog_stalled_batches',
        'schedule': crontab(minute='*/10'),
    },
    # Fraîcheur des synchronisations : une synchro qui ne réussit plus dans son délai est signalée dans les logs (ERROR).
    'core-sync-freshness-hourly': {
        'task': 'core.check_sync_freshness',
        'schedule': crontab(minute=29),
    },
    # 14/12/2026 : imports de facturation restés « En cours » après l'arrêt d'un worker → Échec (réimportables).
    'billing-import-watchdog-10min': {
        'task': 'billing.watchdog_stalled_imports',
        'schedule': crontab(minute='*/10'),
    },
    'fuel-relances-periodes-ouvertes': {
        # addendum v1.2.1 § 3.4 : relance J−3, liste résiduelle J+5, alerte > 45 jours de période ouverte
        'task': 'fuel_tracking.relances_periodes_ouvertes',
        'schedule': crontab(hour=7, minute=17),
    },
    'fuel-controle-quotidien': {
        # lot 2 de l'audit du 29/12/2026 : contrôle du matin et alertes par mail, après le calcul (4 h 23, reprises comprises) et les relances
        'task': 'fuel_tracking.controle_quotidien',
        'schedule': crontab(hour=7, minute=43),
    },
    'fuel-chaine-comptable-quotidienne': {
        # addendum v1.2.1 : bilans terrain et lignes Finance provisoires du premier mois non envoyé à la Finance
        'task': 'fuel_tracking.chaine_comptable_quotidienne',
        'schedule': crontab(hour=4, minute=23),
    },
    'fuel-balances-nightly': {
        'task': 'fuel_tracking.auto_compute_stock_balances',
        'schedule': crontab(hour=3, minute=11),
    },
    'fuel-conso-cache-warm-15min': {
        # écran Suivi Conso toujours prêt : recalcul mis en cache dès qu'une donnée change (version), valeurs FMS / ENOC lues d'avance
        'task': 'fuel_tracking.warm_conso_cache',
        'schedule': crontab(minute='*/15'),
    },
    'fuel-stock-sync-5min': {
        'task': 'fuel_tracking.sync_fuel_stock_current',
        'schedule': crontab(minute='*/5'),
    },
    'financial-conso-sync-30min': {
        'task': 'financial.sync_financial_conso_auto',
        'schedule': crontab(minute='*/30'),
    },
    # Relecture de 13 mois : corrections faites sur Snowflake sur des mois anciens (deux passages, l'un peut trouver la synchro occupée)
    'financial-conso-resync-nightly': {
        'task': 'financial.sync_financial_conso_auto',
        'schedule': crontab(hour='1,4', minute=47),
        'kwargs': {'mois': 13},
    },
    # Vérifie toutes les 15 min si un nouveau fichier Stan a été déposé dans
    # data_imports/stan/ et l'importe automatiquement. Idempotent : pas de
    # ré-import si le fichier n'a pas changé et tous les mois sont couverts.
    'stan-auto-import-15min': {
        'task': 'fuel_tracking.auto_import_stan_periodic',
        'schedule': crontab(minute='*/15'),
    },
    # Registre stock : fichiers déposés dans FUEL_IMPORT_ROOT/incoming/{loliforce,scss,closing,modeles_cuves}
    # (dédoublonnage par empreinte : un fichier déjà traité n'est jamais réimporté).
    'fuel-stock-registry-incoming-15min': {
        'task': 'fuel_tracking.process_fuel_import_incoming',
        'schedule': crontab(minute='7,22,37,52'),
    },
}

# Expiration des tâches planifiées : une synchro qui n'a pas pu démarrer avant la suivante est abandonnée
# (la suivante couvre la même fenêtre — mois en cours / jours récents), au lieu de s'empiler.
# Constaté en prod le 2026-11-09 : 20 432 tâches en attente dans la file « celery », workers saturés par
# les synchros 5 min, et les ~1 900 sous-tâches d'une campagne de certification bloquées derrière (1 % pendant des heures).
_BEAT_EXPIRES_S = {
    'fuel-consommation-sync-5min': 4 * 60,
    'fuel-enoc-sync-5min': 4 * 60,
    'fuel-stock-sync-5min': 4 * 60,
    'stan-auto-import-15min': 14 * 60,
    'fuel-reprise-tickets-enoc-15min': 14 * 60,
    'fuel-stock-registry-incoming-15min': 14 * 60,
    'financial-conso-sync-30min': 28 * 60,
    'financial-conso-resync-nightly': 2 * 3600,
    'fuel-daily-facts-sync-hourly': 55 * 60,
    'fuel-daily-facts-resync-nightly': 6 * 3600,
    'fuel-balances-nightly': 6 * 3600,
    'fuel-cph-health-daily': 6 * 3600,
    'certification-watchdog-10min': 9 * 60,
    'billing-import-watchdog-10min': 9 * 60,
}
for _name, _entry in CELERY_BEAT_SCHEDULE.items():
    _entry.setdefault('options', {}).setdefault('expires', _BEAT_EXPIRES_S.get(_name, 3600))

# Cache Redis (DB 1, distincte du broker Celery en DB 0) — utilisé notamment pour
# mettre en cache les lectures vers des sources externes lentes (Mongo ENOC,
# Snowflake) afin que l'utilisateur ne ressente pas leur latence réseau.
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.redis.RedisCache',
        'LOCATION': 'redis://redis:6379/1',
    }
}

# Email — bascule sur un vrai SMTP en définissant EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
# + EMAIL_HOST/EMAIL_PORT/EMAIL_HOST_USER/EMAIL_HOST_PASSWORD/EMAIL_USE_TLS. Par défaut, les emails sont
# juste loggés en console pour ne jamais bloquer le workflow tant que le SMTP n'est pas configuré.
EMAIL_BACKEND = os.environ.get("EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "noreply@enertrack.local")

# URL du frontend, utilisée dans les emails transactionnels (compte créé/désactivé...)
FRONTEND_URL = os.environ.get("FRONTEND_URL", "https://egrid.camusatsn.com")
EMAIL_HOST = os.environ.get("EMAIL_HOST", "")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", 587))
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "true").lower() == "true"
# 14/12/2026 : eFMS (SQL Server via VPN) n'est plus utilisé — les mesures FMS (GRID_REPORT, AC_METER) sont lues
# dans Snowflake (certification/services/snowflake_efms.py). Variables EFMS_SQL_* et sidecar VPN retirés.

SNOWFLAKE_ACCOUNT   = os.environ.get("SNOWFLAKE_ACCOUNT", "")
SNOWFLAKE_USER      = os.environ.get("SNOWFLAKE_USER", "")
SNOWFLAKE_PASSWORD  = os.environ.get("SNOWFLAKE_PASSWORD", "")
_sf_key_path        = os.environ.get("SNOWFLAKE_PRIVATE_KEY_PATH", "")
SNOWFLAKE_PRIVATE_KEY_PATH = str(BASE_DIR / _sf_key_path) if _sf_key_path else ""
SNOWFLAKE_PRIVATE_KEY_PASSPHRASE = os.environ.get("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", "")
SNOWFLAKE_WAREHOUSE = os.environ.get("SNOWFLAKE_WAREHOUSE", "")
SNOWFLAKE_ROLE      = os.environ.get("SNOWFLAKE_ROLE", "")
# Délais de connexion : sans eux, une connexion Snowflake bloquée garde un processus Celery indéfiniment (file saturée, imports « en attente »).
SNOWFLAKE_LOGIN_TIMEOUT = int(os.environ.get("SNOWFLAKE_LOGIN_TIMEOUT", "60"))
SNOWFLAKE_NETWORK_TIMEOUT = int(os.environ.get("SNOWFLAKE_NETWORK_TIMEOUT", "600"))
SNOWFLAKE_DATABASE  = os.environ.get("SNOWFLAKE_DATABASE", "DB_GFMS_ANALYTICS_PROD")
SNOWFLAKE_SCHEMA    = os.environ.get("SNOWFLAKE_SCHEMA", "GOLD")

ENOC_BASE_URL = os.getenv("ENOC_BASE_URL", "").rstrip("/")

# Répertoire contenant la liste des sites GRID/ESCO.
# Par défaut : data_imports/grid_sites/ (monté via le volume Docker →
#   déposer le fichier xlsx/csv là pour le voir en local sans config).
# En production : surcharger via GRID_SITES_LIST_DIR=/mnt/ESCO/Energie Desk/GRID/Listes Sites
GRID_SITES_LIST_DIR = os.environ.get(
    "GRID_SITES_LIST_DIR",
    str(BASE_DIR / "data_imports" / "grid_sites"),
)
ENOC_INTEGRATION_CLIENT_ID = os.getenv("ENOC_INTEGRATION_CLIENT_ID", "enertrack")
ENOC_INTEGRATION_SHARED_SECRET = os.getenv("ENOC_INTEGRATION_SHARED_SECRET", "")

ENOC_MONGO_HOST     = os.getenv("ENOC_MONGO_HOST", "")
ENOC_MONGO_PORT     = int(os.getenv("ENOC_MONGO_PORT", "27017"))
ENOC_MONGO_USERNAME = os.getenv("ENOC_MONGO_USERNAME", "")
ENOC_MONGO_PASSWORD = os.getenv("ENOC_MONGO_PASSWORD", "")
ENOC_MONGO_DB_NAME  = os.getenv("ENOC_MONGO_DB_NAME", "")
# Ponction ENOC (règle validée) : statuts comptabilisables et seuil d'alerte Fuel Manager
# écart de contrôle > max(FUEL_PONCTION_GAP_MIN_L ; FUEL_PONCTION_GAP_PCT % de la quantité approuvée)
# Mapping figé des statuts ENOC (fuel_tracking/services/enoc_canonical.py::map_status, docs/fuel_stock_registry.md) :
#   validated (ENOC actuel) → VALIDEE_EXECUTABLE ; done (ENOC actuel, validation tracée) → VALIDEE_EXECUTEE ;
#   tout statut de l'ancien connecteur REST → HISTORIQUE_NON_VERIFIABLE ; rejected → REJETEE ; absent / inconnu → STATUT_NON_VERIFIABLE.
FUEL_ENOC_VALIDATED_STATUSES = [x.strip() for x in os.getenv("FUEL_ENOC_VALIDATED_STATUSES", "validated,validee,validée").split(",") if x.strip()]
FUEL_ENOC_DONE_IS_EXECUTED = os.getenv("FUEL_ENOC_DONE_IS_EXECUTED", "true").strip().lower() not in ("0", "false", "non", "no")
FUEL_ENOC_DONE_REQUIRES_VALIDATION = os.getenv("FUEL_ENOC_DONE_REQUIRES_VALIDATION", "true").strip().lower() not in ("0", "false", "non", "no")
FUEL_PONCTION_GAP_MIN_L = float(os.getenv("FUEL_PONCTION_GAP_MIN_L", "20"))
FUEL_PONCTION_GAP_PCT = float(os.getenv("FUEL_PONCTION_GAP_PCT", "10"))
# Lien vers une demande ENOC dans l'interface ENOC (optionnel), ex. https://enoc.example/fuel/requests/{reference}
ENOC_REQUEST_URL_TEMPLATE = os.getenv("ENOC_REQUEST_URL_TEMPLATE", "")

# Registre stock carburant (Suivis Stock) — répertoire partagé monté (voir docker-compose.yml) :
#   incoming/{loliforce,scss,closing,modeles_cuves}, processing, accepted, rejected, archive.
FUEL_IMPORT_ROOT = os.getenv("FUEL_IMPORT_ROOT", "/mnt/Suivi_carburant_prod")
# Tolérance de dépassement de capacité cuve (en %) avant de déclarer un volume invalide.
FUEL_CAPACITY_TOLERANCE_PCT = float(os.getenv("FUEL_CAPACITY_TOLERANCE_PCT", "5"))
# Priorité des sources entre relevés validés du même jour (stock retenu). Snowflake n'est jamais retenu.
FUEL_STOCK_SOURCE_PRIORITY = tuple(
    x.strip() for x in os.getenv("FUEL_STOCK_SOURCE_PRIORITY", "TERRAIN_PREUVE,LOLIFORCE,SCSS,ENOC").split(",") if x.strip()
)
# Conflit Loliforce / SCSS : prestataire prioritaire (LOLIFORCE ou SCSS) ; vide = exception (les deux à traiter).
FUEL_GUARD_CONFLICT_PRIORITY = os.getenv("FUEL_GUARD_CONFLICT_PRIORITY", "")
ENOC_INTEGRATION_TIMEOUT = int(os.getenv("ENOC_INTEGRATION_TIMEOUT", "30"))

FUEL_TRACKING_SITE_MODEL = "core.Site"

# Suivi Carburant / CPH (fuel_tracking/services/cph_engine.py)
FUEL_CPH_COUNTRIES = [c.strip() for c in os.environ.get("FUEL_CPH_COUNTRIES", "Senegal").split(",") if c.strip()]
# Tant que les livraisons ENOC réelles ne sont pas raccordées, tout rapprochement
# reste « LIVRAISONS_ENOC_A_CONTROLER » (instruction §7). Ne passer à 1 qu'après raccordement.
FUEL_ENOC_DELIVERIES_CONNECTED = os.environ.get("FUEL_ENOC_DELIVERIES_CONNECTED", "0") == "1"
# Unités Snowflake à confirmer par `manage.py diagnose_cph_sources` (P_DC en W → kW, rendement en % → ratio).
FUEL_CPH_P_DC_TO_KW_DIVISOR = os.environ.get("FUEL_CPH_P_DC_TO_KW_DIVISOR", "1000")
FUEL_CPH_EFFICIENCY_TO_RATIO_DIVISOR = os.environ.get("FUEL_CPH_EFFICIENCY_TO_RATIO_DIVISOR", "100")
# AC_METER.ACT_ACTIVE_POWER_AVG en W → kW (à confirmer : diagnose_cph_site signale une unité suspecte).
FUEL_CPH_AC_POWER_TO_KW_DIVISOR = os.environ.get("FUEL_CPH_AC_POWER_TO_KW_DIVISOR", "1000")
# Correspondance plaque → courbe : écart relatif max entre kVA inventaire et kVA de la courbe.
FUEL_CPH_MATCH_POWER_TOLERANCE = os.environ.get("FUEL_CPH_MATCH_POWER_TOLERANCE", "0.15")
# Puissance active nominale GE = kVA × facteur (charge GE et plafond 1,05 × kVA × facteur).
FUEL_CPH_NOMINAL_POWER_FACTOR = os.environ.get("FUEL_CPH_NOMINAL_POWER_FACTOR", "0.8")
# Plage de plausibilité de la consommation spécifique GE (L/kWh) : hors plage = alerte (non bloquant).
FUEL_CPH_SFC_MIN_L_KWH = os.environ.get("FUEL_CPH_SFC_MIN_L_KWH", "0.20")
FUEL_CPH_SFC_MAX_L_KWH = os.environ.get("FUEL_CPH_SFC_MAX_L_KWH", "0.50")

# Surveillance CPH : données périmées au-delà de N jours, couverture minimale, part max d'alertes L/kWh.
FUEL_CPH_STALE_AFTER_DAYS = os.environ.get("FUEL_CPH_STALE_AFTER_DAYS", "3")
FUEL_CPH_MIN_COVERAGE = os.environ.get("FUEL_CPH_MIN_COVERAGE", "0.5")
FUEL_CPH_MAX_SFC_ALERT_SHARE = os.environ.get("FUEL_CPH_MAX_SFC_ALERT_SHARE", "0.2")


# ── Bilan stock MVP (fuel_tracking/services/stock_period_balance.py) ─────────────────────────────────────────
# Fraîcheur : relevé à 0-3 j de la borne = exploitable ; 4-14 j = estimation avec réserve ; > 14 j = non calculable.
FUEL_BALANCE_FRESH_STOCK_DAYS = int(os.getenv("FUEL_BALANCE_FRESH_STOCK_DAYS", "3"))
FUEL_BALANCE_RESERVE_STOCK_DAYS = int(os.getenv("FUEL_BALANCE_RESERVE_STOCK_DAYS", "14"))
# Score de confiance 0-100 : ≥ READY (sans réserve) = prêt à certifier ; ≥ RESERVE = estimation avec réserve ; sinon non calculable.
FUEL_BALANCE_SCORE_READY = int(os.getenv("FUEL_BALANCE_SCORE_READY", "80"))
FUEL_BALANCE_SCORE_RESERVE = int(os.getenv("FUEL_BALANCE_SCORE_RESERVE", "50"))
# Barème (points) : stock_initial, stock_final, litre_direct_ou_cuve_validee, mouvements_complets, stock_recent, sans_alerte_majeure
FUEL_BALANCE_SCORE_WEIGHTS = json.loads(os.getenv("FUEL_BALANCE_SCORE_WEIGHTS", "{}") or "{}")
# Score minimal de compatibilité (0-100) pour estimer des litres avec une cuve PROPOSÉE (jamais validée automatiquement).
FUEL_PROPOSED_TANK_MIN_SCORE = int(os.getenv("FUEL_PROPOSED_TANK_MIN_SCORE", "70"))
# Décision Steve : une cuve VALIDÉE mais SANS plaque (dimensions cohérentes) peut-elle produire une estimation ? Désactivé par défaut.
# Si activé : résultat UNIQUEMENT « estimation avec réserve », jamais certifiable automatiquement.
# Closing mensuel et ENOC : une livraison présente au Closing et absente d'ENOC COMPLÈTE le calcul (estimation avec réserve, alerte
# LIVRAISON_CLOSING_ABSENTE_ENOC). Si les deux divergent : conflit tracé (CONFLIT_ENOC_CLOSING), jamais d'écrasement silencieux ;
# au-delà de FUEL_CLOSING_CONFLICT_REVIEW_L litres d'écart, le bilan est « à contrôler » (non calculable).
FUEL_CLOSING_CONFLICT_REVIEW_L = float(os.getenv("FUEL_CLOSING_CONFLICT_REVIEW_L", "300"))
# Périodes (mois AAAA-MM, séparés par des virgules) dont le Closing est VALIDÉ : sur ces périodes seulement, en cas de conflit, les totaux du
# Closing remplacent ceux d'ENOC (ENOC reste affiché). Jamais une règle globale applicable à tous les mois. Exemple : "2026-08".
# Décision métier 17/11/2026 (MVP) : septembre et octobre 2026 — la saisie ENOC d'octobre est incomplète (22 160 L intégrés contre
# 134 605 L livrés au fichier de clôture), les totaux du fichier de clôture (Closing / Output App Fuel) font foi ; ENOC seul ensuite.
# Décision du 18/11/2026 : plus aucune période où les totaux du fichier remplacent ENOC (mouvements ENOC seuls).
FUEL_CLOSING_AUTHORITATIVE_PERIODS = [x.strip() for x in os.getenv("FUEL_CLOSING_AUTHORITATIVE_PERIODS", "").split(",") if x.strip()]
# Cuves à traiter en premier (décision métier), séparées par des virgules.
FUEL_PRIORITY_TANK_SITES = [x.strip() for x in os.getenv("FUEL_PRIORITY_TANK_SITES", "KLD_2035,KLD_2049,KLD_1259,KLD_1775,BKL_0516").split(",") if x.strip()]
# Cuve VALIDÉE sans plaque, dimensions cohérentes : estimation autorisée UNIQUEMENT « avec réserve » (jamais certifiable automatiquement).
ALLOW_GEOMETRIC_TANK_ESTIMATION_WITH_RESERVE = os.getenv("ALLOW_GEOMETRIC_TANK_ESTIMATION_WITH_RESERVE", "0").lower() in ("1", "true", "yes", "on")
# Données préparées pour la future recommandation de commande (indicatif, aucune commande automatique).
FUEL_ORDER_HORIZON_DAYS = int(os.getenv("FUEL_ORDER_HORIZON_DAYS", "30"))

# ── Règles MVP Suivi Carburant (cahier des charges Consommation & Stock, 16/11/2026) ─────────────────────────
# Aucune validation manuelle ne bloque le calcul : statuts ENOC en attente / « done » sans trace de validation / opérations
# sans demande comptés (seuls rejeté et historique non vérifiable restent exclus) ; relevés non validés utilisables (sauf rejetés).
FUEL_MVP_IGNORE_VALIDATION = os.getenv("FUEL_MVP_IGNORE_VALIDATION", "true").strip().lower() not in ("0", "false", "non", "no")
# Stock initial : avant cette date, fichier de clôture (Closing) = historique ; à partir de cette date, stock final du bilan
# précédent calculé par l'application (repli : dernier Closing connu, avec réserve).
FUEL_APP_STOCK_START = os.getenv("FUEL_APP_STOCK_START", "2026-11-01")
# Mois du Closing dont la feuille « GENSET DB » donne la Puissance PRP par type de GE (Suivi Conso)
FUEL_GENSET_DB_MONTH = os.getenv("FUEL_GENSET_DB_MONTH", "2026-09")
# Stock final : relevé le plus récent parmi ces sources (ordre = priorité à date égale). ENOC = niveaux avant / après ravitaillement.
# ENOC_TERRAIN / ENOC_GARDIENNAGE : à ajouter dès que leurs collections Mongo sont raccordées.
FUEL_FINAL_STOCK_SOURCES = [x.strip() for x in os.getenv("FUEL_FINAL_STOCK_SOURCES", "ENOC_TERRAIN,ENOC_GARDIENNAGE,ENOC").split(",") if x.strip()]
# Stock final (à partir de FUEL_APP_STOCK_START) : relevé ENOC accepté jusqu'à N jours APRÈS la fin de période, avec réserve (08/12/2026)
FUEL_FINAL_STOCK_POST_DAYS = int(os.getenv("FUEL_FINAL_STOCK_POST_DAYS", "5"))
# R-08 (tableau Suivi Carburant) : fenêtre du relevé de fin, en jours autour du dernier jour du mois (« avant,après »).
# Porté de J+1 à J+5 le 14/12/2026 (décision de l'utilisateur) : relevés faits début du mois suivant, comme le moteur de bilan
# (FUEL_FINAL_STOCK_POST_DAYS) ; la simulation de novembre donne +20 sites et un ratio variation / théorie plus proche de 1.
FUEL_PARAM_END_WINDOW = tuple(int(x) for x in os.getenv("FUEL_PARAM_END_WINDOW", "-15,5").split(","))
# Relevés Loliforce / SCSS saisis en cm (cuve seulement proposée) : litres estimés « avec réserve » admis comme stock (14/12/2026).
# Fuel Sensor retenu pour le stock FINAL des mois sans fichier de clôture : « CALCUL » (défaut) = fiabilité calculée
# ≥ FUEL_FMS_SEUIL_AUTO_PCT (règle du 10/12/2026, confirmée par l'utilisateur le 14/12/2026 : le fichier « Fiabilité capteurs » du
# 02/12 ne déclare aucun Fuel Sensor « Oui ») ; « FICHIER » = statut déclaré « Oui » du dernier fichier « Fiabilité capteurs ».
FUEL_FMS_FINAL_REGLE = os.getenv("FUEL_FMS_FINAL_REGLE", "CALCUL")
# Options de la simulation du 14/12/2026 (décision de l'utilisateur du 15/12/2026, à confirmer par le Fuel Manager) :
#   A : DÉSACTIVÉE — une ponction est comptée dès sa validation (règle conservée) ; à 1 : seulement une fois faite (« done ») ;
#   B : ACTIVÉE (désactivable à 0) — relevé estimé (cm converti avec réserve) écarté s'il rend la variation négative au-delà de FUEL_ESTIME_TOLERANCE_L.
FUEL_PONCTION_FAITES_SEULEMENT = os.getenv("FUEL_PONCTION_FAITES_SEULEMENT", "0").lower() in ("1", "true", "yes", "on")
FUEL_ESTIME_INCOHERENT_ECARTE = os.getenv("FUEL_ESTIME_INCOHERENT_ECARTE", "1").lower() in ("1", "true", "yes", "on")
FUEL_ESTIME_TOLERANCE_L = float(os.getenv("FUEL_ESTIME_TOLERANCE_L", "50"))
# Prix du litre [FCFA] de Suivis Stock (projection) : valeur du classeur « Projection Stock & Sites a risque v5 » (636), à confirmer
# par le Fuel Manager ; vide = valeur du stock et coût des commandes affichés « n.d. ».
FUEL_PRIX_LITRE_FCFA = os.getenv("FUEL_PRIX_LITRE_FCFA", "636")
# Clôture carburant (vue Direction) : destinataires du mail « Envoyer à la Finance », séparés par des virgules (réglé par l'IT dans .env).
# Gel de l'envoi Finance (addendum v1.2.1 § 15.2 E1, décision du 23/12/2026) : la clôture du mois N est envoyée APRÈS
# J + FUEL_GEL_FINANCE_JOURS (J = dernier jour du mois), pour que les relevés de J+1 à J+5 puissent fermer les bilans.
FUEL_GEL_FINANCE_JOURS = int(os.getenv("FUEL_GEL_FINANCE_JOURS", "5"))
FUEL_FINANCE_DESTINATAIRES = [a.strip() for a in os.getenv("FUEL_FINANCE_DESTINATAIRES", "").split(",") if a.strip()]
# Relances des périodes ouvertes (addendum v1.2.1 § 3.4). Vide = Fuel Managers et Energy Desk locaux actifs (e-mail du compte).
FUEL_RELANCE_DESTINATAIRES = [a.strip() for a in os.getenv("FUEL_RELANCE_DESTINATAIRES", "").split(",") if a.strip()]
# Alertes du contrôle quotidien Fuel (lot 2, 29/12/2026) : pannes techniques aux adresses de l'IT ci-dessous ; données manquantes et blocages
# de la clôture aux comptes Energy Desk local et Fuel Manager. « 0 » arrête les mails ; le contrôle et l'écran « État du Fuel » restent.
FUEL_ALERTES_IT_DESTINATAIRES = [a.strip() for a in os.getenv("FUEL_ALERTES_IT_DESTINATAIRES", "").split(",") if a.strip()]
FUEL_ALERTES_MAIL_ACTIF = os.getenv("FUEL_ALERTES_MAIL_ACTIF", "1").strip().lower() in ("1", "true", "yes", "on", "oui")
# Pilotage ESCO : mail quotidien des tickets à chaque compte qui a un rôle ESCO ; « 0 » dans .env l'arrête sans toucher aux rôles
ESCO_ALERTES_MAIL_ACTIF = os.getenv("ESCO_ALERTES_MAIL_ACTIF", "1").strip().lower() in ("1", "true", "yes", "on", "oui")
# A8 : destinataires du rapport et des alertes du batch d'estimation grid (en plus des rôles ESCO NRJ Desk / Grid Manager)
GRID_ESTIMATION_DESTINATAIRES = [a.strip() for a in os.getenv("GRID_ESTIMATION_DESTINATAIRES", "").split(",") if a.strip()]
FUEL_GUARD_CM_ESTIME = os.getenv("FUEL_GUARD_CM_ESTIME", "1").lower() in ("1", "true", "yes", "on")
# Relevés de terrain ENOC (Fuel & GE › Relevé de terrain, codes REL-…, collection fuel_declarations), décision de l'utilisateur du
# 21/12/2026 : première source du stock final des mois sans fichier de clôture, relevé le plus proche à ± FUEL_TERRAIN_ENOC_FENETRE_J
# jours de la fin du mois ; cm seuls → barème de la cuve avec réserve ; 0 L gardé. 0 = règle précédente (comparer_releves_terrain_enoc).
# Base de sites unique : la tâche de nuit n'écrit dans Gestion des sites que si activée (après relecture d'un essai à blanc).
REFERENTIEL_SITES_SYNC_AUTO = os.getenv("REFERENTIEL_SITES_SYNC_AUTO", "0").lower() in ("1", "true", "yes", "on")
FUEL_TERRAIN_ENOC_PRIORITE = os.getenv("FUEL_TERRAIN_ENOC_PRIORITE", "1").lower() in ("1", "true", "yes", "on")
FUEL_TERRAIN_ENOC_FENETRE_J = int(os.getenv("FUEL_TERRAIN_ENOC_FENETRE_J", "3"))
# Vols (VOL-…) et pertes / écarts de stock (PER-…) déclarés dans ENOC, demande de l'utilisateur du 28/12/2026 : copiés et montrés
# dans tous les cas, et déduits de la variation de stock (ACTIVÉ le 28/12/2026 : décision du Fuel Manager). 0 = montrés seulement
# (avant / après : comparer_declarations_pertes_enoc). Règles : services/declarations_pertes_enoc.
FUEL_ENOC_DECLARATIONS_PERTES = os.getenv("FUEL_ENOC_DECLARATIONS_PERTES", "1").lower() in ("1", "true", "yes", "on")
# Propositions du Fuel Manager du 15/12/2026 (DÉSACTIVÉES, mesurées par simuler_variation_stock E8 à E10 avant décision) :
#   C : hauteur en cm des tickets de refueling convertie avec la cuve quand les litres sont inutilisables ou = quantité livrée ;
#   D : relevé ENOC du jour = le plus récent qui donne une valeur utilisable (gardiennage, gardien, refueling).
FUEL_ENOC_CM_CONVERTI = os.getenv("FUEL_ENOC_CM_CONVERTI", "0").lower() in ("1", "true", "yes", "on")
FUEL_ENOC_PLUS_RECENT_VALABLE = os.getenv("FUEL_ENOC_PLUS_RECENT_VALABLE", "0").lower() in ("1", "true", "yes", "on")
# Règles validées par le Fuel Manager le 15/12/2026 (DÉSACTIVÉES jusqu'à décision d'activation, mesurées par simuler_variation_stock
# E11 à E13) :
#   P1 : ticket clôturé sans niveau après utilisable (absent, 0 L, = quantité livrée) mais niveau avant utilisable → stock après
#        ravitaillement = niveau avant + quantité livrée, estimé avec réserve ;
#   P3 : hauteur en cm des tickets convertie avec la cuve (comme C), volume géométrique accepté si plaque inconnue ou écart
#        plaque / géométrie ≤ FUEL_ENOC_CM_ECART_PLAQUE_MAX (15 %).
FUEL_ENOC_AVANT_PLUS_LIVRE = os.getenv("FUEL_ENOC_AVANT_PLUS_LIVRE", "0").lower() in ("1", "true", "yes", "on")
FUEL_ENOC_CM_GEOMETRIQUE = os.getenv("FUEL_ENOC_CM_GEOMETRIQUE", "0").lower() in ("1", "true", "yes", "on")
FUEL_ENOC_CM_ECART_PLAQUE_MAX = float(os.getenv("FUEL_ENOC_CM_ECART_PLAQUE_MAX", "0.15"))
# Option F (proposée le 15/12/2026, DÉSACTIVÉE, simulée en E14) : stock du Fuel Sensor écarté quand il rend la variation négative
# au-delà de FUEL_ESTIME_TOLERANCE_L (même règle que l'option B pour les relevés estimés).
FUEL_FMS_INCOHERENT_ECARTE = os.getenv("FUEL_FMS_INCOHERENT_ECARTE", "0").lower() in ("1", "true", "yes", "on")
# 16/12/2026 : à partir de FUEL_APP_STOCK_START, un ticket Carte Total / Camion validé mais jamais clôturé dans ENOC = livraison de la
# quantité approuvée, à sa date de validation (même principe que l'extraction ENOC). 0 = désactivé.
FUEL_ENOC_VALIDEES_COMPTEES = os.getenv("FUEL_ENOC_VALIDEES_COMPTEES", "1").lower() in ("1", "true", "yes", "on")
# 16/12/2026 — méthode du Fuel Manager (fichier « Export ENOC v16122026 v2 », onglet TCD) pour le stock de fin ENOC des mois sans
# fichier de clôture : dernier jour de ticket ENOC (date de création) dans FUEL_PARAM_END_WINDOW, tous statuts et types ; niveau après,
# s'il vaut 0 : niveau avant + quantité approuvée (tickets du jour additionnés). 0 = ancienne règle (relevé le plus proche, 05/12).
# 16/12/2026 — statut de fiabilité Fuel Sensor (3 contrôles cuve : capacité, livraisons ENOC, jauge manuelle) : statuts qui laissent
# retenir le Fuel Sensor pour le stock des mois sans fichier de clôture. Vide = contrôle désactivé.
FUEL_FMS_CERTIFICATION_STATUTS = os.getenv("FUEL_FMS_CERTIFICATION_STATUTS", "CERTIFIE,PROBABLE,SANS_PREUVE")
# Sites facturés SANS GE qui reçoivent du carburant (Pure Solar boostés, manque secteur…) affichés au Suivi Carburant ;
# sans cuve : variation = carburant reçu, conso théorique non disponible (décision du user du 17/12/2026). 0 = désactivé.
FUEL_SITES_BOOSTES = os.getenv("FUEL_SITES_BOOSTES", "1").strip().lower() not in ("0", "false", "non", "no", "")
# Point 3 (17/12/2026) : sites dont la variation de stock est n.d. mais avec preuve de conso → conso estimée (théorique, sinon
# Fuel Sensor) et stock estimé, affichés à part (jamais une variation ni un relevé). 0 = désactivé.
FUEL_CONSO_ESTIMEE_SANS_VARIATION = os.getenv("FUEL_CONSO_ESTIMEE_SANS_VARIATION", "1").strip().lower() not in ("0", "false", "non", "no", "")
# Jours sans relevé réel : ambre puis rouge (tableau « Sites à traiter », note de l'Energy Desk du 31/12/2026, seuils à confirmer)
FUEL_URGENCE_AMBRE_J = int(os.getenv("FUEL_URGENCE_AMBRE_J", "31"))
FUEL_URGENCE_ROUGE_J = int(os.getenv("FUEL_URGENCE_ROUGE_J", "46"))
FUEL_ENOC_METHODE_FM = os.getenv("FUEL_ENOC_METHODE_FM", "1").lower() in ("1", "true", "yes", "on")
# Option (à valider après simulation, 16/12/2026) : ticket validé non clôturé écarté s'il y a une livraison clôturée (intégrée) sur
# le même site à ±N jours de sa validation (probable doublon de la même opération). 0 = désactivée.
FUEL_ENOC_VALIDEES_AGE_MAX_J = int(os.getenv("FUEL_ENOC_VALIDEES_AGE_MAX_J", "15"))   # P1-5 (28/12/2026) : âge maximal, au gel, d'un ticket validé non clôturé
# E7 (28/12/2026) : ordre des sources d'un relevé le même jour (codes RELEVE_ENOC, GARDIENNAGE, REFUELING)
FUEL_ORDRE_SOURCES = os.getenv("FUEL_ORDRE_SOURCES", "RELEVE_ENOC,GARDIENNAGE,REFUELING")
FUEL_ENOC_VALIDEES_DOUBLON_JOURS = int(os.getenv("FUEL_ENOC_VALIDEES_DOUBLON_JOURS", "0"))
# Relevé de clôture (Closing / Output App Fuel) daté jusqu'à N jours APRÈS le début ou la fin de période : utilisé avec réserve
# (la campagne terrain d'octobre 2026 a relevé des stocks jusqu'au 05/11). 0 = jamais (règle stricte). À confirmer métier.
FUEL_BALANCE_CLOSING_POST_BOUNDARY_DAYS = int(os.getenv("FUEL_BALANCE_CLOSING_POST_BOUNDARY_DAYS", "6"))
# Variation négative d'au plus N litres = écart d'arrondi des stocks fichier → 0 L (pas CONSO_NEGATIVE).
FUEL_BALANCE_NEGATIVE_TOLERANCE_L = float(os.getenv("FUEL_BALANCE_NEGATIVE_TOLERANCE_L", "1"))
# Mois de RÉFÉRENCE (optionnel) : le bilan affiche TELLE QUELLE la ligne du fichier Closing. Décision du 18/11/2026 : aucun mois de
# référence — septembre et octobre sont CALCULÉS par le programme (stocks des fichiers, mouvements ENOC). Ex. pour réactiver : "2026-09".
FUEL_CLOSING_REFERENCE_PERIODS = [m.strip() for m in os.getenv("FUEL_CLOSING_REFERENCE_PERIODS", "").split(",") if m.strip()]
# Mouvements issus des fichiers (Closing, terrain, gardiennage) : désactivés, seuls les mouvements ENOC sont comptés.
FUEL_BALANCE_FILE_MOVEMENTS = os.getenv("FUEL_BALANCE_FILE_MOVEMENTS", "false").strip().lower() in ("1", "true", "yes", "on")
# Rapprochement Closing / ENOC : actif uniquement quand les deux stocks viennent d'un fichier de clôture (périodes historiques : septembre,
# octobre 2026) ; sur les périodes de FUEL_CLOSING_AUTHORITATIVE_PERIODS, les totaux du fichier remplacent ENOC. À partir de novembre les
# stocks viennent de l'application et d'ENOC : aucun rapprochement, mouvements ENOC seuls.
# Décision du 18/11/2026 : les fichiers de clôture ne fournissent QUE les stocks initial et final ; tous les mouvements (livraisons,
# rajouts, retraits, vols, vidanges) viennent d'ENOC et le programme fait le calcul. Rapprochement désactivé par défaut (la conso du
# fichier reste affichée comme contrôle).
FUEL_BALANCE_CLOSING_CROSSCHECK = os.getenv("FUEL_BALANCE_CLOSING_CROSSCHECK", "false").strip().lower() in ("1", "true", "yes", "on")

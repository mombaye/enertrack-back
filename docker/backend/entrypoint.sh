#!/bin/sh
set -e

# Si une commande est passée (ex. celery worker, celery beat), on attend juste
# PostgreSQL puis on l'exécute directement — migrations et collectstatic ne sont
# faits que par le service web (un seul lanceur pour éviter les conflits).
if [ -n "$1" ]; then
    echo "Attente de PostgreSQL (service worker)..."
    until python -c "
import psycopg2, os, sys
try:
    psycopg2.connect(
        dbname=os.environ['POSTGRES_DB'],
        user=os.environ['POSTGRES_USER'],
        password=os.environ['POSTGRES_PASSWORD'],
        host=os.environ['POSTGRES_HOST'],
        port=os.environ.get('POSTGRES_PORT', '5432'),
    )
    sys.exit(0)
except Exception:
    sys.exit(1)
"; do
        echo "  PostgreSQL non prêt, attente 2s..."
        sleep 2
    done
    exec "$@"
fi

# ── Service web uniquement ────────────────────────────────────────────────────

echo "Attente de PostgreSQL..."
until python -c "
import psycopg2, os, sys
try:
    psycopg2.connect(
        dbname=os.environ['POSTGRES_DB'],
        user=os.environ['POSTGRES_USER'],
        password=os.environ['POSTGRES_PASSWORD'],
        host=os.environ['POSTGRES_HOST'],
        port=os.environ.get('POSTGRES_PORT', '5432'),
    )
    sys.exit(0)
except Exception:
    sys.exit(1)
"; do
    echo "  PostgreSQL non prêt, attente 2s..."
    sleep 2
done
echo "PostgreSQL prêt."

echo "Application des migrations..."
python manage.py migrate --no-input

echo "Collecte des fichiers statiques..."
python manage.py collectstatic --no-input

echo "Import auto fichier Stan (data_imports/stan/)..."
# 14/12/2026 : un fichier Stan en erreur ne bloque plus le démarrage de l'API (set -e → redémarrage en boucle) ;
# la tâche planifiée stan-auto-import-15min reprend l'import.
python manage.py auto_import_stan || echo "  Import Stan en échec — repris par la tâche planifiée."

echo "Synchronisation carburant initiale en arrière-plan (3 derniers mois)..."
python manage.py sync_recent_months --months 3 &

echo "Tâches post-déploiement en arrière-plan (tables Pilotage Grid, bilans obsolètes)..."
python manage.py fuel_post_deploy &

echo "Démarrage de Gunicorn..."
# 14/12/2026 : 3 processus × 4 fils (gthread) — les lectures lentes (Snowflake, ENOC, gros exports) n'occupent plus
# chacune un processus entier : 12 requêtes simultanées au lieu de 3 avant que l'API (connexion comprise) ne se fige.
exec gunicorn enertrack_backend.wsgi:application \
    --bind 0.0.0.0:8000 \
    --workers 3 \
    --worker-class gthread \
    --threads 4 \
    --timeout 180

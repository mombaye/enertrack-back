"""
Calcule une campagne de certification au PREMIER PLAN, dans ce processus (pas de fork Celery) :
  --action lancer    : création des résultats puis calcul (comme le bouton de lancement) ;
  --action reprendre : calcul des seules factures encore « En attente » (défaut ; rien n'est supprimé).

    docker compose exec web python manage.py certification_calculer 72
Utilisée aussi par les tâches Celery de certification (sous-processus), voir certification.tasks._run_in_subprocess.
"""
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Calcule une campagne de certification dans ce processus (lancer / reprendre)."

    def add_arguments(self, parser):
        parser.add_argument("batch_id", type=int)
        parser.add_argument("--action", choices=("lancer", "reprendre"), default="reprendre")

    def handle(self, *args, batch_id, action, **opts):
        from certification.models import CertificationBatch as B
        from certification.tasks import launch_certification_batch_direct, resume_certification_batch_direct

        out = launch_certification_batch_direct(batch_id) if action == "lancer" else resume_certification_batch_direct(batch_id)
        b = B.objects.filter(pk=batch_id).first()
        self.stdout.write(f"Campagne #{batch_id} : {b.status if b else 'supprimée'} — {out}")

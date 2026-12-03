"""
Détail d'un ticket ENOC tel que copié dans eGrid (LECTURE SEULE) : niveaux avant / après en LITRES et en CM, quantités, statut,
et le chemin du champ ENOC d'où vient chaque niveau (field_sources). Sert à vérifier qu'une hauteur en cm n'a pas été lue comme
des litres.

    docker compose exec web python manage.py enoc_ticket FUEL-261001-OA
"""
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Détail lecture seule d'un ticket ENOC copié dans eGrid (niveaux L / cm et leur champ source)."

    def add_arguments(self, parser):
        parser.add_argument("refs", nargs="+")

    def handle(self, *args, refs, **opts):
        from fuel_tracking.models import FuelEnocQualifiedMovement as Q
        from fuel_tracking.services.stock_initial_sources import refuel_readings

        w = self.stdout.write
        champs = ("enoc_reference", "site_id_resolved", "type_family", "raw_movement_type", "raw_status", "requested_at", "approved_at",
                  "planned_at", "actual_operation_at", "requested_quantity_l", "approved_quantity_l", "actual_quantity_l",
                  "tank_level_before_l", "tank_level_before_cm", "tank_level_after_l", "tank_level_after_cm",
                  "generator_hourmeter_before_h", "generator_hourmeter_after_h")
        for ref in refs:
            qs = list(Q.objects.filter(enoc_reference=ref).values(*champs, "id", "field_sources"))
            if not qs:
                w(f"\n{ref} : introuvable dans la copie ENOC d'eGrid.")
                continue
            for m in qs:
                w(f"\n== {ref} (mouvement {m['id']}) ==")
                for k in champs[1:]:
                    w(f"  {k:32} {m[k]}")
                fs = {k: v for k, v in (m.get("field_sources") or {}).items() if "level" in k or "unit" in k or "approved" in k}
                w("  champs ENOC d'origine :")
                for k, v in sorted(fs.items()):
                    w(f"    {k:30} ← {v}")
                for (site, jour), rel in refuel_readings([m]).items():
                    for x in rel:
                        w(f"  relevé déduit {jour} {x.get('heure')} : type {x.get('type')}, litres {x.get('litres')}, motif {x.get('motif')}")

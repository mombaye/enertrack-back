"""Export LECTURE SEULE des tickets de ravitaillement ENOC dont le niveau avant vaut 0 L / 0 cm (ou est vide),
pour que le Fuel Manager vérifie, ticket par ticket, si la cuve était vraiment vide.

Source : table qualifiée FuelEnocQualifiedMovement (copie d'ENOC lue par le Suivi Carburant ; contrôlée identique à
MongoDB ENOC par controle_copie_enoc). Aucune écriture, ni en base ni dans ENOC.

Indice affiché (jamais une décision) : quand le niveau APRÈS est saisi, on le compare à la quantité livrée.
  - après ≈ livré (±15 %)      → cohérent avec une cuve vide avant : le 0 peut être réel ;
  - après nettement > livré    → il restait du gasoil avant : le 0 est une valeur par défaut ;
  - pas de niveau après        → non vérifiable par ce moyen (voir photos / commentaire / compteur).

    python manage.py export_tickets_enoc_zero --mois 2026-11
    python manage.py export_tickets_enoc_zero --mois 2026-11 --tous-statuts --sortie /tmp/tickets_zero.xlsx
"""
import calendar
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

STATUTS_EXCLUS = ("rejected", "cancelled", "canceled", "rejetee", "rejetée", "annulee", "annulée")
STATUTS_CLOTURES = ("done", "closed", "completed", "termine", "terminé", "terminee", "terminée", "cloture", "clôturé")
TOL_APRES = Decimal("0.15")


def _z(v):
    """0 ou vide."""
    return v is None or Decimal(str(v)) == 0


def indice(t: dict):
    """(code, libellé) de l'indice « cuve vide avant ? » à partir du niveau après et de la quantité livrée."""
    livre = t["actual_quantity_l"]
    apres = t["tank_level_after_l"]
    if apres is None or Decimal(str(apres)) <= 0:
        if t["tank_level_after_cm"] not in (None, 0):
            return "APRES_CM_SEUL", "Niveau après en cm seulement : à convertir (abaque de la cuve)"
        return "NON_VERIFIABLE", "Pas de niveau après : vérifier photos, commentaire, compteur"
    if livre is None or Decimal(str(livre)) <= 0:
        return "NON_VERIFIABLE", "Pas de quantité livrée : opération non clôturée ?"
    apres, livre = Decimal(str(apres)), Decimal(str(livre))
    r = apres / livre - 1
    if abs(r) <= TOL_APRES:
        return "VIDE_PLAUSIBLE", f"Après ≈ livré ({r:+.0%}) : cuve probablement vide avant, le 0 peut être réel"
    if r > TOL_APRES:
        return "ZERO_PAR_DEFAUT", f"Après > livré de {apres - livre:.0f} L : il restait du gasoil, le 0 est une valeur par défaut"
    return "INCOHERENT", f"Après < livré ({r:+.0%}) : niveau après ou quantité livrée à vérifier"


class Command(BaseCommand):
    help = "Lecture seule : export Excel des tickets ENOC avec niveau avant 0 L / 0 cm, à vérifier."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM (date de la demande)")
        parser.add_argument("--tous-statuts", action="store_true",
                            help="Toutes les demandes non rejetées (par défaut : validées ou clôturées, avec quantité approuvée)")
        parser.add_argument("--sortie", default=None,
                            help="Chemin du fichier (défaut : MEDIA_ROOT/exports/tickets_enoc_zero_AAAA-MM.xlsx)")

    def handle(self, *args, **o):
        from django.conf import settings

        from fuel_tracking.models import FuelEnocQualifiedMovement as Q
        from fuel_tracking.services import stock_initial_sources as S

        try:
            y, m = (int(x) for x in o["mois"].split("-"))
            a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        except ValueError as exc:
            raise CommandError("--mois attendu au format AAAA-MM") from exc
        w = self.stdout.write

        champs = ("enoc_reference", "site_id_resolved", "site_id", "site_name", "zone", "raw_status", "type_family",
                  "requested_at", "approved_at", "actual_operation_at", "closed_at",
                  "requested_quantity_l", "approved_quantity_l", "actual_quantity_l",
                  "tank_level_before_l", "tank_level_before_cm", "tank_level_after_l", "tank_level_after_cm",
                  "generator_hourmeter_before_h", "generator_hourmeter_after_h",
                  "technician_name", "validator_name", "closer_name", "comment", "proof_count", "proof_urls_or_ids",
                  "supplier_name", "delivery_note_number")
        qs = (Q.objects.filter(requested_at__date__gte=a, requested_at__date__lte=b, type_family__in=S.REFUEL_FAMILIES)
              .order_by("requested_at").values(*champs))
        tickets = []
        for t in qs:
            st = (t["raw_status"] or "").lower()
            if st in STATUTS_EXCLUS or not (_z(t["tank_level_before_l"]) and _z(t["tank_level_before_cm"])):
                continue
            if not o["tous_statuts"] and not ((st == "validated" or st in STATUTS_CLOTURES) and t["approved_quantity_l"]):
                continue
            tickets.append(t)

        caps = S.tank_capacities({t["site_id_resolved"] for t in tickets if t["site_id_resolved"]})
        compte = Counter()
        for t in tickets:
            t["indice"], t["indice_libelle"] = indice(t)
            compte[t["indice"]] += 1

        perimetre = "demandes non rejetées" if o["tous_statuts"] else "demandes validées ou clôturées, avec quantité approuvée"
        w(f"TICKETS ENOC AVEC NIVEAU AVANT 0 L / 0 cm — {a:%m/%Y} ({perimetre}) : {len(tickets)}")
        w(f"   sites concernés : {len({t['site_id_resolved'] or t['site_id'] for t in tickets})}")
        w(f"   avec photo(s) : {sum(1 for t in tickets if t['proof_count'])} · avec commentaire : "
          f"{sum(1 for t in tickets if (t['comment'] or '').strip())} · opération clôturée : "
          f"{sum(1 for t in tickets if t['actual_operation_at'])}")
        clos = [t for t in tickets if (t["raw_status"] or "").lower() in STATUTS_CLOTURES]
        w(f"   dont clôturés (opération saisie) : {len(clos)} · validés jamais clôturés : {len(tickets) - len(clos)} "
          "(pour ceux-là, le 0 est en général un niveau non saisi)")
        w("   Indice à partir du niveau après (à confirmer par le Fuel Manager) :")
        for code, lib in (("VIDE_PLAUSIBLE", "cuve probablement vide avant (après ≈ livré)"),
                          ("ZERO_PAR_DEFAUT", "il restait du gasoil (après > livré) : 0 par défaut"),
                          ("INCOHERENT", "après < livré : à vérifier"),
                          ("APRES_CM_SEUL", "niveau après en cm seulement"),
                          ("NON_VERIFIABLE", "pas de niveau après")):
            w(f"   {compte.get(code, 0):5d}  {lib}")

        out = Path(o["sortie"] or Path(settings.MEDIA_ROOT) / "exports" / f"tickets_enoc_zero_{a:%Y-%m}.xlsx")
        self._excel(out, a, perimetre, tickets, caps, compte)
        w(f"\nFichier : {out}")
        w("Rien n'a été modifié.")

    def _excel(self, out, a, perimetre, tickets, caps, compte):
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter

        loc = lambda d: timezone.localtime(d).replace(tzinfo=None) if d else None  # noqa: E731
        num = lambda v: float(v) if v is not None else None  # noqa: E731
        wb = Workbook()
        head_fill, head_font = PatternFill("solid", fgColor="1F3864"), Font(bold=True, color="FFFFFF")
        couleurs = {"VIDE_PLAUSIBLE": "E2EFDA", "ZERO_PAR_DEFAUT": "FCE4D6", "INCOHERENT": "FFF2CC"}

        ws = wb.active
        ws.title = "Synthèse"
        lignes = [
            (f"Tickets ENOC avec niveau avant 0 L / 0 cm — {a:%m/%Y}",),
            (f"Périmètre : {perimetre}, ravitaillements (camion, carte Total). Source : copie ENOC d'eGrid, lecture seule.",),
            (),
            ("Tickets", len(tickets)),
            ("Sites", len({t["site_id_resolved"] or t["site_id"] for t in tickets})),
            (),
            ("Indice (niveau après comparé à la quantité livrée)", "Tickets"),
            ("Cuve probablement vide avant (après ≈ livré, ±15 %)", compte.get("VIDE_PLAUSIBLE", 0)),
            ("Il restait du gasoil (après > livré) : 0 = valeur par défaut", compte.get("ZERO_PAR_DEFAUT", 0)),
            ("Après < livré : à vérifier", compte.get("INCOHERENT", 0)),
            ("Niveau après en cm seulement", compte.get("APRES_CM_SEUL", 0)),
            ("Pas de niveau après : vérifier photos / commentaire / compteur", compte.get("NON_VERIFIABLE", 0)),
            (),
            ("L'indice aide à trier ; la décision (0 réel ou non) revient au Fuel Manager. Colonne « Vérification » à remplir.",),
        ]
        for ligne in lignes:
            ws.append(list(ligne))
        ws["A1"].font = Font(bold=True, size=13)
        ws["A7"].font = ws["B7"].font = Font(bold=True)
        ws.column_dimensions["A"].width = 70
        ws.column_dimensions["B"].width = 12

        ws = wb.create_sheet("Tickets")
        cols = [
            ("Ticket", 18), ("Site", 12), ("Nom du site", 24), ("Zone", 12), ("Statut", 11), ("Type", 11),
            ("Demande le", 17), ("Opération le", 17), ("Qté approuvée (L)", 11), ("Qté livrée (L)", 11),
            ("Avant (L)", 9), ("Avant (cm)", 9), ("Après (L)", 9), ("Après (cm)", 9), ("Capacité cuves (L)", 11),
            ("Indice", 18), ("Explication", 48), ("Compteur GE avant (h)", 11), ("Compteur GE après (h)", 11),
            ("Technicien", 18), ("Validé par", 18), ("Clôturé par", 18), ("Commentaire ENOC", 40),
            ("Nb photos", 8), ("Photos (liens / id)", 40), ("Fournisseur", 14), ("Bon de livraison", 14),
            ("Vérification Fuel Manager (0 réel ? oui / non)", 24), ("Niveau avant corrigé (L)", 14),
        ]
        ws.append([c for c, _ in cols])
        for i, (_, lg) in enumerate(cols, 1):
            cell = ws.cell(row=1, column=i)
            cell.fill, cell.font = head_fill, head_font
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            ws.column_dimensions[get_column_letter(i)].width = lg
        for t in tickets:
            sid = t["site_id_resolved"] or t["site_id"]
            preuves = t["proof_urls_or_ids"] or []
            ws.append([
                t["enoc_reference"], sid, t["site_name"], t["zone"], t["raw_status"], t["type_family"],
                loc(t["requested_at"]), loc(t["actual_operation_at"]), num(t["approved_quantity_l"]), num(t["actual_quantity_l"]),
                num(t["tank_level_before_l"]), num(t["tank_level_before_cm"]), num(t["tank_level_after_l"]),
                num(t["tank_level_after_cm"]), num(caps.get(t["site_id_resolved"])), t["indice"], t["indice_libelle"],
                num(t["generator_hourmeter_before_h"]), num(t["generator_hourmeter_after_h"]),
                t["technician_name"], t["validator_name"], t["closer_name"], t["comment"],
                t["proof_count"], " ; ".join(str(p) for p in preuves) if isinstance(preuves, list) else str(preuves),
                t["supplier_name"], t["delivery_note_number"], None, None,
            ])
            fill = couleurs.get(t["indice"])
            if fill:
                ws.cell(row=ws.max_row, column=16).fill = PatternFill("solid", fgColor=fill)
        for col in (7, 8):
            for (c,) in ws.iter_rows(min_row=2, min_col=col, max_col=col):
                c.number_format = "dd/mm/yyyy hh:mm"
        ws.freeze_panes = "B2"
        ws.auto_filter.ref = ws.dimensions

        out.parent.mkdir(parents=True, exist_ok=True)
        wb.save(out)

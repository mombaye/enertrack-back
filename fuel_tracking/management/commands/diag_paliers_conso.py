"""Diagnostic LECTURE SEULE (demande du 16/12/2026) : consommation carburant par palier de facturation, y compris les sites
facturés SANS GE (Pure Solar boostés par GE mobile, Good Grid en manque secteur…), aujourd'hui hors du tableau Suivi Carburant
(qui ne garde que les sites dont la Base GE déclare un GE).

Palier = colonne « Statut Site facturé avec ou sans GE » du dernier fichier Base GE (VF7) : Site facturé avec GE / Site facturé
sans GE / Site Hors Scope ESCO. Sous-palier des sites facturés sans GE, selon ce qui s'est passé dans le mois :
  - « GE installé non facturé » : la Base GE déclare un GE (type, fabricant ou kVA) alors que le site est facturé sans GE ;
  - « Pure Solar boosté » / « Good Grid en manque secteur » / « Autre sans GE avec carburant » : carburant dans le mois
    (ticket ENOC de ravitaillement clôturé, ou temps de marche GE / conso mesurée Snowflake en base) ;
  - « Sans carburant » : rien de tout cela (affiché tel quel, jamais 0 L).
Sources (en base, aucune lecture Snowflake ni ENOC) : dernier fichier Base GE, tickets ENOC copiés (FuelEnocQualifiedMovement),
faits journaliers Snowflake (FuelSiteDailyFacts), cuves (FuelTankMaster). Rien n'est écrit en base.

    python manage.py diag_paliers_conso --mois 2026-11 [--top 20] [--xlsx [chemin]]
"""
import calendar
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from django.core.management.base import BaseCommand, CommandError

from fuel_tracking.services import stock_initial_sources as S

AVEC, SANS, HORS, ND = "Site facturé avec GE", "Site facturé sans GE", "Site Hors Scope ESCO", "Statut non renseigné"
SP_GE, SP_PS, SP_GG, SP_AUTRE, SP_RIEN = ("GE installé non facturé", "Pure Solar boosté", "Good Grid en manque secteur",
                                         "Autre sans GE avec carburant", "Sans carburant")
ABSENT = "Absent de la Base GE"
ORDRE = (AVEC, SANS, HORS, ND, ABSENT)
FAITE = S.PONCTION_FAITE
REJET = S.REFUEL_REJECTED


def L(x: float) -> str:
    """Litres arrondis, milliers séparés par une espace."""
    return f"{x:,.0f}".replace(",", " ")


def palier(statut) -> str:
    t = " ".join(str(statut or "").split()).lower()
    if "hors scope" in t:
        return HORS
    if "avec ge" in t:
        return AVEC
    if "sans ge" in t:
        return SANS
    return ND


def sous_palier(pal: str, details, ge_declare: bool, carburant: bool) -> str | None:
    """Sous-palier d'un site facturé sans GE (None pour les autres paliers)."""
    if pal != SANS:
        return None
    if ge_declare:
        return SP_GE
    if not carburant:
        return SP_RIEN
    d = " ".join(str(details or "").split()).lower()
    if "pure solar" in d:
        return SP_PS
    if "good grid" in d:
        return SP_GG
    return SP_AUTRE


def qte(ferme: bool, actual, integ, appr, req) -> float | None:
    """Quantité d'un ticket : clôturé → réalisée (sinon intégrée, sinon approuvée) ; non clôturé → approuvée, sinon demandée."""
    for v in ((actual, integ, appr) if ferme else (appr, req)):
        if v is not None and float(v) > 0:
            return float(v)
    return None


def base_ge_sites() -> tuple[dict, str | None]:
    """site → {statut, details, typo, ge} pour TOUS les sites du dernier fichier Base GE (première occurrence)."""
    from fuel_tracking.models import FuelImportBatch as B, FuelImportRow as Row
    from fuel_tracking.services.base_ge import declare_ge

    b = B.objects.filter(source_type="BASE_GE").exclude(status__in=("REJECTED", "FAILED")).order_by("-received_at").first()
    if b is None:
        return {}, None
    out = {}
    for res, brut, raw in (Row.objects.filter(batch=b).exclude(validation_status="REJECTED").order_by("row_number")
                           .values_list("site_id_resolved", "site_id_raw", "raw_payload")):
        k = (res or brut or "").strip().upper()
        if not k or k in out:
            continue
        raw = raw or {}
        inv = raw.get("inventaire") or {}
        out[k] = {"statut": inv.get("statut_facture_ge"), "details": inv.get("details_typologie_facturee_standard"),
                  "typo": inv.get("typo_simple") or raw.get("typo_simple"), "ge": declare_ge(raw)}
    return out, b.file_name


class Command(BaseCommand):
    help = "Diagnostic lecture seule : consommation carburant par palier (avec GE / sans GE : boost, manque secteur…)."

    def add_arguments(self, p):
        p.add_argument("--mois", required=True, help="AAAA-MM")
        p.add_argument("--top", type=int, default=20)
        p.add_argument("--xlsx", nargs="?", const="", default=None, help="écrit aussi un classeur Excel")

    def handle(self, *a, **o):
        from django.utils import timezone

        from fuel_tracking.models import FuelEnocQualifiedMovement as EQ, FuelSiteDailyFacts as FD

        try:
            y, m = (int(x) for x in o["mois"].split("-"))
            d0, d1 = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        except Exception as e:
            raise CommandError("--mois attendu au format AAAA-MM") from e
        w = self.stdout.write
        inv, fichier = base_ge_sites()
        if not inv:
            raise CommandError("Aucun fichier Base GE importé : paliers impossibles.")
        if not any(v["statut"] for v in inv.values()):
            raise CommandError("Le fichier Base GE en vigueur n'a pas la colonne « Statut Site facturé avec ou sans GE » "
                               "(réimporter Base GE VF7).")
        tz = timezone.get_current_timezone()
        a = timezone.make_aware(datetime.combine(d0, datetime.min.time()), tz)
        b = timezone.make_aware(datetime.combine(d1 + timedelta(days=1), datetime.min.time()), tz)

        sites = defaultdict(lambda: {"clos_l": 0.0, "clos_n": 0, "attente_l": 0.0, "attente_n": 0, "autres": Counter(),
                                     "dg_h": 0.0, "dse_h": 0.0, "mesure_l": 0.0, "jours_fms": 0})
        # tickets ENOC du mois (date de l'opération, sinon de la demande)
        from django.db.models import Q
        for sid, fam, st, qa, qi, qp, qr in (EQ.objects.filter(Q(actual_operation_at__gte=a, actual_operation_at__lt=b)
                                                               | Q(actual_operation_at__isnull=True, requested_at__gte=a, requested_at__lt=b))
                                             .exclude(site_id_resolved__isnull=True).exclude(site_id_resolved="")
                                             .values_list("site_id_resolved", "type_family", "raw_status", "actual_quantity_l",
                                                          "integrated_quantity_l", "approved_quantity_l", "requested_quantity_l")):
            s, st = sites[sid.upper()], str(st or "").lower()
            if fam not in S.REFUEL_FAMILIES:
                s["autres"][fam or "inconnu"] += 1
                continue
            if st in REJET:
                continue
            ferme = st in FAITE
            q = qte(ferme, qa, qi, qp, qr)
            if ferme:
                s["clos_n"] += 1
                s["clos_l"] += q or 0
            else:
                s["attente_n"] += 1
                s["attente_l"] += q or 0
        # faits journaliers Snowflake en base : un seul enregistrement retenu par site et par jour (le plus grand)
        jour = {}
        for sid, d, dg, dse, mes, lvl in (FD.objects.filter(date__gte=d0, date__lte=d1)
                                          .values_list("site_id", "date", "dg_on_runtime_h", "dse_runtime_h", "measured_conso_l", "fms_level_l")):
            k = (sid.upper(), d)
            prev = jour.get(k, (0.0, 0.0, 0.0, False))
            jour[k] = (max(prev[0], float(dg or 0)), max(prev[1], float(dse or 0)), max(prev[2], float(mes or 0)), prev[3] or lvl is not None)
        for (sid, _d), (dg, dse, mes, lvl) in jour.items():
            s = sites[sid]
            s["dg_h"] += dg
            s["dse_h"] += dse
            s["mesure_l"] += mes
            s["jours_fms"] += int(lvl)
        caps = {k.upper(): v for k, v in S.tank_capacities(list(set(inv) | set(sites))).items()}

        lignes = []
        for sid in sorted(set(inv) | set(sites)):
            i, s = inv.get(sid), sites.get(sid) or sites.default_factory()
            carbu = s["clos_l"] > 0 or s["dg_h"] > 0 or s["dse_h"] > 0 or s["mesure_l"] > 0
            pal = palier(i["statut"]) if i else ABSENT
            if pal == ABSENT and not (carbu or s["attente_n"]):
                continue
            sp = sous_palier(pal, i and i["details"], bool(i and i["ge"]), carbu)
            lignes.append({"site": sid, "palier": pal, "sous_palier": sp or "", "details": (i or {}).get("details") or "",
                           "typo": (i or {}).get("typo") or "", "ge_declare": bool(i and i["ge"]), "dans_tableau": bool(i and i["ge"]),
                           "carburant": carbu, "cuve_l": caps.get(sid), "fuel_sensor_jours": s["jours_fms"],
                           "tickets_clos": s["clos_n"], "livre_clos_l": round(s["clos_l"], 1), "tickets_attente": s["attente_n"],
                           "attente_l": round(s["attente_l"], 1), "marche_dg_h": round(s["dg_h"], 1), "marche_dse_h": round(s["dse_h"], 1),
                           "conso_mesuree_l": round(s["mesure_l"], 1),
                           "autres_tickets": ", ".join(f"{k} ×{n}" for k, n in s["autres"].most_common())})

        w(f"Diagnostic des paliers — {d0:%d/%m/%Y} au {d1:%d/%m/%Y} — Base GE : {fichier} — lecture seule\n")
        groupes = defaultdict(list)
        for r in lignes:
            groupes[(r["palier"], r["sous_palier"])].append(r)
        en_tete = (f"{'Palier / sous-palier':<48}{'sites':>7}{'au tableau':>11}{'avec carb.':>11}{'cuve':>6}{'F.Sensor':>9}"
                   f"{'tickets clos':>13}{'livré clos (L)':>15}{'en attente (L)':>15}{'marche GE (h)':>14}")
        w(en_tete)
        w("─" * len(en_tete))
        ordre_sp = ("", SP_PS, SP_GG, SP_AUTRE, SP_GE, SP_RIEN)
        for (pal, sp) in sorted(groupes, key=lambda k: (ORDRE.index(k[0]), ordre_sp.index(k[1]))):
            g = groupes[(pal, sp)]
            lib = pal + (f" › {sp}" if sp else "")
            w(f"{lib:<48}{len(g):>7}{sum(r['dans_tableau'] for r in g):>11}{sum(r['carburant'] for r in g):>11}"
              f"{sum(1 for r in g if r['cuve_l']):>6}{sum(1 for r in g if r['fuel_sensor_jours']):>9}{sum(r['tickets_clos'] for r in g):>13}"
              f"{sum(r['livre_clos_l'] for r in g):>15,.0f}{sum(r['attente_l'] for r in g):>15,.0f}"
              f"{sum(r['marche_dg_h'] for r in g):>14,.0f}".replace(",", " "))
        tot = lignes
        w("─" * len(en_tete))
        w(f"{'Total':<48}{len(tot):>7}{sum(r['dans_tableau'] for r in tot):>11}{sum(r['carburant'] for r in tot):>11}"
          f"{sum(1 for r in tot if r['cuve_l']):>6}{sum(1 for r in tot if r['fuel_sensor_jours']):>9}{sum(r['tickets_clos'] for r in tot):>13}"
          f"{sum(r['livre_clos_l'] for r in tot):>15,.0f}{sum(r['attente_l'] for r in tot):>15,.0f}"
          f"{sum(r['marche_dg_h'] for r in tot):>14,.0f}".replace(",", " "))

        hors = [r for r in lignes if not r["dans_tableau"] and r["livre_clos_l"] > 0]
        livre_tot = sum(r["livre_clos_l"] for r in lignes)
        livre_hors = sum(r["livre_clos_l"] for r in hors)
        w(f"\nCarburant livré (tickets clôturés) sur des sites ABSENTS du tableau Suivi Carburant : {len(hors)} sites, "
          f"{L(livre_hors)} L sur {L(livre_tot)} L ({100 * livre_hors / livre_tot:.1f} %)" if livre_tot else
          "\nAucun ticket de ravitaillement clôturé sur le mois.")
        sans_cuve = [r for r in hors if not r["cuve_l"]]
        w(f"  dont sans cuve connue (conso = livré si la règle est validée) : {len(sans_cuve)} sites, "
          f"{L(sum(r['livre_clos_l'] for r in sans_cuve))} L")
        fam = Counter()
        for r in lignes:
            if r["palier"] == SANS:
                for x in filter(None, r["autres_tickets"].split(", ")):
                    k, n = x.rsplit(" ×", 1)
                    fam[k] += int(n)
        if fam:
            w("  Autres tickets ENOC (hors ravitaillement) sur les sites facturés sans GE : "
              + ", ".join(f"{k} ×{n}" for k, n in fam.most_common()))

        for sp in (SP_PS, SP_GG, SP_GE, SP_AUTRE):
            g = sorted((r for r in lignes if r["sous_palier"] == sp), key=lambda r: (-r["livre_clos_l"], -r["marche_dg_h"]))
            if not g:
                continue
            w(f"\n{sp} — top {min(o['top'], len(g))} (livré clôturé, puis marche GE) :")
            for r in g[:o["top"]]:
                w(f"  {r['site']:<12} {r['details'][:28]:<28} livré {r['livre_clos_l']:>7,.0f} L ({r['tickets_clos']} t.)  "
                  f"attente {r['attente_l']:>6,.0f} L  marche GE {r['marche_dg_h']:>6.1f} h  cuve {('%.0f L' % r['cuve_l']) if r['cuve_l'] else 'aucune':>8}"
                  f"  F.Sensor {r['fuel_sensor_jours']:>2} j".replace(",", " "))
        w("\nLecture : « avec carb. » = ticket de ravitaillement clôturé, temps de marche GE ou conso mesurée dans le mois. "
          "« en attente » = tickets validés non clôturés (comptés comme livraison par la règle G). Rien n'a été écrit.")
        if o["xlsx"] is not None:
            chemin = self.ecrire_xlsx(o["xlsx"], d0, lignes, fichier)
            w(f"\nClasseur écrit : {chemin}")

    def ecrire_xlsx(self, chemin, d0, lignes, fichier) -> str:
        from pathlib import Path

        import openpyxl
        from django.conf import settings
        from openpyxl.styles import Font, PatternFill

        p = Path(chemin) if chemin else Path(settings.BASE_DIR) / "data_imports" / f"diag_paliers_{d0:%Y-%m}.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Lisez-moi"
        for t in (f"Diagnostic des paliers de consommation — {d0:%m/%Y} — lecture seule", f"Base GE : {fichier}", "",
                  "Palier : colonne « Statut Site facturé avec ou sans GE » de la Base GE.",
                  "Sous-palier (sites facturés sans GE) : GE installé non facturé ; Pure Solar boosté ; Good Grid en manque secteur ; "
                  "Autre sans GE avec carburant ; Sans carburant.",
                  "Carburant = ticket ENOC de ravitaillement clôturé, temps de marche GE ou conso mesurée Snowflake dans le mois.",
                  "Au tableau = site actuellement affiché dans Suivi Carburant (GE déclaré dans la Base GE)."):
            ws.append([t])
        ws["A1"].font = Font(bold=True, size=13)
        ws.column_dimensions["A"].width = 120
        cols = list(lignes[0].keys()) if lignes else []
        ws2 = wb.create_sheet("Sites")
        ws2.append(cols)
        for c in ws2[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="1F3864")
        for r in lignes:
            ws2.append([("Oui" if r[c] else "Non") if isinstance(r[c], bool) else r[c] for c in cols])
        ws2.freeze_panes = "B2"
        ws2.auto_filter.ref = ws2.dimensions
        for i, c in enumerate(cols, 1):
            ws2.column_dimensions[openpyxl.utils.get_column_letter(i)].width = max(12, min(40, len(c) + 4))
        p.parent.mkdir(parents=True, exist_ok=True)
        wb.save(p)
        return str(p)

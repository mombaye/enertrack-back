"""Diagnostic LECTURE SEULE : sur combien de sites les tickets ENOC (Carte Total / Truck) donnent-ils une donnée de stock ?

Question du Fuel Manager. Lit la copie des tickets ENOC de notre base (synchro automatique, jamais ENOC directement) et applique
EXACTEMENT les règles de l'écran (refuel_readings, enoc_litres_retenables, stock_plausible) :
  1. tickets du mois : nombre, sites, statuts ;
  2. niveaux saisis dans les tickets : niveau AVANT, niveau APRÈS, et pourquoi un ticket ne donne pas de niveau ;
  3. sites avec au moins un niveau ENOC utilisable dans le mois, puis dans la fenêtre du stock de début et du stock de fin ;
  4. ce que l'écran Consommations retient réellement en « Refueling ENOC » (stock de début / de fin).
Rien n'est écrit.

    python manage.py stock_tickets_enoc --mois 2026-11 [--sans-ecran] [--liste] [--excel]
"""
import calendar
import copy
import re
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from fuel_tracking.models import FuelEnocQualifiedMovement as EQ
from fuel_tracking.services import stock_initial_sources as S

CHAMPS = ("id", "site_id_resolved", "enoc_reference", "type_family", "raw_movement_type", "raw_status", "requested_at",
          "actual_operation_at", "planned_at", "approved_at", "tank_level_before_l", "tank_level_before_cm", "tank_level_after_l",
          "tank_level_after_cm", "actual_quantity_l", "approved_quantity_l", "generator_hourmeter_before_h",
          "generator_hourmeter_after_h", "field_sources", "comment")


def _aw(d: date):
    return timezone.make_aware(datetime.combine(d, time.min), timezone.get_current_timezone())


def _pct(a, b):
    return "—" if not b else f"{100 * a / b:.0f} %"


class Command(BaseCommand):
    help = "Lecture seule : sites avec une donnée de stock tirée des tickets ENOC, pour un mois."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM (défaut 2026-11)")
        parser.add_argument("--sans-ecran", action="store_true", help="Ne pas recalculer l'écran Consommations (partie 4, plus lente)")
        parser.add_argument("--liste", action="store_true", help="Lister les sites avec un niveau ENOC utilisable")
        parser.add_argument("--pistes", action="store_true",
                            help="Chiffrer les sites récupérables dans les tickets écartés (simulation, rien n'est modifié)")
        parser.add_argument("--excel", action="store_true",
                            help="Écrire aussi le détail par site et par ticket dans MEDIA_ROOT/exports/tickets_enoc_stock_AAAA-MM.xlsx")
        parser.add_argument("--sortie", default=None, help="Chemin du fichier Excel (avec --excel)")
        parser.add_argument("--regles", default="", help="Options à simuler : C (cm des tickets convertis), D (plus récent utilisable), P1 (avant + livré), P3 (cm, géométrie ≤ 15 %%), ex. P1,P3")

    def handle(self, *args, **o):
        from django.test import override_settings

        r = {x.strip().upper() for x in o["regles"].split(",") if x.strip()}
        cfg = {k: True for x, k in (("C", "FUEL_ENOC_CM_CONVERTI"), ("D", "FUEL_ENOC_PLUS_RECENT_VALABLE"),
                                          ("P1", "FUEL_ENOC_AVANT_PLUS_LIVRE"), ("P3", "FUEL_ENOC_CM_GEOMETRIQUE")) if x in r}
        if r:
            print(f"Simulation avec les options : {', '.join(sorted(r))} (rien n'est modifié)")
        with override_settings(**cfg):
            self._handle(**o)

    def _handle(self, **o):
        try:
            y, m = (int(x) for x in o["mois"].split("-"))
            a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        except ValueError as exc:
            raise CommandError("--mois attendu au format AAAA-MM") from exc
        wa, wb = S.end_window()
        prev_end = a - timedelta(days=1)
        fen_debut = (prev_end + timedelta(days=wa), prev_end + timedelta(days=wb))
        fen_fin = (b + timedelta(days=wa), b + timedelta(days=wb))
        lo, hi = min(a, fen_debut[0]), max(b, fen_fin[1])

        win = Q()
        for f in ("requested_at", "actual_operation_at", "planned_at", "approved_at"):
            win |= Q(**{f"{f}__gte": _aw(lo), f"{f}__lt": _aw(hi + timedelta(days=1))})
        tous = list(EQ.objects.filter(win, type_family__in=S.REFUEL_FAMILIES).values(*CHAMPS))
        jour = lambda t: timezone.localtime(t).date() if t else None  # noqa: E731
        du_mois = [t for t in tous if any(a <= (jour(t[f]) or date.min) <= b for f in ("requested_at", "actual_operation_at"))]
        avec_site = [t for t in du_mois if t["site_id_resolved"]]
        sites_ticket = {t["site_id_resolved"] for t in avec_site}

        print(f"TICKETS ENOC ET STOCK — {a:%m/%Y}")
        print(f"(fenêtre du stock de début : {fen_debut[0]:%d/%m} → {fen_debut[1]:%d/%m} ; du stock de fin : {fen_fin[0]:%d/%m} → {fen_fin[1]:%d/%m})")

        # 1. Tickets du mois
        st = Counter()
        for t in avec_site:
            s = str(t["raw_status"] or "").lower()
            st["rejetés / annulés" if s in S.REFUEL_REJECTED else "clôturés (opération faite)" if t["actual_operation_at"]
               else "non clôturés"] += 1
        print(f"\n1. Tickets Carte Total / Truck du mois : {len(du_mois)} ({len(du_mois) - len(avec_site)} sans site reconnu)")
        print(f"   sites avec au moins un ticket : {len(sites_ticket)}")
        for k, n in st.most_common():
            print(f"      {n:5d}  {k}")

        # 2. Niveaux saisis
        av, ap = Counter(), Counter()
        s_av, s_ap = set(), set()
        v_av, v_ap = {}, {}   # verdict par ticket (export Excel)
        for t in avec_site:
            if str(t["raw_status"] or "").lower() in S.REFUEL_REJECTED:
                v_av[t["id"]] = v_ap[t["id"]] = "ticket rejeté / annulé"
                continue
            lv_av = S._level_ok(t["tank_level_before_l"], t["tank_level_before_cm"])
            if t["tank_level_before_l"] is None and t["tank_level_before_cm"] is None:
                av["niveau avant non saisi"] += 1
                v_av[t["id"]] = "niveau avant non saisi"
            elif lv_av is None:
                av["niveau avant 0 L par défaut ou hauteur (cm) recopiée en litres"] += 1
                v_av[t["id"]] = "niveau avant 0 L par défaut ou hauteur (cm) recopiée en litres"
            else:
                av["niveau avant utilisable"] += 1
                v_av[t["id"]] = "niveau avant utilisable"
                s_av.add(t["site_id_resolved"])
            if not t["actual_operation_at"]:
                v_ap[t["id"]] = "ticket non clôturé : pas de niveau après"
                continue
            lv_ap = S._level_ok(t["tank_level_after_l"], t["tank_level_after_cm"])
            q = S._f(t["actual_quantity_l"])
            if lv_ap is None:
                ap["niveau après absent, 0 L ou cm recopiés"] += 1
                v_ap[t["id"]] = "niveau après absent, 0 L ou cm recopiés"
            elif q is not None and abs(lv_ap - q) < 0.5:
                ap["niveau après = quantité livrée (quantité saisie à la place du niveau ?)"] += 1
                v_ap[t["id"]] = "niveau après = quantité livrée (quantité saisie à la place du niveau ?)"
            elif lv_av is not None and q is not None and abs(lv_ap - (lv_av + q)) > S.REFUEL_COHERENCE_L:
                ap["niveau après ≠ avant + livré (> 10 L) : écarté"] += 1
                v_ap[t["id"]] = "niveau après ≠ avant + livré (> 10 L) : écarté"
            elif not S._apres_mesure(t, lv_av, q):
                ap["niveau après recopié (avant + livré) ou ticket importé : pas une mesure"] += 1
                v_ap[t["id"]] = "niveau après recopié (avant + livré) ou ticket importé : pas une mesure"
            else:
                ap["niveau après mesuré et cohérent"] += 1
                v_ap[t["id"]] = "niveau après mesuré et cohérent"
                s_ap.add(t["site_id_resolved"])
        n_ok = sum(1 for t in avec_site if str(t["raw_status"] or "").lower() not in S.REFUEL_REJECTED)
        print(f"\n2. Niveaux saisis dans les {n_ok} tickets non rejetés")
        print(f"   niveau AVANT ravitaillement (à la demande) — sites avec un niveau utilisable : {len(s_av)}")
        for k, n in av.most_common():
            print(f"      {n:5d}  {k} ({_pct(n, n_ok)})")
        n_cl = sum(ap.values())
        print(f"   niveau APRÈS ravitaillement (tickets clôturés : {n_cl}) — sites avec un niveau mesuré : {len(s_ap)}")
        for k, n in ap.most_common():
            print(f"      {n:5d}  {k} ({_pct(n, n_cl)})")

        # 3. Niveaux utilisables (règles de l'écran) par période
        lus = S.refuel_readings([t for t in tous if t["site_id_resolved"]])
        caps = S.tank_capacities({s for s, _ in lus})
        ok = defaultdict(set)
        motifs = Counter()
        for (sid, d), lst in lus.items():
            g = S.enoc_reading(None, lst, None)
            v, raison = S.enoc_litres_retenables(g, None)
            plaus, pmotif = S.stock_plausible(v, caps.get(sid)) if v is not None else (False, None)
            if v is not None and plaus:
                for nom, (d1, d2) in (("mois", (a, b)), ("debut", fen_debut), ("fin", fen_fin)):
                    if d1 <= d <= d2:
                        ok[nom].add(sid)
            elif a <= d <= b:
                txt = raison or pmotif or "niveau inutilisable — 0 L par défaut, cm recopiés ou compteur seul"
                txt = re.sub(r"\b[A-Z]+-\d{6}-\w+\s*", "", txt)          # référence du ticket
                txt = re.sub(r"^\d+(?:\.\d+)? L ", "niveau ", txt)        # valeur
                motifs[txt.split(" (")[0].split(" : ")[0][:95]] += 1
        print("\n3. Sites avec au moins un niveau ENOC UTILISABLE pour le stock (mêmes règles que l'écran)")
        print(f"   dans le mois                         : {len(ok['mois'])} sites (sur {len(sites_ticket)} sites avec un ticket)")
        print(f"   dans la fenêtre du stock de début    : {len(ok['debut'])} sites")
        print(f"   dans la fenêtre du stock de fin      : {len(ok['fin'])} sites")
        print(f"   début ET fin (variation possible avec ENOC seul) : {len(ok['debut'] & ok['fin'])} sites")
        print("   relevés du mois écartés, principaux motifs :")
        for k, n in motifs.most_common(6):
            print(f"      {n:5d}  {k}")

        if o["pistes"]:
            self._pistes(a, b, fen_debut, fen_fin, avec_site, ok, caps)

        # 4. Écran Consommations
        rows = None
        if not o["sans_ecran"]:
            from fuel_tracking.views_comparison import _cached_build

            rows = copy.deepcopy(_cached_build(a, b, {"date_debut": a.isoformat(), "date_fin": b.isoformat()})["rows"])
            S.enrich(rows, fetch=True)
            per = {r["site_id"] for r in rows}
            ini = {r["site_id"] for r in rows if (r.get("stock_initial_sources") or {}).get("source") == S.SRC_REFUEL
                   and (r.get("stock_initial_sources") or {}).get("retenue_l") is not None}
            fin = {r["site_id"] for r in rows if (r.get("stock_final_sources") or {}).get("source") == S.SRC_REFUEL
                   and (r.get("stock_final_sources") or {}).get("retenue_l") is not None}
            fin_tot = sum(1 for r in rows if (r.get("stock_final_sources") or {}).get("retenue_l") is not None)
            print(f"\n4. Écran Consommations ({len(per)} sites au tableau)")
            print(f"   sites au tableau avec un ticket ENOC dans le mois : {len(sites_ticket & per)}")
            print(f"   stock de DÉBUT retenu depuis un ticket ENOC : {len(ini)} sites")
            print(f"   stock de FIN retenu depuis un ticket ENOC   : {len(fin)} sites (sur {fin_tot} sites avec un stock de fin)")
            perdus = (ok["fin"] & per) - fin
            if perdus:
                print(f"   niveau ENOC utilisable en fin de mois mais autre source retenue (gardiennage / Fuel Sensor plus proche) : {len(perdus)}")
        if o["excel"]:
            path = self._excel(o, a, b, fen_debut, fen_fin, tous, avec_site, v_av, v_ap, ok, caps, rows)
            print(f"\nFichier Excel : {path}")
        if o["liste"]:
            print("\nSites avec un niveau ENOC utilisable dans le mois :")
            print("   " + ", ".join(sorted(ok["mois"])))
        print("\nRien n'a été modifié.")

    def _excel(self, o, a, b, fen_debut, fen_fin, tous, avec_site, v_av, v_ap, ok, caps, rows):
        from pathlib import Path

        from django.conf import settings
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter

        loc = lambda t: timezone.localtime(t).replace(tzinfo=None) if t else None  # noqa: E731
        fl = S._f
        # Niveau retenable de chaque ticket pris seul (mêmes règles que l'écran)
        par_ticket = {}
        for t in avec_site:
            vals, motif = [], None
            for (sid, d), lst in S.refuel_readings([t]).items():
                v, raison = S.enoc_litres_retenables(S.enoc_reading(None, lst, None), None)
                plaus, pm = S.stock_plausible(v, caps.get(sid)) if v is not None else (False, None)
                if v is not None and plaus:
                    vals.append((d, v))
                else:
                    motif = motif or raison or pm
            par_ticket[t["id"]] = (max(vals) if vals else None, motif)
        ecran = {}
        if rows is not None:
            for r in rows:
                i, f = r.get("stock_initial_sources") or {}, r.get("stock_final_sources") or {}
                ecran[r["site_id"]] = (fl(i.get("retenue_l")), i.get("source"), fl(f.get("retenue_l")), f.get("source"))

        wb = Workbook()
        head_fill, head_font = PatternFill("solid", fgColor="1F3864"), Font(bold=True, color="FFFFFF")

        def sheet(ws, headers, data, widths):
            ws.append(headers)
            for c in ws[1]:
                c.fill, c.font, c.alignment = head_fill, head_font, Alignment(wrap_text=True, vertical="center")
            for row in data:
                ws.append(row)
            for i, w in enumerate(widths, start=1):
                ws.column_dimensions[get_column_letter(i)].width = w
            ws.freeze_panes = "B2"
            ws.auto_filter.ref = ws.dimensions

        ws = wb.active
        ws.title = "Synthèse"
        n_ok = sum(1 for t in avec_site if v_av.get(t["id"]) != "ticket rejeté / annulé")
        lignes = [
            ("Mois", f"{a:%m/%Y}"),
            ("Tickets Carte Total / Truck du mois (avec site)", len(avec_site)),
            ("Sites avec au moins un ticket", len({t["site_id_resolved"] for t in avec_site})),
            ("Tickets non rejetés", n_ok),
            ("Sites avec au moins un niveau ENOC utilisable dans le mois", len(ok["mois"])),
            (f"… dans la fenêtre du stock de début ({fen_debut[0]:%d/%m} → {fen_debut[1]:%d/%m})", len(ok["debut"])),
            (f"… dans la fenêtre du stock de fin ({fen_fin[0]:%d/%m} → {fen_fin[1]:%d/%m})", len(ok["fin"])),
            ("… au début ET à la fin (variation possible avec ENOC seul)", len(ok["debut"] & ok["fin"])),
        ]
        if rows is not None:
            lignes += [("Sites au tableau Suivi Conso", len(rows)),
                       ("Stock de début retenu à l'écran depuis un ticket ENOC", sum(1 for e in ecran.values() if e[1] == S.SRC_REFUEL and e[0] is not None)),
                       ("Stock de fin retenu à l'écran depuis un ticket ENOC", sum(1 for e in ecran.values() if e[3] == S.SRC_REFUEL and e[2] is not None)),
                       ("Sites avec un stock de fin (toutes sources)", sum(1 for e in ecran.values() if e[2] is not None))]
        for k, n in Counter(v_av[t["id"]] for t in avec_site).most_common():
            lignes.append((f"Tickets — niveau avant : {k}", n))
        for k, n in Counter(v_ap[t["id"]] for t in avec_site).most_common():
            lignes.append((f"Tickets — niveau après : {k}", n))
        sheet(ws, ["Indicateur", "Valeur"], lignes, [80, 14])

        par_site = defaultdict(list)
        for t in avec_site:
            par_site[t["site_id_resolved"]].append(t)
        data = []
        for sid in sorted(par_site):
            ts = par_site[sid]
            e = ecran.get(sid)
            data.append([sid, ("oui" if e else "non") if rows is not None else "—", len(ts),
                         sum(1 for t in ts if t["actual_operation_at"] and v_ap[t["id"]] != "ticket rejeté / annulé"),
                         sum(1 for t in ts if v_av[t["id"]] == "niveau avant utilisable"),
                         sum(1 for t in ts if v_ap[t["id"]] == "niveau après mesuré et cohérent"),
                         "oui" if sid in ok["mois"] else "non", "oui" if sid in ok["debut"] else "non", "oui" if sid in ok["fin"] else "non",
                         e[0] if e else None, e[1] if e else None, e[2] if e else None, e[3] if e else None])
        sheet(wb.create_sheet("Sites"), ["Site", "Au tableau Suivi Conso", "Tickets", "Tickets clôturés", "Niveaux avant utilisables",
                                         "Niveaux après mesurés", "Niveau ENOC utilisable dans le mois", "… en début de mois",
                                         "… en fin de mois", "Stock de début retenu (L)", "Source du stock de début",
                                         "Stock de fin retenu (L)", "Source du stock de fin"],
              data, [12, 12, 9, 10, 12, 12, 14, 12, 12, 14, 30, 14, 30])

        data = []
        for t in sorted(avec_site, key=lambda x: (x["site_id_resolved"], x["requested_at"] or x["actual_operation_at"])):
            (dv, motif) = par_ticket[t["id"]]
            st = str(t["raw_status"] or "")
            data.append([t["enoc_reference"], t["site_id_resolved"], t["type_family"], st,
                         "rejeté / annulé" if st.lower() in S.REFUEL_REJECTED else "clôturé" if t["actual_operation_at"] else "non clôturé",
                         loc(t["requested_at"]), loc(t["actual_operation_at"]), fl(t["approved_quantity_l"]), fl(t["actual_quantity_l"]),
                         fl(t["tank_level_before_l"]), fl(t["tank_level_before_cm"]), v_av.get(t["id"]),
                         fl(t["tank_level_after_l"]), fl(t["tank_level_after_cm"]), v_ap.get(t["id"]),
                         dv[1] if dv else None, dv[0] if dv else None, None if dv else motif])
        ws = wb.create_sheet("Tickets")
        sheet(ws, ["Ticket", "Site", "Type", "Statut ENOC", "État", "Créé le", "Opération le", "Quantité approuvée (L)",
                   "Quantité livrée (L)", "Niveau avant (L)", "Niveau avant (cm)", "Niveau avant : verdict", "Niveau après (L)",
                   "Niveau après (cm)", "Niveau après : verdict", "Stock utilisable tiré du ticket (L)", "Date du stock",
                   "Pourquoi aucun stock"], data, [18, 11, 11, 12, 13, 17, 17, 11, 11, 10, 10, 40, 10, 10, 44, 13, 12, 60])
        for row in ws.iter_rows(min_row=2):
            for i in (5, 6):
                row[i].number_format = "DD/MM/YYYY HH:MM"
            row[16].number_format = "DD/MM/YYYY"

        out = Path(o["sortie"] or Path(settings.MEDIA_ROOT) / "exports" / f"tickets_enoc_stock_{a:%Y-%m}.xlsx")
        out.parent.mkdir(parents=True, exist_ok=True)
        wb.save(out)
        return out

    def _pistes(self, a, b, fen_debut, fen_fin, avec_site, ok, caps):
        """Sites gagnés si l'on récupérait les tickets écartés : P1 ticket clôturé avec niveau avant utilisable → avant + quantité
        livrée ; P2 hauteur en cm convertie avec la cuve (règles actuelles) ; P3 conversion géométrique avec réserve (plaque
        inconnue, ou écart plaque / géométrie ≤ 15 %). Simulation pure."""
        from fuel_tracking.services import stock_registry as R
        from fuel_tracking.services import tank_conversion as TC

        periodes = (("mois", (a, b)), ("debut", fen_debut), ("fin", fen_fin))
        tanks = R.site_tanks({t["site_id_resolved"] for t in avec_site})
        jour = lambda t: timezone.localtime(t).date() if t else None  # noqa: E731
        vivants = [t for t in avec_site if str(t["raw_status"] or "").lower() not in S.REFUEL_REJECTED]

        def plaus(sid, v):
            return v is not None and v > 0 and S.stock_plausible(v, caps.get(sid))[0]

        def p1():
            out = []
            for t in vivants:
                if not t["actual_operation_at"]:
                    continue
                av = S._level_ok(t["tank_level_before_l"], t["tank_level_before_cm"])
                q = S._f(t["actual_quantity_l"])
                if av is not None and q and plaus(t["site_id_resolved"], av + q):
                    out.append((t["site_id_resolved"], jour(t["actual_operation_at"]), "P1"))
            return out

        def conv3(tk, cm):
            v = S._cm_litres(tk, cm)
            if v is not None or len(tk) != 1 or not S._f(cm) or S._f(cm) <= 0:
                return v
            r = TC.convert(S._f(cm), "CM", tk)
            codes = {m.get("code") for m in (r.messages or [])}
            if r.status != TC.GEOMETRIC_ONLY:
                return None
            if "PLATE_MISSING" in codes:
                return r.geometric_l
            if "PLATE_INCOHERENT" in codes and r.k and abs(1 / r.k - 1) <= 0.15:
                return r.calibrated_l
            return None

        sites_sans_cuve = set()

        def cm(conv=S._cm_litres):
            out, sans = [], Counter()
            for t in vivants:
                c0 = t["tank_level_after_cm"] if t["actual_operation_at"] else t["tank_level_before_cm"]
                if c0 is not None and (S._f(c0) or 0) <= 0:
                    sans["tickets avec hauteur 0 cm (valeur par défaut)"] += 1
                    continue
                sid = t["site_id_resolved"]
                tk = tanks.get(sid) or []
                if t["actual_operation_at"]:
                    l_ap = S._level_ok(t["tank_level_after_l"], t["tank_level_after_cm"])
                    q = S._f(t["actual_quantity_l"])
                    if t["tank_level_after_cm"] is not None and (l_ap is None or (q is not None and abs(l_ap - q) < 0.5)):
                        if not tk:
                            sans["site sans cuve au référentiel"] += 1
                            sites_sans_cuve.add(sid)
                            continue
                        v = conv(tk, t["tank_level_after_cm"])
                        if plaus(sid, v):
                            out.append((sid, jour(t["actual_operation_at"]), "apres"))
                        else:
                            sans["conversion refusée (cuve à plusieurs compartiments, cotes ou plaque)"] += 1
                else:
                    appr = S._approuve(t)
                    if S._level_ok(t["tank_level_before_l"], t["tank_level_before_cm"]) is None and t["tank_level_before_cm"] is not None and appr:
                        if not tk:
                            sans["site sans cuve au référentiel"] += 1
                            sites_sans_cuve.add(sid)
                            continue
                        v = conv(tk, t["tank_level_before_cm"])
                        if v is not None and plaus(sid, v + appr):
                            out.append((sid, jour(t["planned_at"] or t["approved_at"] or t["requested_at"]), "avant"))
                        else:
                            sans["conversion refusée (cuve à plusieurs compartiments, cotes ou plaque)"] += 1
            return out, sans

        def gain(lst):
            g = {n: set() for n, _ in periodes}
            for sid, d, _ in lst:
                for n, (d1, d2) in periodes:
                    if d and d1 <= d <= d2:
                        g[n].add(sid)
            return {n: g[n] - ok[n] for n in g}, g

        l1 = p1()
        l2, refus5 = cm()
        l3, refus15 = cm(conv3)
        print("\n5. PISTES pour récupérer des tickets écartés (simulation, rien n'est modifié)")
        print("   sites GAGNÉS en plus des sites actuels (mois / fenêtre début / fenêtre fin / début ET fin) :")
        for lib, lst in (("P1 ticket clôturé : niveau avant utilisable + quantité livrée", l1),
                         ("P2 hauteur en cm du ticket convertie avec la cuve (règles actuelles)", l2),
                         ("P3 idem + volume géométrique si plaque inconnue ou écart ≤ 15 %", l3),
                         ("P1 + P3", l1 + l3)):
            gg, tout = gain(lst)
            both = ((ok["debut"] | tout["debut"]) & (ok["fin"] | tout["fin"])) - (ok["debut"] & ok["fin"])
            print(f"      {lib:<75} +{len(gg['mois']):3d} / +{len(gg['debut']):3d} / +{len(gg['fin']):3d} / +{len(both):3d}  "
                  f"({len(lst)} ticket(s))")
        for lib, r in (("P2", refus5), ("P3", refus15)):
            if r:
                print(f"   hauteurs en cm non converties ({lib}) : " + ", ".join(f"{n} {k}" for k, n in r.most_common()))
        if sites_sans_cuve:
            print(f"   sites avec une hauteur en cm dans un ticket mais aucune cuve au référentiel : {len(sites_sans_cuve)} — "
                  + ", ".join(sorted(sites_sans_cuve)[:40]) + (" …" if len(sites_sans_cuve) > 40 else ""))
        n0 = sum(1 for t in vivants if S._f(t["tank_level_before_l"]) in (0, None) and t["tank_level_before_cm"] is None
                 and not (t["actual_operation_at"] and S._level_ok(t["tank_level_after_l"], t["tank_level_after_cm"])))
        print(f"   irrécupérables : {n0} ticket(s) sans aucun niveau (0 L par défaut, ni cm, ni niveau après)")

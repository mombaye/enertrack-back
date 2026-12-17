"""Diagnostic LECTURE SEULE (demande du 16/12/2026) : consommation carburant par palier de facturation, y compris les sites
facturés SANS GE (Pure Solar boostés par GE mobile, Good Grid en manque secteur…), aujourd'hui hors du tableau Suivi Carburant
(qui ne garde que les sites dont la Base GE déclare un GE).

Palier = colonne « Statut Site facturé avec ou sans GE » du dernier fichier Base GE (VF7) : Site facturé avec GE / Site facturé
sans GE / Site Hors Scope ESCO. Sous-palier des sites facturés sans GE, selon ce qui s'est passé dans le mois :
  - « GE installé non facturé » : la Base GE déclare un GE (type, fabricant ou kVA) alors que le site est facturé sans GE ;
  - « Pure Solar boosté » / « Good Grid en manque secteur » / « Autre sans GE avec carburant » : carburant dans le mois (17/12 : + tickets validés en attente et ponctions reçues)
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
                                     "recue_l": 0.0, "recue_n": 0, "donnee_l": 0.0, "donnee_n": 0, "sources": Counter(), "dests": Counter(),
                                     "dg_h": 0.0, "dse_h": 0.0, "mesure_l": 0.0, "jours_fms": 0})
        ponctions = []
        # tickets ENOC du mois (date de l'opération, sinon de la demande)
        from django.db.models import Q
        for sid, fam, st, qa, qi, qp, qr, src, ref, tst in (
                EQ.objects.filter(Q(actual_operation_at__gte=a, actual_operation_at__lt=b)
                                  | Q(actual_operation_at__isnull=True, requested_at__gte=a, requested_at__lt=b))
                .exclude(site_id_resolved__isnull=True).exclude(site_id_resolved="")
                .values_list("site_id_resolved", "type_family", "raw_status", "actual_quantity_l", "integrated_quantity_l",
                             "approved_quantity_l", "requested_quantity_l", "ponction_source_site_resolved", "enoc_reference",
                             "transfer_status")):
            sid, st = sid.upper(), str(st or "").lower()
            s = sites[sid]
            if fam == "PONCTION":   # site_id = destinataire, site source = celui qui donne le carburant
                if st in REJET:
                    continue
                ferme = st in FAITE
                q = qte(ferme, qa, qi, qp, qr) or 0
                src = (src or "").upper() or None
                s["recue_l"] += q
                s["recue_n"] += 1
                s["sources"][src or "source inconnue"] += q
                if src:
                    sites[src]["donnee_l"] += q
                    sites[src]["donnee_n"] += 1
                    sites[src]["dests"][sid] += q
                ponctions.append({"ticket": ref, "destinataire": sid, "source": src, "statut": st, "faite": ferme, "litres": round(q, 1),
                                  "transfert": tst})
                continue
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
            # carburant dans le mois : livraison clôturée, ticket validé en attente (règle G), ponction reçue, marche GE ou conso mesurée
            carbu = (s["clos_l"] > 0 or s["attente_l"] > 0 or s["recue_l"] > 0 or s["dg_h"] > 0 or s["dse_h"] > 0 or s["mesure_l"] > 0)
            pal = palier(i["statut"]) if i else ABSENT
            if pal == ABSENT and not (carbu or s["donnee_n"]):
                continue
            sp = sous_palier(pal, i and i["details"], bool(i and i["ge"]), carbu)
            entre = s["clos_l"] + s["attente_l"] + s["recue_l"]
            lignes.append({"site": sid, "palier": pal, "sous_palier": sp or "", "details": (i or {}).get("details") or "",
                           "typo": (i or {}).get("typo") or "", "ge_declare": bool(i and i["ge"]), "dans_tableau": bool(i and i["ge"]),
                           "carburant": carbu, "cuve_l": caps.get(sid), "fuel_sensor_jours": s["jours_fms"],
                           "tickets_clos": s["clos_n"], "livre_clos_l": round(s["clos_l"], 1), "tickets_attente": s["attente_n"],
                           "attente_l": round(s["attente_l"], 1), "ponctions_recues": s["recue_n"], "ponction_recue_l": round(s["recue_l"], 1),
                           "ponctions_donnees": s["donnee_n"], "ponction_donnee_l": round(s["donnee_l"], 1),
                           # règle proposée pour un site sans GE et sans cuve : conso = tout ce qui est entré (livré + attente + ponctions)
                           "conso_proposee_l": round(entre, 1) if pal == SANS and not caps.get(sid) and entre > 0 else None,
                           "marche_dg_h": round(s["dg_h"], 1), "marche_dse_h": round(s["dse_h"], 1),
                           "conso_mesuree_l": round(s["mesure_l"], 1),
                           "sources_ponction": ", ".join(f"{k} ({v:.0f} L)" for k, v in s["sources"].most_common()),
                           "destinataires_ponction": ", ".join(f"{k} ({v:.0f} L)" for k, v in s["dests"].most_common()),
                           "autres_tickets": ", ".join(f"{k} ×{n}" for k, n in s["autres"].most_common())})
        par_site = {r["site"]: r for r in lignes}
        for pn in ponctions:
            rs, rd = par_site.get(pn["source"] or ""), par_site.get(pn["destinataire"])
            pn["palier_destinataire"] = (rd["palier"] + (f" › {rd['sous_palier']}" if rd["sous_palier"] else "")) if rd else ABSENT
            pn["palier_source"] = (rs["palier"] + (f" › {rs['sous_palier']}" if rs["sous_palier"] else "")) if rs else ("" if not pn["source"] else ABSENT)
            pn["source_au_tableau"] = bool(rs and rs["dans_tableau"])
            pn["destinataire_au_tableau"] = bool(rd and rd["dans_tableau"])

        w(f"Diagnostic des paliers — {d0:%d/%m/%Y} au {d1:%d/%m/%Y} — Base GE : {fichier} — lecture seule\n")
        groupes = defaultdict(list)
        for r in lignes:
            groupes[(r["palier"], r["sous_palier"])].append(r)
        synthese = []
        ordre_sp = ("", SP_PS, SP_GG, SP_AUTRE, SP_GE, SP_RIEN)
        for (pal, sp) in sorted(groupes, key=lambda k: (ORDRE.index(k[0]), ordre_sp.index(k[1]))):
            synthese.append((pal + (f" › {sp}" if sp else ""), groupes[(pal, sp)]))
        synthese.append(("Total", lignes))
        COLS = (("sites", 7, len), ("au tableau", 11, lambda g: sum(r["dans_tableau"] for r in g)),
                ("avec carb.", 11, lambda g: sum(r["carburant"] for r in g)), ("cuve", 6, lambda g: sum(1 for r in g if r["cuve_l"])),
                ("livré clos (L)", 15, lambda g: L(sum(r["livre_clos_l"] for r in g))), ("en attente (L)", 15, lambda g: L(sum(r["attente_l"] for r in g))),
                ("ponct. reçues (L)", 18, lambda g: L(sum(r["ponction_recue_l"] for r in g))),
                ("ponct. données (L)", 19, lambda g: L(sum(r["ponction_donnee_l"] for r in g))),
                ("marche GE (h)", 14, lambda g: L(sum(r["marche_dg_h"] for r in g))))
        en_tete = f"{'Palier / sous-palier':<50}" + "".join(f"{c:>{n}}" for c, n, _ in COLS)
        w(en_tete)
        w("─" * len(en_tete))
        for lib, g in synthese:
            if lib == "Total":
                w("─" * len(en_tete))
            w(f"{lib[:50]:<50}" + "".join(f"{f(g):>{n}}" for _c, n, f in COLS))

        # ── Conso des sites facturés sans GE ─────────────────────────────────────────────────────────────────────────────
        sans = [r for r in lignes if r["palier"] == SANS and r["sous_palier"] != SP_GE]
        w("\nSites facturés SANS GE (hors « GE installé non facturé », déjà au tableau) — carburant entré dans le mois :")
        for lib, cle in (("livraisons clôturées", "livre_clos_l"), ("tickets validés en attente (règle G)", "attente_l"),
                         ("ponctions reçues d'un autre site", "ponction_recue_l")):
            g = [r for r in sans if r[cle] > 0]
            w(f"  {lib:<42}{len(g):>5} sites {L(sum(r[cle] for r in g)):>9} L")
        prop = [r for r in sans if r["conso_proposee_l"]]
        avec_cuve = [r for r in sans if r["cuve_l"] and (r["livre_clos_l"] + r["attente_l"] + r["ponction_recue_l"]) > 0]
        w(f"  → conso proposée (sans cuve : conso = livré + attente + ponctions) : {len(prop)} sites, "
          f"{L(sum(r['conso_proposee_l'] for r in prop))} L")
        if avec_cuve:
            w(f"  → {len(avec_cuve)} site(s) sans GE AVEC une cuve et du carburant entré : variation de stock à calculer comme les autres")
        conso_ge = sum(r["livre_clos_l"] + r["attente_l"] for r in lignes if r["palier"] == AVEC)
        if conso_ge:
            w(f"  Pour comparaison, entrées des sites facturés avec GE : {L(conso_ge)} L "
              f"(sans GE = {100 * sum(r['conso_proposee_l'] for r in prop) / conso_ge:.1f} %)")

        # ── Ponctions ───────────────────────────────────────────────────────────────────────────────────────────────────
        vers_sans = [pn for pn in ponctions if pn["palier_destinataire"].startswith(SANS)]
        if ponctions:
            w(f"\nPonctions du mois : {len(ponctions)} tickets, {L(sum(pn['litres'] for pn in ponctions))} L "
              f"(faites : {sum(pn['faite'] for pn in ponctions)}, validées non faites : {sum(not pn['faite'] for pn in ponctions)})")
            w(f"  vers des sites facturés sans GE : {len(vers_sans)} tickets, {L(sum(pn['litres'] for pn in vers_sans))} L")
            depuis_tab = [pn for pn in vers_sans if pn["source_au_tableau"]]
            w(f"    dont prises sur un site AU TABLEAU : {len(depuis_tab)} tickets, {L(sum(pn['litres'] for pn in depuis_tab))} L "
              "— aujourd'hui comptées en retrait du site source (sa variation baisse d'autant), jamais en conso du site boosté")
            sans_src = [pn for pn in ponctions if not pn["source"]]
            if sans_src:
                w(f"  ⚠ {len(sans_src)} ponction(s) sans site source connu ({L(sum(pn['litres'] for pn in sans_src))} L)")
            par_src = Counter()
            for pn in vers_sans:
                par_src[pn["palier_source"] or "source inconnue"] += pn["litres"]
            for k, v in par_src.most_common():
                w(f"    source {k:<60}{L(v):>9} L")

        for sp in (SP_PS, SP_GG, SP_AUTRE):
            g = sorted((r for r in lignes if r["sous_palier"] == sp),
                       key=lambda r: -(r["livre_clos_l"] + r["attente_l"] + r["ponction_recue_l"]))
            if not g:
                continue
            w(f"\n{sp} — top {min(o['top'], len(g))} sur {len(g)} (carburant entré) :")
            for r in g[:o["top"]]:
                w(f"  {r['site']:<12} {r['details'][:24]:<24} livré {L(r['livre_clos_l']):>5} L  attente {L(r['attente_l']):>5} L  "
                  f"ponctions {L(r['ponction_recue_l']):>5} L  cuve {('%.0f L' % r['cuve_l']) if r['cuve_l'] else 'aucune':>8}"
                  + (f"  ← {r['sources_ponction'][:60]}" if r["sources_ponction"] else ""))

        # ── Listes à corriger ─────────────────────────────────────────────────────────────────────────────────────────
        base_ge = [r for r in lignes if r["palier"] == AVEC and not r["dans_tableau"]]
        w(f"\nÀ COMPLÉTER DANS LA BASE GE — {len(base_ge)} site(s) facturé(s) AVEC GE mais sans type, fabricant ni kVA "
          "(donc absents du tableau) :")
        for r in base_ge:
            w(f"  {r['site']:<12} {r['details'][:22]:<22} {r['typo'][:22]:<22}"
              + (f"  carburant : livré {L(r['livre_clos_l'])} L, attente {L(r['attente_l'])} L" if r["carburant"] else ""))
        fact = [r for r in lignes if r["sous_palier"] == SP_GE]
        w(f"\nÀ VÉRIFIER AVEC LA FACTURATION — {len(fact)} site(s) avec un GE dans la Base GE mais facturé(s) SANS GE "
          f"({sum(r['carburant'] for r in fact)} avec du carburant dans le mois, {sum(1 for r in fact if r['cuve_l'])} avec une cuve) :")
        for k, n in Counter(r["details"] for r in fact).most_common():
            w(f"  {k:<40}{n:>5} sites")
        hs = [r for r in lignes if r["palier"] == HORS and r["dans_tableau"]]
        if hs:
            w(f"\nHORS SCOPE ESCO AFFICHÉS AU TABLEAU — {len(hs)} site(s) : " + ", ".join(r["site"] for r in hs))

        w("\nLecture : « avec carb. » = livraison clôturée, ticket validé en attente, ponction reçue, marche GE ou conso mesurée "
          "dans le mois. « en attente » = tickets validés non clôturés (comptés comme livraison par la règle G). "
          "Ponction : site du ticket = destinataire, site source = celui qui donne. Rien n'a été écrit.")
        if o["xlsx"] is not None:
            chemin = self.ecrire_xlsx(o["xlsx"], d0, lignes, fichier, synthese, COLS, ponctions, base_ge, fact, hs)
            w(f"\nClasseur écrit : {chemin}")

    def ecrire_xlsx(self, chemin, d0, lignes, fichier, synthese, cols_synth, ponctions, base_ge, fact, hs) -> str:
        from pathlib import Path

        import openpyxl
        from django.conf import settings
        from openpyxl.styles import Font, PatternFill
        from openpyxl.utils import get_column_letter

        p = Path(chemin) if chemin else Path(settings.BASE_DIR) / "data_imports" / f"diag_paliers_{d0:%Y-%m}.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Lisez-moi"
        for t in (f"Diagnostic des paliers de consommation — {d0:%m/%Y} — lecture seule", f"Base GE : {fichier}", "",
                  "Palier : colonne « Statut Site facturé avec ou sans GE » de la Base GE.",
                  "Sous-palier (sites facturés sans GE) : GE installé non facturé ; Pure Solar boosté ; Good Grid en manque secteur ; "
                  "Autre sans GE avec carburant ; Sans carburant.",
                  "Carburant = livraison clôturée, ticket validé en attente (règle G), ponction reçue, marche GE ou conso mesurée.",
                  "Ponction : le site du ticket est le destinataire ; le site source donne le carburant (retrait de sa cuve).",
                  "Conso proposée (site sans GE et sans cuve) = livré + en attente + ponctions reçues : à valider par le Fuel Manager.",
                  "Au tableau = site actuellement affiché dans Suivi Carburant (GE déclaré dans la Base GE).", "",
                  "Feuilles : Synthèse · Sites · Ponctions · Base GE à compléter · Facturation à vérifier · Hors scope au tableau."):
            ws.append([t])
        ws["A1"].font = Font(bold=True, size=13)
        ws.column_dimensions["A"].width = 120

        def feuille(nom, entetes, lignes_):
            f = wb.create_sheet(nom)
            f.append(list(entetes))
            for c in f[1]:
                c.font = Font(bold=True, color="FFFFFF")
                c.fill = PatternFill("solid", fgColor="1F3864")
            for r in lignes_:
                f.append([("Oui" if v else "Non") if isinstance(v, bool) else v for v in r])
            f.freeze_panes = "B2"
            if f.max_row > 1:
                f.auto_filter.ref = f.dimensions
            for i, c in enumerate(entetes, 1):
                f.column_dimensions[get_column_letter(i)].width = max(12, min(48, len(str(c)) + 4))
            return f

        def nombre(v):
            return float(v.replace(" ", "")) if isinstance(v, str) and v.replace(" ", "").replace("-", "").isdigit() else v

        feuille("Synthèse", ["Palier / sous-palier"] + [c for c, _n, _f in cols_synth],
                [[lib] + [nombre(f(g)) for _c, _n, f in cols_synth] for lib, g in synthese])
        cols = list(lignes[0].keys()) if lignes else []
        feuille("Sites", cols, [[r[c] for c in cols] for r in lignes])
        pc = ["ticket", "destinataire", "palier_destinataire", "destinataire_au_tableau", "source", "palier_source", "source_au_tableau",
              "statut", "faite", "litres", "transfert"]
        feuille("Ponctions", pc, [[pn.get(c) for c in pc] for pn in sorted(ponctions, key=lambda x: -x["litres"])])
        bc = ["site", "details", "typo", "carburant", "livre_clos_l", "attente_l", "ponction_recue_l", "cuve_l"]
        feuille("Base GE à compléter", bc, [[r[c] for c in bc] for r in base_ge])
        fc = ["site", "details", "typo", "carburant", "cuve_l", "fuel_sensor_jours", "livre_clos_l", "attente_l", "ponction_recue_l",
              "ponction_donnee_l", "marche_dg_h"]
        feuille("Facturation à vérifier", fc, [[r[c] for c in fc] for r in sorted(fact, key=lambda r: (not r["carburant"], r["site"]))])
        hc = ["site", "typo", "details", "carburant", "livre_clos_l", "attente_l", "marche_dg_h"]
        feuille("Hors scope au tableau", hc, [[r[c] for c in hc] for r in hs])
        p.parent.mkdir(parents=True, exist_ok=True)
        wb.save(p)
        return str(p)

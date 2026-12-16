"""Audit LECTURE SEULE d'un mois sans fichier de clôture (ex. novembre 2026) : pourquoi la variation de stock n'est pas calculable
sur la plupart des sites, et ce qu'on récupérerait en allant chercher les mesures qui existent ailleurs dans le mois.

1. Situation : sites du tableau, variation calculable / négative / n.d., motif.
2. Stock de fin n.d. : pour chaque site, toutes les mesures du 1er du mois au J+15 sont relues (Fuel Sensor des faits journaliers
   en base, refuelings ENOC en base, fichiers de gardiennage, relevés de gardien ENOC déjà en cache — aucune lecture ENOC
   supplémentaire). Classement : mesure admise trouvée à N jours de la fin du mois (hors fenêtre actuelle), Fuel Sensor présent
   mais jamais assez fiable, relevé ENOC inutilisable (0 L, sans cm…), aucune mesure du tout.
3. Stock de début n.d. : motifs.
4. Variations négatives : tickets ENOC de la période NON comptés (rejetés, en attente, ponction, hors dates) qui pourraient
   être la livraison manquante, ou mélange d'instruments.
Rien n'est écrit.

    python manage.py audit_variation_mois --mois 2026-11 [--apres 15] [--brut] [--xlsx [chemin]]

--xlsx : écrit aussi un classeur Excel (défaut data_imports/audit_variation_AAAA-MM.xlsx) : Lisez-moi, Synthèse, Tous les sites,
Stock de fin n.d., Variations négatives, Stock de début n.d.
"""
import calendar
from collections import Counter
from datetime import date, datetime, timedelta

from django.core.management.base import BaseCommand, CommandError

from fuel_tracking.services import stock_initial_sources as S

TRANCHES = ((-15, 1, "dans la fenêtre actuelle (J−15 / J+1)"), (-30, -16, "J−30 à J−16"), (2, 5, "J+2 à J+5"),
            (6, 10, "J+6 à J+10"), (11, 15, "J+11 à J+15"))


def tranche(k: int) -> str:
    """Tranche d'écart (jours) entre la mesure trouvée et le dernier jour du mois."""
    for a, b, lib in TRANCHES:
        if a <= k <= b:
            return lib
    return "plus loin"


def plus_proche(jours: list, cible: date, d0: date | None) -> date | None:
    """Jour le plus proche de la cible (à distance égale : avant la fin du mois), strictement après la date initiale."""
    ok = [x for x in jours if d0 is None or x > d0]
    return min(ok, key=lambda x: (abs((x - cible).days), x > cible)) if ok else None


def cause_negative(neg_l: float, tickets: list, sources: str) -> str:
    """Cause probable d'une variation négative : ticket non compté de quantité suffisante, mélange d'instruments, ou relevé."""
    t = [x for x in tickets if (x.get("qte") or 0) >= 0.5 * abs(neg_l)]
    if t:
        x = max(t, key=lambda x: x["qte"])
        return f"livraison probable non comptée : ticket {x['statut']}"
    if tickets:
        return "tickets non comptés, mais trop petits pour expliquer l'écart"
    a, _, b = sources.partition(" → ")
    if a != b:
        return "aucun ticket : relevé de début et de fin d'instruments différents"
    return "aucun ticket : relevé de début ou de fin à vérifier"


LISEZ_MOI = [
    ("Objet", "Audit en lecture seule de la variation de stock du mois : pourquoi elle n'est pas calculable sur certains sites, ce "
              "qu'on récupérerait en allant chercher les mesures ailleurs dans le mois, et d'où viennent les variations négatives."),
    ("Variation de stock", "stock initial + livraisons (EYDON, Carte Total) + ajouts − retraits − volé − vidangé − stock final."),
    ("Calculable", "stock initial ET stock final connus, variation ≥ 0."),
    ("Négative", "le stock a monté plus que les livraisons enregistrées : livraison absente d'ENOC ou relevé faux."),
    ("n.d.", "non disponible : il manque le stock initial ou le stock final (jamais remplacé par 0)."),
    ("Stock de fin (règle R-08)", "mesure admise (Fuel Sensor fiable, relevé ENOC exploitable) la plus proche du dernier jour du "
                                  "mois, dans la fenêtre J−15 / J+1 (réglage FUEL_PARAM_END_WINDOW)."),
    ("Onglet « Stock de fin n.d. »", "toutes les mesures du 1er du mois au J+15 ont été relues. « Mesure admise trouvée (J+6 à J+10) » "
                                     "= récupérable en élargissant la fenêtre ; « DANS la fenêtre mais non retenue » = à examiner "
                                     "(bug possible) ; « aucune mesure » = il faut un relevé terrain."),
    ("Onglet « Variations négatives »", "tickets ENOC de la période NON comptés (rejetés, en attente, à cheval sur les dates) qui "
                                         "pourraient être la livraison manquante ; sinon instruments différents ou relevé à vérifier."),
    ("Colonne « Baisse sans marche GE »", "simulation (règle NON appliquée, en attente du Fuel Manager) : GE ≤ 24 h, baisse ≥ 100 L et "
                                          "≥ 3 × la conso théorique."),
    ("Avertissement", "Aucune donnée n'est modifiée. Les tranches « récupérables » chiffrent un assouplissement possible, à valider "
                      "par le Fuel Manager avant toute application."),
]


def classeur_audit(mois: str, synthese: list, sites: list, fins: list, negs: list, inis: list):
    """Classeur Excel de l'audit (openpyxl). synthese : [(rubrique, libellé, nombre, litres)] ; les autres : listes de dicts."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    entete = PatternFill("solid", fgColor="1F4E78")

    def feuille(ws, cols, lignes, larg=None):
        ws.append([c for c, _ in cols])
        for c in ws[1]:
            c.font, c.fill = Font(bold=True, color="FFFFFF"), entete
            c.alignment = Alignment(wrap_text=True, vertical="center")
        for ln in lignes:
            ws.append([ln.get(k) for _, k in cols])
        ws.freeze_panes = "B2"
        if lignes:
            ws.auto_filter.ref = ws.dimensions
        for i, (c, k) in enumerate(cols, 1):
            ws.column_dimensions[get_column_letter(i)].width = (larg or {}).get(k, max(12, min(45, len(c) + 2)))

    ws = wb.active
    ws.title = "Lisez-moi"
    ws.append([f"Audit de la variation de stock — {mois}"])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append([])
    for k, v in LISEZ_MOI:
        ws.append([k, v])
        ws.cell(ws.max_row, 1).font = Font(bold=True)
        ws.cell(ws.max_row, 2).alignment = Alignment(wrap_text=True, vertical="top")
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width = 32, 110

    feuille(wb.create_sheet("Synthèse"), [("Rubrique", "rubrique"), ("Constat", "libelle"), ("Sites", "n"), ("Litres", "l")],
            [{"rubrique": a, "libelle": b, "n": c, "l": d} for a, b, c, d in synthese], {"rubrique": 28, "libelle": 80})
    feuille(wb.create_sheet("Tous les sites"),
            [("Site", "site"), ("État", "etat"), ("Variation (L)", "var"), ("Conso théorique (L)", "theo"), ("Var / théo", "ratio"),
             ("Stock initial (L)", "ini"), ("Source stock initial", "ini_src"), ("Stock final (L)", "fin"),
             ("Source stock final", "fin_src"), ("Livraisons (L)", "entrees"), ("dont tickets validés non clôturés (L)", "validees"),
             ("Temps de marche GE (h)", "tm"), ("Source temps de marche", "tm_src"), ("Baisse sans marche GE (simulation)", "baisse"),
             ("Motif si n.d.", "motif"), ("Audit stock de fin", "cas_fin")],
            sites, {"motif": 60, "cas_fin": 50, "ini_src": 28, "fin_src": 28, "tm_src": 24})
    feuille(wb.create_sheet("Stock de fin n.d."),
            [("Site", "site"), ("Constat", "cas"), ("Source trouvée", "source"), ("Date trouvée", "date"),
             ("Écart avec la fin du mois (j)", "jours"), ("Jours avec niveau Fuel Sensor", "fs"),
             ("dont fiables (3 plus proches)", "fs_ok"), ("Jours avec relevé ENOC exploitable", "enoc_ok"),
             ("Jours avec relevé ENOC inutilisable", "enoc_ko"), ("Motif ENOC principal", "enoc_motif"), ("Date initiale", "d0")],
            fins, {"cas": 55, "enoc_motif": 45})
    feuille(wb.create_sheet("Variations négatives"),
            [("Site", "site"), ("Variation (L)", "var"), ("Sources début → fin", "sources"), ("Cause probable", "cause"),
             ("Tickets ENOC non comptés", "tickets")], negs, {"sources": 40, "cause": 60, "tickets": 90})
    feuille(wb.create_sheet("Stock de début n.d."), [("Site", "site"), ("Motif", "motif")], inis, {"motif": 100})
    return wb


class Command(BaseCommand):
    help = "Audit lecture seule : pourquoi la variation de stock du mois n'est pas calculable, et ce qu'on peut récupérer."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM (défaut 2026-11)")
        parser.add_argument("--apres", type=int, default=15, help="Jours après la fin du mois relus (défaut 15)")
        parser.add_argument("--brut", action="store_true", help="Une ligne par site (pour analyse)")
        parser.add_argument("--xlsx", nargs="?", const="", default=None,
                            help="Écrit aussi un classeur Excel (défaut data_imports/audit_variation_AAAA-MM.xlsx)")

    def handle(self, *args, **o):
        from fuel_tracking.models import FuelEnocQualifiedMovement as EQ, FuelSiteDailyFacts as F
        from fuel_tracking.services import fiabilite_capteurs as FC
        from fuel_tracking.views_comparison import _cached_build

        try:
            y, m = (int(x) for x in o["mois"].split("-"))
            a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        except ValueError as exc:
            raise CommandError("--mois attendu au format AAAA-MM") from exc
        rows = _cached_build(a, b, {"date_debut": a.isoformat(), "date_fin": b.isoformat()})["rows"]
        S.enrich(rows, fetch=True)   # même calcul que l'écran (lectures seules)
        fmt = lambda v: f"{v:,.0f}".replace(",", " ")  # noqa: E731
        src = lambda bl: (bl.get("source") or "n.d.").split(" (")[0]  # noqa: E731

        # ── 1. Situation ──
        etat = {}
        for r in rows:
            av = r.get("analyse_variation") or {}
            v = av.get("variation_l")
            etat[r["site_id"]] = "n.d." if v is None else ("négative" if float(v) < 0 else "calculable")
        c = Counter(etat.values())
        print(f"Mois {a:%m/%Y} — sites du tableau : {len(rows)} | variation calculable ≥ 0 : {c['calculable']} | "
              f"négative : {c['négative']} | n.d. : {c['n.d.']}")
        print("  Motifs du « n.d. » :")
        mot = Counter(((r.get("analyse_variation") or {}).get("variation_motif") or "motif n.d.").split(" : ")[0][:80]
                      for r in rows if etat[r["site_id"]] == "n.d.")
        for k, n in mot.most_common(8):
            print(f"    {n:5d}  {k}")

        # ── 2. Stock de fin n.d. : toutes les mesures du mois et du début du mois suivant ──
        nd = [r for r in rows if (r.get("stock_final_sources") or {}).get("retenue_l") is None]
        jours = [a + timedelta(days=i) for i in range((b - a).days + 1 + o["apres"])]
        ids = [r["site_id"] for r in nd]
        pairs = {(s, d) for s in ids for d in jours}
        caps = S.tank_capacities(ids)
        niveaux: dict = {}
        for sid, d, lvl in F.objects.filter(site_id__in=ids, date__in=jours, fms_level_l__isnull=False).values_list("site_id", "date", "fms_level_l"):
            niveaux.setdefault(sid, {}).setdefault(d, set()).add(float(lvl))
        refuels = S._refuel_readings(pairs)
        gfiles = S.guard_file_readings(pairs)
        guards, _ = S._guard_readings(pairs, False)   # cache seulement : aucune lecture ENOC
        # fiabilité Fuel Sensor : seulement pour les 3 jours de niveau les plus proches de la fin du mois, par site
        cand = set()
        for sid, dd in niveaux.items():
            ok = [d for d, v in dd.items() if len(v) == 1 and S.stock_plausible(next(iter(v)), caps.get(sid))[0]]
            cand |= {(sid, d) for d in sorted(ok, key=lambda d: abs((d - b).days))[:3]}
        fiab, ferr = S._fms_reliabilities(cand, True)
        statuts = FC.statuts()
        res, brut, fins_x = [], [], []
        for r in nd:
            sid, st = r["site_id"], r["stock"]
            d0 = S._day(st.get("date_initial"))
            cap = caps.get(sid)
            fs_jours = [d for d, v in (niveaux.get(sid) or {}).items() if len(v) == 1 and S.stock_plausible(next(iter(v)), cap)[0]]
            fs_ok = [d for d in fs_jours if (sid, d) in cand and S.fms_final_retenable(fiab, sid, d, True, statuts)[0]]
            en_jours, en_ko = [], Counter()
            for d in jours:
                g, rf, gf = guards.get((sid, d)), refuels.get((sid, d)), gfiles.get((sid, d))
                if not (g or rf or gf):
                    continue
                lit, motif = S.enoc_litres_retenables(S.enoc_reading(g, rf, gf), None)
                if lit is not None and S.stock_plausible(lit, cap)[0]:
                    en_jours.append(d)
                else:
                    en_ko[(motif or "hors capacité").split(" (")[0][:70]] += 1
            best = plus_proche(fs_ok + en_jours, b, d0)
            if best is not None:
                k = (best - b).days
                quoi = "Fuel Sensor fiable" if best in fs_ok else "relevé ENOC"
                cas = f"mesure admise trouvée ({tranche(k)})"
                if tranche(k).startswith("dans la fenêtre"):
                    cas = "mesure admise DANS la fenêtre mais non retenue (à examiner)"
            elif fs_jours:
                quoi, k, cas = "Fuel Sensor", None, ("Fuel Sensor présent, fiabilité non lue (Snowflake)" if ferr
                                                     else "Fuel Sensor présent mais pas assez fiable (3 jours les plus proches)")
            elif en_ko:
                quoi, k, cas = "ENOC", None, f"relevés ENOC tous inutilisables ({en_ko.most_common(1)[0][0]})"
            else:
                quoi, k, cas = None, None, "aucune mesure du 1er du mois au J+" + str(o["apres"])
            res.append((cas, quoi, k))
            fins_x.append({"site": sid, "cas": cas, "source": quoi, "date": best.isoformat() if best else None, "jours": k,
                           "fs": len(fs_jours), "fs_ok": len(fs_ok), "enoc_ok": len(en_jours), "enoc_ko": sum(en_ko.values()),
                           "enoc_motif": en_ko.most_common(1)[0][0] if en_ko else None, "d0": d0.isoformat() if d0 else None})
            brut.append(f"F;{sid};{cas};{quoi or ''};{'' if k is None else k};{len(fs_jours)};{len(fs_ok)};{len(en_jours)};"
                        f"{sum(en_ko.values())};{d0 or ''}")
        print(f"\nStock de fin n.d. : {len(nd)} sites — mesures relues du {a:%d/%m} au {jours[-1]:%d/%m/%Y} :")
        for k, n in Counter(x[0] for x in res).most_common():
            print(f"    {n:5d}  {k}")
        trouves = [x for x in res if x[2] is not None]
        if trouves:
            print("  Mesures admises trouvées, par source :", dict(Counter(x[1] for x in trouves)))
        if ferr:
            print(f"  Attention : fiabilité Fuel Sensor partiellement lue ({ferr})")

        # ── 3. Stock de début n.d. ──
        ini_nd = [r for r in rows if (r.get("stock_initial_sources") or {}).get("retenue_l") is None]
        print(f"\nStock de début n.d. : {len(ini_nd)} sites — motifs :")
        for k, n in Counter(((r.get("stock_initial_sources") or {}).get("retenue_motif") or "motif n.d.")[:90]
                            for r in ini_nd).most_common(6):
            print(f"    {n:5d}  {k}")

        # ── 4. Variations négatives : tickets non comptés ──
        neg = [r for r in rows if etat[r["site_id"]] == "négative"]
        tz = __import__("django.utils.timezone", fromlist=["x"]).get_current_timezone()
        causes = Counter()
        lignes_neg, negs_x = [], []
        for r in neg:
            sid, rv = r["site_id"], r.get("ravitaillement") or {}
            d0, d1 = S._day(rv.get("debut")), S._day(rv.get("fin"))
            v = float(r["analyse_variation"]["variation_l"])
            tickets = []
            if d0 and d1:
                lo = datetime.combine(d0 - timedelta(days=5), datetime.min.time(), tz)
                hi = datetime.combine(d1 + timedelta(days=6), datetime.min.time(), tz)
                for ref, stt, integ, cause, fam, appr, qint, w1, w2, w3 in (
                        EQ.objects.filter(site_id_resolved=sid).exclude(type_family="PONCTION")
                        .values_list("enoc_reference", "raw_status", "integration_status", "non_integration_cause", "type_family",
                                     "approved_quantity_l", "integrated_quantity_l", "accounting_at", "actual_operation_at", "approved_at")):
                    w = w1 or w2 or w3
                    if not w or not (lo <= w < hi):
                        continue
                    dans = datetime.combine(d0, datetime.min.time(), tz) < w <= datetime.combine(d1, datetime.min.time(), tz)
                    compte = dans and (integ == "INTEGRE" or (str(stt).lower() == "validated" and cause == "DEMANDE_NON_EXECUTEE"))
                    if compte:
                        continue
                    q = float(qint or appr or 0)
                    tickets.append({"ref": ref, "qte": q, "statut": f"{ref} {stt}/{integ}{'' if dans else ' hors dates'} {q:.0f} L"})
            sources = f"{src(r.get('stock_initial_sources') or {})} → {src(r.get('stock_final_sources') or {})}"
            cz = cause_negative(v, tickets, sources)
            causes[cz.split(" : ticket")[0]] += 1
            negs_x.append({"site": sid, "var": round(v), "sources": sources, "cause": cz,
                           "tickets": ", ".join(t["statut"] for t in tickets) or None})
            lignes_neg.append((v, f"    {sid:10s} {fmt(v):>6} L | {sources} | {cz}"
                                  + (f" | autres : {', '.join(t['statut'] for t in tickets[:3])}" if tickets else "")))
        print(f"\nVariations négatives : {len(neg)} sites, {fmt(sum(x[0] for x in lignes_neg))} L — cause probable :")
        for k, n in causes.most_common():
            print(f"    {n:5d}  {k}")
        for _, ligne in sorted(lignes_neg)[:25]:
            print(ligne)
        if o["xlsx"] is not None:
            from pathlib import Path

            from django.conf import settings

            from fuel_tracking.management.commands.diag_variation_excedent import baisse_sans_marche

            cas_fin = {x["site"]: x["cas"] for x in fins_x}
            sites_x = []
            for r in rows:
                av, rv, e = r.get("analyse_variation") or {}, r.get("ravitaillement") or {}, r.get("estimation_theorique") or {}
                ini, fin = r.get("stock_initial_sources") or {}, r.get("stock_final_sources") or {}
                v, t = av.get("variation_l"), av.get("conso_theorique_retenue_l")
                tm = e.get("tm_retenu_h")
                ent = None if not rv.get("source") else round(sum(float(rv.get(k) or 0) for k in ("eydon_l", "carte_total_l")))
                bs = None
                if v is not None and t is not None and float(v) >= 0:
                    bs = "oui" if baisse_sans_marche({"theo": float(t), "var": float(v), "tm_h": None if tm is None else float(tm)}, 24, 3) else "non"
                sites_x.append({"site": r["site_id"], "etat": etat[r["site_id"]], "var": None if v is None else round(float(v)),
                                "theo": None if t is None else round(float(t)),
                                "ratio": round(float(v) / float(t), 2) if v is not None and t and float(t) > 0 else None,
                                "ini": None if ini.get("retenue_l") is None else round(float(ini["retenue_l"])), "ini_src": ini.get("source"),
                                "fin": None if fin.get("retenue_l") is None else round(float(fin["retenue_l"])), "fin_src": fin.get("source"),
                                "entrees": ent, "validees": rv.get("dont_validees_non_cloturees_l"),
                                "tm": None if tm is None else round(float(tm), 1), "tm_src": e.get("tm_source"), "baisse": bs,
                                "motif": av.get("variation_motif") if v is None else None, "cas_fin": cas_fin.get(r["site_id"])})
            syn = [("Situation", "Sites du tableau", len(rows), None),
                   ("Situation", "Variation calculable (≥ 0)", c["calculable"],
                    round(sum(x["var"] for x in sites_x if x["etat"] == "calculable"))),
                   ("Situation", "Variation négative", c["négative"], round(sum(x["var"] for x in sites_x if x["etat"] == "négative"))),
                   ("Situation", "Variation n.d.", c["n.d."], None)]
            syn += [("Motif du n.d.", k, n, None) for k, n in mot.most_common()]
            syn += [("Stock de fin n.d.", k, n, None) for k, n in Counter(x["cas"] for x in fins_x).most_common()]
            syn += [("Stock de début n.d.", k, n, None) for k, n in
                    Counter(((r.get("stock_initial_sources") or {}).get("retenue_motif") or "motif n.d.")[:120] for r in ini_nd).most_common()]
            syn += [("Variations négatives", k, n, round(sum(x["var"] for x in negs_x if x["cause"].split(" : ticket")[0] == k)))
                    for k, n in causes.most_common()]
            bs = [x for x in sites_x if x["baisse"] == "oui"]
            syn.append(("Baisse sans marche GE (simulation)", "GE ≤ 24 h, baisse ≥ 100 L et ≥ 3 × théorique", len(bs),
                        sum(x["var"] for x in bs)))
            inis_x = [{"site": r["site_id"], "motif": (r.get("stock_initial_sources") or {}).get("retenue_motif")} for r in ini_nd]
            chemin = Path(o["xlsx"] or Path(getattr(settings, "BASE_DIR", ".")) / "data_imports" / f"audit_variation_{o['mois']}.xlsx")
            chemin.parent.mkdir(parents=True, exist_ok=True)
            classeur_audit(f"{a:%m/%Y}", syn, sites_x, fins_x, negs_x, inis_x).save(chemin)
            print(f"\nClasseur Excel écrit : {chemin}")
        if o["brut"]:
            print("--- DONNÉES BRUTES ---")
            print("F;site;cas;source;jours_vs_fin;jours_fs;jours_fs_fiables;jours_enoc_ok;jours_enoc_ko;date_initiale")
            print("\n".join(brut))
            print("--- FIN ---")
        print("\nRien n'a été modifié.")

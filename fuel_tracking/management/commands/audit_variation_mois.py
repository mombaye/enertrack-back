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

    python manage.py audit_variation_mois --mois 2026-11 [--apres 15] [--brut]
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


class Command(BaseCommand):
    help = "Audit lecture seule : pourquoi la variation de stock du mois n'est pas calculable, et ce qu'on peut récupérer."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM (défaut 2026-11)")
        parser.add_argument("--apres", type=int, default=15, help="Jours après la fin du mois relus (défaut 15)")
        parser.add_argument("--brut", action="store_true", help="Une ligne par site (pour analyse)")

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
        res, brut = [], []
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
        lignes_neg = []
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
            lignes_neg.append((v, f"    {sid:10s} {fmt(v):>6} L | {sources} | {cz}"
                                  + (f" | autres : {', '.join(t['statut'] for t in tickets[:3])}" if tickets else "")))
        print(f"\nVariations négatives : {len(neg)} sites, {fmt(sum(x[0] for x in lignes_neg))} L — cause probable :")
        for k, n in causes.most_common():
            print(f"    {n:5d}  {k}")
        for _, ligne in sorted(lignes_neg)[:25]:
            print(ligne)
        if o["brut"]:
            print("--- DONNÉES BRUTES ---")
            print("F;site;cas;source;jours_vs_fin;jours_fs;jours_fs_fiables;jours_enoc_ok;jours_enoc_ko;date_initiale")
            print("\n".join(brut))
            print("--- FIN ---")
        print("\nRien n'a été modifié.")

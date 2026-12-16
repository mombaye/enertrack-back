"""Diagnostic LECTURE SEULE : tickets de refueling ENOC (Carte Total, Camion) de la fenêtre du relevé de fin, et pourquoi ils
sont, ou ne sont pas, retenus comme stock de fin (colonne « Source de donnée de stock » = Refueling ENOC).

Pour chaque site qui a un ticket dans la fenêtre (PARAM_END_WINDOW autour du dernier jour du mois), le programme refait le
calcul de l'écran puis classe le site : retenu en Refueling ENOC, autre source retenue (Fuel Sensor, gardiennage), autre date
de fin, ticket à la date de début, valeur écartée, site hors tableau, ou aucun ticket exploitable (et pourquoi). Rien n'est
écrit (ni base, ni Snowflake, ni ENOC).

    python manage.py diag_stock_final_enoc --mois 2026-11
"""
import calendar
import re
from collections import Counter
from datetime import date, datetime, timedelta

from django.core.management.base import BaseCommand, CommandError

from fuel_tracking.services import stock_initial_sources as S

RETENU = "1 retenu en Refueling ENOC"
AUTRE_SOURCE = "2 ticket exploitable, mais une autre source est retenue à la date de fin"
AUTRE_DATE = "3 ticket exploitable, mais la date de fin retenue est un autre jour"
AVANT_DEBUT = "4 ticket exploitable, mais à la date de début ou avant (jamais pris comme fin)"
ECARTE = "5 ticket exploitable à la date de fin, mais valeur écartée"
HORS_TABLEAU = "6 site absent du tableau Suivi Conso (pas de GE ou hors périmètre)"
INEXPLOITABLE = "7 aucun ticket exploitable (aucun niveau mesuré)"


def classer(sid: str, row: dict | None, exploitables: dict, motifs: list) -> tuple[str, str]:
    """(catégorie, détail) d'un site qui a au moins un ticket de refueling dans la fenêtre.
    exploitables : jour → (litres, réf. du ticket) des jours où un ticket donne une valeur retenable ; motifs : raisons des
    tickets écartés. row : ligne enrichie du tableau (None = site absent du tableau)."""
    if row is None:
        return HORS_TABLEAU, ""
    if not exploitables:
        return INEXPLOITABLE, (Counter(motifs).most_common(1)[0][0] if motifs else "ticket sans niveau")
    sf = row.get("stock_final_sources") or {}
    jours = ", ".join(f"{d:%d/%m} {v[1]} ({v[0]:g} L)" for d, v in sorted(exploitables.items()))
    if sf.get("source") == S.SRC_REFUEL:
        return RETENU, jours
    df = S._day(sf.get("date"))
    if sf.get("retenue_l") is not None and df in exploitables:
        return AUTRE_SOURCE, f"{sf.get('source')} retenu le {df:%d/%m} ({sf['retenue_l']:g} L) ; ticket : {jours}"
    d0 = S._day((row.get("stock") or {}).get("date_initial"))
    if d0 is not None and all(d <= d0 for d in exploitables):
        return AVANT_DEBUT, f"date de début {d0:%d/%m} ; ticket : {jours}"
    if df not in exploitables:
        quoi = f"{sf.get('source')} ({sf['retenue_l']:g} L)" if sf.get("retenue_l") is not None else "stock n.d."
        return AUTRE_DATE, f"date de fin {df:%d/%m} : {quoi} ; ticket : {jours}" if df else f"date de fin absente ; ticket : {jours}"
    raison = (sf.get("enoc_ecarte_motif") or "; ".join(sf.get("hors_capacite_motifs") or [])
              or ("variation négative (option B / F)" if sf.get("estime_ecarte_l") is not None
                  or sf.get("fms_incoherent_ecarte_l") is not None else None) or sf.get("retenue_motif") or "motif n.d.")
    return ECARTE, f"{raison} ; ticket : {jours}"


def sans_ref(motif: str) -> str:
    """Motif sans la référence du ticket, pour regrouper : « niveau avant 0 L sans hauteur (FUEL-261205-TW) » → sans « (…) »."""
    return re.sub(r"\s*\(?\b(?:FUEL|SUIVI)-[\w-]+\)?", "", motif or "").strip(" :") or "motif n.d."


def raison_hors_tableau(sid: str, sf: tuple | None, bge: set, ids: set) -> str:
    """Pourquoi un site ravitaillé par ENOC n'est pas dans le tableau Suivi Conso (périmètre : GE selon l'inventaire Snowflake,
    Base GE, stock des fichiers de clôture ; un site sans GE selon Snowflake est retiré)."""
    u = sid.upper()
    if u in ids:
        return "identifiant écrit autrement dans le tableau (majuscules / minuscules)"
    if sf is None:
        return "inventaire Snowflake jamais synchronisé"
    if u in bge:
        return "dans la Base GE mais retiré du tableau (filtre)"
    if u in sf[0] and u not in sf[1]:
        return "inventaire Snowflake : aucun GE déclaré (dg_count = 0) et absent de la Base GE — pourtant ravitaillé"
    return "inconnu de l'inventaire Snowflake et de la Base GE (identifiant ENOC à vérifier)"


def tickets_fenetre(a: date, b: date) -> dict:
    """Site → (jour → (litres, réf.), [motifs]) pour les tickets de refueling ENOC des jours a..b (copie ENOC de NOTRE base)."""
    from django.db.models import Q
    from django.utils import timezone

    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ

    lo = timezone.make_aware(datetime.combine(a, datetime.min.time()) - timedelta(days=1))
    hi = timezone.make_aware(datetime.combine(b, datetime.min.time()) + timedelta(days=2))
    win = Q()
    for f in ("requested_at", "actual_operation_at", "planned_at", "approved_at"):
        win |= Q(**{f"{f}__gte": lo, f"{f}__lt": hi})
    movs = (EQ.objects.filter(win, type_family__in=S.REFUEL_FAMILIES).exclude(site_id_resolved__isnull=True)
            .values("id", "site_id_resolved", "enoc_reference", "type_family", "raw_status", "requested_at", "actual_operation_at",
                    "planned_at", "approved_at", "tank_level_before_l", "tank_level_before_cm", "tank_level_after_l",
                    "tank_level_after_cm", "actual_quantity_l", "approved_quantity_l", "generator_hourmeter_before_h",
                    "generator_hourmeter_after_h", "field_sources", "comment"))
    out: dict = {}
    for (sid, d), refuels in S.refuel_readings(movs).items():
        if not a <= d <= b:
            continue
        ok, motifs = out.setdefault(sid, ({}, []))
        g = S.enoc_reading(None, refuels)
        v, motif = S.enoc_litres_retenables(g, None)
        if v is not None:
            ok[d] = (v, (g.get("releve") or {}).get("ref") or "")
        else:
            motifs.extend([motif] if motif else (g.get("ecartes") or ["ticket sans niveau"]))
    return out


def lignes_brutes(a: date, b: date, res: dict, par_site: dict) -> list[str]:
    """Données de prod en lignes courtes « ; » (option --brut), à comparer hors serveur avec un export ENOC :
      S;site;dans le tableau (1/0);cas (1-7);source du stock de fin;litres;date de fin
      T;réf.;site;statut;famille;avant L;avant cm;après L;après cm;approuvé;livré;jour de l'opération (ou de la demande)
    Tickets : toutes familles (ponctions comprises) et tous statuts de la fenêtre."""
    from django.db.models import Q
    from django.utils import timezone

    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ

    f = lambda v: "" if v is None else (f"{float(v):g}" if not isinstance(v, str) else v)  # noqa: E731
    out = []
    for sid, (cat, _) in sorted(res.items()):
        sf = (par_site.get(sid) or {}).get("stock_final_sources") or {}
        out.append(";".join(["S", sid, "1" if sid in par_site else "0", cat[0], sf.get("source") or "", f(sf.get("retenue_l")),
                             sf.get("date") or ""]))
    lo = timezone.make_aware(datetime.combine(a, datetime.min.time()))
    hi = timezone.make_aware(datetime.combine(b, datetime.min.time()) + timedelta(days=1))
    win = Q()
    for c in ("requested_at", "actual_operation_at", "planned_at", "approved_at"):
        win |= Q(**{f"{c}__gte": lo, f"{c}__lt": hi})
    for m in (EQ.objects.filter(win).order_by("site_id_resolved", "enoc_reference")
              .values("enoc_reference", "site_id_resolved", "raw_status", "type_family", "tank_level_before_l", "tank_level_before_cm",
                      "tank_level_after_l", "tank_level_after_cm", "approved_quantity_l", "actual_quantity_l", "actual_operation_at",
                      "requested_at")):
        t = m["actual_operation_at"] or m["requested_at"]
        out.append(";".join(["T", m["enoc_reference"] or "", m["site_id_resolved"] or "", m["raw_status"] or "", m["type_family"] or "",
                             *(f(m[k]) for k in ("tank_level_before_l", "tank_level_before_cm", "tank_level_after_l",
                                                 "tank_level_after_cm", "approved_quantity_l", "actual_quantity_l")),
                             timezone.localtime(t).date().isoformat() if t else ""]))
    return out


class Command(BaseCommand):
    help = "Diagnostic lecture seule : pourquoi les tickets ENOC de fin de mois sont, ou non, retenus comme stock de fin."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM (défaut 2026-11)")
        parser.add_argument("--brut", action="store_true",
                            help="Ajoute les données de prod en lignes courtes (sites S;… et tickets T;…) pour comparer avec un export ENOC")

    def handle(self, *args, **o):
        from fuel_tracking.views_comparison import _cached_build

        try:
            y, m = (int(x) for x in o["mois"].split("-"))
            a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        except ValueError as exc:
            raise CommandError("--mois attendu au format AAAA-MM") from exc
        rows = _cached_build(a, b, {"date_debut": a.isoformat(), "date_fin": b.isoformat()})["rows"]
        S.enrich(rows, fetch=True)   # même calcul que l'écran (lectures seules)
        par_site = {r["site_id"]: r for r in rows}
        lo, hi = S.end_window()
        fa, fb = b + timedelta(days=lo), b + timedelta(days=hi)
        tk = tickets_fenetre(fa, fb)
        res = {sid: classer(sid, par_site.get(sid), ok, motifs) for sid, (ok, motifs) in tk.items()}
        src = Counter((r.get("stock_final_sources") or {}).get("source") for r in rows)
        print(f"Mois {a:%m/%Y} — {len(rows)} sites au tableau ; « Refueling ENOC » en source du stock de fin : {src.get(S.SRC_REFUEL, 0)}")
        print(f"Tickets de refueling ENOC (Carte Total, Camion ; ponctions exclues) du {fa:%d/%m/%Y} au {fb:%d/%m/%Y} : "
              f"{len(tk)} sites, dont {sum(1 for ok, _ in tk.values() if ok)} avec au moins un ticket exploitable\n")
        cats = Counter(c for c, _ in res.values())
        for c in sorted(cats):
            print(f"  {cats[c]:5d}  {c}")
        motifs = Counter(sans_ref(d) for c, d in res.values() if c == INEXPLOITABLE)
        if motifs:
            print("\n  Pourquoi aucun ticket exploitable (7) :")
            for mo, n in motifs.most_common(6):
                print(f"    {n:5d}  {mo}")
        hors = sorted(sid for sid, (c, _) in res.items() if c == HORS_TABLEAU)
        if hors:
            from fuel_tracking.services.base_ge import latest_sites
            from fuel_tracking.services.conso_comparison import snowflake_sites

            sf, bge, ids = snowflake_sites(), {x.upper() for x in latest_sites()}, {r["site_id"].upper() for r in rows}
            pq = {sid: raison_hors_tableau(sid, sf, bge, ids) for sid in hors}
            print(f"\n  Sites ravitaillés absents du tableau (6) — pourquoi :")
            for mo, k in Counter(pq.values()).most_common():
                print(f"    {k:5d}  {mo}")
            print("    Détail (✔ = au moins un ticket exploitable) :")
            for sid in hors:
                print(f"    {sid:12s} {'✔' if tk[sid][0] else ' '} {pq[sid]}")
        for c in (AUTRE_SOURCE, AUTRE_DATE, AVANT_DEBUT, ECARTE):
            sites = sorted((sid, d) for sid, (cc, d) in res.items() if cc == c)
            if sites:
                print(f"\n  {c} :")
                for sid, d in sites:
                    print(f"    {sid:12s} {d}")
        if o.get("brut"):
            print("\n--- DONNÉES BRUTES (copier tout ce qui suit) ---")
            print("S;site;tableau;cas;source;litres;date_fin")
            print("T;ref;site;statut;famille;avant_l;avant_cm;apres_l;apres_cm;approuve;livre;jour")
            for line in lignes_brutes(fa, fb, res, par_site):
                print(line)
            print("--- FIN ---")
        print("\nRien n'a été modifié.")

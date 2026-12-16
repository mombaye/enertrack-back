"""Diagnostic LECTURE SEULE : tickets de refueling ENOC (Carte Total, Camion) de la fenêtre du relevé de fin, et pourquoi ils
sont, ou ne sont pas, retenus comme stock de fin (colonne « Source de donnée de stock » = Refueling ENOC).

Pour chaque site qui a un ticket dans la fenêtre (PARAM_END_WINDOW autour du dernier jour du mois), le programme refait le
calcul de l'écran puis classe le site : retenu en Refueling ENOC, autre source retenue (Fuel Sensor, gardiennage), autre date
de fin, ticket à la date de début, valeur écartée, site hors tableau, ou aucun ticket exploitable (et pourquoi). Rien n'est
écrit (ni base, ni Snowflake, ni ENOC).

    python manage.py diag_stock_final_enoc --mois 2026-11
"""
import calendar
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


class Command(BaseCommand):
    help = "Diagnostic lecture seule : pourquoi les tickets ENOC de fin de mois sont, ou non, retenus comme stock de fin."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM (défaut 2026-11)")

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
        motifs = Counter(d for c, d in res.values() if c == INEXPLOITABLE)
        if motifs:
            print("\n  Pourquoi aucun ticket exploitable (7) :")
            for mo, n in motifs.most_common(6):
                print(f"    {n:5d}  {mo}")
        for c in (AUTRE_SOURCE, AUTRE_DATE, AVANT_DEBUT, ECARTE):
            sites = sorted((sid, d) for sid, (cc, d) in res.items() if cc == c)
            if sites:
                print(f"\n  {c} :")
                for sid, d in sites:
                    print(f"    {sid:12s} {d}")
        print("\nRien n'a été modifié.")

# scripts/diag_variations_negatives.py — LECTURE SEULE (base EnerTrack, ENOC et Snowflake jamais modifiés ; aucun nom de personne)
"""
Pourquoi des sites ont-ils une variation de stock NÉGATIVE (stock final > stock initial + livraisons) ?

Refait le calcul de l'écran (mêmes fonctions : _cached_build + enrich) puis, pour chaque site en variation négative, cherche
dans la copie ENOC (FuelEnocQualifiedMovement) les livraisons de la période qui ne sont PAS comptées, classées par cause :

  A  livraison le jour du relevé de fin (ou après minuit du jour final) : la période des livraisons s'arrête à 00:00 du jour
     final, alors que le relevé de fin peut être pris après la livraison du jour ;
  B  livraison faite dans la période mais dont la date comptable est hors période (comptée le mois suivant / précédent) ;
  C  livraison dans la période mais non intégrée au stock (statut d'intégration ≠ INTEGRE) ;
  puis, si les livraisons non comptées n'expliquent pas l'écart : source du relevé de fin / de début à vérifier.

« Expliqué » = la variation devient ≥ 0 en ajoutant les litres non comptés. Rien n'est corrigé : sert à décider la règle.

Usage (prod) :
  docker compose exec -T -e DIAG_MOIS=2026-11 web python manage.py shell < scripts/diag_variations_negatives.py
"""
import calendar
import os
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from django.db.models import Q
from django.utils import timezone

from fuel_tracking.models import FuelEnocQualifiedMovement as EQ
from fuel_tracking.services import stock_initial_sources as S
from fuel_tracking.views_comparison import _cached_build

y, m = map(int, os.environ.get("DIAG_MOIS", "2026-11").split("-"))
a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
rows = _cached_build(a, b, {"date_debut": a.isoformat(), "date_fin": b.isoformat()})["rows"]
S.enrich(rows, fetch=True)

neg = []
for r in rows:
    av = r.get("analyse_variation") or {}
    v = av.get("variation_l")
    rv = r.get("ravitaillement") or {}
    if v is not None and v < 0 and rv.get("debut") and rv.get("fin"):
        neg.append((r, float(v), date.fromisoformat(rv["debut"]), date.fromisoformat(rv["fin"])))
print(f"Mois {a:%m/%Y} — sites du tableau : {len(rows)} ; variation négative : {len(neg)} sites "
      f"({sum(v for _, v, _, _ in neg):,.0f} L)".replace(",", " "))

tz = timezone.get_current_timezone()
at = lambda d: timezone.make_aware(datetime.combine(d, datetime.min.time()), tz)  # noqa: E731
loc = lambda t: timezone.localtime(t) if t else None  # noqa: E731
sites = {r["site_id"] for r, _, _, _ in neg}
lo = min(d0 for *_, d0, _ in neg) - timedelta(days=2) if neg else a
hi = max(d1 for *_, d1 in neg) + timedelta(days=3) if neg else b
win = Q()
for f in ("actual_operation_at", "accounting_at"):
    win |= Q(**{f"{f}__gte": at(lo), f"{f}__lt": at(hi)})
tickets = defaultdict(list)
for t in (EQ.objects.filter(win, site_id_resolved__in=sites).exclude(type_family="PONCTION")
          .values("site_id_resolved", "enoc_reference", "type_family", "raw_status", "integration_status", "accounting_at",
                  "actual_operation_at", "integrated_quantity_l", "actual_quantity_l")):
    tickets[t["site_id_resolved"]].append(t)

# Ponctions (transferts entre sites) où le site est destinataire (site de la demande) ou source (« Site source » ENOC)
ponctions = defaultdict(list)
for t in (EQ.objects.filter(win, type_family="PONCTION").filter(Q(site_id_resolved__in=sites) | Q(ponction_source_site_resolved__in=sites))
          .values("site_id_resolved", "ponction_source_site_resolved", "enoc_reference", "raw_status", "transfer_status",
                  "accounting_at", "approved_quantity_l", "tank_level_before_l", "tank_level_after_l", "source_level_before_l",
                  "source_level_after_l")):
    for sid_p, role in ((t["site_id_resolved"], "destinataire"), (t["ponction_source_site_resolved"], "source")):
        if sid_p in sites:
            ponctions[sid_p].append((role, t))

causes = Counter()
litres = Counter()
lignes = []
for r, v, d0, d1 in sorted(neg, key=lambda x: x[1]):
    sid = r["site_id"]
    t0, t1 = at(d0), at(d1)
    fin = r.get("stock_final_sources") or {}
    ini = r.get("stock_initial_sources") or {}
    rel = ((fin.get("releve_enoc") or {}).get("releve") or {})
    h_fin = rel.get("heure")   # heure locale naïve « AAAA-MM-JJTHH:MM »
    manque = []
    for t in tickets.get(sid, []):
        q = t["integrated_quantity_l"] if t["integrated_quantity_l"] is not None else t["actual_quantity_l"]
        if q is None or str(t["raw_status"] or "").lower() in S.REFUEL_REJECTED:
            continue
        q = abs(float(q))
        real, acc = t["actual_operation_at"], t["accounting_at"]
        quand = acc or real
        compte = t["integration_status"] == "INTEGRE" and quand is not None and t0 < quand <= t1
        if compte:
            continue
        hr = loc(real).replace(tzinfo=None).isoformat(timespec="minutes") if real is not None else None
        if real is not None and loc(real).date() == d1 and (h_fin is None or hr <= h_fin):
            manque.append(("A", q, t["enoc_reference"], f"livraison le {loc(real):%d/%m %H:%M}, jour du relevé de fin"))
        elif real is not None and t0 < real <= t1 and t["integration_status"] == "INTEGRE":
            manque.append(("B", q, t["enoc_reference"], f"faite le {loc(real):%d/%m}, date comptable {loc(acc):%d/%m}" if acc else "date comptable absente"))
        elif real is not None and t0 < real <= t1:
            manque.append(("C", q, t["enoc_reference"], f"faite le {loc(real):%d/%m}, intégration « {t['integration_status']} »"))
    total = sum(q for _, q, _, _ in manque)
    if manque and v + total >= -1:
        cause = "+".join(sorted({c for c, *_ in manque}))
    elif manque:
        cause = "partiel " + "+".join(sorted({c for c, *_ in manque}))
    else:
        cause = f"relevé à vérifier (fin : {fin.get('source') or 'n.d.'})"
    causes[cause] += 1
    litres[cause] += v
    rv = r.get("ravitaillement") or {}
    entrees = {k: rv.get(k) for k in S.RAV_KEYS if rv.get(k)}
    autour = []
    for t in sorted(tickets.get(sid, []), key=lambda t: t["actual_operation_at"] or t["accounting_at"]):
        q = t["integrated_quantity_l"] if t["integrated_quantity_l"] is not None else t["actual_quantity_l"]
        autour.append(f"{t['enoc_reference']} {t['type_family']} « {t['raw_status']} » {t['integration_status']} "
                      f"op {loc(t['actual_operation_at']):%d/%m %H:%M} " if t["actual_operation_at"] else
                      f"{t['enoc_reference']} {t['type_family']} « {t['raw_status']} » {t['integration_status']} op — ")
        autour[-1] += (f"compta {loc(t['accounting_at']):%d/%m} " if t["accounting_at"] else "compta — ") + (f"{float(q):g} L" if q is not None else "qté —")
    releve = {k: rel.get(k) for k in ("type", "ref", "heure", "quantite_l", "cloture") if rel.get(k) is not None}
    lignes.append((sid, v, d0, d1, ini.get("source"), ini.get("retenue_l"), fin.get("source"), fin.get("retenue_l"), cause, manque,
                   entrees, rv.get("corrections_refueling"), releve, autour))

print("\nCauses (nombre de sites, Σ variation négative) :")
for c, n in causes.most_common():
    print(f"  {n:4d}  {litres[c]:>10,.0f} L  {c}".replace(",", " "))
print("\nA = livraison le jour du relevé de fin non comptée ; B = date comptable hors période ; C = livraison non intégrée.")
print("\nDétail par site (variation, période, stock initial → final et sources, livraisons non comptées) :")
for sid, v, d0, d1, si, li, sf, lf, cause, manque, entrees, corr, releve, autour in lignes:
    print(f"  {sid:10s} {v:>8,.0f} L  {d0:%d/%m}→{d1:%d/%m}  ini {li if li is not None else 'n.d.'} L ({si})  "
          f"fin {lf if lf is not None else 'n.d.'} L ({sf})  → {cause}".replace(",", " "))
    for c, q, ref, txt in manque:
        print(f"        {c} {q:>7,.0f} L  {ref}  {txt}".replace(",", " "))
    print(f"        entrées comptées : {entrees or 'aucune'} ; corrections refueling : "
          f"{[c.get('motif') for c in corr] if corr else 'aucune'}")
    if releve:
        print(f"        relevé de fin ENOC : {releve}")
    for x in autour:
        print(f"        ticket : {x}")
    for role, t in ponctions.get(sid, []):
        f = lambda v: f"{float(v):g}" if v is not None else "—"  # noqa: E731
        print(f"        ponction : {t['enoc_reference']} « {t['raw_status']} » {t['transfer_status']} compta "
              f"{loc(t['accounting_at']):%d/%m} " if t["accounting_at"] else f"        ponction : {t['enoc_reference']} compta — ", end="")
        print(f"{f(t['approved_quantity_l'])} L ; ce site = {role} ; destinataire {t['site_id_resolved']} niveau {f(t['tank_level_before_l'])}"
              f"→{f(t['tank_level_after_l'])} L ; source {t['ponction_source_site_resolved']} niveau {f(t['source_level_before_l'])}"
              f"→{f(t['source_level_after_l'])} L")
print("\nRien n'a été modifié.")

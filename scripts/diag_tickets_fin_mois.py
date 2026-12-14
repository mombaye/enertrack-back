# scripts/diag_tickets_fin_mois.py — LECTURE SEULE (base EnerTrack et ENOC jamais modifiés ; aucun secret ni nom affiché)
"""
Combien de stocks de fin de mois les tickets ENOC peuvent-ils donner, et où se perdent-ils ?

Lit la copie des tickets ENOC de notre base (FuelEnocQualifiedMovement, synchro automatique) sur la fenêtre du relevé de fin
(R-08 : J-15 à J+5 du dernier jour du mois) et applique EXACTEMENT les règles de l'écran (refuel_readings,
enoc_litres_retenables, stock_plausible) :

  1. tickets de la fenêtre par type ENOC (dont les types NON lus comme relevé de stock : déclarations, relevés de terrain…) ;
  2. sort de chaque ticket Carte Total / Truck (niveau utilisable, 0 L par défaut, cm recopiés, niveau après incohérent…) ;
  3. sites avec au moins un niveau retenable dans la fenêtre, comparés aux sites du tableau.

Usage (prod) :
  docker compose exec -T -e DIAG_MOIS=2026-11 web python manage.py shell < scripts/diag_tickets_fin_mois.py
"""
import os
from collections import Counter
from datetime import date, datetime, timedelta

from django.db.models import Q
from django.utils import timezone

from fuel_tracking.models import FuelEnocQualifiedMovement as EQ
from fuel_tracking.services import conso_comparison as C
from fuel_tracking.services import stock_initial_sources as S

y, m = map(int, os.environ.get("DIAG_MOIS", "2026-11").split("-"))
d_from = date(y, m, 1)
fin = date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
lo, hi = fin + timedelta(days=-15), fin + timedelta(days=5)
nos_sites = {r["site_id"] for r in C.build(d_from, fin, {}, with_cph_quality=False)["rows"]}
print(f"== Mois {d_from:%m/%Y} : {len(nos_sites)} sites au tableau ; fenêtre du relevé de fin : {lo:%d/%m} → {hi:%d/%m/%Y}")

a = timezone.make_aware(datetime.combine(lo, datetime.min.time()))
b = timezone.make_aware(datetime.combine(hi + timedelta(days=1), datetime.min.time()))
win = Q()
for f in ("requested_at", "actual_operation_at", "planned_at", "approved_at"):
    win |= Q(**{f"{f}__gte": a, f"{f}__lt": b})
tous = list(EQ.objects.filter(win).values(
    "id", "site_id_resolved", "enoc_reference", "type_family", "raw_movement_type", "raw_status", "requested_at",
    "actual_operation_at", "planned_at", "approved_at", "tank_level_before_l", "tank_level_before_cm", "tank_level_after_l",
    "tank_level_after_cm", "actual_quantity_l", "approved_quantity_l", "generator_hourmeter_before_h",
    "generator_hourmeter_after_h", "field_sources", "comment"))

# 1. types
print(f"\n1. Tickets ENOC dans la fenêtre : {len(tous)}")
for (fam, raw), n in Counter((t["type_family"], t["raw_movement_type"]) for t in tous).most_common(15):
    lu = "lu comme relevé de stock" if fam in S.REFUEL_FAMILIES else "NON lu comme relevé de stock"
    print(f"   {n:5d}  {raw!s:40.40} ({fam}, {lu})")
print("   sans site reconnu :", sum(1 for t in tous if not t["site_id_resolved"]))

# 2. sort de chaque ticket Carte Total / Truck
ref = [t for t in tous if t["type_family"] in S.REFUEL_FAMILIES and t["site_id_resolved"]]
sort = Counter()
for t in ref:
    st = str(t["raw_status"] or "").lower()
    av_l, av_cm = t["tank_level_before_l"], t["tank_level_before_cm"]
    if st in S.REFUEL_REJECTED:
        sort["rejeté / annulé"] += 1
    elif av_l is None and av_cm is None:
        sort["niveau avant non saisi"] += 1
    elif S._level_ok(av_l, av_cm) is None:
        sort["niveau avant 0 L par défaut ou cm recopiés en litres"] += 1
    elif t["actual_operation_at"] is None:
        sort["non clôturé" + ("" if S._approuve(t) else " et sans quantité approuvée")] += 1
    else:
        sort["clôturé avec niveau avant utilisable"] += 1
print(f"\n2. Tickets Carte Total / Truck avec site ({len(ref)}) — niveau AVANT :")
for k, n in sort.most_common():
    print(f"   {n:5d}  {k}")
apres = Counter()
for t in ref:
    if t["actual_operation_at"] is None or str(t["raw_status"] or "").lower() in S.REFUEL_REJECTED:
        continue
    ap = S._level_ok(t["tank_level_after_l"], t["tank_level_after_cm"])
    av = S._level_ok(t["tank_level_before_l"], t["tank_level_before_cm"])
    q = S._f(t["actual_quantity_l"])
    if ap is None:
        apres["niveau après absent, 0 L ou cm recopiés"] += 1
    elif q is not None and abs(ap - q) < 0.5:
        apres["niveau après = quantité livrée (quantité saisie à la place du niveau ?)"] += 1
    elif av is not None and q is not None and abs(ap - (av + q)) > S.REFUEL_COHERENCE_L:
        apres["niveau après ≠ avant + livré (> 10 L) : écarté"] += 1
    elif not S._apres_mesure(t, av, q):
        apres["niveau après recopié (avant + livré) ou ticket importé : estimation seulement"] += 1
    else:
        apres["niveau après mesuré et cohérent"] += 1
print(f"   tickets clôturés — niveau APRÈS :")
for k, n in apres.most_common():
    print(f"   {n:5d}  {k}")

# 3. sites avec un niveau retenable (mêmes règles que l'écran)
lus = S.refuel_readings(ref)
caps = S.tank_capacities({s for s, _ in lus})
ok_sites, motifs = set(), Counter()
for (sid, day), lst in lus.items():
    if not (lo <= day <= hi):
        continue
    g = S.enoc_reading(None, lst, None)
    v, raison = S.enoc_litres_retenables(g, None)
    if v is not None and S.stock_plausible(v, caps.get(sid))[0]:
        ok_sites.add(sid)
    elif raison:
        motifs[raison.split(" (")[0].split(" : ")[0][:90]] += 1
print(f"\n3. Sites avec au moins un niveau ENOC retenable dans la fenêtre : {len(ok_sites)} "
      f"(dont {len(ok_sites & nos_sites)} au tableau) ; sites avec un ticket : {len({t['site_id_resolved'] for t in ref})}")
for k, n in motifs.most_common(6):
    print(f"   {n:5d}  écarté : {k}")
print("\nRien n'a été modifié.")

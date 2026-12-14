# scripts/diag_gardiennage_fin_mois.py — LECTURE SEULE (base EnerTrack jamais modifiée ; aucun secret ni nom affiché)
"""
Les fichiers des sociétés de gardiennage (Loliforce / SCSS) importés dans Configuration : combien de relevés de la fenêtre du
relevé de fin (R-08 : J-15 à J+5) servent au stock, et pourquoi les autres ne servent pas ?

L'écran ne retient un relevé de gardiennage que s'il a des LITRES (level_liters) : saisis en litres, ou convertis depuis les cm
avec une cuve validée du site. Un relevé en cm sur un site sans cuve validée garde seulement une estimation à part
(estimated_liters), non utilisée. Ce script compte chaque cas.

Usage (prod) :
  docker compose exec -T -e DIAG_MOIS=2026-11 web python manage.py shell < scripts/diag_gardiennage_fin_mois.py
"""
import os
from collections import Counter
from datetime import date, timedelta

from fuel_tracking.models import FuelStockObservation as Obs
from fuel_tracking.services import conso_comparison as C

y, m = map(int, os.environ.get("DIAG_MOIS", "2026-11").split("-"))
d_from = date(y, m, 1)
fin = date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
lo, hi = fin + timedelta(days=-15), fin + timedelta(days=5)
nos_sites = {r["site_id"] for r in C.build(d_from, fin, {}, with_cph_quality=False)["rows"]}
print(f"== Mois {d_from:%m/%Y} : {len(nos_sites)} sites au tableau ; fenêtre du relevé de fin : {lo:%d/%m} → {hi:%d/%m/%Y}")

obs = list(Obs.objects.filter(source_type__in=("LOLIFORCE", "SCSS"), observation_datetime__date__gte=lo,
                              observation_datetime__date__lte=hi)
           .values("source_type", "site_id", "observation_datetime", "level_unit", "level_liters", "estimated_liters",
                   "validation_status", "conversion_status", "issue_codes", "guard_scope_status"))
print(f"\n1. Relevés importés dans la fenêtre : {len(obs)} — par fichier :",
      dict(Counter(o["source_type"] for o in obs)), "— sites distincts :", len({o["site_id"] for o in obs}))
print("   dernier jour importé par fichier :",
      {s: max((o["observation_datetime"].date() for o in obs if o["source_type"] == s), default=None).isoformat()
       for s in ("LOLIFORCE", "SCSS") if any(o["source_type"] == s for o in obs)})
print("   sites hors tableau :", len({o["site_id"] for o in obs} - nos_sites))

sort = Counter()
for o in obs:
    if o["validation_status"] == "REJECTED":
        sort["rejeté (non lu par l'écran)"] += 1
    elif o["level_liters"] is not None:
        sort["litres connus → UTILISABLE"] += 1
    elif o["estimated_liters"] is not None:
        sort["cm seuls, cuve non validée : estimation seulement (non utilisée)"] += 1
    elif o["level_unit"] == "CM":
        sort["cm seuls, aucune conversion possible"] += 1
    else:
        sort[f"sans niveau exploitable ({o['level_unit'] or 'unité vide'})"] += 1
print("\n2. Sort de chaque relevé :")
for k, n in sort.most_common():
    print(f"   {n:5d}  {k}")
print("   statut de conversion :", dict(Counter(o["conversion_status"] for o in obs)))
print("   statut de validation :", dict(Counter(o["validation_status"] for o in obs)))
print("   anomalies les plus fréquentes :",
      Counter(c for o in obs for c in (o["issue_codes"] or [])).most_common(8))

utiles = {o["site_id"] for o in obs if o["validation_status"] != "REJECTED" and o["level_liters"] is not None}
estim = {o["site_id"] for o in obs if o["validation_status"] != "REJECTED" and o["level_liters"] is None
         and o["estimated_liters"] is not None} - utiles
cm = {o["site_id"] for o in obs if o["validation_status"] != "REJECTED" and o["level_unit"] == "CM"} - utiles
print(f"\n3. Sites du tableau avec un relevé de gardiennage UTILISABLE : {len(utiles & nos_sites)}")
print(f"   sites en plus si les cm étaient convertis (cuve du site validée) : {len(cm & nos_sites)}"
      f" — dont {len(estim & nos_sites)} ont déjà une estimation calculée")
print("\nRien n'a été modifié.")

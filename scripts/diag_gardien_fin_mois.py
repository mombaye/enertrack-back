# scripts/diag_gardien_fin_mois.py — LECTURE SEULE (ENOC et base EnerTrack jamais modifiés ; aucun secret ni nom affiché)
"""
Pourquoi aucun stock de fin de mois ne vient d'un « Relevé de gardien » ENOC (Suivi Carburant > Consommations) ?

La simulation de novembre 2026 (simuler_variation_stock) trouve 0 stock de fin venant des gardiens ENOC. Ce script dit,
étape par étape, où les relevés se perdent, sur la fenêtre du relevé de fin (R-08 : du J-15 au J+5 du dernier jour du mois) :

  1. ENOC contient-il des relevés de gardien récents (flux vivant) ou seulement l'ancien import historique ?
  2. Combien de relevés dans la fenêtre, tous sites confondus ?
  3. Leurs identifiants de site correspondent-ils aux nôtres (sinon : correspondance en ignorant casse / espaces) ?
  4. Portent-ils des litres (sinon : hauteur en cm seule, ou 0 L par défaut, que le calcul ne convertit jamais) ?
  5. Les litres sont-ils plausibles (≤ 105 % de la cuve) et ne sont-ils pas masqués par un ticket de refueling du même jour ?

Usage (prod) :
  docker compose exec -T -e DIAG_MOIS=2026-11 web python manage.py shell < scripts/diag_gardien_fin_mois.py
"""
import os
from collections import Counter
from datetime import date, datetime, timedelta

from django.conf import settings

from fuel_tracking.services import conso_comparison as C
from fuel_tracking.services import stock_initial_sources as S
from fuel_tracking.services.enoc_mongo_service import _connect

y, m = map(int, os.environ.get("DIAG_MOIS", "2026-11").split("-"))
d_from = date(y, m, 1)
fin = date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
a, b = -15, 5
lo, hi = fin + timedelta(days=a), fin + timedelta(days=b)

rows = C.build(d_from, fin, {}, with_cph_quality=False)["rows"]
nos_sites = {r["site_id"] for r in rows}
norm = lambda s: str(s or "").strip().upper()  # noqa: E731
par_norme = {norm(s): s for s in nos_sites}
print(f"== Mois {d_from:%m/%Y} : {len(nos_sites)} sites au tableau ; fenêtre du relevé de fin : {lo:%d/%m} → {hi:%d/%m/%Y}")

client = _connect()
try:
    col = client[settings.ENOC_MONGO_DB_NAME].fuel_level_readings

    # 1. flux vivant ou import figé ?
    print("\n1. Collection ENOC des relevés de gardien")
    print("   relevés au total :", col.estimated_document_count())
    last = next(iter(col.find({}, {"date_releve": 1}).sort("date_releve", -1).limit(1)), {})
    print("   relevé le plus récent :", last.get("date_releve"))
    for k in range(3, -1, -1):
        mm = (m - 1 - k) % 12 + 1
        yy = y + (m - 1 - k) // 12
        p0, p1 = date(yy, mm, 1), date(yy + (mm == 12), mm % 12 + 1, 1)
        n = col.count_documents({"$or": [{"date_releve": {"$gte": p0.isoformat(), "$lt": p1.isoformat()}},
                                         {"date_releve": {"$gte": datetime.combine(p0, datetime.min.time()),
                                                          "$lt": datetime.combine(p1, datetime.min.time())}}]})
        print(f"   relevés datés de {p0:%m/%Y} : {n}")

    # 2. relevés de la fenêtre, tous sites
    h = hi + timedelta(days=1)
    docs = list(col.find({"$or": [
        {"date_releve": {"$gte": lo.isoformat(), "$lt": h.isoformat()}},
        {"date_releve": {"$gte": datetime.combine(lo, datetime.min.time()), "$lt": datetime.combine(h, datetime.min.time())}},
    ]}))
    print(f"\n2. Relevés de gardien dans la fenêtre : {len(docs)} (sites distincts : {len({d.get('site_id') for d in docs})})")
    if docs:
        print("   par jour :", sorted(Counter(str(S._enoc_day(d.get("date_releve"))) for d in docs).items()))
        print("   origine (champ source) :", dict(Counter(str(d.get("source")) for d in docs)))
        print("   marqués « import historique » :",
              sum(1 for d in docs if "import historique" in str(d.get("submitted_by_name") or "").lower()))
        print("   champs d'un relevé (noms seulement) :", sorted(docs[0].keys()),
              "| cuves :", sorted(((docs[0].get("tanks") or [{}])[0] or {}).keys()))

    # 3. correspondance des identifiants de site
    exacts = [d for d in docs if d.get("site_id") in nos_sites]
    approx = [d for d in docs if d.get("site_id") not in nos_sites and norm(d.get("site_id")) in par_norme]
    autres = Counter(str(d.get("site_id")) for d in docs if d.get("site_id") not in nos_sites and norm(d.get("site_id")) not in par_norme)
    print(f"\n3. Identifiants : {len(exacts)} relevé(s) sur un de nos sites ; {len(approx)} ne correspondent qu'en ignorant "
          f"casse / espaces (à corriger côté lecture) ; {sum(autres.values())} sur des sites absents du tableau")
    if autres:
        print("   exemples hors tableau :", [s for s, _ in autres.most_common(10)])

    # 4. litres présents ?
    pairs, motifs = {}, Counter()
    for d in exacts + approx:
        sid, day = par_norme[norm(d.get("site_id"))], S._enoc_day(d.get("date_releve"))
        v = S._parse_guard_doc(d)
        if v["litres"] is not None:
            motifs["litres présents"] += 1
            k = (sid, day)
            if k not in pairs or str(d.get("date_releve")) >= pairs[k][0]:
                pairs[k] = (str(d.get("date_releve")), v)
        elif any((t or {}).get("level_cm") is not None for t in d.get("tanks") or []):
            motifs["hauteur en cm seule (jamais convertie)"] += 1
        elif d.get("tanks"):
            motifs["0 L sans cm (valeur par défaut d'ENOC) ou vide"] += 1
        else:
            motifs["aucune cuve renseignée"] += 1
    print(f"\n4. Contenu des relevés de nos sites : {dict(motifs)}")

    # 5. retenables ? (plafond de cuve, ticket de refueling du même jour)
    if pairs:
        caps = S.tank_capacities({s for s, _ in pairs})
        refuels, files = S._refuel_readings(set(pairs)), S.guard_file_readings(set(pairs))
        res = Counter()
        for (sid, day), (_, v) in pairs.items():
            ok, _r = S.stock_plausible(v["litres"], caps.get(sid))
            if not ok:
                res["au-delà de 105 % de la cuve (écarté)"] += 1
                continue
            g = S.enoc_reading(v, refuels.get((sid, day)), files.get((sid, day)))
            lit = S.enoc_litres_retenables(g, None)[0]
            if g.get("source") == S.SRC_GUARD:
                res["retenu comme relevé de gardien"] += 1
            elif lit is None:
                res["MASQUÉ : ticket de refueling plus récent du même jour non retenable"] += 1
            else:
                res["remplacé par un relevé plus récent du même jour (refueling / fichier)"] += 1
        print(f"\n5. Relevés de gardien avec litres ({len(pairs)} site×jour, {len({s for s, _ in pairs})} sites) : {dict(res)}")
finally:
    client.close()

print("\nRien n'a été modifié.")

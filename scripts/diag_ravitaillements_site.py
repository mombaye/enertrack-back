# scripts/diag_ravitaillements_site.py — LECTURE SEULE (base EnerTrack et ENOC jamais modifiés ; aucun nom de personne affiché)
"""
Tous les ravitaillements ENOC d'une liste de sites, sous TOUTES leurs formes, et pourquoi chacun est compté ou non dans la
variation de stock (ravitaillement() ne compte que : ticket qualifié, site résolu, statut d'intégration INTEGRE, hors PONCTION,
date comptable ou date réelle dans la période).

Cherche :
  1. opérations ENOC brutes (FuelEnocMovement) dont le site ressemble au site cherché (identifiant exact ou numéro contenu),
     toutes dates connues (opération, création, validation, réalisation) dans la fenêtre ;
  2. leur version qualifiée (FuelEnocQualifiedMovement) : famille, statut d'intégration, état d'exécution, quantités, site résolu ;
  3. opérations brutes dont le bloc « ponction » cite le site (site source / destinataire) ;
  et donne le verdict « COMPTÉ » ou la raison du « NON COMPTÉ ».

Usage (prod) :
  docker compose exec -T -e DIAG_SITES=KLD_0203,KLK_1826,ORG_2094,THS_1836,KLD_0857 web python manage.py shell \
      < scripts/diag_ravitaillements_site.py
  (fenêtre par défaut : 25/10/2026 → 07/12/2026 ; DIAG_DU=2026-10-25 DIAG_AU=2026-12-07 pour la changer)
"""
import json
import os
import re
from collections import Counter
from datetime import date, datetime

from django.db.models import Q
from django.utils import timezone

from fuel_tracking.models import FuelEnocMovement as RAW, FuelEnocQualifiedMovement as EQ

sites = [s.strip().upper() for s in os.environ.get("DIAG_SITES", "KLD_0203,KLK_1826,ORG_2094,THS_1836,KLD_0857").split(",") if s.strip()]
du = date.fromisoformat(os.environ.get("DIAG_DU", "2026-10-25"))
au = date.fromisoformat(os.environ.get("DIAG_AU", "2026-12-07"))
tz = timezone.get_current_timezone()
lo = timezone.make_aware(datetime.combine(du, datetime.min.time()), tz)
hi = timezone.make_aware(datetime.combine(au, datetime.max.time()), tz)
DATES = ("operation_date", "created_at_source", "validated_at_source", "done_at_source")
f = lambda v: "—" if v is None else f"{float(v):g}"  # noqa: E731
d = lambda t: timezone.localtime(t).strftime("%d/%m %H:%M") if t else "—"  # noqa: E731
print(f"Fenêtre {du:%d/%m/%Y} → {au:%d/%m/%Y}")

win = Q()
for c in DATES:
    win |= Q(**{f"{c}__gte": lo, f"{c}__lte": hi})

for site in sites:
    num = (re.search(r"(\d{3,})", site) or [None, site])[1]
    raws = list(RAW.objects.filter(win).filter(Q(site_id__iexact=site) | Q(site_id__icontains=num)).order_by("operation_date", "pk"))
    # ponctions qui citent le site dans leur bloc brut (site source ou destinataire)
    pon = [m for m in RAW.objects.filter(win).exclude(ponction=None).exclude(pk__in=[r.pk for r in raws]).only("pk", "ponction")
           if site in json.dumps(m.ponction or {}, default=str).upper()]
    print(f"\n=== {site} : {len(raws)} opération(s) ENOC brutes au nom du site, {len(pon)} ponction(s) le citant ailleurs")
    verdicts = Counter()
    for m in raws:
        try:
            q = m.qualified
        except Exception:   # noqa: BLE001 — opération jamais qualifiée
            q = None
        brut = (f"  {m.request_code or m.source_id} site « {m.site_id} » type « {m.operation_type} » statut « {m.status} » "
                f"op {d(m.operation_date)} créé {d(m.created_at_source)} validé {d(m.validated_at_source)} fait {d(m.done_at_source)} | "
                f"demandé {f(m.requested_quantity_liters)} approuvé {f(m.approved_quantity_liters)} ajouté {f(m.quantity_added_liters)} L | "
                f"niveau {f(m.level_before)}{m.level_before_unit or ''}→{f(m.level_after)}{m.level_after_unit or ''}")
        if q is None:
            v = "NON COMPTÉ : opération non qualifiée (absente de la copie qualifiée)"
        else:
            quand = q.accounting_at or q.actual_operation_at
            raisons = []
            if (q.site_id_resolved or "").upper() != site:
                raisons.append(f"site résolu « {q.site_id_resolved} »")
            if q.type_family == "PONCTION":
                raisons.append("ponction (comptée comme transfert entre sites, pas comme livraison)")
            if q.integration_status != "INTEGRE":
                raisons.append(f"intégration « {q.integration_status} »")
            if quand is None:
                raisons.append("ni date comptable ni date réelle")
            if q.integrated_quantity_l is None:
                raisons.append("quantité intégrée absente")
            v = ("COMPTÉ si la date est dans la période" if not raisons else "NON COMPTÉ : " + ", ".join(raisons))
            brut += (f"\n      qualifié : famille {q.type_family} « {q.raw_status} » exécution {q.execution_state} métier {q.business_status} "
                     f"| réel {f(q.actual_quantity_l)} approuvé {f(q.approved_quantity_l)} intégré {f(q.integrated_quantity_l)} L "
                     f"| compta {d(q.accounting_at)} réel {d(q.actual_operation_at)} | manquant {q.quality_missing or '—'}")
        verdicts[v.split(" : ")[0] if v.startswith("COMPTÉ") else v] += 1
        print(brut + f"\n      → {v}")
    for m in pon:
        p = {k: v for k, v in (m.ponction or {}).items() if re.search(r"site|quant|qty|level|niveau|litre", str(k), re.I)}
        print(f"  ponction {m.request_code or m.source_id} (site « {m.site_id} », {m.operation_type}, « {m.status} », op {d(m.operation_date)}) : {p}")
    print("  Bilan :", dict(verdicts) or "aucune opération")
print("\nRien n'a été modifié.")

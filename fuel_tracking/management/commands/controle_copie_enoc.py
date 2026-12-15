"""Contrôle LECTURE SEULE de la copie ENOC d'eGrid : est-ce que nous récupérons bien TOUTES les demandes de refueling d'ENOC,
à jour (statut, quantité approuvée, niveaux avant / après, opération) ?

Compare, demande par demande, la base MongoDB ENOC (fuel_requests + fuel_operations, lecture seule : find uniquement) avec :
  - la table brute FuelEnocMovement (synchro sync_enoc_fuel_movements, toutes les 5 min) ;
  - la table qualifiée FuelEnocQualifiedMovement (celle que lit le Suivi Carburant).
Affiche aussi la dernière synchro réussie. Aucune écriture (ni Mongo, ni base).

    python manage.py controle_copie_enoc --mois 2026-11
    python manage.py controle_copie_enoc --mois 2026-11 FUEL-261130-GN FUEL-261119-HN    # + détail de ces tickets
"""
import calendar
from collections import Counter
from datetime import date, datetime
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone


def _n(v):
    """Nombre comparable (None reste None)."""
    if v is None or v == "":
        return None
    try:
        return round(float(Decimal(str(v))), 3)
    except Exception:
        return str(v)


def _d(v):
    """Date (jour) d'une valeur Mongo (datetime ou texte ISO)."""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")[:26]).date()
    except ValueError:
        return None


def _mongo_level(doc, kind):
    """(litres, cm) d'un document ENOC : champs level_<kind>_l / _cm, ou ancien champ level_<kind> + unité."""
    d = doc or {}
    lit, cm = d.get(f"level_{kind}_l"), d.get(f"level_{kind}_cm")
    if lit is None and cm is None and d.get(f"level_{kind}") is not None:
        unit = str(d.get(f"level_{kind}_unit") or "L").lower()
        return (None, d.get(f"level_{kind}")) if unit.startswith("c") else (d.get(f"level_{kind}"), None)
    return lit, cm


class Command(BaseCommand):
    help = "Contrôle lecture seule : copie ENOC d'eGrid comparée à MongoDB ENOC (demandes du mois)."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM des demandes (date de création)")
        parser.add_argument("refs", nargs="*", help="Tickets à détailler (ex. FUEL-261130-GN)")
        parser.add_argument("--exemples", type=int, default=8, help="Exemples affichés par écart")

    def handle(self, *args, **o):
        from django.conf import settings

        from fuel_tracking.models import FuelEnocMovement as RAW, FuelEnocQualifiedMovement as Q, FuelEnocSyncRun as RUN
        from fuel_tracking.services.enoc_mongo_service import _connect

        try:
            y, m = (int(x) for x in o["mois"].split("-"))
            a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        except ValueError as exc:
            raise CommandError("--mois attendu au format AAAA-MM") from exc
        w = self.stdout.write
        now = timezone.localtime()
        w(f"CONTRÔLE DE LA COPIE ENOC — demandes créées en {a:%m/%Y} (contrôle du {now:%d/%m/%Y %H:%M})")

        # 0. Fraîcheur de la synchro
        ok = RUN.objects.filter(status="SUCCESS").order_by("-started_at").first()
        ko = RUN.objects.filter(status="FAILED").order_by("-started_at").first()
        w("\n0. Synchro ENOC → eGrid (toutes les 5 min)")
        if ok:
            w(f"   dernière synchro réussie : {timezone.localtime(ok.finished_at or ok.started_at):%d/%m/%Y %H:%M} "
              f"({ok.rows_fetched} lus, {ok.rows_created} créés, {ok.rows_updated} mis à jour)")
        else:
            w("   aucune synchro réussie enregistrée")
        if ko and (not ok or ko.started_at > ok.started_at):
            w(f"   ATTENTION dernière synchro en ÉCHEC : {timezone.localtime(ko.started_at):%d/%m/%Y %H:%M} — {(ko.error_message or '')[:160]}")

        # 1. Lecture Mongo (find seulement)
        client = _connect()
        try:
            db = client[settings.ENOC_MONGO_DB_NAME]
            ops = {}
            for op in db.fuel_operations.find():
                c = op.get("request_code")
                if c and (c not in ops or str(op.get("operation_date") or op.get("created_at") or "") >
                          str(ops[c].get("operation_date") or ops[c].get("created_at") or "")):
                    ops[c] = op
            reqs = {}
            for r in db.fuel_requests.find():
                c = r.get("request_code") or str(r.get("_id"))
                if a <= (_d(r.get("created_at")) or date.min) <= b or c in o["refs"]:
                    reqs[c] = r
        finally:
            client.close()
        mongo = {}
        for c, r in reqs.items():
            op = ops.get(c)
            lb, cb = _mongo_level(r, "before")
            la, ca = _mongo_level(op, "after") if op else (None, None)
            mongo[c] = {"statut": str(r.get("status") or "").lower() or None, "approuve": _n(r.get("approved_quantity_liters")),
                        "avant_l": _n(lb), "avant_cm": _n(cb), "operation": op is not None,
                        "livre": _n((op or {}).get("quantity_added_liters")), "apres_l": _n(la), "apres_cm": _n(ca),
                        "maj": r.get("updated_at"), "site": r.get("site_id")}

        # 2. Copies eGrid
        codes = set(mongo)
        raw = {x["source_id"]: x for x in RAW.objects.filter(source_id__in=codes).values(
            "source_id", "status", "approved_quantity_liters", "level_before", "level_before_unit", "quantity_added_liters",
            "level_after", "level_after_unit")}
        qual = {}
        for x in Q.objects.filter(enoc_reference__in=codes).values(
                "enoc_reference", "raw_status", "approved_quantity_l", "tank_level_before_l", "tank_level_before_cm",
                "actual_operation_at", "actual_quantity_l", "tank_level_after_l", "tank_level_after_cm", "site_id_resolved"):
            qual[x["enoc_reference"]] = x
        # Demandes du mois présentes chez nous mais pas dans Mongo
        from fuel_tracking.services.stock_initial_sources import REFUEL_FAMILIES

        en_trop = set(Q.objects.filter(requested_at__date__gte=a, requested_at__date__lte=b, type_family__in=REFUEL_FAMILIES)
                      .exclude(enoc_reference__in=codes).exclude(enoc_reference__isnull=True)
                      .values_list("enoc_reference", flat=True))

        w(f"\n1. Demandes créées en {a:%m/%Y} : MongoDB ENOC {len(mongo)} | table brute eGrid {len(raw)} | table qualifiée {len(qual)}")
        manque_raw = sorted(c for c in mongo if c not in raw)
        manque_q = sorted(c for c in mongo if c not in qual)
        w(f"   absentes de la table brute    : {len(manque_raw)}" + (f" — ex. {', '.join(manque_raw[:o['exemples']])}" if manque_raw else ""))
        w(f"   absentes de la table qualifiée : {len(manque_q)}" + (f" — ex. {', '.join(manque_q[:o['exemples']])}" if manque_q else ""))
        w(f"   dans eGrid mais plus dans Mongo (supprimées côté ENOC ?) : {len(en_trop)}"
          + (f" — ex. {', '.join(sorted(en_trop)[:o['exemples']])}" if en_trop else ""))

        # 3. Écarts champ par champ (table qualifiée = ce que lit le Suivi Carburant)
        champs = (("statut", "raw_status", lambda v: str(v or "").lower() or None),
                  ("quantité approuvée", "approved_quantity_l", _n),
                  ("niveau avant (L)", "tank_level_before_l", _n), ("niveau avant (cm)", "tank_level_before_cm", _n),
                  ("opération (clôture)", "actual_operation_at", lambda v: v is not None),
                  ("quantité livrée", "actual_quantity_l", _n),
                  ("niveau après (L)", "tank_level_after_l", _n), ("niveau après (cm)", "tank_level_after_cm", _n))
        cles = {"statut": "statut", "quantité approuvée": "approuve", "niveau avant (L)": "avant_l", "niveau avant (cm)": "avant_cm",
                "opération (clôture)": "operation", "quantité livrée": "livre", "niveau après (L)": "apres_l", "niveau après (cm)": "apres_cm"}
        ecarts, ex = Counter(), {}
        for c, mg in mongo.items():
            q = qual.get(c)
            if not q:
                continue
            for lib, f, conv in champs:
                v_m, v_q = mg[cles[lib]], conv(q[f])
                if v_m != v_q:
                    ecarts[lib] += 1
                    ex.setdefault(lib, []).append(f"{c} (ENOC {v_m} / eGrid {v_q})")
        w(f"\n2. Écarts entre MongoDB ENOC et la table qualifiée ({len(set(mongo) & set(qual))} demandes comparées)")
        if not ecarts:
            w("   aucun écart : la copie est complète et à jour pour ces champs")
        for lib, k in ecarts.most_common():
            w(f"   {k:5d}  {lib} — ex. {' ; '.join(ex[lib][:o['exemples']])}")

        # 4. Ce que dit ENOC lui-même sur le niveau avant (pour la règle « 0 L sans cm »)
        st = Counter()
        for mg in mongo.values():
            if mg["statut"] in ("rejected", "cancelled", "canceled", "rejetee", "rejetée", "annulee", "annulée"):
                continue
            if mg["avant_l"] is None and mg["avant_cm"] is None:
                st["niveau avant absent dans ENOC"] += 1
            elif (mg["avant_l"] in (0, None)) and (mg["avant_cm"] in (0, None)):
                st["niveau avant = 0 L et 0 cm (ou vide) dans ENOC"] += 1
            elif mg["avant_cm"] is not None and mg["avant_l"] == mg["avant_cm"]:
                st["même nombre en L et en cm"] += 1
            else:
                st["niveau avant renseigné (> 0)"] += 1
        w("\n3. Niveau avant tel qu'il est saisi dans ENOC (demandes non rejetées)")
        for k, n in st.most_common():
            w(f"   {n:5d}  {k}")
        appr0 = sum(1 for mg in mongo.values() if mg["statut"] == "validated" and mg["avant_l"] in (0, None) and not mg["avant_cm"]
                    and mg["approuve"])
        w(f"   dont demandes VALIDÉES avec quantité approuvée et niveau avant 0 L / 0 cm : {appr0}")

        # 5. Détail des tickets demandés
        for c in o["refs"]:
            w(f"\n--- {c}")
            mg, q, r = mongo.get(c), qual.get(c), raw.get(c)
            w(f"   MongoDB ENOC      : {mg if mg else 'introuvable'}")
            w(f"   table brute eGrid : {({k: v for k, v in r.items() if k != 'source_id'}) if r else 'introuvable'}")
            w(f"   table qualifiée   : {({k: v for k, v in q.items() if k != 'enoc_reference'}) if q else 'introuvable'}")
        w("\nRien n'a été modifié.")

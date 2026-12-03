"""
Contrôle LECTURE SEULE : fichier Ops « Suivi refueling <mois> » (onglet « Suivi refueling … ») contre la copie ENOC de la
plateforme (FuelEnocQualifiedMovement, relue dans ENOC toutes les 5 min). Sert à vérifier que les mises à jour faites dans ENOC
sont bien récupérées avant de recalculer les bilans et le bloc DONNÉES DE RAVITAILLEMENT.

    docker compose exec web python manage.py comparer_refueling_ops /chemin/Suivi_refueling_Octobre_2026.xlsx
    docker compose exec web python manage.py comparer_refueling_ops fichier.xlsx --csv /mnt/Suivi_carburant_prod/ecarts_refueling.csv

Rapprochement (le fichier n'a pas la référence ENOC FUEL-…) : même site, même date de demande (± 1 jour), même famille
(TOTAL → Carte Total, EYDON → camion, Ponction → ponction) et même quantité demandée ou approuvée. Pour chaque ligne :
TROUVÉ (valeurs identiques), ÉCART (niveaux avant / après en L ou en cm, quantité réalisée différents), ABSENT (aucun ticket ENOC).
Rien n'est écrit en base.
"""
from collections import Counter
from datetime import date, datetime, timedelta

from django.core.management.base import BaseCommand, CommandError

FAMILLE = {"TOTAL": "TOTAL_CARD", "EYDON": "TRUCK", "PONCTION": "PONCTION"}
COLS = {"site": "SiteID", "date": "Date de la demande", "source": "Source", "sens": "retrait", "qte": "Quantité demandée (L)",
        "av_l": "QTT initiale mesurée sur site (L)", "av_cm": "QTT initiale mesurée sur site (cm)",
        "ap_l": "Qtt finale mesurée sur sites (L)", "ap_cm": "Qtt finale mesurée sur sites (cm)", "statut": "Statut", "ticket": "N° Ticket FMS"}


def _num(v):
    try:
        return None if v in (None, "", "#N/A") else round(float(v), 2)
    except (TypeError, ValueError):
        return None


def _day(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return datetime.strptime(str(v).strip()[:10], "%d/%m/%Y").date()
    except ValueError:
        return None


class Command(BaseCommand):
    help = "Contrôle lecture seule du fichier Ops « Suivi refueling » contre la copie ENOC de la plateforme."

    def add_arguments(self, parser):
        parser.add_argument("fichier")
        parser.add_argument("--csv", default=None, help="Écrire le détail ligne par ligne dans ce fichier CSV.")

    def handle(self, *args, fichier, csv=None, **opts):
        csv_path = csv
        import openpyxl

        from fuel_tracking.models import FuelEnocQualifiedMovement as EQ

        w = self.stdout.write
        wb = openpyxl.load_workbook(fichier, read_only=True, data_only=True)
        ws = next((s for s in wb.worksheets if s.title.lower().startswith("suivi refueling")), None)
        if ws is None:
            raise CommandError("Onglet « Suivi refueling … » introuvable.")
        rows = list(ws.iter_rows(values_only=True))
        hi = next((i for i, r in enumerate(rows[:10]) if r and "SiteID" in [str(x).strip() if x else "" for x in r]), None)
        if hi is None:
            raise CommandError("Ligne d'en-tête (colonne « SiteID ») introuvable.")
        head = [str(x).strip() if x else "" for x in rows[hi]]
        idx = {k: head.index(v) if v in head else None for k, v in COLS.items()}
        get = lambda r, k: r[idx[k]] if idx[k] is not None and idx[k] < len(r) else None  # noqa: E731
        lignes = [r for r in rows[hi + 1:] if r and get(r, "site")]
        days = [d for d in (_day(get(r, "date")) for r in lignes) if d]
        if not days:
            raise CommandError("Aucune date de demande lisible.")
        lo, hi_d = min(days) - timedelta(days=1), max(days) + timedelta(days=1)
        sites = {str(get(r, "site")).strip().upper() for r in lignes}
        enoc: dict = {}
        for m in (EQ.objects.filter(site_id_resolved__in=sites, requested_at__date__gte=lo, requested_at__date__lte=hi_d)
                  .values("id", "enoc_reference", "site_id_resolved", "type_family", "raw_status", "requested_at", "requested_quantity_l",
                          "approved_quantity_l", "actual_quantity_l", "tank_level_before_l", "tank_level_before_cm", "tank_level_after_l",
                          "tank_level_after_cm")):
            enoc.setdefault(m["site_id_resolved"].upper(), []).append(m)
        pris, out, stats = set(), [], Counter()
        for r in lignes:
            site, d, src = str(get(r, "site")).strip().upper(), _day(get(r, "date")), str(get(r, "source") or "").strip().upper()
            qte, fam = _num(get(r, "qte")), FAMILLE.get(src)
            qte = abs(qte) if qte is not None else None   # ponction sortante saisie en négatif dans le fichier
            cands = [m for m in enoc.get(site, []) if m["id"] not in pris and m["requested_at"] and d
                     and abs((m["requested_at"].date() - d).days) <= 1 and (fam is None or m["type_family"] == fam)
                     and qte is not None and qte in (_num(m["requested_quantity_l"]), _num(m["approved_quantity_l"]), _num(m["actual_quantity_l"]))]
            m = min(cands, key=lambda x: abs((x["requested_at"].date() - d).days), default=None)
            ligne = {"ticket_fms": get(r, "ticket"), "site": site, "date_demande": d, "source": src, "sens": get(r, "sens"),
                     "quantite_fichier": qte, "statut_fichier": get(r, "statut")}
            if m is None:
                stats["ABSENT"] += 1
                out.append({**ligne, "resultat": "ABSENT", "ref_enoc": None, "ecarts": "aucun ticket ENOC correspondant dans la plateforme"})
                continue
            pris.add(m["id"])
            ecarts = []
            for k_f, k_e, lib in (("av_l", "tank_level_before_l", "niveau avant (L)"), ("av_cm", "tank_level_before_cm", "niveau avant (cm)"),
                                  ("ap_l", "tank_level_after_l", "niveau après (L)"), ("ap_cm", "tank_level_after_cm", "niveau après (cm)")):
                vf, ve = _num(get(r, k_f)), _num(m[k_e])
                if vf is not None and vf != ve:
                    ecarts.append(f"{lib} : fichier {vf:g}, ENOC {'vide' if ve is None else f'{ve:g}'}")
            res = "ECART" if ecarts else "TROUVE"
            stats[res] += 1
            out.append({**ligne, "resultat": res, "ref_enoc": m["enoc_reference"], "statut_enoc": m["raw_status"], "ecarts": " ; ".join(ecarts) or None})
        w("=" * 90 + f"\nFICHIER OPS : {len(lignes)} ligne(s) du {min(days):%d/%m/%Y} au {max(days):%d/%m/%Y}, {len(sites)} site(s)\n" + "=" * 90)
        w(f"  TROUVÉ (valeurs identiques)       : {stats['TROUVE']}")
        w(f"  ÉCART (niveaux L / cm différents) : {stats['ECART']}")
        w(f"  ABSENT de la copie ENOC           : {stats['ABSENT']}")
        par_src = Counter((x["source"], x["resultat"]) for x in out)
        for src in sorted({s for s, _ in par_src}):
            w(f"    {src or '?':10} : " + ", ".join(f"{res} {par_src[(src, res)]}" for res in ("TROUVE", "ECART", "ABSENT") if par_src[(src, res)]))
        w("\n  Exemples d'écarts :")
        for x in [x for x in out if x["resultat"] == "ECART"][:15]:
            w(f"    {x['site']} {x['date_demande']} {x['ref_enoc']} : {x['ecarts']}")
        w("\n  Exemples d'absents :")
        for x in [x for x in out if x["resultat"] == "ABSENT"][:15]:
            w(f"    {x['site']} {x['date_demande']} {x['source']} {x['quantite_fichier']} L (ticket FMS {x['ticket_fms']})")
        if csv_path:
            keys = ["resultat", "site", "date_demande", "source", "sens", "quantite_fichier", "statut_fichier", "ticket_fms", "ref_enoc", "statut_enoc", "ecarts"]
            with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
                wr = __import__("csv").DictWriter(f, fieldnames=keys, delimiter=";", extrasaction="ignore")
                wr.writeheader()
                wr.writerows(out)
            w(f"\n  Détail écrit dans {csv_path}")

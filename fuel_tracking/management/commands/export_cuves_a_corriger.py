"""Export Excel, LECTURE SEULE sur les données, des cuves à corriger pour convertir les relevés en cm d'un mois.

Pour chaque relevé en cm resté sans litres (mois + 5 jours), le site est classé dans UNE catégorie (même motif que la commande
controle_conversion_cm) ; une ligne par site et par cuve, avec ce qu'EnerTrack connaît aujourd'hui (forme, cotes, plaque,
volume calculé, écart, modèle, score) et des colonnes vides « À COMPLÉTER » pour le Fuel Manager.
Seul un fichier Excel est écrit (par défaut dans MEDIA_ROOT/exports) ; aucune donnée n'est modifiée.

    python manage.py export_cuves_a_corriger --mois 2026-11
    docker compose cp web:/code/media/exports/cuves_a_corriger_2026-11.xlsx .
"""
import calendar
import re
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from core.models import Site
from fuel_tracking.models import FuelStockObservation as OBS
from fuel_tracking.models import FuelTankMaster as TANK
from fuel_tracking.services import tank_conversion as TC

CATEGORIES = [
    ("1", "1. Sans cuve", "Site sans cuve référencée : fournir forme, dimensions (cm) et capacité de plaque."),
    ("2", "2. Plaque incohérente", "Capacité de plaque incohérente avec les dimensions : vérifier la plaque ou les dimensions."),
    ("3", "3. Plusieurs cuves", "Plusieurs cuves : identifier chaque cuve (n°, dimensions) ; les relevés doivent indiquer le n° de cuve."),
    ("4", "4. Dimensions incomplètes", "Forme ou dimensions incomplètes : compléter les valeurs manquantes."),
    ("5", "5. Cuve à confirmer", "Cuve proposée trop éloignée du modèle : confirmer le modèle sur site."),
    ("6", "6. Autres", "Autre motif : voir la colonne « Motif EnerTrack »."),
]
LIB = {k: (s, d) for k, s, d in CATEGORIES}
A_COMPLETER = ["N° cuve (à compléter)", "Forme (à compléter)", "Longueur cm (à compléter)", "Largeur cm (à compléter)",
               "Hauteur cm (à compléter)", "Diamètre cm (à compléter)", "Capacité de plaque L (à compléter)", "Commentaire Fuel Manager"]
CONNU = ["Catégorie", "Site ID", "Nom du site", "Relevés en cm sans litres", "Sources", "Dernier relevé (date)", "Dernier relevé (cm)",
         "N° cuve EnerTrack", "Statut cuve", "Forme EnerTrack", "Cote 1 (cm)", "Cote 2 (cm)", "Cote 3 (cm)", "Fonds",
         "Capacité de plaque EnerTrack (L)", "Volume plein calculé (L)", "Écart plaque / calcul (%)", "Modèle rapproché",
         "Score compatibilité", "Motif EnerTrack", "Remarque"]


def _cat(refus: str, statut: str, site_multi: bool, tank_id) -> str:
    r = refus or ""
    if site_multi and not tank_id or "PLUSIEURS_CUVES" in r:
        return "3"
    if "CM_SANS_CUVE" in r:
        return "1"
    if "Plaque" in r and "incohérente" in r:
        return "2"
    if "Forme ou cotes" in r or "Calcul géométrique impossible" in r:
        return "4"
    if "score de compatibilité" in r or "À CONFIRMER" in r.upper() or "A_CONFIRMER" in r:
        return "5"
    return "6"


# Relevé qui donne plusieurs cuves : « Cuve1:44 et Cuve 2: 27 », « C1=20 et C2= 13 », « C1 : 09 cm / C2 :20 cm »
_MULTI = re.compile(r"(?:\bc(?:uve)?\s*2\b)|(?:\d\s*(?:cm)?\s*(?:et|/)\s*\d)", re.I)


def nb_cuves_releve(raw) -> int:
    """Nombre de cuves lues dans le texte du relevé (2 si le relevé donne deux valeurs, sinon 1)."""
    return 2 if raw and _MULTI.search(str(raw)) else 1


def _n(v, d=0):
    return None if v is None else round(float(v), d)


class Command(BaseCommand):
    help = "Excel des cuves à corriger (relevés en cm sans litres d'un mois), avec colonnes à compléter. Aucune donnée modifiée."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM (défaut 2026-11)")
        parser.add_argument("--jours-apres", type=int, default=5)
        parser.add_argument("--sortie", default=None, help="Chemin du fichier (défaut MEDIA_ROOT/exports/cuves_a_corriger_AAAA-MM.xlsx)")
        parser.add_argument("--terminal", action="store_true",
                            help="Affiche la liste dans le terminal (à copier-coller) au lieu d'écrire le fichier Excel")

    def handle(self, *args, **o):
        try:
            y, m = (int(x) for x in o["mois"].split("-"))
            a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        except ValueError as exc:
            raise CommandError("--mois attendu au format AAAA-MM") from exc
        tz = timezone.get_current_timezone()
        lo = timezone.make_aware(datetime.combine(a, time.min), tz)
        hi = timezone.make_aware(datetime.combine(b + timedelta(days=o["jours_apres"] + 1), time.min), tz)
        obs = list(OBS.objects.filter(observation_datetime__gte=lo, observation_datetime__lt=hi, level_cm__isnull=False,
                                      level_liters__isnull=True, estimated_liters__isnull=True)
                   .values("site_id", "tank_id", "source_type", "observation_datetime", "level_cm", "level_raw", "estimation_detail",
                           "conversion_status").order_by("observation_datetime"))
        sites = sorted({r["site_id"] for r in obs})
        tanks = defaultdict(list)
        for t in TANK.objects.filter(site_id__in=sites, active=True).exclude(validation_status="REJETEE").select_related("tank_model").order_by("site_id", "tank_id"):
            tanks[t.site_id].append(t)
        noms = dict(Site.objects.filter(site_id__in=sites).values_list("site_id", "name"))

        par_site = defaultdict(list)
        for r in obs:
            par_site[r["site_id"]].append(r)
        lignes = []
        for sid in sites:
            rs = par_site[sid]
            ts = tanks.get(sid, [])
            multi = len(ts) > 1
            last = rs[-1]
            n_rel = max(nb_cuves_releve(r["level_raw"]) for r in rs)
            cats = Counter(_cat((r["estimation_detail"] or {}).get("refus"), r["conversion_status"], multi, r["tank_id"]) for r in rs)
            cat = min(cats, key=lambda k: (-cats[k], k))
            manque = n_rel > 1 and n_rel > len(ts)   # le relevé donne 2 cuves, le référentiel en connaît moins (un site sans cuve à 1 valeur reste « Sans cuve »)
            if manque:
                cat = "3"
            note_cuves = (f"Le relevé donne {n_rel} cuves, le référentiel EnerTrack en a {len(ts)} : décrire la (les) cuve(s) "
                          "manquante(s)" if manque else None)
            motifs = Counter((r["estimation_detail"] or {}).get("refus") or f"statut {r['conversion_status']}" for r in rs)
            motif = motifs.most_common(1)[0][0]
            base = [LIB[cat][0], sid, noms.get(sid), len(rs), ", ".join(sorted({r["source_type"] for r in rs})),
                    timezone.localtime(last["observation_datetime"]).date(), last["level_raw"] or _n(last["level_cm"], 1)]
            if not ts:
                lignes.append(base + [None] * 12 + [motif, note_cuves or "Aucune cuve dans le référentiel EnerTrack"])
                continue
            for t in ts:
                spec = TC.TankSpec.from_model(t)
                full = cal = None
                try:
                    full = spec.geometric_capacity_l() if spec.has_geometry() else None
                    cal = spec.calibration()
                except Exception:  # noqa: BLE001 — cotes incohérentes : la colonne reste vide
                    pass
                rem = note_cuves or ("Cuve décrite depuis le relevé : un recalcul suffit (reestimate_stock_observations)"
                                     if cat == "1" and spec.has_geometry() else None)
                if t.shape_family == "h-circ" and spec.d2:
                    rem = "; ".join(x for x in (rem, f"Cuve ronde avec une 2e cote ({_n(spec.d2):g} cm) : vérifier la forme "
                                                     "(rectangulaire ou elliptique ?)") if x)
                lignes.append(base + [t.tank_id, t.validation_status, t.shape_family or t.shape, _n(spec.d1, 1), _n(spec.d2, 1),
                                      _n(spec.d3, 1), " / ".join(x for x in (spec.bottom, spec.top) if x), _n(spec.plate_capacity_l),
                                      _n(full), (cal or {}).get("gap_pct"), getattr(t.tank_model, "tank_model_id", None),
                                      t.compat_score, motif, rem])

        if o["terminal"]:
            self._terminal(lignes, a, b + timedelta(days=o["jours_apres"]), len(obs), len(sites))
            return

        wb = Workbook()
        ws = wb.active
        ws.title = "Notice"
        ws.append([f"Cuves à corriger — relevés en cm sans litres du {a:%d/%m/%Y} au {b + timedelta(days=o['jours_apres']):%d/%m/%Y}"])
        ws["A1"].font = Font(bold=True, size=13)
        ws.append([f"Extrait de la production EnerTrack le {timezone.localtime():%d/%m/%Y %H:%M} — {len(obs)} relevés sur {len(sites)} sites."])
        ws.append([])
        ws.append(["Catégorie", "Ce qu'il faut faire", "Sites", "Relevés"])
        for k, s, d in CATEGORIES:
            ls = [x for x in lignes if x[0] == s]
            ws.append([s, d, len({x[1] for x in ls}), sum(x[3] for x in {x[1]: x for x in ls}.values())])
        ws.append([])
        ws.append(["Colonnes grises : ce qu'EnerTrack connaît aujourd'hui. Colonnes jaunes : à compléter. Dimensions en cm, capacité en litres."])
        ws.append(["Formes : horizontale ronde, horizontale elliptique, verticale ronde, rectangulaire… (une ligne par cuve si plusieurs cuves)."])
        ws.append(["Retour : ressaisie dans EnerTrack (Suivi Carburant > Suivis Stock > Cuves à traiter) ou renvoi de ce fichier complété."])
        for c, w in zip("ABCD", (28, 100, 8, 8)):
            ws.column_dimensions[c].width = w

        gris, jaune = PatternFill("solid", fgColor="E7E9EE"), PatternFill("solid", fgColor="FFF2B3")
        head = CONNU + A_COMPLETER
        for k, s, _ in CATEGORIES:
            ls = [x for x in lignes if x[0] == s]
            if not ls:
                continue
            sh = wb.create_sheet(s[:31])
            sh.append(head)
            for i, h in enumerate(head, 1):
                cell = sh.cell(row=1, column=i)
                cell.font, cell.alignment = Font(bold=True), Alignment(wrap_text=True, vertical="top")
                cell.fill = jaune if h in A_COMPLETER else gris
                sh.column_dimensions[get_column_letter(i)].width = 14 if h not in ("Nom du site", "Motif EnerTrack", "Remarque") else 40
            for x in ls:
                sh.append(x + [None] * len(A_COMPLETER))
            for (cell,) in sh.iter_rows(min_row=2, min_col=6, max_col=6):
                cell.number_format = "DD/MM/YYYY"
            for row in sh.iter_rows(min_row=2, min_col=len(CONNU) + 1, max_col=len(head)):
                for cell in row:
                    cell.fill = jaune
            sh.freeze_panes = "C2"
            sh.auto_filter.ref = sh.dimensions

        out = Path(o["sortie"] or Path(settings.MEDIA_ROOT) / "exports" / f"cuves_a_corriger_{a:%Y-%m}.xlsx")
        out.parent.mkdir(parents=True, exist_ok=True)
        wb.save(out)
        print(f"{len(obs)} relevés sans litres, {len(sites)} sites, {len(lignes)} lignes (site × cuve) → {out}")
        for k, s, _ in CATEGORIES:
            n = len({x[1] for x in lignes if x[0] == s})
            if n:
                print(f"   {s} : {n} sites")
        print("Aucune donnée n'a été modifiée (seul le fichier Excel a été écrit).")


    @staticmethod
    def _terminal(lignes, a, fin, n_obs, n_sites):
        """Liste lisible à copier-coller : un bloc par catégorie, une ligne par site et par cuve."""
        print(f"CUVES À CORRIGER — relevés en cm sans litres du {a:%d/%m/%Y} au {fin:%d/%m/%Y} : {n_obs} relevés sur {n_sites} sites")
        print("Valeurs EnerTrack actuelles ; « — » = inconnu. Cotes en cm, capacités en litres.")
        for k, s, d in CATEGORIES:
            ls = [x for x in lignes if x[0] == s]
            if not ls:
                continue
            print(f"\n=== {s.upper()} — {len({x[1] for x in ls})} sites ===")
            print(d)
            for x in ls:
                (cat, sid, nom, n, src, dte, cm, cuve, statut, forme, c1, c2, c3, fonds, plaque, plein, ecart, modele, score, motif, rem) = x
                v = lambda z: "—" if z in (None, "") else (f"{z:g}" if isinstance(z, float) else str(z))  # noqa: E731
                cotes = " × ".join(v(c) for c in (c1, c2, c3) if c is not None) or "—"
                quand = dte.strftime("%d/%m") if hasattr(dte, "strftime") else v(dte)
                txt = (f"- {sid} ({v(nom)}) : {n} relevés, dernier le {quand} = « {v(cm)} »"
                       + (f" | cuve {v(cuve)} {v(statut)}, {v(forme)} {cotes}, plaque {v(plaque) + ' L' if plaque is not None else 'inconnue'}, calculé {v(plein) + ' L' if plein is not None else '—'}"
                          + (f" (écart {v(ecart)} %)" if ecart is not None else "") if cuve is not None else " | aucune cuve connue"))
                print(txt)
                if rem:
                    print(f"    → {rem}")
                if k == "6" and motif:
                    print(f"    → motif EnerTrack : {motif}")

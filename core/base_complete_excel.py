"""Base complète : export Excel du tableau (par partie) et import du fichier modifié en MISE À JOUR SEULE.

Export : ligne 1 = parties (cellules fusionnées, en couleur), ligne 2 = libellés, puis une ligne par site. Les colonnes grisées
sont en lecture seule (calculées ou tenues par leur partie : statut GE, cuves, gardiennage, factures du Pilotage GRID).
Import : on relit la ligne des libellés, on retrouve chaque site par son code. Règles :
  - une cellule vide ne change rien (rien n'est jamais effacé) ; une colonne grisée est ignorée ;
  - un code site inconnu n'est pas créé (signalé : la création se fait dans Gestion des sites) ;
  - une valeur invalide (zone inconnue, nombre illisible…) est signalée et ignorée ;
  - chaque valeur modifiée est journalisée et marquée « corrigée à la main » : la synchro de nuit ne l'écrase plus ;
  - sans appliquer=True : aperçu seulement, rien n'est écrit.
"""
from __future__ import annotations

import io
import re
from collections import Counter
from datetime import date, datetime
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

# (champ, libellé, partie, importable)
PARTIES = ["Identification", "Inventaire", "Facturation & contrat", "GE & énergie", "Cuves & carburant", "Pilotage GRID"]
COULEURS = {"Identification": "1E3A8A", "Inventaire": "0F766E", "Facturation & contrat": "1D4ED8", "GE & énergie": "B45309",
            "Cuves & carburant": "92400E", "Pilotage GRID": "047857"}
COLONNES = [
    ("site_id", "Code site", "Identification", False),
    ("name", "Nom", "Identification", True),
    ("zone", "Zone", "Identification", True),
    ("referentiel_origine", "Origine", "Identification", False),
    ("referentiel_a_valider", "À valider", "Identification", False),
    ("billing_typology", "Typologie facturée", "Inventaire", True),
    ("installed_typology", "Typologie installée", "Inventaire", True),
    ("ordered_typology", "Typologie contractuelle", "Inventaire", True),
    ("site_type", "Type (Indoor/Outdoor)", "Inventaire", True),
    ("configuration", "Configuration", "Inventaire", True),
    ("load_band", "Bande de load", "Inventaire", True),
    ("contract_number", "Contrat", "Facturation & contrat", True),
    ("meter_number", "Compteur", "Facturation & contrat", True),
    ("invoice_payment", "Paiement facture", "Facturation & contrat", True),
    ("grid_fee", "Redevance Grid", "Facturation & contrat", True),
    ("scope_status", "Scope", "Facturation & contrat", False),
    ("statut_ge", "Statut GE", "GE & énergie", False),
    ("nb_ge", "Nombre de GE", "GE & énergie", False),
    ("raccordement_grid", "Raccordement réseau", "GE & énergie", True),
    ("nb_cuves", "Cuves", "Cuves & carburant", False),
    ("capacite_cuves_l", "Capacité des cuves (L)", "Cuves & carburant", False),
    ("fuel_sensor", "Fuel Sensor", "Cuves & carburant", False),
    ("gardiennage", "Gardiennage", "Cuves & carburant", False),
    ("tarif_senelec", "Tarif Senelec", "Pilotage GRID", True),
    ("tension", "Tension", "Pilotage GRID", True),
    ("puissance_souscrite_kw", "Puissance souscrite (kW)", "Pilotage GRID", True),
    ("porteur_facture", "Porteur de la facture", "Pilotage GRID", True),
    ("pg_derniere_facture", "Dernière facture", "Pilotage GRID", False),
    ("pg_mois_complet", "Dernier mois complet", "Pilotage GRID", False),
    ("pg_ttc_dernier_mois", "TTC de ce mois (F)", "Pilotage GRID", False),
    ("pg_ttc_moyen_12m", "TTC moyen 12 mois (F)", "Pilotage GRID", False),
]
POURQUOI_LECTURE = {
    "statut_ge": "Statut GE : corriger dans Gestion des sites › Référentiel GE (correction tracée).",
    "nb_cuves": "Cuves : modifier la Base cuves (Configuration Fuel).",
    "gardiennage": "Gardiennage : modifier dans Configuration Fuel.",
}
STATUT_GE = {"GE_FIXE": "GE fixe", "SANS_GE": "Sans GE", "GE_MOBILE": "GE mobile ponctuel"}
SCOPE = {"IN_SCOPE": "In scope", "OUT_OF_SCOPE": "Out of scope", "UNKNOWN": "Inconnu"}
ORIGINE = {"": "Gestion des sites", "FUEL": "Créé depuis le Fuel", "PILOTAGE_GRID": "Créé depuis le Pilotage GRID"}
SITE_TYPES = {"INDOOR": "INDOOR", "OUTDOOR": "OUTDOOR"}


def _affiche(champ, v):
    if champ == "referentiel_origine":
        return ORIGINE.get(v or "", v)
    if v is None or v == "":
        return None
    if champ == "statut_ge":
        return STATUT_GE.get(v, v)
    if champ == "scope_status":
        return SCOPE.get(v, v)
    if champ in ("grid_fee", "referentiel_a_valider"):
        return "Oui" if v else "Non"
    if isinstance(v, Decimal):
        return float(v)
    return v


def exporter(lignes: list[dict]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Base complète"
    blanc = Font(bold=True, color="FFFFFF")
    gris = PatternFill("solid", fgColor="E5E7EB")
    col = 1
    for partie in PARTIES:
        cols = [c for c in COLONNES if c[2] == partie]
        ws.cell(1, col, partie).font = blanc
        for i in range(len(cols)):
            ws.cell(1, col + i).fill = PatternFill("solid", fgColor=COULEURS[partie])
        ws.merge_cells(start_row=1, start_column=col, end_row=1, end_column=col + len(cols) - 1)
        ws.cell(1, col).alignment = Alignment(horizontal="center")
        col += len(cols)
    for j, (champ, lib, partie, imp) in enumerate(COLONNES, start=1):
        c = ws.cell(2, j, lib)
        c.font = Font(bold=True, color="111827" if imp else "6B7280")
        c.fill = PatternFill("solid", fgColor="DBEAFE" if imp else "E5E7EB")
        if not imp:
            c.comment = Comment(POURQUOI_LECTURE.get(champ, "Lecture seule : colonne ignorée à l'import."), "EnerTrack")
        ws.column_dimensions[get_column_letter(j)].width = max(12, min(30, len(lib) + 4))
    for i, l in enumerate(lignes, start=3):
        for j, (champ, _, _, imp) in enumerate(COLONNES, start=1):
            c = ws.cell(i, j, _affiche(champ, l.get(champ)))
            if not imp:
                c.fill = gris
    ws.freeze_panes = "B3"
    ws.auto_filter.ref = f"A2:{get_column_letter(len(COLONNES))}{max(2, len(lignes) + 2)}"
    aide = wb.create_sheet("Lisez-moi")
    for ligne in [
        ["Base complète — export EnerTrack du " + timezone.localtime().strftime("%d/%m/%Y %H:%M")],
        [],
        ["Ce fichier peut être modifié puis réimporté (Base complète › Importer). L'import ne fait que des mises à jour :"],
        ["• une cellule vide ne change rien : aucune donnée n'est jamais effacée ;"],
        ["• les colonnes grisées sont en lecture seule et ignorées (statut GE, cuves, gardiennage, factures du Pilotage GRID) ;"],
        ["• un code site inconnu n'est pas créé : créez-le dans Gestion des sites ;"],
        ["• ne modifiez pas les lignes 1 et 2 (parties et libellés) ; l'ordre des colonnes peut changer ;"],
        ["• avant d'écrire, l'import montre un aperçu des changements à valider ;"],
        ["• une valeur importée est marquée « corrigée à la main » : la mise à jour automatique de nuit ne l'écrase plus."],
        [],
        ["Valeurs : Zone = code à 3 lettres (DKR, THS…) ; Redevance Grid = Oui / Non ; Puissance = nombre (kW)."],
    ]:
        aide.append(ligne)
    aide.column_dimensions["A"].width = 120
    aide["A1"].font = Font(bold=True, size=13)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _norm(champ, v):
    """Valeur de cellule → valeur du champ ; (None, None) = vide (pas de changement) ; (None, message) = invalide."""
    from core.models import Site

    if v is None or (isinstance(v, str) and not v.strip()):
        return None, None
    if isinstance(v, (datetime, date)):
        v = v.isoformat()[:10]
    if champ == "zone":
        z = str(v).strip().upper()
        return (z, None) if z in dict(Site.ZONE_CHOICES) else (None, f"zone « {v} » inconnue")
    if champ == "grid_fee":
        s = str(v).strip().lower()
        if s in ("oui", "o", "yes", "true", "1", "vrai"):
            return True, None
        if s in ("non", "n", "no", "false", "0", "faux"):
            return False, None
        return None, f"Redevance Grid « {v} » : Oui ou Non attendu"
    if champ == "site_type":
        s = str(v).strip().upper()
        return (SITE_TYPES[s], None) if s in SITE_TYPES else (None, f"type « {v} » : Indoor ou Outdoor attendu")
    if champ == "puissance_souscrite_kw":
        try:
            x = float(str(v).replace(",", ".").replace(" ", ""))
        except ValueError:
            return None, f"puissance « {v} » illisible"
        return (x, None) if x > 0 else (None, "puissance ≤ 0")
    if isinstance(v, float) and v.is_integer() and champ in ("contract_number", "meter_number"):
        v = int(v)   # Excel lit les numéros comme des nombres
    return str(v).strip(), None


def _cle(v):
    """Forme comparable d'une cellule (Excel relit les nombres en float et les dates en datetime)."""
    if v is None or v == "":
        return ""
    if isinstance(v, (datetime, date)):
        return v.isoformat()[:10]
    if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
        return round(float(v), 3)
    return str(v).strip()


def _egal(a, b) -> bool:
    if isinstance(b, float) or isinstance(a, (float, Decimal)):
        try:
            return a is not None and abs(float(a) - float(b)) < 1e-6
        except (TypeError, ValueError):
            return False
    return (a if a is not None else "") == b


def importer(fichier, user, appliquer: bool = False) -> dict:
    from openpyxl import load_workbook

    from core.models import Site, SiteReferentielChange

    try:
        wb = load_workbook(fichier, read_only=True, data_only=True)
    except Exception:   # noqa: BLE001
        return {"erreur": "Fichier illisible : un fichier Excel (.xlsx) exporté depuis Base complète est attendu."}
    ws = wb["Base complète"] if "Base complète" in wb.sheetnames else wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    entete, lus = None, 0
    par_lib = {lib.lower(): (champ, imp) for champ, lib, _, imp in COLONNES}
    for r in rows:   # la ligne des libellés : celle qui contient « Code site » (ligne 2 de l'export, ou 1)
        lus += 1
        if any(str(c or "").strip().lower() == "code site" for c in r):
            entete = [par_lib.get(str(c or "").strip().lower()) for c in r]
            break
        if lus >= 5:
            break
    if not entete:
        return {"erreur": "Colonne « Code site » introuvable dans les 5 premières lignes : utiliser un fichier exporté depuis Base complète."}
    i_code = next(i for i, e in enumerate(entete) if e and e[0] == "site_id")
    from core.views_base_complete import _avec_pilotage, _ligne

    qs, dernier = _avec_pilotage(Site.objects.filter(country=getattr(user, "pays", "sen")))
    sites, lecture = {}, {}
    for s in qs:
        sites[s.site_id.upper()] = s
        lecture[s.site_id] = _ligne(s, dernier)   # valeurs telles qu'exportées, pour repérer les colonnes grisées modifiées
    lot = "IMPORT-" + timezone.now().strftime("%Y%m%d-%H%M%S")
    source = f"Import Base complète ({getattr(user, 'username', '')})"
    modifs: dict = {}
    journal, exemples, inconnus, invalides = [], [], [], []
    par_champ, ignores = Counter(), Counter()
    nb_lignes = 0
    for n, r in enumerate(rows, start=lus + 1):
        code = str(r[i_code] or "").strip().upper() if i_code < len(r) else ""
        if not code:
            continue
        nb_lignes += 1
        site = sites.get(code)
        if site is None:
            inconnus.append(code)
            continue
        for i, e in enumerate(entete):
            if not e or e[0] == "site_id" or i >= len(r):
                continue
            champ, imp = e
            v, err = _norm(champ, r[i]) if imp else (None, None)
            if not imp:
                if r[i] not in (None, "") and _cle(_affiche(champ, lecture[site.site_id].get(champ))) != _cle(r[i]):
                    ignores[champ] += 1
                continue
            if err:
                invalides.append({"ligne": n, "site": code, "message": err})
                continue
            if v is None or _egal(getattr(site, champ), v):
                continue
            ancien = getattr(site, champ)
            setattr(site, champ, v)
            modifs.setdefault(site.pk, (site, set()))[1].add(champ)
            par_champ[champ] += 1
            ligne = {"site": site.site_id, "champ": champ, "ancien": "" if ancien is None else str(ancien), "nouveau": str(v)}
            exemples.append(ligne)
            journal.append(SiteReferentielChange(lot=lot, site_id=site.site_id, champ=champ, ancien=ligne["ancien"],
                                                 nouveau=ligne["nouveau"], source=source))
    if appliquer and modifs:
        maintenant = timezone.now()
        with transaction.atomic():
            for site, champs in modifs.values():
                site.referentiel_champs_manuels = sorted(set(site.referentiel_champs_manuels or []) | champs)
                site.referentiel_sources = {**(site.referentiel_sources or {}),
                                            **{c: {"source": source, "date": maintenant.date().isoformat()} for c in champs}}
                site.save()   # save() : les règles de Gestion des sites s'appliquent (scope, rattachement des contrats)
            SiteReferentielChange.objects.bulk_create(journal, batch_size=1000)
    lib = {c: l for c, l, _, _ in COLONNES}
    return {
        "applique": bool(appliquer and modifs), "lot": lot if appliquer and modifs else None, "lignes": nb_lignes,
        "sites_modifies": len(modifs), "valeurs_modifiees": sum(par_champ.values()),
        "par_champ": {lib[c]: n for c, n in par_champ.most_common()},
        "colonnes_lecture_seule_ignorees": {lib[c]: n for c, n in ignores.most_common()},
        "inconnus": inconnus[:200], "nb_inconnus": len(inconnus), "invalides": invalides[:200], "nb_invalides": len(invalides),
        "exemples": [{**x, "champ": lib[x["champ"]]} for x in exemples[:300]],
    }

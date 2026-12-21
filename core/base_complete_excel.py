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
PARTIES = ["Identification", "Inventaire (Base GE)", "Gestion des sites", "Facturation & contrat", "GE & énergie",
           "Cuves & carburant", "Pilotage GRID"]
COULEURS = {"Identification": "1E3A8A", "Inventaire (Base GE)": "0F766E", "Gestion des sites": "334155",
            "Facturation & contrat": "1D4ED8", "GE & énergie": "B45309", "Cuves & carburant": "92400E", "Pilotage GRID": "047857"}
_I, _G, _F = "Inventaire (Base GE)", "Gestion des sites", "Facturation & contrat"
COLONNES = [
    ("site_id", "Code site", "Identification", False),
    ("name", "Nom", "Identification", True),
    ("zone", "Zone", "Identification", True),
    ("referentiel_origine", "Origine", "Identification", False),
    ("referentiel_a_valider", "À valider", "Identification", False),
    # Bloc INVENTAIRE du Suivi Conso : dernier fichier Base GE de la Configuration Fuel (à corriger dans ce fichier)
    ("inv_statut_facturation", "Statut Facturation", _I, False),
    ("inv_batch_operationnel", "Batch opérationnel", _I, False),
    ("inv_ville", "Ville", _I, False),
    ("inv_zone_urbain_rural", "Zone (Urbain / Rural)", _I, False),
    ("inv_type_site", "Type de site (Greenfield / Rooftop)", _I, False),
    ("inv_region", "Région O&M", _I, False),
    ("inv_typologie_reelle", "Typologie réelle", _I, False),
    ("inv_typo_simple", "Typo simple", _I, False),
    ("inv_typologie_facturee", "Typologie Facturée (Base GE)", _I, False),
    ("inv_typologie_facturee_standard", "Typologie facturée standard", _I, False),
    ("inv_details_typologie_facturee_standard", "Détails Typologie facturée standard", _I, False),
    ("inv_statut_facture_ge", "Statut Site facturé avec ou sans GE", _I, False),
    ("inv_typologie_cible", "Typologie Cible Contractuelle", _I, False),
    ("inv_puissance_contractuelle", "Puissance contractuelle", _I, False),
    ("inv_indoor_outdoor", "Indoor / Outdoor", _I, False),
    ("inv_on_grid", "On-Grid / Off-Grid", _I, False),
    ("inv_priorite", "Priorité", _I, False),
    ("inv_categorie", "Catégorie", _I, False),
    ("inv_site_class", "Site class", _I, False),
    ("fuel_sensor_fiable", "Données Fuel Sensor fiables (Fuel Manager)", _I, False),
    # Gestion des sites
    ("billing_typology", "Typologie facturée", _G, True),
    ("installed_typology", "Typologie installée", _G, True),
    ("ordered_typology", "Typologie contractuelle", _G, True),
    ("site_type", "Type (Indoor/Outdoor)", _G, True),
    ("installed_site_type", "Type installé", _G, False),
    ("ordered_site_type", "Type contractuel", _G, False),
    ("configuration", "Configuration", _G, True),
    ("load_band", "Bande de load", _G, True),
    ("analysis_load", "Load d'analyse (W)", _G, False),
    ("batch_operational", "Batch opérationnel (Gestion des sites)", _G, True),
    ("modernized", "Modernisé", _G, False),
    ("transformer_capacity", "Capacité transformateur", _G, False),
    ("indoor_billed_outdoor", "Indoor facturé Outdoor", _G, False),
    ("not_yet_solarized", "Pas encore solarisé", _G, False),
    ("solarization_date", "Date de solarisation", _G, False),
    ("target_mapping_key", "Clé de target", _G, False),
    ("load_comment_category", "Catégorie commentaire load", _G, True),
    ("energy_desk_comment", "Commentaire Energy Desk", _G, True),
    ("contract_number", "Contrat", _F, True),
    ("meter_number", "Compteur", _F, True),
    ("meter_status", "Statut compteur", _F, False),
    ("invoice_payment", "Paiement facture", _F, True),
    ("grid_fee", "Redevance Grid", _F, True),
    ("scope_status", "Scope", _F, False),
    ("statut_ge", "Statut GE", "GE & énergie", False),
    ("nb_ge", "Nombre de GE", "GE & énergie", False),
    ("ge_type", "Type de GE", "GE & énergie", False),
    ("ge_fabricant", "Fabricant GE", "GE & énergie", False),
    ("ge_puissance_kva", "Puissance GE (kVA)", "GE & énergie", False),
    ("batterie_ah", "Capacité batterie (Ah)", "GE & énergie", False),
    ("raccordement_grid", "Raccordement réseau", "GE & énergie", True),
    ("nb_cuves", "Cuves", "Cuves & carburant", False),
    ("capacite_cuves_l", "Capacité des cuves (L)", "Cuves & carburant", False),
    ("fuel_sensor", "Fuel Sensor", "Cuves & carburant", False),
    ("gardiennage", "Gardiennage", "Cuves & carburant", False),
    ("tarif_senelec", "Tarif Senelec", "Pilotage GRID", True),
    ("tension", "Tension", "Pilotage GRID", True),
    ("puissance_souscrite_kw", "Puissance souscrite (kW)", "Pilotage GRID", True),
    ("porteur_facture", "Porteur de la facture", "Pilotage GRID", True),
    ("pg_region", "Région (Pilotage)", "Pilotage GRID", False),
    ("pg_contrat", "Contrat (Pilotage)", "Pilotage GRID", False),
    ("pg_changement_contrat", "Changement de contrat", "Pilotage GRID", False),
    ("pg_derniere_facture", "Dernière facture", "Pilotage GRID", False),
    ("pg_mois_complet", "Dernier mois complet", "Pilotage GRID", False),
    ("pg_kwh_dernier_mois", "kWh de ce mois", "Pilotage GRID", False),
    ("pg_ht_dernier_mois", "HT de ce mois (F)", "Pilotage GRID", False),
    ("pg_ttc_dernier_mois", "TTC de ce mois (F)", "Pilotage GRID", False),
    ("pg_ttc_moyen_12m", "TTC moyen 12 mois (F)", "Pilotage GRID", False),
]
POURQUOI_LECTURE = {
    "statut_ge": "Statut GE : corriger dans Gestion des sites › Référentiel GE (correction tracée).",
    "nb_cuves": "Cuves : modifier la Base cuves (Configuration Fuel).",
    "gardiennage": "Gardiennage : modifier dans Configuration Fuel.",
    **{c: "Bloc INVENTAIRE : modifier le fichier Base GE puis le réimporter dans Configuration Fuel." for c, _, p, _ in COLONNES
       if p == "Inventaire (Base GE)"},
    **{c: "GE : modifier le fichier Base GE (Configuration Fuel)." for c in ("ge_type", "ge_fabricant", "ge_puissance_kva", "batterie_ah")},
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
    if champ in ("grid_fee", "referentiel_a_valider", "modernized", "indoor_billed_outdoor", "not_yet_solarized", "pg_changement_contrat"):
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
        ["• les colonnes grisées sont en lecture seule et ignorées (bloc Inventaire du fichier Base GE, GE, cuves, gardiennage, factures du Pilotage GRID) ;"],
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
    from core.views_base_complete import _avec_pilotage, _enrichir, _ligne

    qs, dernier = _avec_pilotage(Site.objects.filter(country=getattr(user, "pays", "sen")))
    sites, lecture = {}, {}
    for s in qs:
        sites[s.site_id.upper()] = s
        lecture[s.site_id] = _ligne(s, dernier)
    _enrichir(list(lecture.values()))   # valeurs telles qu'exportées, pour repérer les colonnes grisées modifiées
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

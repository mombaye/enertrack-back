# fuel_tracking/services/base_ge.py
"""
Fichier « Base GE » (rubrique Configuration, type BASE_GE) : type de GE par site, source du champ « Type de GE » du
Suivi Conso (bloc ESTIMATION CONSOMMATION FUEL THÉORIQUE) — décision métier.

Feuille lue : la première dont une ligne d'en-tête contient « Site ID » et « Type de GE » (ex. « Feuil32 »).
Colonnes : Site ID, Type de GE (libellé « MARQUE - MODÈLE », ex. « SDMO - K22 », ou modèle seul « K22 » dans Base GE VF5),
Fabricant GE (facultatif, Base GE VF5 : quand la colonne existe, c'est elle qui donne le fabricant), Puissance GE (KVA).
Onglet « GENSET DB » du même fichier (Base GE VF5, décision du 25/11/2026) : PRP [kVA] et courbe CPH (a, b, c) par type de GE,
lus à l'import et gardés dans le résumé du lot ; source PRIORITAIRE de la PRP et des courbes du Suivi Conso (GENSET DB du
Closing de référence et fiches constructeur seulement pour un type absent de cet onglet).
Colonne facultative « Capacité (totale) batterie installée [Ah] » (décision du Fuel Manager du 07/12/2026, plus de fichier
Output App Fuel à partir de novembre) : source de la capacité batterie de la formule du Closing (puissance GE des sites sans
puissance GE / redresseur ni recharge batterie Snowflake) ; case vide → rien (jamais 0).
Chaque ligne devient une ligne d'import (FuelImportRow) : ACCEPTED ; WARNING si site inconnu de Gestion des sites, doublon
(première occurrence conservée) ou type vide ; jamais de type inventé. Le dernier fichier importé fait foi (relu par ge_info).
"""
from __future__ import annotations

import re

from fuel_tracking.services import stock_import_files as F

SOURCE_LABEL = "Fichier Base GE"


def _norm(v) -> str:
    return " ".join(str(v or "").replace("\n", " ").split()).strip().lower()


# Bloc INVENTAIRE du Suivi Conso (demande du 16/12/2026, fichier Base GE VF7) : en-tête normalisé (_norm) → champ du bloc.
# Les 5 premiers champs existaient déjà (Gestion des sites / Snowflake) : la valeur du fichier passe devant quand elle existe.
INVENTAIRE_COLS = {
    "région o&m": "region", "indoor / outdoor": "indoor_outdoor", "on-grid / off-grid": "on_grid",
    "typology cible contractuel": "typologie_cible", "typologie facturée": "typologie_facturee",
    "statut facturation": "statut_facturation", "batch opérationel": "batch_operationnel", "ville": "ville",
    "zone (urbain / rural)": "zone_urbain_rural", "type de site (greenfield / rooftop)": "type_site",
    "typologie réelle": "typologie_reelle", "typo simple": "typo_simple", "typologie facturée standard": "typologie_facturee_standard",
    "détails typologie facturée standard": "details_typologie_facturee_standard",
    "statut site facturé avec ou sans ge": "statut_facture_ge", "puissance contractuelle": "puissance_contractuelle",
    "priorité": "priorite", "categorie": "categorie", "site class": "site_class",
}
INVENTAIRE_FIELDS = tuple(INVENTAIRE_COLS.values())
_VIDES = ("", "#N/A", "#REF!", "#VALUE!", "#DIV/0!", "#NAME?", "N/A")


def _inv_value(v):
    """Valeur d'inventaire du fichier : texte aux espaces normalisés, nombre tel quel ; vide / erreur Excel → None (jamais 0)."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    t = " ".join(str(v).split())
    return None if t in _VIDES else t


def find_header(rows) -> tuple[int, dict] | None:
    for n, row in enumerate(rows):
        if n > 30:
            break
        h = [_norm(v) for v in (row or [])]
        if "site id" in h and "type de ge" in h:
            kva = next((i for i, x in enumerate(h) if x.startswith("puissance ge")), None)
            nom = h.index("nom") if "nom" in h else None
            fab = h.index("fabricant ge") if "fabricant ge" in h else None   # Base GE VF5 : colonne fabricant à part
            batt = next((i for i, x in enumerate(h) if "batterie" in x and "capacit" in x), None)   # capacité batterie (Ah)
            # colonnes qui déclarent un GE sur le site (périmètre Suivi Carburant, 08/12/2026) : le fichier liste désormais TOUS les sites
            tfac = h.index("typologie facturée") if "typologie facturée" in h else None
            tsim = h.index("typo simple") if "typo simple" in h else None
            bop = next((i for i, x in enumerate(h) if x.startswith("batch op")), None)
            inv = {}
            for i, x in enumerate(h):
                k = INVENTAIRE_COLS.get(x) or ("batch_operationnel" if x.startswith("batch op") else None)
                if k and k not in inv:   # première colonne de ce nom
                    inv[k] = i
            return n, {"site": h.index("site id"), "type": h.index("type de ge"), "kva": kva, "nom": nom, "fab": fab, "batt": batt,
                       "tfac": tfac, "tsim": tsim, "bop": bop, "inv": inv}
    return None


# Colonnes propres au GE (décision du 16/12/2026) : Base GE VF7 remplit typologie facturée, typo simple et batch opérationnel
# pour TOUS les sites (3 391 sites au lieu de 582) ; seules ces colonnes déclarent désormais un GE.
GE_FIELDS = ("type_ge", "fabricant_ge", "puissance_ge_kva")


def declare_ge(raw: dict) -> bool:
    """Le fichier déclare un GE sur le site : type de GE, fabricant ou puissance GE (kVA) renseigné. Le fichier Base GE liste tous
    les sites (capacité batterie, bloc INVENTAIRE) ; seuls ceux-là entrent dans le périmètre du Suivi Carburant (règle du
    08/12/2026, restreinte aux colonnes du GE le 16/12/2026 : le tableau n'affiche que les sites avec GE, comme avant)."""
    return any((raw or {}).get(f) not in (None, "", 0, "0") for f in GE_FIELDS)


def process_base_ge_file(batch, file_bytes: bytes, file_name: str) -> dict:
    from fuel_tracking.models import FuelImportRow as Row
    from fuel_tracking.services.stock_registry import SiteResolver

    found = None
    for name, rows in F.iter_sheets(file_bytes, file_name):
        rows = list(rows)
        head = find_header(rows)
        if head:
            found = (name, rows, head)
            break
    if found is None:
        raise ValueError("Colonnes « Site ID » et « Type de GE » introuvables : fichier Base GE non reconnu.")
    name, rows, (hi, cols) = found
    resolver = SiteResolver()
    # filtre du périmètre seulement si le fichier liste aussi des sites sans GE (colonnes Typologie facturée / Typo simple / Batch
    # opérationnel présentes) ; sinon, fichier réduit aux sites avec GE : tous ses sites restent dans le périmètre, comme avant
    filtre = any(cols.get(c) is not None for c in ("tfac", "tsim", "bop"))
    stats = {"onglet": name, "lignes_lues": 0, "types": 0, "sans_type": 0, "doublons": 0, "sites_inconnus": 0, "sites_perimetre": 0,
             "perimetre_ge": filtre}   # True : latest_sites ne garde que les sites qui déclarent un GE (raw["declare_ge"])
    seen, out = set(), []
    get = lambda row, k: row[cols[k]] if cols.get(k) is not None and cols[k] < len(row) else None  # noqa: E731
    for k, row in enumerate(rows[hi + 1:], start=hi + 2):
        row = list(row or [])
        site_raw = str(get(row, "site") or "").strip()
        if not re.match(r"^[A-Za-z0-9]+_[A-Za-z0-9]+", site_raw):
            continue
        stats["lignes_lues"] += 1
        resolved = resolver.resolve(site_raw)
        key = (resolved or site_raw).upper()
        typ = " ".join(str(get(row, "type") or "").split()) or None
        kva = F.parse_number(get(row, "kva"))
        fab = " ".join(str(get(row, "fab") or "").split()) or None
        raw = {"site_id": site_raw, "nom": F._jsonable(get(row, "nom")), "type_ge": typ, "puissance_ge_kva": kva}
        if cols.get("fab") is not None:
            raw["fabricant_ge"] = fab
        if cols.get("batt") is not None:
            ah = F.parse_number(get(row, "batt"))
            raw["batterie_ah"] = ah if ah is not None and ah > 0 else None   # 0 ou vide : capacité non renseignée
        for c, f in (("tfac", "typologie_facturee"), ("tsim", "typo_simple"), ("bop", "batch_operationnel")):
            if cols.get(c) is not None:
                v = " ".join(str(get(row, c) or "").split())
                raw[f] = v if v not in ("", "0") else None
        if cols.get("inv"):   # bloc INVENTAIRE (Base GE VF7)
            raw["inventaire"] = {k: _inv_value(row[i] if i < len(row) else None) for k, i in cols["inv"].items()}
        raw["declare_ge"] = declare_ge(raw)
        if raw["declare_ge"] and key not in seen:
            stats["sites_perimetre"] += 1
        msgs, status = [], Row.ValidationStatus.ACCEPTED
        if key in seen:
            msgs.append({"code": "DUPLICATE_ALREADY_IMPORTED", "message": "Site déjà présent plus haut : première occurrence conservée."})
            status = Row.ValidationStatus.WARNING
            stats["doublons"] += 1
        else:
            seen.add(key)
            if not typ:
                msgs.append({"code": "TYPE_GE_VIDE", "message": "Type de GE vide dans le fichier : aucun type retenu pour ce site."})
                status = Row.ValidationStatus.WARNING
                stats["sans_type"] += 1
            else:
                stats["types"] += 1
            if resolved is None:
                from fuel_tracking.services.sites_en_attente import CODE, MESSAGE   # lot R2 : en attente, jamais chargé

                msgs.append({"code": CODE, "message": MESSAGE})
                status = Row.ValidationStatus.PENDING
                stats["sites_inconnus"] += 1
        out.append(Row(batch=batch, sheet_name=name, row_number=k, raw_payload=raw, site_id_raw=site_raw, site_id_resolved=resolved,
                       validation_status=status, messages=msgs, row_fingerprint=F.fingerprint("BASE_GE", key, typ)))
    Row.objects.bulk_create(out, batch_size=1000)
    stats["genset_db"] = genset_db_from_file(file_bytes, file_name)   # onglet « GENSET DB » du même fichier (Base GE VF5)
    # Pas de vidage de cache : le Suivi Conso lit le dernier fichier Base GE en base à chaque affichage (ge_info.sites_info) ;
    # les puissances GENSET DB et les données Snowflake / ENOC en cache restent disponibles.
    return stats


def _latest_rows() -> tuple[dict, str | None]:
    """site → ligne brute (type renseigné, première occurrence) du dernier fichier Base GE importé ; (lignes, nom du fichier)."""
    from fuel_tracking.models import FuelImportBatch as B, FuelImportRow as Row

    b = B.objects.filter(source_type="BASE_GE").exclude(status__in=("REJECTED", "FAILED")).order_by("-received_at").first()
    if b is None:
        return {}, None
    out = {}
    for sid_res, sid_raw, raw in (Row.objects.filter(batch=b).exclude(validation_status="REJECTED").order_by("row_number")
                                  .values_list("site_id_resolved", "site_id_raw", "raw_payload")):
        if not (raw or {}).get("type_ge"):
            continue
        key = (sid_res or "").strip().upper()   # lot R2 : site inconnu en attente, jamais lu
        if key and key not in out:
            out[key] = raw
    return out, b.file_name


def latest_sites() -> dict[str, str | None]:
    """Sites du dernier fichier Base GE importé qui DÉCLARENT un GE (voir declare_ge) → nom du site du fichier (None si absent).
    Ces sites font partie du périmètre du Suivi Carburant ; vide si aucun fichier. Lot importé avant le 08/12/2026 (sans le
    marquage « declare_ge ») : tous ses sites, comme avant (l'ancien fichier ne listait que les sites avec GE) — réimporter le
    fichier pour appliquer le filtre."""
    from fuel_tracking.models import FuelImportBatch as B, FuelImportRow as Row

    b = B.objects.filter(source_type="BASE_GE").exclude(status__in=("REJECTED", "FAILED")).order_by("-received_at").first()
    if b is None:
        return {}
    filtre = bool((b.summary or {}).get("perimetre_ge"))
    out: dict[str, str | None] = {}
    for sid_res, sid_raw, raw in (Row.objects.filter(batch=b).exclude(validation_status="REJECTED").order_by("row_number")
                                  .values_list("site_id_resolved", "site_id_raw", "raw_payload")):
        key = (sid_res or "").strip().upper()   # lot R2 : site inconnu en attente, jamais lu
        if filtre and not (raw or {}).get("declare_ge"):
            continue
        if key and key not in out:
            nom = (raw or {}).get("nom")
            out[key] = str(nom).strip() if nom not in (None, "") else None
    return out


def latest_site_count() -> tuple[int, str] | None:
    """(nombre de sites distincts, nom du fichier) du fichier Base GE en vigueur : TOUS ses sites, avec ou sans GE (lignes rejetées
    exclues). None si aucun fichier Base GE n'a été importé. Sert à « Nbre de site » de la synthèse (décision du 08/12/2026)."""
    from fuel_tracking.models import FuelImportBatch as B, FuelImportRow as Row

    b = B.objects.filter(source_type="BASE_GE").exclude(status__in=("REJECTED", "FAILED")).order_by("-received_at").first()
    if b is None:
        return None
    keys = {(r or s or "").strip().upper() for r, s in Row.objects.filter(batch=b).exclude(validation_status="REJECTED")
            .values_list("site_id_resolved", "site_id_raw")}
    keys.discard("")
    return (len(keys), b.file_name) if keys else None


def latest_types() -> tuple[dict, str | None]:
    """site → (type de GE, puissance GE kVA du fichier) du dernier fichier Base GE importé ; (valeurs, nom du fichier)."""
    rows, name = _latest_rows()
    return {k: (r["type_ge"], r.get("puissance_ge_kva")) for k, r in rows.items()}, name


def genset_db_from_file(file_bytes: bytes, file_name: str) -> dict | None:
    """Onglet « GENSET DB » du classeur → {"types": clé → [PRP kVA], "courbes": clé → [[a, b, c]], "fabricants", "lignes"} ;
    None si le fichier n'a pas cet onglet (ancien fichier Base GE : la GENSET DB du Closing reste la source)."""
    from fuel_tracking.services.ge_info import parse_genset_db

    for _n, rows in F.iter_sheets(file_bytes, file_name, only={"GENSET DB"}):
        mfs, crv = set(), {}
        gdb = parse_genset_db(list(rows), mfs, crv)
        if gdb:
            return {"types": {k: sorted(v) for k, v in gdb.items()}, "courbes": {k: sorted(list(x) for x in v) for k, v in crv.items()},
                    "fabricants": sorted(mfs), "lignes": len(gdb)}
    return None


def latest_genset_db() -> tuple[dict, dict, list, str | None]:
    """(clé type → {PRP kVA}, clé type → {(a, b, c)}, fabricants, nom du fichier) de l'onglet GENSET DB du dernier fichier Base GE ;
    ({}, {}, [], None) s'il n'en a pas. Lu dans le résumé du lot ; lot importé avant cette lecture : copie d'archive relue une
    fois (mise en cache par lot)."""
    from pathlib import Path

    from django.core.cache import cache

    from fuel_tracking.models import FuelImportBatch as B

    b = B.objects.filter(source_type="BASE_GE").exclude(status__in=("REJECTED", "FAILED")).order_by("-received_at").first()
    if b is None:
        return {}, {}, [], None
    summary = b.summary or {}
    g = summary.get("genset_db")
    if "genset_db" not in summary:   # lot importé avant la lecture de l'onglet
        key = f"fuel-base-ge-gdb:{b.pk}"
        g = cache.get(key, "absent")
        if g == "absent":
            g = None
            try:
                if b.archive_path and Path(b.archive_path).is_file():
                    g = genset_db_from_file(Path(b.archive_path).read_bytes(), b.file_name)
            except Exception:  # noqa: BLE001 — archive illisible : GENSET DB du Closing
                g = None
            cache.set(key, g, 24 * 3600)
    if not g:
        return {}, {}, [], None
    return ({k: set(v) for k, v in g["types"].items()}, {k: {tuple(x) for x in v} for k, v in g["courbes"].items()},
            g.get("fabricants") or [], b.file_name)


def latest_fabricants() -> dict:
    """site → fabricant de la colonne « Fabricant GE » du dernier fichier Base GE (Base GE VF5) ; vide pour un ancien fichier
    sans cette colonne (le fabricant est alors lu dans le libellé du type)."""
    rows, _name = _latest_rows()
    return {k: " ".join(str(r["fabricant_ge"]).split()) for k, r in rows.items() if str(r.get("fabricant_ge") or "").strip()}


def looks_like_base_ge(file_bytes: bytes, file_name: str) -> bool:
    """Vrai si le classeur est un fichier Base GE (« Site ID » + « Type de GE ») et non un fichier de clôture. Lecture .xlsx
    seulement (un Closing est un .xlsb volumineux : jamais relu ici)."""
    if not str(file_name).lower().endswith((".xlsx", ".xlsm")):
        return False
    try:
        import io

        import openpyxl

        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
        try:
            names = [_norm(n) for n in wb.sheetnames]
            if any(n in ("synthese conso fuel", "output") for n in names):
                return False
            return any(find_header(list(ws.iter_rows(max_row=31, values_only=True))) for ws in wb.worksheets)
        finally:
            wb.close()
    except Exception:  # noqa: BLE001 — classeur illisible : laissé au traitement habituel
        return False


# ── Fabricant lu dans le libellé « Type de GE » du fichier (le fichier n'a pas de colonne fabricant) ──
SEP = re.compile(r"\s+-+\s*|\s*-{2,}\s*|\s*\|\s*")   # « SDMO - K22 », « SDMO--J66 », « PRAMAC | GDW50 »


def known_brands(labels, extra=()) -> list[str]:
    """Marques connues : celles écrites avec un séparateur dans le fichier lui-même + fabricants de GENSET DB."""
    out = {}
    for lab in list(labels) + list(extra):
        parts = SEP.split(str(lab or "").strip(), maxsplit=1)
        b = (parts[0] if len(parts) == 2 else (lab if lab in extra else "")).strip()
        if b and not b.isdigit() and len(b) >= 2:
            out.setdefault(b.upper(), b)
    return sorted(out.values(), key=len, reverse=True)


def split_label(label, brands) -> tuple[str | None, str | None]:
    """(fabricant, modèle) lus dans le libellé : séparateur « - », « -- » ou « | » ; sinon marque connue en début de libellé
    (« FG Wilson P33-3U ») ; sinon pas de fabricant (« PA50 »). Jamais déduit du modèle."""
    lab = " ".join(str(label or "").split())
    if not lab:
        return None, None
    parts = SEP.split(lab, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        return parts[0].strip(), parts[1].strip()
    up = lab.upper()
    for b in brands:
        n = len(b)
        if up.startswith(b.upper()) and (len(lab) == n or not lab[n].isalnum()):
            return lab[:n].strip(), lab[n:].strip() or None
    return None, lab


def latest_batteries() -> tuple[dict[str, float], str | None]:
    """site → capacité batterie installée (Ah) du dernier fichier Base GE importé (colonne facultative ; sites avec ou sans
    type de GE, première occurrence) ; (valeurs, nom du fichier). Vide si aucun fichier ou colonne absente."""
    from fuel_tracking.models import FuelImportBatch as B, FuelImportRow as Row

    b = B.objects.filter(source_type="BASE_GE").exclude(status__in=("REJECTED", "FAILED")).order_by("-received_at").first()
    if b is None:
        return {}, None
    out: dict[str, float] = {}
    seen = set()
    for sid_res, sid_raw, raw in (Row.objects.filter(batch=b).exclude(validation_status="REJECTED").order_by("row_number")
                                  .values_list("site_id_resolved", "site_id_raw", "raw_payload")):
        key = (sid_res or "").strip().upper()   # lot R2 : site inconnu en attente, jamais lu
        if not key or key in seen:
            continue
        seen.add(key)
        ah = (raw or {}).get("batterie_ah")
        if ah is not None:
            out[key] = float(ah)
    return out, b.file_name


def latest_inventaire() -> tuple[dict[str, dict], str | None]:
    """site → champs du bloc INVENTAIRE (INVENTAIRE_FIELDS présents dans le fichier) du dernier fichier Base GE importé, pour TOUS
    ses sites (avec ou sans GE) ; (valeurs, nom du fichier). Site écrit deux fois : la ligne la mieux remplie (Base GE VF8 garde une
    ligne vide « Site Hors Scope ESCO » devant la vraie pour KDG_2763 et THS_2839), la première à égalité. Vide si aucun fichier, ou
    lot importé avant la lecture de ces colonnes (16/12/2026) : réimporter le fichier pour les obtenir."""
    from fuel_tracking.models import FuelImportBatch as B, FuelImportRow as Row

    b = B.objects.filter(source_type="BASE_GE").exclude(status__in=("REJECTED", "FAILED")).order_by("-received_at").first()
    if b is None:
        return {}, None
    out: dict[str, dict] = {}
    for sid_res, sid_raw, raw in (Row.objects.filter(batch=b).exclude(validation_status="REJECTED").order_by("row_number")
                                  .values_list("site_id_resolved", "site_id_raw", "raw_payload")):
        key = (sid_res or "").strip().upper()   # lot R2 : site inconnu en attente, jamais lu
        inv = (raw or {}).get("inventaire")
        if key and inv and (key not in out or _remplis(inv) > _remplis(out[key])):
            out[key] = inv
    return out, b.file_name


def _remplis(inv: dict) -> int:
    return sum(v is not None for v in inv.values())

# fuel_tracking/services/fiabilite_capteurs.py
"""
Fichier « Fiabilité capteurs » (rubrique Configuration, type FIABILITE_CAPTEURS), fourni par le Fuel Manager :
statut de fiabilité DÉCLARÉ par site du Fuel Sensor et du débitmètre. Snowflake n'a pas cette information (inventaire du
02/12/2026 : seulement Online / Offline, c'est-à-dire « envoie des données », pas « données exactes »).

Colonnes (ligne d'en-tête repérée dans les 30 premières lignes, libellés libres) :
  Site Id · Site name · Statut de fiabilité du fuel sensor (Oui/Non) · Statut de fiabilité du débitmètre (Oui/Non, facultative)
Format du Fuel Manager « ESCO_SN_Fuel_Sensor_Level_Status » (02/12/2026, onglet « Database ») aussi reconnu :
  Site ID · Site Name · Fuel Level [Liters] · Last data receiving time and date - from FS · Données Fuel Sensor Fiables [OUI/NON/NON INSTALLE]
  (« NON INSTALLE » / « PAS INSTALLE » = pas de Fuel Sensor sur le site : non fiable ; niveau et dernière donnée gardés pour affichage).
  - fuel sensor fiable : le capteur remonte les données exactes du niveau de carburant ;
  - débitmètre fiable  : le capteur remonte les données exactes du débit de carburant.

Règle du Fuel Manager (02/12/2026) pour les stocks initial et final retenus (pas le compteur : l'Index Compteur FMS vient
du panel GE, sans condition Fuel Sensor depuis le 05/12/2026) : Fuel Sensor UNIQUEMENT si son
statut de fiabilité est renseigné à « Oui » dans ce fichier, sinon relevé ENOC, sinon relevé de terrain.
Valeurs reconnues : Oui / Non (aussi O, N, Yes, No, 1, 0, Vrai, Faux). Vide = non renseigné. Autre valeur = ligne rejetée, jamais
devinée. Le DERNIER fichier importé fait foi (un nouveau fichier remplace le précédent).
"""
from __future__ import annotations

import re

from fuel_tracking.services import stock_import_files as F

SOURCE_TYPE = "FIABILITE_CAPTEURS"
OUI = {"oui", "o", "yes", "y", "1", "vrai", "true", "x"}
NON = {"non", "n", "no", "0", "faux", "false"}
NON_INSTALLE = {"non installe", "non installé", "non installée", "pas installe", "pas installé", "pas installée", "not installed", "ni"}
LIBELLE = {True: "OUI", False: "NON", "NON_INSTALLE": "NON INSTALLÉ"}


def _norm(v) -> str:
    return " ".join(str(v or "").replace("\n", " ").split()).strip().lower()


def find_header(rows) -> tuple[int, dict] | None:
    for n, row in enumerate(rows):
        if n > 30:
            break
        h = [_norm(v) for v in (row or [])]
        site = next((i for i, x in enumerate(h) if re.fullmatch(r"(site ?id|id (du )?site|site)", x)), None)
        fuel = next((i for i, x in enumerate(h) if "fiab" in x and ("fuel" in x or "niveau" in x or "sensor" in x)), None)
        if fuel is None:
            fuel = next((i for i, x in enumerate(h) if "fuel" in x and "sensor" in x and "last" not in x), None)
        debit = next((i for i, x in enumerate(h) if "débitm" in x or "debitm" in x or "flow" in x or "débit" in x and "fiab" in x), None)
        if site is not None and (fuel is not None or debit is not None):
            nom = next((i for i, x in enumerate(h) if x in ("site name", "nom du site", "nom", "site_name")), None)
            niveau = next((i for i, x in enumerate(h) if "fuel level" in x or x.startswith("niveau")), None)
            derniere = next((i for i, x in enumerate(h) if "last data" in x or "dernière donnée" in x or "derniere donnee" in x), None)
            return n, {"site": site, "nom": nom, "fuel": fuel, "debit": debit, "niveau": niveau, "derniere": derniere}
    return None


def parse_statut(v) -> tuple[bool | None, bool]:
    """(valeur, reconnue) : Oui → True, Non (ou capteur non installé) → False, vide → None ; valeur non reconnue → (None, False)."""
    t = _norm(v)
    if t in ("", "none", "nan", "-", "n.d.", "nd"):
        return None, True
    if t in OUI:
        return True, True
    if t in NON or t in NON_INSTALLE:
        return False, True
    return None, False


def non_installe(v) -> bool:
    return _norm(v) in NON_INSTALLE


def process_file(batch, file_bytes: bytes, file_name: str) -> dict:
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
        raise ValueError("Colonnes « Site Id » et « Statut de fiabilité fuel sensor / débitmètre » introuvables : fichier non reconnu.")
    name, rows, (hi, cols) = found
    resolver = SiteResolver()
    stats = {"onglet": name, "lignes_lues": 0, "fuel_sensor_oui": 0, "fuel_sensor_non": 0, "fuel_sensor_vide": 0, "fuel_sensor_non_installe": 0,
             "debitmetre_oui": 0, "debitmetre_non": 0, "debitmetre_vide": 0, "rejetees": 0, "doublons": 0, "sites_inconnus": 0,
             "colonne_debitmetre": cols["debit"] is not None, "colonne_fuel_sensor": cols["fuel"] is not None}
    get = lambda row, k: row[cols[k]] if cols.get(k) is not None and cols[k] < len(row) else None  # noqa: E731
    seen, out = set(), []
    for k, row in enumerate(rows[hi + 1:], start=hi + 2):
        row = list(row or [])
        site_raw = str(get(row, "site") or "").strip()
        if not re.match(r"^[A-Za-z0-9]+_[A-Za-z0-9]+", site_raw):
            continue
        stats["lignes_lues"] += 1
        resolved = resolver.resolve(site_raw)
        key = (resolved or site_raw).upper()
        fuel, ok_f = parse_statut(get(row, "fuel"))
        debit, ok_d = parse_statut(get(row, "debit"))
        ni = non_installe(get(row, "fuel"))
        raw = {"site_id": site_raw, "site_name": F._jsonable(get(row, "nom")), "fuel_sensor_fiable": fuel, "debitmetre_fiable": debit,
               "fuel_sensor_installe": False if ni else None,
               "fuel_sensor_brut": F._jsonable(get(row, "fuel")), "debitmetre_brut": F._jsonable(get(row, "debit")),
               "niveau_l_fichier": F._jsonable(get(row, "niveau")), "derniere_donnee_fs": F._jsonable(get(row, "derniere"))}
        msgs, status = [], Row.ValidationStatus.ACCEPTED
        if not (ok_f and ok_d):
            bad = [lbl for lbl, ok, v in (("fuel sensor", ok_f, get(row, "fuel")), ("débitmètre", ok_d, get(row, "debit"))) if not ok]
            msgs.append({"code": "STATUT_INVALIDE", "message": f"Statut {', '.join(bad)} non reconnu (attendu Oui ou Non) : ligne ignorée."})
            status = Row.ValidationStatus.REJECTED
            stats["rejetees"] += 1
        elif key in seen:
            msgs.append({"code": "DUPLICATE_ALREADY_IMPORTED", "message": "Site déjà présent plus haut : première occurrence conservée."})
            status = Row.ValidationStatus.WARNING
            stats["doublons"] += 1
        else:
            seen.add(key)
            for champ, v in (("fuel_sensor", fuel), ("debitmetre", debit)):
                stats[f"{champ}_{'oui' if v is True else 'non' if v is False else 'vide'}"] += 1
            if ni:
                stats["fuel_sensor_non_installe"] += 1
            if resolved is None:
                from fuel_tracking.services.sites_en_attente import CODE, MESSAGE   # lot R2 : en attente, jamais chargé

                msgs.append({"code": CODE, "message": MESSAGE})
                status = Row.ValidationStatus.PENDING
                stats["sites_inconnus"] += 1
        out.append(Row(batch=batch, sheet_name=name, row_number=k, raw_payload=raw, site_id_raw=site_raw, site_id_resolved=resolved,
                       validation_status=status, messages=msgs, row_fingerprint=F.fingerprint(SOURCE_TYPE, key, fuel, debit)))
    Row.objects.bulk_create(out, batch_size=1000)
    return stats


def statuts() -> dict[str, dict]:
    """Site (majuscules) → {"fuel_sensor": bool|None, "debitmetre": bool|None, "fichier": nom, "lot": id} du DERNIER fichier
    importé (première occurrence par site, lignes rejetées exclues). Aucun fichier : {} (aucun Fuel Sensor retenu)."""
    from fuel_tracking.models import FuelImportBatch as B, FuelImportRow as Row

    b = B.objects.filter(source_type=SOURCE_TYPE).exclude(status__in=("REJECTED", "FAILED")).order_by("-received_at", "-pk").first()
    if b is None:
        return {}
    out: dict[str, dict] = {}
    for sid_res, sid_raw, raw in (Row.objects.filter(batch=b).exclude(validation_status="REJECTED").order_by("row_number")
                                  .values_list("site_id_resolved", "site_id_raw", "raw_payload")):
        key = (sid_res or "").strip().upper()   # lot R2 : site inconnu en attente, jamais lu
        if key and key not in out:
            raw = raw or {}
            fs = raw.get("fuel_sensor_fiable")
            out[key] = {"fuel_sensor": fs, "debitmetre": raw.get("debitmetre_fiable"),
                        "statut": LIBELLE["NON_INSTALLE"] if raw.get("fuel_sensor_installe") is False else LIBELLE.get(fs),
                        "niveau_l_fichier": raw.get("niveau_l_fichier"), "derniere_donnee_fs": raw.get("derniere_donnee_fs"),
                        "fichier": b.file_name, "lot": b.pk}
    return out


def champs_site(st: dict, site: str) -> dict:
    """Champs affichés dans le Suivi Conso (bloc INVENTAIRE) : statut déclaré du Fuel Sensor et sa provenance ; n.d. + raison."""
    v = st.get((site or "").upper())
    if v is None:
        motif = "aucun fichier « Fiabilité capteurs » importé (Configuration)" if not st else "site absent du fichier « Fiabilité capteurs »"
        return {"fuel_sensor_fiable": None, "fuel_sensor_fiable_detail": {"motif": motif}}
    statut = v.get("statut", LIBELLE.get(v.get("fuel_sensor")))
    return {"fuel_sensor_fiable": statut,
            "fuel_sensor_fiable_detail": {"motif": None if statut else "statut vide dans le fichier", "fichier": v.get("fichier"),
                                          "niveau_l_fichier": v.get("niveau_l_fichier"), "derniere_donnee_fs": v.get("derniere_donnee_fs"),
                                          "debitmetre": LIBELLE.get(v.get("debitmetre"))}}

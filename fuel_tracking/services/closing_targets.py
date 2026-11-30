# fuel_tracking/services/closing_targets.py
"""
Target fuel mensuel par site lu dans le fichier de clôture du mois (2ᵉ source du bloc « ANALYSE ESTIMATION CONSOMMATION FUEL
MENSUELLE Vs TARGET », après Snowflake FACT_ENERGY_TARGETS_MTH) :
  - Closing (xlsb) : onglet « Akt Inv. Senegal », colonne « Reference Monthly Fuel Targets » (celle que reprend le fichier
    Output App Fuel d'Ops : identique pour 96 % des sites d'octobre 2026) ;
  - Output App Fuel : colonne « Fuel target [L/mois] ».
Valeur enregistrée dans le contexte de la ligne de clôture du site (target_mensuel_l + target_source). Case vide ou texte : rien
(jamais 0) ; 0 écrit dans le fichier : 0 (site sans target fuel). Lecture seule des fichiers.
"""
from __future__ import annotations

AKT_SHEET = "Akt Inv. Senegal"
SRC_AKT = "Fichier de closing (Akt Inv. Senegal — Reference Monthly Fuel Targets)"
SRC_OAF = "Fichier Output App Fuel (Fuel target [L/mois])"  # = output_app_fuel.SRC_TARGET


def _norm(v) -> str:
    return " ".join(str(v or "").replace("\n", " ").split()).strip().lower()


def parse_akt_targets(rows) -> dict[str, float | None]:
    """Lignes de l'onglet « Akt Inv. Senegal » → {Site ID (brut, majuscules): target mensuel en L ou None si case vide / texte}.
    En-tête cherché dans les 30 premières lignes : « Site ID » et « Reference Monthly Fuel Targets ». Absent : {}."""
    from fuel_tracking.services.stock_import_files import parse_number

    rows = list(rows)
    for n, row in enumerate(rows[:30]):
        h = [_norm(x) for x in (row or [])]
        i_site = next((i for i, x in enumerate(h) if x == "site id"), None)
        i_tgt = next((i for i, x in enumerate(h) if x.startswith("reference monthly fuel target")), None)
        if i_site is None or i_tgt is None:
            continue
        out: dict[str, float | None] = {}
        for row in rows[n + 1:]:
            row = list(row or [])
            sid = row[i_site] if i_site < len(row) else None
            if not isinstance(sid, str) or not sid.strip():
                continue
            v = row[i_tgt] if i_tgt < len(row) else None
            num = parse_number(v)
            out[sid.strip().upper()] = float(num) if num is not None and num >= 0 else None
        return out
    return {}


def closing_file_targets(file_bytes: bytes, file_name: str) -> dict[str, float | None]:
    """Targets de l'onglet « Akt Inv. Senegal » d'un fichier de closing ; onglet absent : {}."""
    from fuel_tracking.services.stock_import_files import iter_sheets

    for _name, rows in iter_sheets(file_bytes, file_name, only={AKT_SHEET}):
        return parse_akt_targets(rows)
    return {}


def target_context(targets: dict, raw_site: str | None, site_id: str | None) -> dict:
    """Champs à ajouter au contexte d'une ligne de clôture ; site absent de l'onglet ou case vide : {} (target n.d.)."""
    for k in (site_id, raw_site):
        if k and k.strip().upper() in targets and targets[k.strip().upper()] is not None:
            return {"target_mensuel_l": targets[k.strip().upper()], "target_source": SRC_AKT}
    return {}


def backfill_targets() -> int:
    """Fichiers de clôture importés avant la lecture du target (01/12/2026) : relit la copie d'archive et ajoute le target
    mensuel au contexte des relevés de clôture. Idempotent (lot marqué « target_repris_v1 ») ; aucune valeur inventée."""
    from pathlib import Path

    from fuel_tracking.models import FuelImportBatch, FuelStockObservation as Obs
    from fuel_tracking.services import output_app_fuel as OAF
    from fuel_tracking.services.stock_import_files import iter_sheets
    from fuel_tracking.services.stock_registry import SiteResolver

    done = 0
    for b in FuelImportBatch.objects.filter(source_type="CLOSING").exclude(status__in=("REJECTED", "FAILED")):
        st = (b.summary or {}).get("stocks_closing") or {}
        if "target_repris_v1" in st or not b.archive_path or not Path(b.archive_path).is_file():
            continue
        data = Path(b.archive_path).read_bytes()
        resolver = SiteResolver()
        by_site: dict = {}     # Closing : par site
        by_key: dict = {}      # Output App Fuel : par (site, date initiale)
        if st.get("format") == OAF.FILE_LABEL:
            for _n, rows in iter_sheets(data, b.file_name, only={OAF.SHEET}):
                for r in OAF.parse_rows(list(rows)):
                    sid = resolver.resolve(r["site"])
                    if sid and r.get("date_initiale") and r.get("target_mensuel_l") is not None:
                        by_key[(sid.upper(), r["date_initiale"].isoformat()[:10])] = {"target_mensuel_l": r["target_mensuel_l"],
                                                                                    "target_source": SRC_OAF}
        else:
            raw = closing_file_targets(data, b.file_name)
            for k, v in raw.items():
                sid = resolver.resolve(k)
                if v is not None:
                    by_site[(sid or k).upper()] = {"target_mensuel_l": v, "target_source": SRC_AKT}
        upd = []
        for o in Obs.objects.filter(batch=b, source_type="CLOSING").only("pk", "site_id", "source_context"):
            ctx = o.source_context if isinstance(o.source_context, dict) else {}
            per = ctx.get("periode") or [None]
            sid = (o.site_id or "").upper()
            v = by_key.get((sid, str(per[0] or "")[:10])) or by_site.get(sid)
            if v and any(ctx.get(k) != x for k, x in v.items()):
                o.source_context = {**ctx, **v}
                upd.append(o)
        Obs.objects.bulk_update(upd, ["source_context"], batch_size=1000)
        b.summary = {**(b.summary or {}), "stocks_closing": {**st, "target_repris_v1": len(upd)}}
        b.save(update_fields=["summary"])
        done += 1
    return done

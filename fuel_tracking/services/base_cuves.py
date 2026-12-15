# fuel_tracking/services/base_cuves.py
"""
Fichier « Base cuves » (rubrique Configuration, type BASE_CUVES) : dimensions des cuves par site, lues dans le fichier
Base GE VF7 (onglet « Liste », blocs « Dimension Cuve #1 » et « Dimension Cuve #2 »). Import distinct de l'import Base GE
(type de GE), décision de l'utilisateur du 15/12/2026 :
  - le DERNIER fichier Base cuves fait foi pour les cuves qu'il décrit, même s'il diffère beaucoup du référentiel précédent
    (Closing, refueling) ; une cuve venue de ce fichier n'est plus remplacée par un Closing ou un refueling importé ensuite ;
  - un site SANS cuve décrite dans le fichier garde ses anciennes cuves (aucune donnée effacée) ;
  - un site décrit avec N cuves : ses autres cuves (n° > N, non validées par un humain) sont désactivées (réactivées si un
    fichier suivant les décrit) ;
  - une cuve validée ou corrigée par un humain (Cuves à traiter) n'est jamais modifiée : écart signalé sur la ligne d'import.

Colonnes de chaque bloc (en-têtes de la ligne « Site ID ») : Type de Cuve, Géométrie de cuve, Cote 1 Ø / W, Cote 2 flèche du
fond Z, Cote 3 Longueur L, Cote 4 Largeur A, Cote 5 Hauteur H / B, Capacité Cuve [L], Réf. modèle.
  Horizontale circulaire (Bombé ellipsoïdal / Plat) → h-circ : Ø = cote 1, longueur = cote 3, fond bombé de flèche Z ;
  Rectangulaire / cubique → rect : largeur = cote 4, hauteur = cote 5, longueur = cote 3 ;
  Verticale cylindrique → v-cyl : Ø = cote 1, hauteur = cote 5.
« Capacité Cuve [L] » est le volume calculé par le fichier (pas une plaque) : gardée comme capacité déclarée, jamais comme
plaque. La plaque vient du modèle (« Réf. modèle ») s'il existe dans la bibliothèque et que ses cotes concordent (± 10 %) ;
sinon la plaque déjà connue de la cuve est conservée si elle reste à ± 15 % du volume des nouvelles cotes ; sinon aucune plaque.
Après l'import, les relevés en cm des sites modifiés sont reconvertis (hors relevés validés par un humain).
"""
from __future__ import annotations

import re

from django.db import transaction

from fuel_tracking.services import stock_import_files as F
from fuel_tracking.services import stock_registry as R
from fuel_tracking.services import tank_conversion as TC

SOURCE = "BASE_CUVES"
MODEL_TOL = 0.10
OLD_PLATE_TOL = 0.15   # k = plaque / géométrie des modèles de Steve : 0,87 à 1,13


def _norm(v) -> str:
    return " ".join(str(v or "").replace("\n", " ").split()).strip().lower()


def _num(v):
    x = F.parse_number(v)
    return x if x is not None and x > 0 else None


def find_layout(rows) -> tuple[int, int, list[int]] | None:
    """(ligne d'en-tête, colonne Site ID, [début de chaque bloc « Géométrie de cuve »]) ou None."""
    for n, row in enumerate(rows):
        if n > 30:
            break
        h = [_norm(v) for v in (row or [])]
        if "site id" in h and "géométrie de cuve" in h:
            starts = [i - 1 for i, x in enumerate(h) if x == "géométrie de cuve"]   # « Type de Cuve » précède la géométrie
            return n, h.index("site id"), starts
    return None


def geometry(label: str, c1, z, c3, c4, c5) -> tuple[dict | None, str | None]:
    """Champs FuelTankMaster d'une cuve du fichier, ou (None, motif)."""
    g = _norm(label)
    if not g:
        return None, None
    if "horizontale circulaire" in g:
        bombe = "bomb" in g
        return {"shape_family": "h-circ", "dimension_1_cm": c1, "dimension_2_cm": None, "dimension_3_cm": c3,
                "bottom_profile": "ellip" if bombe and z else "plat", "bottom_z_cm": z if bombe and z else None,
                "top_profile": "plat", "top_z_cm": None}, None
    if "rectangul" in g or "cubique" in g:
        return {"shape_family": "rect", "dimension_1_cm": c4, "dimension_2_cm": c5, "dimension_3_cm": c3,
                "bottom_profile": "plat", "bottom_z_cm": None, "top_profile": "plat", "top_z_cm": None}, None
    if "verticale" in g and "cylind" in g:
        return {"shape_family": "v-cyl", "dimension_1_cm": c1, "dimension_2_cm": c5, "dimension_3_cm": None,
                "bottom_profile": "plat", "bottom_z_cm": None, "top_profile": "plat", "top_z_cm": None}, None
    return None, f"Géométrie de cuve inconnue : « {label} »."


def _spec(site_id, tank_id, f) -> TC.TankSpec:
    return TC.TankSpec(site_id, tank_id, family=f["shape_family"], d1=f["dimension_1_cm"], d2=f["dimension_2_cm"],
                       d3=f["dimension_3_cm"], bottom=f["bottom_profile"], bz=f["bottom_z_cm"], top="plat")


def _model_plate(ref: str | None, geo: float | None, models: dict) -> tuple[object | None, float | None, str | None]:
    if not ref:
        return None, None, None
    m = models.get(ref.strip().upper())
    if m is None:
        return None, None, f"Réf. modèle « {ref} » absente de la bibliothèque des modèles de cuves."
    mg = TC.TankSpec("", "", family=m.shape_code, d1=F.parse_number(m.dimension_1_cm), d2=F.parse_number(m.dimension_2_cm),
                     d3=F.parse_number(m.dimension_3_cm), bottom=m.bottom_profile or "plat",
                     bz=F.parse_number(m.bottom_z_cm)).geometric_capacity_l()
    if geo and mg and abs(geo - mg) <= MODEL_TOL * mg:
        plate = F.parse_number(m.nominal_capacity_l)
        return m, plate, None
    return m, None, (f"Réf. modèle « {ref} » ({mg:.0f} L) incohérente avec les cotes du fichier ({geo:.0f} L) : "
                     "plaque du modèle non reprise." if geo and mg else f"Réf. modèle « {ref} » : géométrie non comparable.")


def process_base_cuves_file(batch, file_bytes: bytes, file_name: str) -> dict:
    from fuel_tracking.models import FuelImportRow as Row
    from fuel_tracking.models import FuelTankMaster, FuelTankModel

    found = None
    for name, rows in F.iter_sheets(file_bytes, file_name):
        rows = list(rows)
        lay = find_layout(rows)
        if lay and lay[2]:
            found = (name, rows, lay)
            break
    if found is None:
        raise ValueError("Colonnes « Site ID » et « Géométrie de cuve » introuvables : fichier Base cuves non reconnu "
                         "(attendu : Base GE VF7, onglet Liste, blocs Dimension Cuve #1 / #2).")
    name, rows, (hi, c_site, starts) = found
    models = {m.tank_model_id.strip().upper(): m for m in FuelTankModel.objects.all()}
    resolver = R.SiteResolver()
    stats = {"onglet": name, "blocs_cuve": len(starts), "lignes_lues": 0, "sites_avec_cuve": 0, "sites_sans_cuve_gardes": 0,
             "cuves_creees": 0, "cuves_mises_a_jour": 0, "cuves_inchangees": 0, "cuves_desactivees": 0,
             "ecarts_cuve_validee_humain": 0, "sites_inconnus": 0, "geometries_inconnues": 0, "doublons": 0, "relevés_reconvertis": 0}
    seen, touched, out = set(), set(), []
    for k, row in enumerate(rows[hi + 1:], start=hi + 2):
        row = list(row or [])
        cell = lambda i: row[i] if 0 <= i < len(row) else None  # noqa: E731
        site_raw = str(cell(c_site) or "").strip()
        if not re.match(r"^[A-Za-z0-9]+_[A-Za-z0-9]+", site_raw):
            continue
        stats["lignes_lues"] += 1
        site_id = resolver.resolve(site_raw)
        key = (site_id or site_raw).upper()
        tanks, msgs = [], []
        for b, s in enumerate(starts, start=1):
            label = cell(s + 1)
            c1, z, c3, c4, c5 = (_num(cell(s + i)) for i in (2, 3, 4, 5, 6))
            f, why = geometry(label, c1, z, c3, c4, c5)
            if why:
                msgs.append({"code": "GEOMETRIE_INCONNUE", "message": f"Cuve #{b} : {why}"})
                stats["geometries_inconnues"] += 1
            if f is None:
                continue
            tanks.append((str(len(tanks) + 1), f, _num(cell(s + 7)), str(cell(s + 8) or "").strip() or None,
                          str(cell(s + 0) or "").strip() or None, b))
        raw = {"site_id": site_raw, "cuves": [{"bloc": b, "type": t, **{k2: F._jsonable(v) for k2, v in f.items()},
                                                 "capacite_fichier_l": cap, "ref_modele": ref} for _, f, cap, ref, t, b in tanks]}
        status = Row.ValidationStatus.ACCEPTED
        if key in seen:
            msgs.append({"code": "DUPLICATE_ALREADY_IMPORTED", "message": "Site déjà présent plus haut : première occurrence conservée."})
            stats["doublons"] += 1
            status = Row.ValidationStatus.WARNING
            tanks = []
        seen.add(key)
        if site_id is None:
            msgs.append({"code": "UNKNOWN_SITE", "message": f"Site « {site_raw} » absent de Gestion des sites : cuves non reprises."})
            stats["sites_inconnus"] += 1
            status = Row.ValidationStatus.WARNING
        elif not tanks:
            if FuelTankMaster.objects.filter(site_id=site_id, active=True).exists():
                stats["sites_sans_cuve_gardes"] += 1
                msgs.append({"code": "NO_TANK_KEEP_PREVIOUS", "message": "Aucune cuve décrite : cuves déjà connues du site conservées."})
        else:
            stats["sites_avec_cuve"] += 1
            with transaction.atomic():
                for tank_id, f, cap, ref, _t, b in tanks:
                    spec = _spec(site_id, tank_id, f)
                    geo = spec.geometric_capacity_l()
                    model, plate, mwhy = _model_plate(ref, geo, models)
                    if mwhy:
                        msgs.append({"code": "MODEL_REF", "message": f"Cuve #{b} : {mwhy}"})
                    if geo is None:
                        st, why = "INCOMPLETE", f"Cuve #{b} du fichier Base cuves {file_name} : cotes incomplètes pour la forme."
                    else:
                        st, why = "VALIDEE", f"Cuve #{b} du fichier Base cuves {file_name} (référentiel à jour)."
                    values = {**f, "shape": TC.FAMILY_TO_SHAPE.get(f["shape_family"]), "capacity_l": F._dim(cap),
                              "number_of_tanks_on_site": len(tanks), "source_file": file_name[:255], "source_sheet": name[:128],
                              "source_row": k, "validation_status": st, "validation_reason": why}
                    if plate:
                        values["capacity_plate_l"] = F._dim(plate)
                        values["capacity_plate_source"] = f"Plaque du modèle {model.tank_model_id} (fichier Base cuves {file_name})"[:255]
                    elif geo:   # ancienne plaque gardée seulement si elle reste cohérente avec les nouvelles cotes
                        old = FuelTankMaster.objects.filter(site_id=site_id, tank_id=tank_id).values_list("capacity_plate_l", flat=True).first()
                        if old and abs(geo - float(old)) > OLD_PLATE_TOL * float(old):
                            values["capacity_plate_l"], values["capacity_plate_source"] = None, None
                            msgs.append({"code": "OLD_PLATE_DROPPED", "message": f"Cuve #{b} : ancienne plaque {float(old):.0f} L "
                                         f"incohérente avec les cotes du fichier ({geo:.0f} L) : non reprise."})
                    if model is not None:
                        values["tank_model"] = model
                    outcome = F._upsert_tank(batch, site_id, tank_id, values, msgs)
                    stats[{"created": "cuves_creees", "updated": "cuves_mises_a_jour", "unchanged": "cuves_inchangees",
                           "differs_validated": "ecarts_cuve_validee_humain"}[outcome]] += 1
                    if outcome == "differs_validated":
                        status = Row.ValidationStatus.WARNING
                    if outcome in ("created", "updated"):
                        touched.add(site_id)
                ids = {t[0] for t in tanks}
                for extra in FuelTankMaster.objects.filter(site_id=site_id, active=True, validated_by__isnull=True).exclude(tank_id__in=ids):
                    R.log_correction("TANK", extra.pk, "SYSTEM", f"Cuve absente du fichier Base cuves {file_name} "
                                     f"(le site y a {len(tanks)} cuve(s)) : désactivée", site_id=site_id, field="active",
                                     old=True, new=False, author_label=f"import #{batch.pk} (BASE_CUVES)")
                    extra.active = False
                    extra.save(update_fields=["active", "updated_at"])
                    stats["cuves_desactivees"] += 1
                    touched.add(site_id)
                    msgs.append({"code": "TANK_DEACTIVATED", "message": f"Cuve {extra.tank_id} absente du fichier : désactivée."})
        out.append(Row(batch=batch, sheet_name=name[:128], row_number=k, raw_payload=raw, site_id_raw=site_raw[:128],
                       site_id_resolved=site_id, validation_status=status, messages=msgs,
                       row_fingerprint=F.fingerprint(SOURCE, key, len(tanks))))
    Row.objects.bulk_create(out, batch_size=1000)
    for sid in sorted(touched):
        stats["relevés_reconvertis"] += R.reconvert_site_observations(sid)
    stats["sites_modifies"] = len(touched)
    return stats

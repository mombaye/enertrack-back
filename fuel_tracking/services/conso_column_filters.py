# fuel_tracking/services/conso_column_filters.py
"""
Filtres de colonnes « comme Excel » du tableau Suivi Conso (bouton ▼ de chaque en-tête).

Chaque colonne filtrable est repérée par « bloc.champ » (ex. « estimation_theorique.type_ge ») ou un champ de la ligne
(« site_id », « site_name »). La valeur filtrée est celle AFFICHÉE dans le tableau (lignes enrichies comme à l'affichage,
cache uniquement, aucun appel Snowflake / ENOC), réduite à une clé texte :
  - case vide / absente / liste vide → "" (affichée « (Vides) » : « n.d. » n'est jamais confondu avec 0) ;
  - nombre → au plus 3 décimales, sans zéros inutiles (« 1234.5 ») ; plusieurs GE → valeurs jointes par « / » ;
  - texte → tel quel (espaces normalisés).
Filtre = {colonne: [clés cochées]} : un site est gardé si, pour CHAQUE colonne filtrée, sa clé est cochée.
"""
from __future__ import annotations

from decimal import Decimal

TOP = ("site_id", "site_name")
FILTER_KEYS = TOP + tuple(f"inventaire.{k}" for k in ("region", "indoor_outdoor", "on_grid", "typologie_cible", "typologie_facturee", "fuel_sensor_fiable",
                                                       # colonnes du fichier Base GE VF7 (16/12/2026)
                                                       "statut_facturation", "batch_operationnel", "ville", "zone_urbain_rural", "type_site",
                                                       "typologie_reelle", "typo_simple", "typologie_facturee_standard",
                                                       "details_typologie_facturee_standard", "statut_facture_ge", "coherence_inventaire", "puissance_contractuelle",
                                                       "priorite", "categorie", "site_class")) \
    + tuple(f"{b}.{k}" for b in ("stock_initial_sources", "stock_final_sources") for k in (
        "date", "terrain_l", "gardiennage_l", "fms_l", "fms_fiabilite_pct", "fms_certification", "retenue_l", "source", "compteur_terrain_h", "compteur_gardiennage_h",
        "compteur_fms_h", "compteur_retenu_h", "source_compteur")) \
    + tuple(f"ravitaillement.{k}" for k in ("date_finale_fichier", "eydon_l", "carte_total_l", "ajout_l", "retrait_l", "vole_l", "fuite_l",
                                                     "vole_closing_l", "vidange_closing_l", "vole_retenu_l", "vidange_retenu_l")) \
    + tuple(f"estimation_theorique.{k}" for k in (
        "fabricant_ge", "type_ge", "source_ge", "prp_kva", "prp_kw", "tm_dg_on_h", "tm_rectifier_h", "tm_terrain_h", "tm_index_fms_h",
        "tm_controleur_h", "tm_controleur_visibilite_pct", "tm_terrain_controle", "tm_dg_on_visibilite_pct", "tm_rectifier_visibilite_pct", "tm_terrain_visibilite_pct", "tm_index_fms_visibilite_pct",
        "tm_retenu_h", "tm_source", "p_rect_kw", "p_ge_kw", "p_grid_kw", "p_rect_min_kw", "p_rect_max_kw", "p_ge_min_kw",
        "p_ge_max_kw", "p_grid_min_kw", "p_grid_max_kw", "p_load_dc_kw", "p_batt_kw", "batterie_ah", "p_retenue_kw", "p_retenue_source",
        "p_rect_pct_crete", "p_rect_pct_mediane", "p_rect_pct_min", "p_ge_pct_crete", "p_ge_pct_mediane", "p_ge_pct_min",
        "p_grid_pct_crete", "p_grid_pct_mediane", "p_grid_pct_min",
        "taux_charge", "cph_l_h", "cph_min_l_h", "cph_median_l_h", "cph_max_l_h", "conso_theorique_l", "conso_ponderee_l", "conso_fuel_sensor_l", "conso_fuel_sensor_avant_l", "conso_retenue_source")) \
    + ("boost.sous_palier", "analyse_variation.conso_boost_l", "conso_estimee.conso_l", "conso_estimee.source", "conso_estimee.stock_final_l") \
    + tuple(f"{b}.{k}" for b in ("stock_initial_terrain", "stock_final_terrain") for k in ("date", "terrain_l", "gardiennage_l", "fms_l", "retenue_l", "source")) \
    + tuple(f"dernier_releve.{k}" for k in ("date", "quantite_l", "source", "remarque", "fms_date", "fms_l")) \
    + ("tickets_refuses.libelle", "tickets_refuses.motifs", "analyse_variation.certification.statut", "analyse_variation.certification.libelle") \
    + tuple(f"estimation_theorique.{k}" for k in ("tm_ge_status1_h", "p5_ge_kw", "p5_ge_min_kw", "p5_ge_max_kw")) \
    + tuple(f"analyse_variation.{k}" for k in ("conso_theorique_retenue_l", "variation_l", "grande_difference", "delta_l", "alerte", "tolerance_l", "certifiable_avec_seuil",
                                               "conso_declaree_l", "variation_mesuree_l", "delta_mesure_l", "taux_projection_l_j", "taux_projection_source")) \
    + tuple(f"analyse_mensuelle.{k}" for k in ("nb_jours", "conso_moyenne_l_j", "estimation_mois_l", "equivalent_n1_l", "delta_l", "tolerance_l", "alerte")) \
    + tuple(f"analyse_target.{k}" for k in ("typologie_facturee", "puissance_facturee", "target_l_j", "target_mois_l", "estimation_mois_l", "delta_l", "tolerance_l", "alerte")) \
    + tuple(f"estimation_stock.{k}" for k in ("stock_debut_mois_l", "stock_fin_mois_l")) \
    + ("fin_periode.etat", "fin_periode.jours", "incoherences.codes") \
    + tuple(f"{b}.alerte_detail" for b in ("analyse_variation", "analyse_mensuelle", "analyse_target"))
PARAM = "filtres_colonnes"
TRI = "tri_colonne"                                   # « bloc.champ:asc » ou « bloc.champ:desc »
TRI_SUR = {"fin_periode.etat": "fin_periode.jours"}   # F4 : « Fin de période » se trie sur les jours sans relevé


def _one(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "Oui" if v else "Non"
    if isinstance(v, (int, float, Decimal)):
        return f"{float(v):.3f}".rstrip("0").rstrip(".")
    return " ".join(str(v).split())


def vkey(v) -> str:
    """Clé texte de la valeur affichée (voir l'en-tête du module)."""
    if isinstance(v, (list, tuple)):
        parts = [_one(x) for x in v if x is not None]
        return " / ".join(p for p in parts if p)
    return _one(v)


def value(row: dict, key: str):
    if key in TOP:
        return row.get(key)
    bloc, champ = key.split(".", 1)
    b = row.get(bloc) or {}
    if champ == "alerte" and b.get(champ) is None and b.get("alerte_nd"):
        return f"n.d. — {b['alerte_nd']}"          # C10 : filtrable, jamais confondu avec une case vide
    for k in champ.split("."):
        b = b.get(k) if isinstance(b, dict) else None
    return b


PLAGES = {"plage:0": lambda x: x == 0, "plage:1-100": lambda x: 0 < x <= 100, "plage:>100": lambda x: x > 100, "plage:<0": lambda x: x < 0}


def accepte(v: str, permis: set[str]) -> bool:
    """A11 : valeur choisie, plage de nombres (« plage:0 », « plage:1-100 », « plage:>100 », « plage:<0 »), ou tout sauf une valeur
    (« sauf:… »). Une case vide n'entre dans aucune plage."""
    if v in permis:
        return True
    sauf = {x[5:] for x in permis if x.startswith("sauf:")}
    if sauf and v not in sauf:
        return True
    plages = [PLAGES[x] for x in permis if x in PLAGES]
    if not plages or v == "":
        return False
    try:
        x = float(v)
    except ValueError:
        return False
    return any(p(x) for p in plages)


def index(enriched_rows: list[dict]) -> dict:
    """site → {colonne: clé} pour toutes les colonnes filtrables."""
    return {r["site_id"]: {k: vkey(value(r, k)) for k in FILTER_KEYS} for r in enriched_rows}


def parse(raw) -> dict[str, set[str]]:
    """Paramètre `filtres_colonnes` (JSON {colonne: [clés]}) → {colonne: ensemble} ; colonnes inconnues ignorées."""
    import json

    try:
        d = json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
    except ValueError:
        return {}
    if not isinstance(d, dict):
        return {}
    return {k: {str(x) for x in v} for k, v in d.items() if k in FILTER_KEYS and isinstance(v, list)}


def keep(idx: dict, filters: dict[str, set[str]], site_id: str, skip: str | None = None) -> bool:
    vals = idx.get(site_id)
    if vals is None:
        return not filters
    return all(accepte(vals.get(k, ""), allowed) for k, allowed in filters.items() if k != skip)


def parse_tri(raw) -> tuple[str, bool] | None:
    """Paramètre `tri_colonne` → (colonne, décroissant) ; colonne inconnue ou sens absent : aucun tri."""
    col, _, sens = str(raw or "").partition(":")
    return (TRI_SUR.get(col, col), sens == "desc") if col in FILTER_KEYS and sens in ("asc", "desc") else None


def trier(rows: list[dict], idx: dict, tri: tuple[str, bool]) -> list[dict]:
    """F4 : tous les sites du filtre, triés sur la valeur affichée d'une colonne, avant la pagination. Nombres d'abord, dans leur ordre, puis
    textes (une date AAAA-MM-JJ se range d'elle-même) ; les cases vides restent à la fin dans les deux sens ; à égalité, ordre des sites."""
    col, desc = tri
    nombres, textes, vides = [], [], []
    for r in rows:
        v = (idx.get(r["site_id"]) or {}).get(col, "")
        try:
            nombres.append((float(v.split(" / ")[0]), r))
        except ValueError:
            (textes.append((v.lower(), r)) if v else vides.append(r))
    cle = lambda x: x[0]  # noqa: E731
    pleins = [x for liste in ((textes, nombres) if desc else (nombres, textes)) for x in sorted(liste, key=cle, reverse=desc)]
    return [r for _, r in pleins] + vides


def distinct(idx: dict, filters: dict[str, set[str]], site_ids, col: str) -> list[dict]:
    """Valeurs de la colonne `col` (avec leur nombre de sites) parmi les sites retenus par les AUTRES filtres de colonnes,
    comme Excel. Tri : nombres croissants, sinon ordre alphabétique ; « (Vides) » en dernier."""
    counts: dict[str, int] = {}
    for sid in site_ids:
        if keep(idx, filters, sid, skip=col):
            k = (idx.get(sid) or {}).get(col, "")
            counts[k] = counts.get(k, 0) + 1

    def num(s):
        try:
            return float(s)
        except ValueError:
            return None
    vals = [k for k in counts if k != ""]
    if vals and all(num(k) is not None for k in vals):
        vals.sort(key=num)
    else:
        vals.sort(key=str.lower)
    return [{"valeur": k, "nb": counts[k]} for k in vals] + ([{"valeur": "", "nb": counts[""]}] if "" in counts else [])

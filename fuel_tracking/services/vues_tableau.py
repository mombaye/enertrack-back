# fuel_tracking/services/vues_tableau.py
"""
Vues du tableau « Sites à traiter » (F11, note de l'Energy Desk du 31/12/2026). Une vue garde des réglages d'affichage : filtres de colonnes
(compteur d'incohérences compris), tri, blocs repliés, zone, statut, type de site et recherche. Elle ne garde aucun chiffre : le tableau est relu à chaque ouverture.
"""
from __future__ import annotations

import json

from fuel_tracking.services import certification_terrain as CT
from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import conso_column_filters as CF

BLOCS = ("inventaire", "initial", "ravitaillement", "final", "theorique", "variation", "mensuelle", "target", "estimation")
FUEL_MANAGER = ("initial", "ravitaillement", "final", "estimation")      # blocs ouverts du bouton « Fuel Manager »
TEXTES = {"statut_bilan": 60, "zone": 120, "type_site": 60, "site": 120,
          "type_ge": 120, "fabricant_ge": 120, "typologie": 120, "typologie_energie": 120}      # posés par un clic dans l'onglet « Répartition »
MAX_VUES, MAX_OCTETS = 30, 200_000


class VueRefusee(ValueError):
    """Vue illisible ou trop grande : le message est montré à l'utilisateur."""


def nettoyer(etat) -> dict:
    """Garde les seuls réglages connus du tableau ; un réglage absent ou inconnu n'est pas gardé, jamais remplacé par une valeur inventée."""
    if not isinstance(etat, dict):
        raise VueRefusee("Réglages de la vue illisibles.")
    if len(json.dumps(etat, ensure_ascii=False).encode()) > MAX_OCTETS:
        raise VueRefusee("Vue trop grande : trop de valeurs cochées dans les filtres.")
    out: dict = {k: v.strip()[:n] for k, n in TEXTES.items() if isinstance(v := etat.get(k), str) and v.strip()}
    f = etat.get("filtres_colonnes")
    if isinstance(f, dict):
        gardes = {k: [str(x) for x in v] for k, v in f.items() if k in CF.FILTER_KEYS and isinstance(v, list)}
        if gardes:
            out["filtres_colonnes"] = gardes
    if CF.parse_tri(etat.get("tri_colonne")):
        out["tri_colonne"] = etat["tri_colonne"]
    if isinstance(etat.get("blocs_replies"), list):
        out["blocs_replies"] = [b for b in BLOCS if b in etat["blocs_replies"]]
    if isinstance(etat.get("final_detaille"), bool):
        out["final_detaille"] = etat["final_detaille"]
    return out


def _replies(ouverts) -> list[str]:
    return [b for b in BLOCS if b not in ouverts]


def pretes() -> list[dict]:
    """Vues prêtes à l'emploi, les mêmes pour tous. « Tickets à reprendre » remplace « Tickets du 30/12 » de la maquette : ceux-là sont repris dans
    le calcul depuis le 30/12/2026 ; restent, chaque mois, les tickets refusés comme relevé, à corriger dans ENOC."""
    return [
        {"cle": "prioritaires", "nom": "Relevés prioritaires", "aide": "Aucun relevé réel depuis le départ, du plus ancien au plus récent",
         "etat": {"filtres_colonnes": {"dernier_releve.remarque": [cs.DEPART_SANS_SUITE]}, "tri_colonne": "fin_periode.etat:desc", "blocs_replies": _replies(FUEL_MANAGER)}},
        {"cle": "a_qualifier", "nom": "À qualifier", "aide": "Bilans fermés dont l'écart est à qualifier, le plus grand DELTA d'abord",
         "etat": {"filtres_colonnes": {"analyse_variation.certification.libelle": [CT.LIBELLES[cs.A_QUALIFIER]]}, "tri_colonne": "analyse_variation.delta_mesure_l:desc", "blocs_replies": []}},
        {"cle": "tickets", "nom": "Tickets à reprendre", "aide": "Sites dont un ticket ENOC a été refusé comme relevé, avec le motif",
         "etat": {"filtres_colonnes": {"tickets_refuses.motifs": ["sauf:"]}, "blocs_replies": _replies(FUEL_MANAGER)}},
        {"cle": "incoherences", "nom": "Incohérences à vérifier", "aide": "Sites où deux chiffres du tableau se contredisent",
         "etat": {"filtres_colonnes": {"incoherences.codes": ["sauf:"]}, "blocs_replies": []}},
    ]

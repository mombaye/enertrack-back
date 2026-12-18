"""Lot R4 § 4.3 (addendum PO-1) — totaux de la commande Ops : plafond cartes sans site et contrôle de bouclage.

  total du fichier (ligne « TOTAL COMMANDE » de la Synthèse) = Σ commandes des sites (« Suivis commande », avec marge)
                                                              + lignes commandées sans site (plafond cartes, rattrapage)
  CHECK = total du fichier − sites − sans site                → doit valoir 0

Les lignes sans site ne sont pas ventilées : le fichier Ops ne dit pas à quel site va chaque carte. Elles sont affichées à
part, avec leur motif, et comptées dans le total. Le Dashboard et l'écran Commandes lisent ce même bloc : leurs totaux sont
identiques par construction. Aucune valeur n'est inventée : sans ligne « TOTAL COMMANDE », le CHECK est non calculable.
"""
from __future__ import annotations

import re

SANS_SITE = (
    (re.compile(r"CARTE|PLAFOND", re.I), "plafond cartes TOTAL sans site : non ventilé par site dans le fichier Ops"),
    (re.compile(r"RATTRAP", re.I), "rattrapage sans site : non ventilé par site dans le fichier Ops"),
)
TOLERANCE_L = 0.5


def _total_commande(categorie: list[dict]) -> dict | None:
    for r in categorie:
        if r["is_total_row"] and "TOTAL COMMANDE" in r["label"].upper():
            return r
    return None


def _total_sites(categorie: list[dict]) -> dict | None:
    for r in categorie:
        if r["is_total_row"] and "TOTAL SITE" in r["label"].upper():
            return r
    return None


def totaux(categorie: list[dict], sites_l: float, nb_sites: int) -> dict:
    """`categorie` : lignes sérialisées du bloc « par catégorie / batch » ; `sites_l` : Σ commande avec marge des sites."""
    sans_site = []
    for r in categorie:
        if r["is_total_row"]:
            continue
        motif = next((m for rx, m in SANS_SITE if rx.search(r["label"])), None)
        if motif:
            sans_site.append({"label": r["label"], "total_l": r["total_l"], "motif": motif})
    sans_site_l = round(sum(x["total_l"] for x in sans_site), 3)
    tc, ts = _total_commande(categorie), _total_sites(categorie)
    total = tc["total_l"] if tc else None
    check = None if total is None else round(total - sites_l - sans_site_l, 3)
    ecart_sites = None if ts is None else round(ts["total_l"] - sites_l, 3)
    if check is None:
        statut, motif = "NON_CALCULABLE", "ligne « TOTAL COMMANDE » absente de la Synthèse du fichier Ops"
    elif abs(check) <= TOLERANCE_L:
        statut, motif = "BOUCLE", None
    else:
        statut, motif = "NON_BOUCLE", f"{check:+.0f} L du total du fichier ne sont ni sur un site ni sur une ligne sans site"
    return {
        "total_fichier_l": total, "total_fichier_label": tc["label"] if tc else None,
        "sites_l": round(sites_l, 3), "nb_sites": nb_sites,
        "sans_site": sans_site, "sans_site_l": sans_site_l,
        "check_l": check, "statut": statut, "motif": motif,
        "total_sites_fichier_l": ts["total_l"] if ts else None, "ecart_total_sites_l": ecart_sites,
    }

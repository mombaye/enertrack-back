"""Lot R5 (addendum PO-1 § 5, 17/12/2026) — Bilan du mois qui boucle, et autonomie des cuves.

Bilan du mois, sur le MÊME périmètre au début et à la fin (sites qui ont un stock initial ET un stock final retenus) :

    stock début + livré ± transferts − stock fin = sorties de cuve
    sorties de cuve = conso retenue + pertes qualifiées + écart non expliqué          // CHECK = 0

Les valeurs sont celles de Suivis Consommations (mêmes lignes enrichies, aucun second calcul) :
  - stock début / fin   = stocks retenus (`stock_initial_sources.retenue_l` / `stock_final_sources.retenue_l`) ;
  - livré               = EYDON + carte TOTAL ; transferts = ajouts (+) et retraits (−) ;
  - pertes qualifiées   = quantités volées + vidangées retenues (fichier de clôture, ou ENOC) ;
  - conso retenue       = variation de stock nette des pertes (règle unique du lot R1) ;
  - écart non expliqué  = conso retenue − régularisations d'un mois déjà envoyé − conso théorique (CPH × temps de marche).
Un site dont une valeur manque n'entre pas dans le bilan : il est compté à part, avec la raison (jamais 0).
Le CHECK vérifie que les totaux bouclent (somme des sites = total, et les deux égalités ci-dessus) : il doit valoir 0.

Écarts non expliqués : un par site au-delà du seuil de la règle unique (statut NON_CERTIFIE de `regle_certification`) ; sur une
période d'analyse, sans certification : un par site dont l'écart mesuré dépasse max(50 L ; 5 %).

Autonomie (jours) = stock actuel / conso journalière ; « inconnue » (null) si le relevé a plus de 30 jours, s'il manque, ou si
la conso journalière n'est pas connue. Jamais de valeur supposée.
"""
from __future__ import annotations

from datetime import date

RELEVE_MAX_J = 30
SEUIL_CRITIQUE_PCT = 15


def _f(v):
    return None if v is None else float(v)


def ligne_site(r: dict) -> dict:
    """Bilan d'un site à partir d'une ligne enrichie de Suivis Conso."""
    av = r.get("analyse_variation") or {}
    rv = r.get("ravitaillement") or {}
    ini = _f((r.get("stock_initial_sources") or {}).get("retenue_l"))
    fin = _f((r.get("stock_final_sources") or {}).get("retenue_l"))
    sid = r.get("site_id") or (r.get("site") or {}).get("site_id")
    out = {"site_id": sid, "stock_debut_l": ini, "stock_fin_l": fin}
    livre = None
    if rv.get("source") == "ENOC":
        livre = round((_f(rv.get("eydon_l")) or 0) + (_f(rv.get("carte_total_l")) or 0), 3)
    out.update({
        "livre_l": livre,
        "transferts_l": None if rv.get("source") != "ENOC" else round((_f(rv.get("ajout_l")) or 0) - (_f(rv.get("retrait_l")) or 0), 3),
        "pertes_qualifiees_l": None if any(rv.get(k) is None for k in ("vole_retenu_l", "vidange_retenu_l"))
        else round(_f(rv["vole_retenu_l"]) + _f(rv["vidange_retenu_l"]), 3),
        "conso_retenue_l": _f(av.get("variation_l")),
        "conso_theorique_l": _f(av.get("conso_theorique_retenue_l")),
    })
    manque = [lib for k, lib in (("stock_debut_l", "stock début"), ("stock_fin_l", "stock fin"), ("livre_l", "livraisons ENOC"),
                                 ("pertes_qualifiees_l", "pertes qualifiées"), ("conso_retenue_l", "conso retenue"))
              if out[k] is None]
    if manque:
        out.update({"dans_bilan": False, "sorties_cuve_l": None, "ecart_non_explique_l": None,
                    "motif": av.get("variation_motif") or f"{', '.join(manque)} n.d."})
        return out
    sorties = round(out["stock_debut_l"] + out["livre_l"] + out["transferts_l"] - out["stock_fin_l"], 3)
    mu = r.get("moteur")
    if mu is not None and mu.get("mesurable"):       # C8 : la théorique de l'écart, ramenée à tous les jours de la période
        from fuel_tracking.services.moteur_unique import theo_comparee

        out["conso_theorique_l"] = _f(theo_comparee(mu))
    theo = out["conso_theorique_l"]
    if mu is not None:   # moteur unique : régularisations et écart d'inventaire du mois dans la ventilation
        g = lambda k: _f(mu.get(k)) or 0  # noqa: E731
        out["transferts_l"] = round(out["transferts_l"] + g("regularisation_livraisons_l"), 3)
        out["pertes_qualifiees_l"] = round(out["pertes_qualifiees_l"] + g("pertes_regularisees_l") + g("ecart_inventaire_l"), 3)
        sorties = round(out["stock_debut_l"] + out["livre_l"] + out["transferts_l"] - out["stock_fin_l"], 3)
        if not mu.get("mesurable"):
            theo = None
    regul = 0.0
    if mu is not None and mu.get("conso_comparee_l") is not None:
        regul = round(out["conso_retenue_l"] - _f(mu["conso_comparee_l"]), 3)
    ecart = None if theo is None else round(out["conso_retenue_l"] - regul - theo, 3)
    cert = av.get("certification") or {}
    seuil = cert.get("seuil_l")
    if seuil is None and mu is not None and theo is not None:
        from fuel_tracking.services.moteur_unique import seuil_unique

        seuil = round(seuil_unique(theo, mu), 3)
    hors_seuil = mu is not None and mu.get("type") == "ANALYSE" and ecart is not None and not mu.get("non_certifiable") and abs(ecart) > seuil
    from fuel_tracking.services.moteur_unique import motif_bilan

    out["bilan_terrain"] = mu["bilan_terrain"] if mu is not None and motif_bilan(mu) else None     # écart et seuil du bilan qui bloque
    out.update({"dans_bilan": True, "sorties_cuve_l": sorties, "ecart_non_explique_l": ecart, "regularisations_l": regul,
                "statut": cert.get("statut"), "seuil_l": seuil,
                "motif": None if theo is not None else (av.get("motif") if mu is not None else None) or (av.get("conso_theorique_motif") or "conso théorique n.d."),
                # liste « au-delà du seuil » : un relevé à valider avec réserve ou un écart n.d. se traite dans « Sites à traiter »
                "ticket": hors_seuil or (cert.get("statut") == "NON_CERTIFIE" and (
                    mu is None or out["bilan_terrain"] is not None or (ecart is not None and abs(ecart) > seuil)))})
    return out


def bilan(rows: list[dict]) -> dict:
    """Bilan du mois sur les lignes enrichies de Suivis Conso ; CHECK = 0 attendu."""
    lignes = [ligne_site(r) for r in rows]
    dans = [x for x in lignes if x["dans_bilan"]]
    avec_theo = [x for x in dans if x["ecart_non_explique_l"] is not None]
    s = lambda k, xs: round(sum(x[k] for x in xs), 3)  # noqa: E731
    t = {k: s(k, dans) for k in ("stock_debut_l", "livre_l", "transferts_l", "stock_fin_l", "sorties_cuve_l",
                                 "conso_retenue_l", "pertes_qualifiees_l")}
    # 1) sorties de cuve = stock début + livré ± transferts − stock fin (sur le total)
    check_sorties = round(t["stock_debut_l"] + t["livre_l"] + t["transferts_l"] - t["stock_fin_l"] - t["sorties_cuve_l"], 3)
    # 2) sorties de cuve = conso retenue + pertes qualifiées (la conso retenue est la variation nette des pertes)
    check_ventilation = round(t["sorties_cuve_l"] - t["conso_retenue_l"] - t["pertes_qualifiees_l"], 3)
    # 3) écart non expliqué = conso retenue − régularisations − conso théorique, sur les sites dont la conso théorique est connue
    theo_tot = s("conso_theorique_l", avec_theo)
    ecart_tot = s("ecart_non_explique_l", avec_theo)
    regul_tot = s("regularisations_l", avec_theo)
    check_ecart = round(s("conso_retenue_l", avec_theo) - regul_tot - theo_tot - ecart_tot, 3)
    check = round(abs(check_sorties) + abs(check_ventilation) + abs(check_ecart), 3)
    hors = [x for x in lignes if not x["dans_bilan"]]
    motifs: dict[str, int] = {}
    for x in hors:
        motifs[x["motif"]] = motifs.get(x["motif"], 0) + 1
    tickets = sorted((x for x in dans if x.get("ticket")), key=lambda x: -abs(x["ecart_non_explique_l"] or 0))
    return {
        "analyse": any((r.get("moteur") or {}).get("type") == "ANALYSE" for r in rows),
        "perimetre": {"sites": len(lignes), "dans_bilan": len(dans), "hors_bilan": len(hors), "avec_conso_theorique": len(avec_theo),
                      "regle": "même périmètre au début et à la fin : sites avec stock initial ET stock final retenus",
                      "motifs_hors_bilan": dict(sorted(motifs.items(), key=lambda kv: -kv[1])[:10])},
        "totaux": {**t, "conso_theorique_l": theo_tot, "ecart_non_explique_l": ecart_tot, "regularisations_l": regul_tot},
        "check": {"valeur_l": check, "boucle": check == 0, "sorties_l": check_sorties, "ventilation_l": check_ventilation,
                  "ecart_l": check_ecart},
        "tickets": {"total": len(tickets), "lignes": tickets[:500]},
        "lignes": lignes,
    }


def autonomie(stock_l, releve: date | None, conso_jour_l, aujourd_hui: date) -> dict:
    """Autonomie en jours ; null (« inconnue ») avec la raison si le relevé a plus de 30 jours ou si une donnée manque."""
    if stock_l is None or releve is None:
        return {"autonomie_j": None, "autonomie_motif": "aucun relevé de stock"}
    age = (aujourd_hui - releve).days
    if age > RELEVE_MAX_J:
        return {"autonomie_j": None, "autonomie_motif": f"relevé de {age} j, plus de {RELEVE_MAX_J} j", "age_releve_j": age}
    if not conso_jour_l or conso_jour_l <= 0:
        return {"autonomie_j": None, "autonomie_motif": "conso journalière inconnue", "age_releve_j": age}
    return {"autonomie_j": round(float(stock_l) / float(conso_jour_l), 1), "autonomie_motif": None, "age_releve_j": age}

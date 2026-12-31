# fuel_tracking/services/lecture_tableau.py
"""
Lecture du tableau « Sites à traiter » (note de l'Energy Desk du 31/12/2026, F6, F9 et F10). Rien ici n'est un calcul de conso ou de stock :
  - `fin_de_periode` : période fermée, ou nombre de jours sans relevé réel (barre et pastille d'urgence) ;
  - `incoherences` : deux chiffres affichés du même site qui se contredisent, avec la raison ;
  - `base_variation` : les chiffres du bilan qui a servi à la variation mesurée (relevés de départ et de fin, entrées, pertes, à leurs dates).
Une donnée absente reste n.d. avec son motif, jamais 0.
"""
from __future__ import annotations

from datetime import date

FERMEE, HORS_BILAN, SANS_DEPART = "Fermée", "Hors bilan (site boosté)", "Pas de stock de départ"
TOLERANCE_L = 1.0      # deux chiffres arrondis séparément ne se contredisent pas pour 1 L


def seuils_jours() -> tuple[int, int]:
    """(ambre, rouge) : jours sans relevé réel. Valeurs proposées par l'Energy Desk (31 et 46), réglables sans toucher au code."""
    from django.conf import settings

    a, r = int(getattr(settings, "FUEL_URGENCE_AMBRE_J", 31)), int(getattr(settings, "FUEL_URGENCE_ROUGE_J", 46))
    return (a, r) if 0 < a < r else (31, 46)


def _j(x: str | None) -> str:
    return f"{x[8:10]}/{x[5:7]}/{x[:4]}" if x else "n.d."


def _nb(v: float, d: int = 1) -> str:
    return f"{v:,.{d}f}".replace(",", " ").replace(".", ",").removesuffix(",0")


def fin_de_periode(row: dict, d2: date, sans_stock: bool = True, indisponible: str | None = None) -> dict:
    """F6. Jours comptés du dernier relevé réel (relevé de départ compris) au dernier jour de la période. `sans_stock` : aucun stock de départ
    connu ; `indisponible` : le mois n'est pas calculable, donc rien à dire."""
    vide = {"etat": None, "niveau": None, "jours": None, "depuis": None, "motif": None}
    if row.get("boost"):
        return {**vide, "etat": HORS_BILAN, "niveau": "hors", "motif": "site sans GE fixe : aucun stock suivi, donc aucun relevé attendu"}
    if indisponible:
        return {**vide, "motif": indisponible}
    fin, dernier = row.get("stock_final_terrain") or {}, row.get("dernier_releve") or {}
    if fin.get("date"):
        return {**vide, "etat": FERMEE, "niveau": "vert", "depuis": fin["date"], "motif": f"relevé réel du {_j(fin['date'])}"}
    if not dernier.get("date"):
        motif = dernier.get("motif") or "aucun relevé réel connu"
        return {**vide, "etat": SANS_DEPART, "niveau": "rouge", "motif": motif} if sans_stock else {**vide, "motif": motif}
    n = (d2 - date.fromisoformat(dernier["date"])).days
    ambre, rouge = seuils_jours()
    niveau = "rouge" if n >= rouge else "ambre" if n >= ambre else "gris"
    etat = {"rouge": f"Ouverte, {rouge} j et plus", "ambre": f"Ouverte, {ambre} à {rouge - 1} j", "gris": f"Ouverte, moins de {ambre} j"}[niveau]
    return {"etat": etat, "niveau": niveau, "jours": n, "depuis": dernier["date"],
            "motif": f"{n} j entre le dernier relevé réel ({_j(dernier['date'])}) et le {d2:%d/%m/%Y}"}


def base_variation(bilans: list) -> dict:
    """Chiffres des bilans terrain fermés qui font la variation mesurée : départ + entrées nettes − pertes qualifiées − fin = variation retenue.
    Vide quand les bilans ne se suivent pas : une seule égalité ne les décrirait plus."""
    bs = sorted(bilans, key=lambda b: b.debut_jour)
    if any(a.fin_jour != b.debut_jour for a, b in zip(bs, bs[1:])) or any(b.entrees_l is None or b.debut_stock_l is None or b.fin_stock_l is None for b in bs):
        return {}
    f = lambda v: round(float(v or 0), 3)  # noqa: E731
    return {"stock_debut_l": f(bs[0].debut_stock_l), "stock_fin_l": f(bs[-1].fin_stock_l),
            "entrees_l": round(sum(f(b.entrees_l) for b in bs), 3), "pertes_l": round(sum(f(b.pertes_qualifiees_l) for b in bs), 3)}


def incoherences(r: dict) -> dict:
    """F10. Codes de la note : D1, D2, D3, D8, V, Δ. V et Δ se vérifient sur la base du bilan (entre les deux relevés réels), la seule où les deux
    membres parlent des mêmes jours ; un écart avec les colonnes du mois n'est pas une incohérence, il est expliqué au survol."""
    from fuel_tracking.services import certification_terrain as CT
    from fuel_tracking.services import chaines_stock as cs

    a, mu, e = r.get("analyse_variation") or {}, r.get("moteur") or {}, r.get("estimation_theorique") or {}
    m, out = mu.get("mesure") or {}, []

    def add(code, colonnes, motif):
        out.append({"code": code, "colonnes": colonnes, "motif": motif})

    v, t, delta, b = a.get("variation_mesuree_l"), a.get("theorique_mesuree_l"), a.get("delta_mesure_l"), mu.get("bilan_terrain")
    un_bilan = b if b and m.get("bilans") == 1 and (b.get("debut"), b.get("fin")) == (m.get("debut"), m.get("fin")) else None
    if mu.get("statut_bilan") == cs.CERTIFIE and a.get("dans_seuil") is False:
        add("D1", ["analyse_variation.certification.statut", "analyse_variation.alerte"], "certifié alors que l'écart dépasse le seuil")
    if un_bilan and t is not None:
        voulu = cs.seuil_litres(t, mu.get("regle"))
        if abs(un_bilan["seuil_l"] - voulu) > TOLERANCE_L:
            add("D2", ["analyse_variation.tolerance_l"], f"seuil du bilan {_nb(un_bilan['seuil_l'])} L, attendu {_nb(voulu)} L pour une théorique de {_nb(t)} L")
    if v is not None and v < -cs.EPS_L and not mu.get("certifie") and mu.get("certification") != CT.VARIATION_NEGATIVE:
        add("D3", ["analyse_variation.variation_mesuree_l", "analyse_variation.certification.statut"], f"variation négative ({_nb(v)} L) classée « {mu.get('certification_libelle')} »")
    if v is not None and v > cs.EPS_L and e.get("tm_dg_on_h") == 0:
        ret = f" ; temps retenu : {_nb(e['tm_retenu_h'])} h ({e.get('tm_source') or 'source n.d.'})" if e.get("tm_retenu_h") is not None else ""
        add("D8", ["estimation_theorique.tm_dg_on_h"], f"0 h de marche à l'alarme day_dg_on alors que la cuve a baissé de {_nb(v)} L{ret}")
    if v is not None and m.get("stock_debut_l") is not None:
        c = m["stock_debut_l"] + m["entrees_l"] - m["pertes_l"] - m["stock_fin_l"]
        if abs(c - v) > TOLERANCE_L:
            add("V", ["analyse_variation.variation_mesuree_l"], f"variation affichée {_nb(v)} L, {_nb(c)} L en refaisant le bilan entre les deux relevés")
        for bloc, cle, quoi in (("stock_initial_terrain", "debut", "départ"), ("stock_final_terrain", "fin", "fin")):
            x = r.get(bloc) or {}
            if x.get("date") == m.get(cle) and x.get("retenue_l") is not None and abs(x["retenue_l"] - m[f"stock_{cle}_l"]) > TOLERANCE_L:
                add("V", [f"{bloc}.retenue_l"], f"stock de {quoi} affiché {_nb(x['retenue_l'])} L, {_nb(m[f'stock_{cle}_l'])} L dans le bilan")
    if un_bilan and delta is not None and abs(abs(delta) - abs(un_bilan["ecart_l"])) > TOLERANCE_L:
        add("Δ", ["analyse_variation.delta_mesure_l"], f"DELTA affiché {_nb(delta)} L, écart du bilan terrain {_nb(un_bilan['ecart_l'])} L")
    codes = list(dict.fromkeys(x["code"] for x in out))
    return {"nb": len(out), "codes": ", ".join(codes) or None, "liste": out}

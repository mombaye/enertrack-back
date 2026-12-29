"""Lecture simple du Contrôle CPH (demande du 29/12/2026) : quels GE consomment trop ou pas assez, de combien, et quels sites restent
sans contrôle. Présentation seulement : le verdict, le seuil et la conso théorique viennent du calcul existant, rien n'est redécidé ici.

CPH réel (L/h) = conso réelle ÷ heures de marche, sur la même fenêtre que la conso théorique. Il se lit à côté du CPH retenu.
Calculé sur les seuls sites qui ont un verdict ; sinon None avec son motif, jamais 0."""
from __future__ import annotations

from decimal import Decimal

from fuel_tracking.services import cph_engine as E

SUR = "SURCONSO"                  # hors seuil, le stock a baissé plus que la théorique
SOUS = "SOUS_CONSO"               # hors seuil, le stock a baissé moins que la théorique
BILAN = "BILAN_A_QUALIFIER"       # l'écart du mois tient dans le seuil, mais le bilan terrain n'est pas certifié (son motif est dans la ligne)
DANS_SEUIL = "DANS_SEUIL"
NON_CONTROLE = "NON_CONTROLE"     # aucun verdict : le point bloquant dit pourquoi
GROUPES = (SUR, SOUS, BILAN, DANS_SEUIL, NON_CONTROLE)

ORDRE = {SUR: 0, SOUS: 0, BILAN: 1, DANS_SEUIL: 2, NON_CONTROLE: 3, None: 4}


def compare(rec: dict) -> tuple[Decimal | None, Decimal | None]:
    """(conso, théorique) dont l'écart est la différence : celles de Suivi Conso Fuel, sinon celles du bilan de stock du moteur CPH."""
    if rec.get("source_comparaison") == "CONSO_RETENUE":
        return rec.get("conso_comparee_l"), rec.get("theorique_comparee_l")
    return rec.get("conso_stock_l"), rec.get("conso_theorique_l")


def groupe(r: dict) -> str | None:
    """Groupe d'un site, None s'il est hors calcul (sans GE). Les cinq groupes couvrent tous les sites avec GE, une seule fois."""
    if r.get("perimetre", E.PERIMETRE_GE) != E.PERIMETRE_GE:
        return None
    st, rec = r.get("rapprochement_statut"), r.get("rapprochement") or {}
    if st == E.R_CERTIFIE:
        return DANS_SEUIL
    ecart = rec.get("ecart_l")
    if st != E.R_NON_CERTIFIE:
        return NON_CONTROLE
    if rec.get("bilan_terrain"):                      # statut des bilans terrain (décembre 2026 et après)
        from fuel_tracking.services.moteur_unique import seuil_unique

        if ecart is None or abs(float(ecart)) <= seuil_unique(compare(rec)[1]):
            return BILAN
    if ecart is None:
        return NON_CONTROLE
    return SUR if ecart > 0 else SOUS


def _heures(rec: dict) -> Decimal | None:
    """Heures de la même fenêtre que la conso comparée ; None si elles ne couvrent pas cette fenêtre."""
    return rec.get("heures_comparees_h") if rec.get("source_comparaison") == "CONSO_RETENUE" else rec.get("heures_h")


def cph_reel(r: dict) -> tuple[Decimal | None, str | None]:
    """(CPH réel en L/h, motif s'il est absent)."""
    rec = r.get("rapprochement") or {}
    if groupe(r) in (None, NON_CONTROLE):
        return None, next((m for m in rec.get("motifs") or [] if m), None) or "aucune conso réelle à comparer sur cette période"
    h, conso = _heures(rec), compare(rec)[0]
    if conso is None or rec.get("ecart_l") is None:
        return None, "écart du mois non mesurable : pas de conso réelle entre deux relevés"
    if h is None:
        return None, "heures de marche absentes ou incomplètes sur la période comparée"
    if h <= 0:
        return None, "GE à l'arrêt : aucune heure de marche sur la période"
    if conso < 0:
        return None, "conso du stock négative : livraison manquante ou relevé faux"
    return conso / h, None


def _somme(vals) -> Decimal:
    return sum(vals, Decimal("0"))


def synthese(rows: list[dict]) -> dict:
    """Totaux des sites comparés. Conso du stock, théorique et heures portent sur les MÊMES sites ; None si aucun site n'est comparé."""
    g: dict[str, list[dict]] = {k: [] for k in GROUPES}
    for r in rows:
        k = groupe(r)
        if k:
            g[k].append(r)
    recs = [r["rapprochement"] for k in GROUPES if k != NON_CONTROLE for r in g[k] if r["rapprochement"].get("ecart_l") is not None]
    stock = _somme(compare(x)[0] for x in recs) if recs else None
    theo = _somme(compare(x)[1] for x in recs) if recs else None
    # CPH du parc : mêmes sites que le CPH réel de la ligne (heures connues, conso non négative), GE à l'arrêt compris
    avec_h = [x for x in recs if _heures(x) is not None and compare(x)[0] >= 0]
    h = _somme(_heures(x) for x in avec_h)
    reel = _somme(compare(x)[0] for x in avec_h) / h if h > 0 else None
    theorique = _somme(compare(x)[1] for x in avec_h) / h if h > 0 else None
    f = lambda v, n=1: None if v is None else round(float(v), n)  # noqa: E731
    pct = lambda a, b: None if a is None or not b else round(float(100 * (a - b) / b), 1)  # noqa: E731
    tous = sum(len(x) for x in g.values())
    ecarts = lambda xs: [x["rapprochement"]["ecart_l"] for x in xs if x["rapprochement"].get("ecart_l") is not None]  # noqa: E731
    return {
        "sites_compares": len(recs), "sites_non_controles": len(g[NON_CONTROLE]), "sites_cph": len(avec_h),
        "part_controlee_pct": round(100 * (tous - len(g[NON_CONTROLE])) / tous, 1) if tous else None,
        "conso_stock_l": f(stock), "conso_theorique_l": f(theo), "ecart_l": None if stock is None else f(stock - theo), "ecart_pct": pct(stock, theo),
        "heures_h": f(h) if avec_h else None, "cph_reel_l_h": f(reel, 3), "cph_theorique_l_h": f(theorique, 3), "cph_ecart_pct": pct(reel, theorique),
        "groupes": {k: {"sites": len(xs), "ecart_l": f(_somme(ecarts(xs))) if k != NON_CONTROLE and ecarts(xs) else None} for k, xs in g.items()},
    }


def priorite(r: dict) -> tuple:
    """Ordre du tableau : plus gros écarts hors seuil d'abord, puis le reste des sites comparés, puis les sites sans contrôle dont le GE
    tourne le plus."""
    k = groupe(r)
    ecart = (r.get("rapprochement") or {}).get("ecart_l") if k in (SUR, SOUS, BILAN, DANS_SEUIL) else None
    poids = abs(ecart) if ecart is not None else (r.get("runtime_total_h") or Decimal("0"))
    return ORDRE[k], -poids, r["site_id"]

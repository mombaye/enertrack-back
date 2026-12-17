"""Périmètre unique « sites avec GE » des écrans Fuel (addendum PO-1, lot R2 § 2.2, 17/12/2026).

« Sites avec GE » = sites dont `statut_ge = GE fixe` au référentiel (core.Site, calculé depuis les fichiers de
Configuration : Base GE puis clôture ; Stan / Snowflake en repli — voir referentiel_ge). Les 7 écrans Fuel (Dashboard,
Suivis Consommations, Stock, Contrôle CPH, Validation conso, Commandes, Estimation) lisent ce même ensemble et en affichent
l'effectif ; un écran qui exclut des sites le dit : « 405 calculés sur 501 sites avec GE » (bloc `perimetre_ge`).

Référentiel jamais calculé (aucun site n'a de statut GE) : `ensemble()` renvoie None et chaque écran garde sa règle
propre, signalée comme telle dans le bloc (jamais un périmètre vide qui ferait tout disparaître)."""
from __future__ import annotations

GE_FIXE = "GE_FIXE"
SOURCE = "Référentiel GE (fichiers de Configuration)"


def ensemble() -> set[str] | None:
    """site_id (majuscules) des sites au statut « GE fixe » ; None si le référentiel n'a jamais été calculé."""
    from core.models import Site

    if not Site.objects.filter(statut_ge__isnull=False).exists():
        return None
    return {s.strip().upper() for s in Site.objects.filter(statut_ge=GE_FIXE).values_list("site_id", flat=True) if s}


def identifiants_bruts(s: set[str]) -> list[str]:
    """Identifiants à passer à un filtre `site_id__in` (casse d'origine de Gestion des sites + majuscules)."""
    from core.models import Site

    out = set(s)
    out.update(x for x in Site.objects.filter(statut_ge=GE_FIXE).values_list("site_id", flat=True) if x)
    return list(out)


def garder(s: set[str] | None, site_id) -> bool:
    """Le site entre-t-il dans le périmètre ? (toujours vrai si le référentiel n'est pas calculé)."""
    return s is None or str(site_id or "").strip().upper() in s


def bloc(calcules, s: set[str] | None = ..., regle_ecran: str = "") -> dict:
    """Bloc `perimetre_ge` d'une réponse d'API. `calcules` : site_id des sites que l'écran calcule réellement."""
    if s is ...:
        s = ensemble()
    ids = {str(x or "").strip().upper() for x in (calcules or ()) if x}
    if s is None:
        return {"disponible": False, "sites_avec_ge": None, "calcules": len(ids), "source": regle_ecran or "règle de l'écran",
                "libelle": f"{len(ids)} sites — référentiel GE non calculé, règle propre à l'écran"}
    n = len(ids & s)
    m = len(s)
    return {"disponible": True, "sites_avec_ge": m, "calcules": n, "hors_perimetre": len(ids - s), "source": SOURCE,
            "libelle": f"{m} sites avec GE" if n == m else f"{n} calculés sur {m} sites avec GE"}

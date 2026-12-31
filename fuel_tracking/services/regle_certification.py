"""Règle UNIQUE de certification du module Fuel (addendum PO-1, lot R1 ; décision de Steve du 17/12/2026 ; spec v1.0 § 5.6).

Une seule fonction, `certifier`, donne le statut d'un site pour tous les écrans (Suivis Consommations, Contrôle CPH,
Validation conso) à partir de la conso théorique et de la conso retenue (variation de stock nette des pertes qualifiées) :

    écart = conso théorique − conso retenue ; seuil = max(seuil fixe ; seuil % × conso théorique)
    CERTIFIE      si |écart| ≤ seuil
                  ET, garde-fou actif et théorique < garde-fou (100 L) : ratio_min ≤ retenue / théorique ≤ ratio_max
                  ET, théorique = 0 : retenue = 0
    NON_CERTIFIE  sinon (écart hors seuil, ratio hors bornes, variation négative)
    NON_CALCULABLE si la conso théorique ou la conso retenue manque (jamais remplacée par 0)

Les paramètres viennent de la table RegleCertification (version en vigueur au jour demandé) ; sans version en base, la
version par défaut ci-dessous (identique à la version 1 créée par la migration) s'applique."""
from __future__ import annotations

from datetime import date

CERTIFIE, NON_CERTIFIE, NON_CALCULABLE = "CERTIFIE", "NON_CERTIFIE", "NON_CALCULABLE"
LIBELLES = {CERTIFIE: "Certifié", NON_CERTIFIE: "Non certifié", NON_CALCULABLE: "Non calculable"}
DEFAUT = {"version": "R1-2026-12-17", "seuil_fixe_l": 50.0, "seuil_pct": 5.0, "seuil_additif": False, "garde_fou_actif": True, "garde_fou_theo_max_l": 100.0,
          "ratio_min": 0.5, "ratio_max": 1.5, "seuil_m1_l": 200.0, "seuil_target_l": 200.0, "en_vigueur_du": "2026-10-01",
          "auteur": "Steve (Energy Desk régional)"}
CACHE_KEY = "fuel-regle-certification-v2"
CHAMPS = ("version", "seuil_fixe_l", "seuil_pct", "seuil_additif", "garde_fou_actif", "garde_fou_theo_max_l", "ratio_min", "ratio_max",
          "seuil_m1_l", "seuil_target_l", "en_vigueur_du", "auteur", "valide_par")


def _versions() -> list[dict]:
    """Toutes les versions (plus récente d'abord), en cache 5 min ; vidé à chaque enregistrement (signal ci-dessous)."""
    from django.core.cache import cache

    try:
        v = cache.get(CACHE_KEY)
    except Exception:  # noqa: BLE001 — cache indisponible : lecture directe
        v = None
    if v is not None:
        return v
    from fuel_tracking.models import RegleCertification as R

    v = []
    for x in R.objects.order_by("-en_vigueur_du", "-created_at").values(*CHAMPS):
        x = {k: (float(x[k]) if k not in ("version", "seuil_additif", "garde_fou_actif", "en_vigueur_du", "auteur", "valide_par") else x[k]) for k in CHAMPS}
        x["en_vigueur_du"] = x["en_vigueur_du"].isoformat()
        v.append(x)
    try:
        cache.set(CACHE_KEY, v, 300)
    except Exception:  # noqa: BLE001
        pass
    return v


def vider_cache() -> None:
    from django.core.cache import cache

    try:
        cache.delete(CACHE_KEY)
    except Exception:  # noqa: BLE001
        pass


def regle(jour: date | str | None = None) -> dict:
    """Version en vigueur au jour donné (défaut : aujourd'hui) : la plus récente dont en_vigueur_du ≤ jour ; aucune : la plus
    ancienne en base ; base vide ou illisible : DEFAUT."""
    j = (jour if isinstance(jour, str) else (jour or date.today()).isoformat())[:10]
    try:
        vs = _versions()
    except Exception:  # noqa: BLE001 — table absente (migration pas encore passée) : règle par défaut
        vs = []
    for v in vs:
        if v["en_vigueur_du"] <= j:
            return v
    return vs[-1] if vs else dict(DEFAUT)


def regle_du_mois(annee: int, mois: int) -> dict:
    """D11 (30/12/2026) : une seule règle pour tout le mois, celle en vigueur le 1er. Une version datée en cours de mois vaut à partir du mois suivant."""
    return regle(date(annee, mois, 1))


def suivante(jour: date) -> dict | None:
    """Règle déjà enregistrée pour un mois à venir : date d'effet, seuil et personne qui l'a décidée ; None s'il n'y en a pas."""
    du = min((d for x in _versions() if (d := premier_mois(x["en_vigueur_du"])) > jour), default=None)
    r = regle(du) if du else None
    return r and {"version": r["version"], "du": du.isoformat(), "formule": formule_seuil(r), "auteur": r["auteur"]}


def premier_mois(du: date | str) -> date:
    """1er jour du premier mois où une règle datée du `du` s'applique (D11 : en cours de mois, elle vaut à partir du mois suivant)."""
    d = du if isinstance(du, date) else date.fromisoformat(du[:10])
    return d if d.day == 1 else date(d.year + d.month // 12, d.month % 12 + 1, 1)


def lecteur():
    """`regle_du_mois` lue une fois par mois, pour un calcul de tout le parc."""
    lues: dict = {}
    return lambda m: lues.get(m) or lues.setdefault(m, regle_du_mois(*m))


def resume(r: dict) -> dict:
    """Ce qu'une ligne calculée garde de la règle qui l'a certifiée (trace) ; relu par `cs.seuil_litres`."""
    return {"version": r["version"], "fixe_l": r["seuil_fixe_l"], "pct": r["seuil_pct"], "additif": bool(r.get("seuil_additif"))}


def formule_seuil(r: dict | None) -> str:
    """« max(50 L ; 5 %) », ou « 50 L + 10 % » pour une règle additive ; `r` = règle, ou son `resume`."""
    r = r or resume(DEFAUT)
    r = r if "fixe_l" in r else resume(r)
    return f"{r['fixe_l']:g} L + {r['pct']:g} %" if r["additif"] else f"max({r['fixe_l']:g} L ; {r['pct']:g} %)"


def formule(r: dict) -> str:
    gf = (f" ; garde-fou sous {r['garde_fou_theo_max_l']:g} L de théorique : ratio {r['ratio_min']:g}–{r['ratio_max']:g}"
          if r.get("garde_fou_actif") else "")
    s = (f"{r['seuil_fixe_l']:g} L + {r['seuil_pct']:g} % de la théorique" if r.get("seuil_additif")
         else f"max({r['seuil_fixe_l']:g} L ; {r['seuil_pct']:g} % de la théorique)")
    return f"|théorique − retenue| ≤ {s}{gf}"


def _l(v: float) -> str:
    return f"{round(v):,} L".replace(",", " ")


def certifier(theo, retenue, r: dict | None = None, jour=None) -> dict:
    """Statut de certification d'un site (voir le module). `theo` / `retenue` en litres (None = absent)."""
    r = r or regle(jour)
    base = {"regle_version": r["version"], "regle": formule(r), "ecart_l": None, "seuil_l": None, "ratio": None, "garde_fou": False}
    if theo is None or retenue is None:
        manque = " et ".join(n for n, v in (("conso théorique", theo), ("conso retenue (variation de stock)", retenue)) if v is None)
        return {**base, "statut": NON_CALCULABLE, "libelle": LIBELLES[NON_CALCULABLE], "motif": f"{manque} absente"}
    theo, retenue = float(theo), float(retenue)
    ecart = round(theo - retenue, 3)
    from fuel_tracking.services.chaines_stock import seuil_litres

    seuil = round(seuil_litres(theo, resume(r)), 3)
    out = {**base, "ecart_l": ecart, "seuil_l": seuil}
    if retenue < 0:
        return {**out, "statut": NON_CERTIFIE, "libelle": LIBELLES[NON_CERTIFIE],
                "motif": f"variation de stock négative ({_l(retenue)}) : stock ou mouvement à corriger"}
    if theo == 0:
        ok = retenue == 0
        return {**out, "statut": CERTIFIE if ok else NON_CERTIFIE, "libelle": LIBELLES[CERTIFIE if ok else NON_CERTIFIE],
                "motif": None if ok else f"conso théorique nulle mais {_l(retenue)} consommés"}
    if abs(ecart) > seuil:
        return {**out, "statut": NON_CERTIFIE, "libelle": LIBELLES[NON_CERTIFIE],
                "motif": f"écart {_l(abs(ecart))} > seuil {_l(seuil)}"}
    if r.get("garde_fou_actif") and theo < r["garde_fou_theo_max_l"]:
        ratio = round(retenue / theo, 3)
        out.update(ratio=ratio, garde_fou=True)
        if not r["ratio_min"] <= ratio <= r["ratio_max"]:
            return {**out, "statut": NON_CERTIFIE, "libelle": LIBELLES[NON_CERTIFIE],
                    "motif": (f"garde-fou petits sites (théorique {_l(theo)} < {_l(r['garde_fou_theo_max_l'])}) : ratio retenue / "
                              f"théorique {ratio:g} hors [{r['ratio_min']:g} ; {r['ratio_max']:g}]")}
    return {**out, "statut": CERTIFIE, "libelle": LIBELLES[CERTIFIE], "motif": None}


def _connect():
    from django.db.models.signals import post_delete, post_save

    from fuel_tracking.models import RegleCertification

    for sig in (post_save, post_delete):
        sig.connect(lambda **_: vider_cache(), sender=RegleCertification, weak=False, dispatch_uid=f"regle-certif-{sig}")

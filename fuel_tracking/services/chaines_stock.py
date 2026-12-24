"""Deux chaînes de stock carburant — addendum v1.2.1 du 23/12/2026 (« Chaîne terrain et chaîne comptable »).

Fonctions pures (aucun accès base) : le calcul est testé seul sur les cas chiffrés de l'addendum (T1–T30, C1–C12) avant
d'être branché sur les données (lots suivants).

* **Chaîne terrain** (§ 3) : certification. Un bilan mesuré va d'un relevé réel à un autre relevé réel, à leurs dates
  réelles. Jamais de report ni d'estimation : sans donnée ENOC dans la fenêtre, la période reste **ouverte**.
* **Chaîne comptable** (§ 4) : déclaration Finance, du 1er au dernier jour du mois civil. Le stock du dernier jour
  SF_c(N) est figé à l'envoi ; le mois suivant part de ce stock ; une erreur se corrige par une régularisation dans le
  premier mois ouvert (R6), jamais en rouvrant un mois. La conso déclarée est toujours un bilan (R3), jamais un taux × jours.

Conventions :
* un intervalle ]a ; b] contient les jours strictement après a jusqu'à b inclus. Une livraison datée du jour d'un relevé
  appartient donc au bilan qui **se termine** ce jour-là (ticket de refueling § 3.2, transition C12) ;
* `th` = conso théorique journalière : un dict {date: litres} ou une fonction date → litres ; None = donnée absente ;
* None n'est jamais remplacé par 0.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Callable, Iterable, Mapping, Sequence

# --- Sources admises pour une borne terrain (§ 2) et ordre le même jour (§ 3.1, point ouvert 4) ---
RELEVE_ENOC, GARDIENNAGE, REFUELING = "RELEVE_ENOC", "GARDIENNAGE", "REFUELING"
ORDRE_SOURCES = (RELEVE_ENOC, GARDIENNAGE, REFUELING)
LIBELLE_SOURCE = {RELEVE_ENOC: "Relevé ENOC", GARDIENNAGE: "Gardiennage", REFUELING: "Ticket refueling",
                  "CLOTURE_NOV": "Clôture de novembre (CK)"}

# --- Mouvements ---
LIVRAISON, RAJOUT, RETRAIT, VOL, VIDANGE = "LIVRAISON", "RAJOUT", "RETRAIT", "VOL", "VIDANGE"
ENTREES = (LIVRAISON, RAJOUT)
PERTES = (VOL, VIDANGE)

# --- Statuts ---
CERTIFIE = "CERTIFIE"
CERTIFIE_ECART_QUALIFIE = "CERTIFIE_ECART_QUALIFIE"
A_QUALIFIER = "A_QUALIFIER"
A_VALIDER_RESERVE = "A_VALIDER_RESERVE"
NON_CALCULABLE = "NON_CALCULABLE"
PERIODE_OUVERTE = "PERIODE_OUVERTE"
PAS_DE_BILAN = "PAS_DE_BILAN"
RELEVE = "RELEVE"                    # stock du dernier jour = relevé daté de J
RELEVE_REPORTE = "RELEVE_REPORTE"    # 4.4 a : prorata d'une période mesurée fermée qui contient J
ESTIME_PROJETE = "ESTIME_PROJETE"    # 4.4 b : projection depuis un relevé antérieur à J

# --- Paramètres par défaut (§ 12 : valeurs appliquées en attendant) ---
FENETRE_AVANT_J, FENETRE_APRES_J = 15, 5
SEUIL_FIXE_L, SEUIL_PCT = 50.0, 5.0
ALERTE_PERIODE_OUVERTE_J = 45
SEUIL_COMMENTAIRE_REGUL_L = 50.0
TAUX_MIN_JOURS = 20


def _r(x: float | None, n: int = 3) -> float | None:
    return None if x is None else round(float(x), n)


def _fmt(x: float | None) -> str:
    if x is None:
        return "n.d."
    v = round(float(x), 1)
    s = f"{v:,.1f}".replace(",", " ").replace(".", ",")
    return (s[:-2] if s.endswith(",0") else s) + " L"


def _d(j: date) -> str:
    return j.strftime("%d/%m/%Y")


def dernier_jour(annee: int, mois: int) -> date:
    return date(annee, mois, calendar.monthrange(annee, mois)[1])


def mois_suivant(annee: int, mois: int) -> tuple[int, int]:
    return (annee + 1, 1) if mois == 12 else (annee, mois + 1)


def mois_precedent(annee: int, mois: int) -> tuple[int, int]:
    return (annee - 1, 12) if mois == 1 else (annee, mois - 1)


def jours(a: date, b: date) -> Iterable[date]:
    """Jours de ]a ; b]."""
    d = a + timedelta(days=1)
    while d <= b:
        yield d
        d += timedelta(days=1)


# =====================================================================================================================
# Données d'entrée
# =====================================================================================================================
@dataclass(frozen=True)
class Donnee:
    """Donnée ENOC candidate comme borne terrain : relevé de niveau, gardiennage ou ticket de refueling."""
    jour: date
    source: str
    stock_l: float | None = None          # relevé de niveau / gardiennage
    quantite_l: float | None = None       # ticket : quantité approuvée
    niveau_avant_l: float | None = None   # ticket : niveau avant (None = non saisi, jamais 0)
    niveau_apres_l: float | None = None   # ticket : niveau après
    ref: str = ""
    conversion_incertaine: bool = False   # relevé réel converti en litres avec réserve (cuve sans plaque, proposée)


@dataclass(frozen=True)
class Mouvement:
    """Flux daté au jour près. Les entrées (livraison, rajout) comptent toujours ; un retrait est une sortie de flux ;
    une perte (vol, vidange) ne compte que qualifiée (`qualifie_le` ≤ date de calcul)."""
    jour: date
    litres: float
    nature: str = LIVRAISON
    qualifie_le: date | None = None
    declaree_mois_precedent: bool = False   # transition S5 : livraison du 01/12 à CE déjà déclarée en novembre
    ref: str = ""

    @property
    def signe(self) -> float:
        if self.nature in ENTREES:
            return self.litres
        if self.nature == RETRAIT:
            return -self.litres
        return 0.0

    def qualifiee(self, au: date | None) -> bool:
        return self.nature in PERTES and self.qualifie_le is not None and (au is None or self.qualifie_le <= au)


@dataclass(frozen=True)
class Borne:
    """Borne terrain : relevé réel retenu, à sa date réelle."""
    jour: date
    stock_l: float
    source: str
    ref: str = ""
    conversion_incertaine: bool = False   # relevé réel, conversion cm → L incertaine (§ 15.3 : au mieux avec réserve)

    @property
    def libelle(self) -> str:
        return f"{_d(self.jour)}, {_fmt(self.stock_l)} ({LIBELLE_SOURCE.get(self.source, self.source)})"


@dataclass
class Contexte:
    """Données d'un site partagées par les deux chaînes."""
    mouvements: Sequence[Mouvement] = ()
    th: Mapping[date, float | None] | Callable[[date], float | None] | None = None
    cph_mois: Mapping[tuple[int, int], float] = field(default_factory=dict)   # cascade § 6, méthode 2
    capacite_l: float | None = None
    sans_cuve: bool = False
    seuil_fixe_l: float = SEUIL_FIXE_L
    seuil_pct: float = SEUIL_PCT

    def th_jour(self, j: date) -> float | None:
        if self.th is None:
            return None
        v = self.th(j) if callable(self.th) else self.th.get(j)
        return None if v is None else float(v)

    def th_periode(self, a: date, b: date) -> float | None:
        """Σ th(d) sur ]a ; b] ; None si un jour manque."""
        s = 0.0
        for j in jours(a, b):
            v = self.th_jour(j)
            if v is None:
                return None
            s += v
        return s

    def entrees(self, a: date, b: date, finance: bool = False) -> float:
        """Entrées nettes (livraisons + rajouts − retraits) sur ]a ; b]. `finance` : sans les livraisons déjà déclarées
        le mois précédent (transition § 4.7)."""
        return sum(m.signe for m in self.mouvements if a < m.jour <= b and not (finance and m.declaree_mois_precedent))

    def pertes(self, a: date, b: date, au: date | None) -> float:
        """Pertes qualifiées (au jour `au`) datées dans ]a ; b]."""
        return sum(m.litres for m in self.mouvements if a < m.jour <= b and m.qualifiee(au))


# =====================================================================================================================
# Chaîne terrain (§ 3)
# =====================================================================================================================
def valeur_borne(d: Donnee, capacite_l: float | None) -> tuple[float | None, str | None]:
    """Stock lu dans une donnée ENOC, ou (None, motif de refus). § 3.2 et garde-fous physiques (T9, T10)."""
    if d.source == REFUELING:
        if d.niveau_avant_l is None and d.niveau_apres_l is None:
            return None, "ticket sans niveau avant ni niveau après"
        if d.niveau_apres_l is not None:
            v = float(d.niveau_apres_l)
            if d.niveau_avant_l is None and d.quantite_l is not None and abs(v - float(d.quantite_l)) < 0.5:
                return None, "niveau après égal à la quantité livrée, niveau avant vide"
        elif d.quantite_l is None:
            return None, "niveau après vide et quantité approuvée absente"
        else:
            v = float(d.niveau_avant_l) + float(d.quantite_l)
    else:
        if d.stock_l is None:
            return None, "stock absent"
        v = float(d.stock_l)
    if v < 0:
        return None, f"stock négatif ({_fmt(v)})"
    if capacite_l and v > capacite_l:
        return None, f"stock {_fmt(v)} au-dessus de la capacité de la cuve ({_fmt(capacite_l)})"
    return v, None


def choisir_fin(donnees: Iterable[Donnee], apres: date, j: date, capacite_l: float | None,
                avant_j: int = FENETRE_AVANT_J, apres_j: int = FENETRE_APRES_J,
                ordre: Sequence[str] = ORDRE_SOURCES) -> tuple[Borne | None, list[dict]]:
    """Borne de fin du bilan mesuré (§ 3.1) : donnée datée de J, sinon la plus proche de J dans [J − 15 ; J + 5]
    (égalité : celle d'après J) ; le même jour : relevé ENOC, gardiennage, refueling. Seules les données postérieures
    au début (`apres`) comptent. Renvoie aussi les données refusées (alertes)."""
    rang = {s: i for i, s in enumerate(ordre)}
    lo, hi = max(j - timedelta(days=avant_j), apres + timedelta(days=1)), j + timedelta(days=apres_j)
    cands = sorted((d for d in donnees if lo <= d.jour <= hi),
                   key=lambda d: (abs((d.jour - j).days), 0 if d.jour >= j else 1, rang.get(d.source, 99), d.ref))
    refus = []
    for d in cands:
        v, motif = valeur_borne(d, capacite_l)
        if v is None:
            refus.append({"jour": d.jour, "source": d.source, "ref": d.ref, "motif": motif})
            continue
        return Borne(d.jour, v, d.source, d.ref, d.conversion_incertaine), refus
    return None, refus


def verdict(variation_retenue: float | None, theo: float | None, pertes_l: float, ctx: Contexte,
            debut: Borne, fin: Borne | None) -> dict:
    """§ 3.3 et § 15.3 : |écart| ≤ max(50 L ; 5 %) → certifié sans clic ; sinon à qualifier."""
    if fin is None:
        return {"statut": PERIODE_OUVERTE, "ecart_l": None, "seuil_l": None, "reserve": False}
    if variation_retenue is None or theo is None:
        return {"statut": NON_CALCULABLE, "ecart_l": None, "seuil_l": None, "reserve": False,
                "motif": "conso théorique absente sur une partie de la période"}
    ecart = variation_retenue - theo
    seuil = max(ctx.seuil_fixe_l, ctx.seuil_pct / 100 * abs(theo))
    reserve = debut.conversion_incertaine or fin.conversion_incertaine
    if abs(ecart) > seuil:
        st = A_QUALIFIER
    elif reserve:
        st = A_VALIDER_RESERVE     # § 15.3 : conversion incertaine → au mieux « certifié avec réserve », par le validateur
    else:
        st = CERTIFIE_ECART_QUALIFIE if pertes_l else CERTIFIE
    return {"statut": st, "ecart_l": _r(ecart), "seuil_l": _r(seuil), "reserve": reserve}


@dataclass
class Bilan:
    """Bilan mesuré de la chaîne terrain."""
    debut: Borne
    fin: Borne | None
    entrees_l: float
    pertes_l: float
    variation_brute_l: float | None
    variation_retenue_l: float | None
    theo_l: float | None
    verdict: dict
    refus: list = field(default_factory=list)
    mois: tuple[int, int] | None = None

    @property
    def ferme(self) -> bool:
        return self.fin is not None

    @property
    def statut(self) -> str:
        return self.verdict["statut"]

    @property
    def certifie(self) -> bool:
        return self.statut in (CERTIFIE, CERTIFIE_ECART_QUALIFIE)

    def couvre(self, j: date) -> bool:
        """La période mesurée fermée contient J : début < J ≤ fin."""
        return self.fin is not None and self.debut.jour < j <= self.fin.jour

    def part_conso(self, a: date, b: date, ctx: Contexte) -> float:
        """R5 : variation retenue × Σ th(]a ; b]) / Σ th(P) ; au nombre de jours si Σ th(P) = 0 ou absente."""
        assert self.fin is not None and self.variation_retenue_l is not None
        a, b = max(a, self.debut.jour), min(b, self.fin.jour)
        if b <= a:
            return 0.0
        tp = self.theo_l
        tab = ctx.th_periode(a, b) if tp else None
        if tp and tab is not None:
            return self.variation_retenue_l * tab / tp
        return self.variation_retenue_l * (b - a).days / (self.fin.jour - self.debut.jour).days

    def as_dict(self) -> dict:
        return {
            "debut": {"jour": self.debut.jour.isoformat(), "stock_l": _r(self.debut.stock_l), "source": self.debut.source},
            "fin": ({"jour": self.fin.jour.isoformat(), "stock_l": _r(self.fin.stock_l), "source": self.fin.source}
                    if self.fin else None),
            "entrees_l": _r(self.entrees_l), "pertes_qualifiees_l": _r(self.pertes_l),
            "variation_brute_l": _r(self.variation_brute_l), "variation_retenue_l": _r(self.variation_retenue_l),
            "conso_theorique_l": _r(self.theo_l), **self.verdict,
            "donnees_refusees": [{**x, "jour": x["jour"].isoformat()} for x in self.refus],
        }


def bilan_mesure(debut: Borne, fin: Borne | None, ctx: Contexte, au: date | None = None,
                 refus: list | None = None, mois: tuple[int, int] | None = None) -> Bilan:
    """§ 3.3 : variation = S(début) + entrées(]début ; fin]) − S(fin) ; retenue = variation − pertes qualifiées ;
    écart = retenue − Σ th(]début ; fin])."""
    if fin is None:
        return Bilan(debut, None, 0.0, 0.0, None, None, None, verdict(None, None, 0, ctx, debut, None), refus or [], mois)
    e = ctx.entrees(debut.jour, fin.jour)
    p = ctx.pertes(debut.jour, fin.jour, au)
    brute = debut.stock_l + e - fin.stock_l
    retenue = brute - p
    theo = ctx.th_periode(debut.jour, fin.jour)
    return Bilan(debut, fin, e, p, brute, retenue, theo, verdict(retenue, theo, p, ctx, debut, fin), refus or [], mois)


def premiere_donnee(donnees: Iterable[Donnee], apres: date, jusqu_au: date, capacite_l: float | None,
                    ordre: Sequence[str] = ORDRE_SOURCES) -> tuple[Borne | None, list[dict]]:
    """Première donnée valide après `apres` (fermeture d'une période ouverte, § 3.4 : « au prochain relevé »)."""
    rang = {s: i for i, s in enumerate(ordre)}
    refus = []
    for d in sorted((d for d in donnees if apres < d.jour <= jusqu_au), key=lambda d: (d.jour, rang.get(d.source, 99), d.ref)):
        v, motif = valeur_borne(d, capacite_l)
        if v is None:
            refus.append({"jour": d.jour, "source": d.source, "ref": d.ref, "motif": motif})
            continue
        return Borne(d.jour, v, d.source, d.ref, d.conversion_incertaine), refus
    return None, refus


def chaine_terrain(depart: Borne, donnees: Sequence[Donnee], ctx: Contexte, mois: Sequence[tuple[int, int]],
                   au: date | None = None, historique: Sequence[Bilan] = ()) -> list[Bilan]:
    """Bilans mesurés successifs. `historique` = bilans déjà fixés aux clôtures précédentes : leurs bornes ne changent
    plus (seuls leurs chiffres et verdicts sont recalculés, ex. un vol qualifié après coup) ; `mois` = mois à ajouter.

    * Chaînage obligatoire (§ 15.2 E3) : chaque bilan part de la borne de fin du précédent (même relevé, même date).
    * Fin d'un bilan : § 3.1 (J, puis la plus proche dans [J − 15 ; J + 5]). Les données entre deux bornes ne servent
      que de contrôle (T5).
    * Sans donnée dans la fenêtre, le bilan reste **ouvert** ; il se ferme à la première donnée valide postérieure au
      dernier jour du mois où il s'est ouvert, et toute la période est contrôlée d'un seul bloc (§ 3.4, T19, T28)."""
    if ctx.sans_cuve:
        return []
    bilans = [bilan_mesure(b.debut, b.fin, ctx, au, b.refus, b.mois) for b in historique]
    for (a, m) in mois:
        j = dernier_jour(a, m)
        hi = j + timedelta(days=FENETRE_APRES_J)
        while True:
            if bilans and not bilans[-1].ferme:
                o = bilans[-1]
                fin, refus = premiere_donnee(donnees, dernier_jour(*o.mois), hi, ctx.capacite_l)
                if fin is None:
                    o.refus = o.refus + refus
                    break
                bilans[-1] = bilan_mesure(o.debut, fin, ctx, au, o.refus + refus, (a, m))
                continue
            debut = bilans[-1].fin if bilans else depart
            if debut.jour >= j:
                break
            fin, refus = choisir_fin(donnees, debut.jour, j, ctx.capacite_l)
            bilans.append(bilan_mesure(debut, fin, ctx, au, refus, (a, m)))
            break
    return bilans


# =====================================================================================================================
# Conso estimée (§ 6) et confiance (§ 4.4)
# =====================================================================================================================
def conso_estimee(t: date, j: date, ctx: Contexte, bilans: Sequence[Bilan] = ()) -> dict:
    """Cascade § 6 sur ]t ; J] : 1 conso théorique Σ th(d) ; 2 CPH complète du mois × jours ÷ jours du mois ;
    3 taux du dernier bilan mesuré certifié (≥ 20 jours, conso ≥ 0) ; 4 non estimable."""
    n = (j - t).days
    if n <= 0:
        return {"methode": 0, "litres": 0.0, "jours": 0, "libelle": "aucun jour à projeter"}
    th = ctx.th_periode(t, j)
    if th is not None:
        return {"methode": 1, "litres": th, "jours": n, "taux_l_j": th / n, "libelle": "conso théorique (heures GE × CPH)"}
    s, ok = 0.0, True
    for d in jours(t, j):
        c = ctx.cph_mois.get((d.year, d.month))
        if c is None:
            ok = False
            break
        s += c / calendar.monthrange(d.year, d.month)[1]
    if ok:
        return {"methode": 2, "litres": s, "jours": n, "taux_l_j": s / n, "libelle": "CPH complète du mois au prorata des jours"}
    for b in reversed(bilans):
        if b.ferme and b.certifie and b.fin.jour <= t:
            nj = (b.fin.jour - b.debut.jour).days
            if nj >= TAUX_MIN_JOURS and (b.variation_retenue_l or 0) >= 0:
                taux = b.variation_retenue_l / nj
                return {"methode": 3, "litres": taux * n, "jours": n, "taux_l_j": taux,
                        "libelle": f"taux du dernier bilan certifié ({_d(b.debut.jour)} → {_d(b.fin.jour)})"}
            break
    return {"methode": 4, "litres": None, "jours": n, "libelle": "non estimable"}


def confiance(n_jours: int, methode: int | None = None) -> str:
    """§ 4.4 : ≤ 3 j haute ; 4–7 moyenne ; 8–15 faible (ou méthode 3 au-delà de 7 j) ; > 15 très faible + alerte."""
    n = abs(n_jours)
    if n > 15:
        return "TRES_FAIBLE"
    if n >= 8 or (methode == 3 and n > 7):
        return "FAIBLE"
    if n >= 4:
        return "MOYENNE"
    return "HAUTE"


# =====================================================================================================================
# Chaîne comptable (§ 4)
# =====================================================================================================================
def stock_dernier_jour(j: date, bilans: Sequence[Bilan], ctx: Contexte, au: date | None = None,
                       depart: Borne | None = None) -> dict:
    """SF_c au jour J (R4). a) une période mesurée fermée contient J : prorata (R5) ; b) le dernier relevé réel est
    avant J : projection (cascade § 6). Garde-fous physiques : alerte, jamais de correction silencieuse."""
    alertes: list[str] = []
    b = next((x for x in bilans if x.couvre(j) and x.variation_retenue_l is not None), None)
    if b is not None:
        e = ctx.entrees(b.debut.jour, j)
        p = ctx.pertes(b.debut.jour, j, au)
        part = b.part_conso(b.debut.jour, j, ctx)
        v = b.debut.stock_l + e - p - part
        n = (b.fin.jour - j).days
        st = RELEVE if n == 0 else RELEVE_REPORTE
        phrase = (f"{b.debut.libelle} + {_fmt(e)} d'entrées − {_fmt(p)} de pertes − {_fmt(part)} de conso (part du bilan "
                  f"{_d(b.debut.jour)} → {_d(b.fin.jour)} au prorata de la conso théorique) = {_fmt(v)} au {_d(j)}")
        if n == 0:
            phrase = f"Relevé du {_d(j)} : {_fmt(v)} ({LIBELLE_SOURCE.get(b.fin.source, b.fin.source)})"
        res = {"valeur_l": v, "statut": st, "jours": n, "confiance": confiance(n), "methode": None, "bilan": b,
               "phrase": phrase, "t": b.debut.jour}
    else:
        # dernière borne réelle ≤ J (fin d'un bilan fermé, ou début d'une période ouverte)
        bornes = [x.fin for x in bilans if x.fin is not None and x.fin.jour <= j]
        bornes += [x.debut for x in bilans if x.debut.jour <= j]
        if depart is not None and depart.jour <= j:
            bornes.append(depart)
        if not bornes:
            return {"valeur_l": None, "statut": NON_CALCULABLE, "jours": None, "confiance": None, "methode": None,
                    "bilan": None, "phrase": "aucun relevé réel au plus tard le " + _d(j), "alertes": [], "t": None}
        t = max(bornes, key=lambda x: x.jour)
        ce = conso_estimee(t.jour, j, ctx, bilans)
        e = ctx.entrees(t.jour, j)
        p = ctx.pertes(t.jour, j, au)
        n = (j - t.jour).days
        if ce["litres"] is None:
            return {"valeur_l": None, "statut": NON_CALCULABLE, "jours": -n, "confiance": None, "methode": 4,
                    "bilan": None, "phrase": f"{t.libelle} : conso non estimable jusqu'au {_d(j)}", "alertes": [], "t": t.jour}
        v = t.stock_l + e - p - ce["litres"]
        st = RELEVE if n == 0 else ESTIME_PROJETE
        conf = confiance(n, ce["methode"])
        phrase = (f"{t.libelle} + {_fmt(e)} d'entrées − {_fmt(p)} de pertes − {_fmt(ce['litres'])} de conso estimée "
                  f"({ce['libelle']}, {round(ce.get('taux_l_j', 0), 1):g} L/j × {n} j) = {_fmt(v)} au {_d(j)}")
        if conf == "TRES_FAIBLE":
            alertes.append(f"projection sur {n} jours : confiance très faible")
        res = {"valeur_l": v, "statut": st, "jours": -n, "confiance": conf, "methode": ce["methode"], "bilan": None,
               "phrase": phrase, "t": t.jour}
    v = res["valeur_l"]
    if v is not None and (v < 0 or (ctx.capacite_l and v > ctx.capacite_l)):
        alertes.append(f"stock {_fmt(v)} hors des bornes physiques [0 ; {_fmt(ctx.capacite_l)}]")
    res["alertes"] = alertes
    return res


def libelle_statut(sf: dict) -> str:
    n = sf.get("jours")
    return {RELEVE: "RELEVÉ", RELEVE_REPORTE: f"RELEVÉ REPORTÉ (+{n} j)", ESTIME_PROJETE: f"ESTIMÉ PROJETÉ ({n} j)",
            NON_CALCULABLE: "NON CALCULABLE", PAS_DE_BILAN: "PAS DE BILAN"}.get(sf["statut"], sf["statut"])


@dataclass
class Transition:
    """Démarrage S5 (§ 4.7) : relevé de la clôture de novembre (CE, CK) et stock figé envoyé à la Finance (CM)."""
    ce: date
    ck_l: float
    cm_l: float


def stock_recalcule(j: date, bilans: Sequence[Bilan], ctx: Contexte, au: date | None,
                    transition: Transition | None = None) -> dict | None:
    """SF*_c(J) (R6) : recalculé quand une période mesurée fermée couvre J, sinon None (pas encore de régularisation).
    Transition (§ 4.7) relevé CE après J : SF* = CK − livraisons non déclarées de ]J ; CE] + pertes + conso estimée
    de ]J ; CE] — les livraisons déjà déclarées en novembre restent dans le stock « vu de la Finance »."""
    if transition is not None and transition.ce >= j:
        e = ctx.entrees(j, transition.ce, finance=True)
        p = ctx.pertes(j, transition.ce, au)
        ce = conso_estimee(j, transition.ce, ctx, bilans)
        if ce["litres"] is None:
            return None
        v = transition.ck_l - e + p + ce["litres"]
        return {"valeur_l": v, "motif": (f"transition : relevé du {_d(transition.ce)} ({_fmt(transition.ck_l)}) ramené au "
                                         f"{_d(j)} avec {_fmt(ce['litres'])} de conso du {_d(j + timedelta(days=1))} au "
                                         f"{_d(transition.ce)}")}
    sf = stock_dernier_jour(j, bilans, ctx, au)
    if sf["statut"] not in (RELEVE, RELEVE_REPORTE):
        return None
    b = sf["bilan"]
    motif = "relevé réel au dernier jour" if sf["statut"] == RELEVE else (
        f"prorata du bilan {_d(b.debut.jour)} → {_d(b.fin.jour)}")
    if b is not None and b.statut == A_QUALIFIER:
        motif += " ; écart non qualifié réparti au prorata"
    return {"valeur_l": sf["valeur_l"], "motif": motif}


def passage(j0: date, j: date, bilans: Sequence[Bilan], ctx: Contexte, courante: float | None, regul: float, preg: float) -> dict:
    """§ 8.2 : d'où vient chaque litre déclaré. Part mesurée = Σ part_conso (R5) des bilans fermés sur ]J(N−1) ; J] ;
    le reste de la conso courante est estimé (projection jusqu'à J, moins la projection de N−1 reprise)."""
    parts = []
    for b in bilans:
        if b.ferme and b.variation_retenue_l is not None and b.debut.jour < j and b.fin.jour > j0:
            parts.append({"debut": b.debut.jour.isoformat(), "fin": b.fin.jour.isoformat(), "statut": b.statut,
                          "part_l": _r(b.part_conso(j0, j, ctx))})
    mesure = sum(x["part_l"] for x in parts)
    return {"bilans": parts, "mesure_l": _r(mesure), "estime_l": None if courante is None else _r(courante - mesure),
            "regularisation_l": _r(regul), "reclassement_l": _r(-preg),
            "conso_declaree_l": None if courante is None else _r(courante + regul - preg)}


def ligne_finance(annee: int, mois: int, sf_prec: float, bilans: Sequence[Bilan], ctx: Contexte, au: date,
                  gel_prec: date | None = None, base_regul_prec: float | None = None,
                  transition: Transition | None = None, depart: Borne | None = None) -> dict:
    """Ligne de l'export Finance du mois N (§ 8.1).

    conso déclarée = SF_c(N−1) + entrées civiles(N) − pertes civiles(N) − pertes régularisées − SF_c(N)   (R3)
                   = conso courante + régularisation clôture N−1 + reclassement des pertes régularisées
    régularisation clôture N−1 = base − SF*_c(N−1) (base = SF_c(N−1), ou le dernier SF* déjà régularisé)
    reclassement = − pertes datées d'un mois gelé et qualifiées après son gel (vol de T12 / T29)."""
    j = dernier_jour(annee, mois)
    j0 = dernier_jour(*mois_precedent(annee, mois))
    if ctx.sans_cuve:
        liv = ctx.entrees(j0, j, finance=True)
        return {"mois": f"{annee}-{mois:02d}", "stock_debut_l": 0.0, "livraisons_l": 0.0, "rajouts_retraits_l": 0.0,
                "pertes_l": 0.0, "pertes_regularisees_l": 0.0, "pertes_sites_solaires_l": _r(liv),
                "conso_courante_l": 0.0, "regularisation_cloture_l": 0.0, "reclassement_l": 0.0,
                "conso_declaree_l": 0.0, "stock_fin_l": 0.0, "statut_stock": PAS_DE_BILAN, "libelle_statut": "PAS DE BILAN",
                "confiance": None, "phrase": "site sans cuve : livraisons en « pertes sites pur solaire »",
                "bouclage_l": 0.0, "alertes": [], "verdicts": [], "commentaire_obligatoire": False}
    livr = sum(m.litres for m in ctx.mouvements
               if j0 < m.jour <= j and m.nature == LIVRAISON and not m.declaree_mois_precedent)
    rr = sum(m.signe for m in ctx.mouvements if j0 < m.jour <= j and m.nature in (RAJOUT, RETRAIT))
    pertes = ctx.pertes(j0, j, au)
    preg = sum(m.litres for m in ctx.mouvements
               if m.jour <= j0 and m.qualifiee(au) and gel_prec is not None and m.qualifie_le > gel_prec)
    sf = stock_dernier_jour(j, bilans, ctx, au, depart)
    sfv = sf["valeur_l"]
    star = stock_recalcule(j0, bilans, ctx, au, transition)
    base = sf_prec if base_regul_prec is None else base_regul_prec
    regul = (base - star["valeur_l"]) if star is not None else 0.0
    declaree = None if sfv is None else sf_prec + livr + rr - pertes - preg - sfv
    courante = None if declaree is None else declaree - regul + preg
    verdicts = [{"debut": b.debut.jour.isoformat(), "fin": b.fin.jour.isoformat() if b.fin else None, "statut": b.statut}
                for b in bilans if b.debut.jour <= j and (b.fin is None or b.fin.jour > j0)]
    bouclage = None if declaree is None else sf_prec + livr + rr - pertes - preg - declaree - sfv
    return {
        "mois": f"{annee}-{mois:02d}", "stock_debut_l": _r(sf_prec), "livraisons_l": _r(livr), "rajouts_retraits_l": _r(rr),
        "pertes_l": _r(pertes), "pertes_regularisees_l": _r(preg), "pertes_sites_solaires_l": 0.0,
        "conso_courante_l": _r(courante), "regularisation_cloture_l": _r(regul), "reclassement_l": _r(-preg),
        "motif_regularisation": star["motif"] if star is not None and abs(regul) > 1e-9 else None,
        "stock_recalcule_prec_l": _r(star["valeur_l"]) if star is not None else None,
        "conso_declaree_l": _r(declaree), "stock_fin_l": _r(sfv), "statut_stock": sf["statut"],
        "libelle_statut": libelle_statut(sf), "jours_report": sf["jours"], "confiance": sf["confiance"],
        "methode_estimation": sf["methode"], "phrase": sf["phrase"], "alertes": sf["alertes"],
        "bouclage_l": _r(bouclage), "verdicts": verdicts, "passage": passage(j0, j, bilans, ctx, courante, regul, preg),
        "commentaire_obligatoire": abs(regul) > SEUIL_COMMENTAIRE_REGUL_L or preg > SEUIL_COMMENTAIRE_REGUL_L,
    }


def vue_certification(annee: int, mois: int, bilans: Sequence[Bilan], ligne: dict, au: date | None = None) -> dict:
    """§ 3.4 : un site en période ouverte affiche l'estimation de l'export Finance (même calcul, jamais un second),
    marquée « non certifiable » ; elle n'entre ni dans le verdict ni dans le départ du bilan suivant."""
    j = dernier_jour(annee, mois)
    ouvert = next((b for b in bilans if not b.ferme and b.debut.jour <= j), None)
    if ouvert is None:
        return {"statut": None}
    n = (j - ouvert.debut.jour).days
    age = ((au or j) - ouvert.debut.jour).days
    return {"statut": PERIODE_OUVERTE, "libelle": f"PÉRIODE OUVERTE ({n} j)", "jours": n,
            "dernier_releve": ouvert.debut.libelle,
            "stock_estime_l": ligne["stock_fin_l"], "conso_estimee_l": ligne["conso_courante_l"],
            "statut_estimation": ligne["libelle_statut"], "confiance": ligne["confiance"], "phrase": ligne["phrase"],
            "certifiable": False, "alerte": age > ALERTE_PERIODE_OUVERTE_J,
            "date_alerte": (ouvert.debut.jour + timedelta(days=ALERTE_PERIODE_OUVERTE_J)).isoformat()}


# =====================================================================================================================
# Contrôles bloquants avant l'envoi Finance (§ 8.3)
# =====================================================================================================================
def controles(lignes: Sequence[dict], sf_demarrage: float, sf_figes: Mapping[str, float] | None = None,
              tolerance_l: float = 0.5) -> dict:
    """1 ligne : bouclage à 0 L ; 2 continuité : stock au 1er = SF_c(N−1) figé ; 3 cumul depuis le démarrage."""
    erreurs = []
    for x in lignes:
        if x["bouclage_l"] is None or abs(x["bouclage_l"]) > tolerance_l:
            erreurs.append(f"{x['mois']} : bouclage de ligne {x['bouclage_l']} L")
    prec = sf_demarrage
    for x in lignes:
        attendu = (sf_figes or {}).get(x["mois"], prec)
        if abs(x["stock_debut_l"] - attendu) > tolerance_l:
            erreurs.append(f"{x['mois']} : stock au 1er {x['stock_debut_l']} ≠ SF_c figé {attendu}")
        prec = x["stock_fin_l"] if x["stock_fin_l"] is not None else prec
    decl = sum(x["conso_declaree_l"] or 0 for x in lignes)
    attendu = (sf_demarrage + sum(x["livraisons_l"] + x["rajouts_retraits_l"] - x["pertes_l"] - x["pertes_regularisees_l"]
                                  for x in lignes) - (lignes[-1]["stock_fin_l"] or 0)) if lignes else 0.0
    if abs(decl - attendu) > tolerance_l:
        erreurs.append(f"cumul : Σ conso déclarée {decl:.1f} ≠ {attendu:.1f}")
    return {"ok": not erreurs, "erreurs": erreurs, "cumul_declare_l": _r(decl), "cumul_attendu_l": _r(attendu)}


# =====================================================================================================================
# Enchaînement de clôtures successives (sert aux tests de bout en bout et, plus tard, au calcul mensuel)
# =====================================================================================================================
def cloturer(depart: Borne, sf_demarrage: float, donnees: Sequence[Donnee], ctx: Contexte,
             clotures: Sequence[tuple[int, int, date]], transition: Transition | None = None,
             donnees_au: Callable[[date], Sequence[Donnee]] | None = None) -> list[dict]:
    """Clôtures successives : (année, mois, date du gel). Chaque mois est calculé avec les données connues à son gel
    (`donnees_au(gel)` si fourni, sinon toutes les données datées ≤ gel) ; SF_c(N) est figé et devient le stock au 1er
    de N+1 ; la régularisation de N−1 se calcule avec les données du gel de N."""
    out = []
    sf_prec, gel_prec, base = sf_demarrage, None, None
    bilans: list[Bilan] = []
    for i, (a, m, gel) in enumerate(clotures):
        dn = donnees_au(gel) if donnees_au else [d for d in donnees if d.jour <= gel]
        bilans = chaine_terrain(depart, dn, ctx, [(a, m)], au=gel, historique=bilans)
        ligne = ligne_finance(a, m, sf_prec, bilans, ctx, gel, gel_prec, base, transition if i == 0 else None, depart)
        ligne["bilans"] = bilans
        ligne["certification"] = vue_certification(a, m, bilans, ligne, gel)
        out.append(ligne)
        base = None
        sf_prec, gel_prec = ligne["stock_fin_l"], gel
    return out

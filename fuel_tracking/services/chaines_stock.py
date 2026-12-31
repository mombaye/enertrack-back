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
from typing import Callable, Iterable, Mapping, NamedTuple, Sequence

# --- Sources admises pour une borne terrain (§ 2) et ordre le même jour (§ 3.1, point ouvert 4) ---
RELEVE_ENOC, GARDIENNAGE, REFUELING = "RELEVE_ENOC", "GARDIENNAGE", "REFUELING"
ORDRE_SOURCES = (RELEVE_ENOC, GARDIENNAGE, REFUELING)
LIBELLE_SOURCE = {RELEVE_ENOC: "Relevé ENOC", GARDIENNAGE: "Gardiennage", REFUELING: "Ticket refueling",
                  "CLOTURE_NOV": "Clôture de novembre (CK)", "CLOTURE_FIGEE": "stock figé de la clôture précédente",
                  "CLOTURE_CM": "stock de la clôture (CM), à la date du relevé"}
CLOTURE_FIGEE, CLOTURE_CM = "CLOTURE_FIGEE", "CLOTURE_CM"   # C1 : bases de projection de la chaîne comptable



def ordre_sources() -> tuple[str, ...]:
    """E7 : ordre des sources le même jour, réglable (FUEL_ORDRE_SOURCES, codes séparés par des virgules). Un code inconnu est
    ignoré ; une source oubliée reste admise, après les autres. Sans réglage : ORDRE_SOURCES."""
    try:
        from django.conf import settings

        voulu = getattr(settings, "FUEL_ORDRE_SOURCES", None) or ()
    except Exception:  # noqa: BLE001 — moteur utilisé hors Django
        voulu = ()
    if isinstance(voulu, str):
        voulu = voulu.split(",")
    choix = list(dict.fromkeys(x.strip().upper() for x in voulu if x.strip().upper() in ORDRE_SOURCES))
    return tuple(choix + [x for x in ORDRE_SOURCES if x not in choix])


# --- Mouvements ---
LIVRAISON, RAJOUT, RETRAIT, VOL, VIDANGE = "LIVRAISON", "RAJOUT", "RETRAIT", "VOL", "VIDANGE"
ECART_INVENTAIRE = "ECART_INVENTAIRE"   # P1-8 : stock qui n'existait que dans les comptes ; ni conso ni perte
ENTREES = (LIVRAISON, RAJOUT)
PERTES = (VOL, VIDANGE)

# --- Statuts ---
CERTIFIE = "CERTIFIE"
CERTIFIE_ECART_QUALIFIE = "CERTIFIE_ECART_QUALIFIE"
A_QUALIFIER = "A_QUALIFIER"
A_VALIDER_RESERVE = "A_VALIDER_RESERVE"
NON_CALCULABLE = "NON_CALCULABLE"
NON_CERTIFIABLE = "NON_CERTIFIABLE"  # P1-10 : une borne ou une livraison est estimée / non confirmée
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
TICKET_TOLERANCE_L, TICKET_TOLERANCE_PCT = 10.0, 5.0   # P1-4 : |après − (avant + quantité)|
TICKET_VALIDE_AGE_MAX_J = 15                           # P1-5 : ticket validé non clôturé, âge maximal au gel
EPS_L = 0.05                                           # en dessous, un écart négatif est un arrondi
CK_AGE_ALERTE_J = 15                                   # P1-12 : relevé de départ de plus de 15 jours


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
    avant_zero: bool = False              # ticket : « 0 L » saisi sans hauteur en cm (traité comme non saisi, E7)
    estimee: bool = False                 # relevé « Estimation Energy Desk » (P1-10)
    confirmee: bool = True                # False : ticket validé, livraison non confirmée (P1-5)
    cloturee: bool = False                # avec confirmee=False : ticket clôturé dans ENOC, mais sans quantité réalisée


# D10 (version 6) : « non confirmée » est réservé aux tickets qui ne sont pas clôturés dans ENOC
NON_CONFIRMEE, SANS_QUANTITE = "livraison non confirmée", "clôturée sans quantité réalisée"


@dataclass(frozen=True)
class Mouvement:
    """Flux daté au jour près. Les entrées (livraison, rajout) comptent toujours ; un retrait est une sortie de flux ;
    une perte (vol, vidange) ne compte que qualifiée (`qualifie_le` ≤ date de calcul)."""
    jour: date
    litres: float
    nature: str = LIVRAISON
    qualifie_le: date | None = None
    declaree_mois_precedent: bool = False   # transition S5 : livraison du 01/12 à CE déjà déclarée en novembre
    ref: str = ""                           # n° de demande ENOC
    confirmee: bool = True                  # False : quantité approuvée, livraison non confirmée (P1-5)
    statut_enoc: str = ""

    @property
    def reserve(self) -> str | None:
        """Pourquoi la quantité n'est pas sûre ; None : quantité réalisée."""
        return None if self.confirmee else SANS_QUANTITE if self.statut_enoc == "TERMINEE" else NON_CONFIRMEE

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
    estimee: bool = False                 # valeur estimée (« Estimation Energy Desk », CK à fiabiliser) : jamais certifiable
    confirmee: bool = True                # False : ticket validé non clôturé
    cloturee: bool = False                # avec confirmee=False : ticket clôturé dans ENOC, mais sans quantité réalisée

    @property
    def motif_non_certifiable(self) -> str | None:
        if not self.confirmee:
            return SANS_QUANTITE if self.cloturee else NON_CONFIRMEE
        return "borne estimée" if self.estimee else None

    @property
    def libelle(self) -> str:
        return f"{_d(self.jour)}, {_fmt(self.stock_l)} ({LIBELLE_SOURCE.get(self.source, self.source)})"


TH_JOURS_MIN = 5      # jours connus qu'il faut pour compléter les autres (même minimum que la CPH du mois)
TH_ATTENTE = "heures de marche pas encore reçues de Snowflake"
TH_CONTREDIT = "heures de marche contradictoires certains jours (une source lit 0 h, une autre voit le GE tourner)"
TH_DOUTE = "heures de marche écartées certains jours (source présente moins de la moitié du temps, ou valeur impossible)"
TH_ENVOYE = "mois envoyé avec des jours sans heures de marche"
TH_SANS_CPH = "jours de marche sans CPH calculable"
TH_PEU, TH_ZERO = "trop de jours sans heures de marche", "0 L calculé alors que le site a été ravitaillé"
MARCHE_MIN_H = 1.0      # en dessous, le GE est dit à l'arrêt (même seuil que l'écran : TM_MARCHE_MIN_H)
TH_NON_FIABLE = "temps de marche non fiable : moins de 1 h lue alors que la cuve a baissé"
MOTIF_HCPH = "conso théorique : heures de marche retenues × CPH, comme dans Suivi Conso Fuel"


class ThBilan(NamedTuple):
    """Conso théorique d'un bilan. `manque` : jours sans théorique ; `valeurs` : litres donnés à chacun ; `cause` : pourquoi il n'y a pas de
    théorique malgré tout ; `hcph` : heures retenues × CPH de l'écran, faute de calcul jour par jour."""
    litres: float | None
    manque: tuple[date, ...] = ()
    valeurs: Mapping[date, float] = {}
    cause: str = ""
    hcph: bool = False
    heures: float | None = None


class HeuresCph(NamedTuple):
    """Heures de marche retenues × CPH sur toute la période d'un bilan (C8), ou la cause de son absence (vide : celle du calcul par jour)."""
    litres: float | None
    cause: str = ""
    heures: float | None = None


def seuil_litres(theo: float | None, regle: dict | None = None) -> float:
    """Seuil de certification d'un écart. `regle` = {"fixe_l", "pct", "additif"} (`regle_certification.resume`) ; sans elle, max(50 L ; 5 %).
    Forme additive « 50 L + 10 % » : prête, appliquée seulement si une version de la règle le demande."""
    r = regle or {}
    fixe, part = r.get("fixe_l", SEUIL_FIXE_L), r.get("pct", SEUIL_PCT) / 100 * abs(float(theo or 0))
    return fixe + part if r.get("additif") else max(fixe, part)


@dataclass
class Contexte:
    """Données d'un site partagées par les deux chaînes."""
    mouvements: Sequence[Mouvement] = ()
    th: Mapping[date, float | None] | Callable[[date], float | None] | None = None
    cph_mois: Mapping[tuple[int, int], float] = field(default_factory=dict)   # cascade § 6, méthode 2
    th_lu: Mapping[date, float | None] | None = None      # `th`, jours manquants relus sur la période de chaque bilan (`th_par_bilan`)
    attendus: frozenset[date] = frozenset()       # jours que Snowflake n'a pas encore envoyés pour le parc (`jours_attendus`)
    hcph: Mapping[tuple[date, date], HeuresCph] = field(default_factory=dict)    # {(début, fin) d'un bilan: heures retenues × CPH}
    demandes: set[tuple[date, date]] = field(default_factory=set)      # bilans sans calcul jour par jour, dont `hcph` n'a pas encore été lu
    taux_prec: tuple[float, str] | None = None    # C6 : conso du mois précédent en L/j, et son libellé
    capacite_l: float | None = None
    sans_cuve: bool = False
    regle: Callable[[tuple[int, int]], dict] | None = None      # D11 : (année, mois) → règle de certification en vigueur le 1er du mois

    def seuil(self, theo: float, mois: tuple[int, int]) -> float:
        from fuel_tracking.services.regle_certification import resume

        return seuil_litres(theo, resume(self.regle(mois)) if self.regle else None)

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

    def th_lu_jour(self, j: date) -> float | None:
        return self.th_jour(j) if self.th_lu is None else self.th_lu.get(j)

    def th_bilan(self, a: date, b: date, au: date | None = None) -> ThBilan:
        """Conso théorique d'un bilan mesuré : Σ th(d) sur ]a ; b]. § 2, th(d) : « si ces données manquent, on applique la cascade du § 6 ».
        Seul un jour qui manque encore après relecture sur la période du bilan (`th_lu`) est complété, avec les seules données du bilan :
        1. heures de marche connues, sans litres : ces heures × CPH moyen des jours de marche connus du bilan ;
        2. aucune heure, d'aucune source : moyenne des autres jours, si la moitié du bilan au moins est connue.
        Un compteur terrain discontinu encadre le jour complété : au moins les heures lues, au plus ces heures et le temps non couvert (`bornes`).
        Un jour pas encore reçu (`attendus`), une source écartée (`douteux`) ou des sources qui se contredisent dans le bilan (`contredits`) ne se
        devinent pas : None, avec la cause.
        Pas assez de jours calculables (site hors du moteur jour par jour, sans abaque) : heures retenues × CPH de l'écran (`_par_hcph`).
        0 L sur un site ravitaillé est une donnée manquante et non une conso nulle (C6)."""
        vals = {j: self.th_lu_jour(j) for j in jours(a, b)}
        manque = tuple(j for j, v in vals.items() if v is None)
        connus = {j: v for j, v in vals.items() if v is not None}
        if not manque:
            return ThBilan(sum(connus.values()))
        if (au is not None and manque[-1] >= au) or any(j in self.attendus for j in manque):
            return ThBilan(None, manque, cause=TH_ATTENTE)
        th = self.th if self.th_lu is None else self.th_lu
        heures, vues = getattr(th, "heures", {}), getattr(th, "vues", {})
        if any(j in getattr(th, "contredits", ()) for j in vals):
            return ThBilan(None, manque, cause=TH_CONTREDIT)
        if any(j in getattr(th, "douteux", ()) for j in manque):
            return ThBilan(None, manque, cause=TH_DOUTE)
        if any(vues.get(j, 0) > 0 and not heures.get(j) for j in manque):       # site hors inventaire des GE
            return self._par_hcph(a, b, manque, TH_SANS_CPH)
        marche = [j for j in manque if heures.get(j, 0) > 0]
        refs = [j for j, v in connus.items() if v > 0 and heures.get(j, 0) > 0]
        if marche and len(refs) < min(TH_JOURS_MIN, len(marche)):
            return self._par_hcph(a, b, manque, TH_SANS_CPH)
        cph = sum(connus[j] for j in refs) / sum(heures[j] for j in refs) if refs else 0.0
        plus = {j: heures[j] * cph for j in marche}
        reste = [j for j in manque if j not in plus]
        if reste:
            base = {**connus, **plus}
            if len(base) < TH_JOURS_MIN or 2 * len(base) < len(vals):
                return self._par_hcph(a, b, manque, TH_PEU)
            moyenne = sum(base.values()) / len(base)
            par_mois: dict[tuple[int, int], float] = {}
            for j, v in base.items():
                par_mois[(j.year, j.month)] = par_mois.get((j.year, j.month), 0.0) + v
            if self.recu(a, b) > 0 and (moyenne <= 0 or any(par_mois.get((j.year, j.month), 1.0) <= 0 for j in reste)):
                return ThBilan(None, manque, cause=TH_ZERO)
            bornes = getattr(th, "bornes", {})
            if not cph and any(bornes.get(j, (0, 0))[0] > 0 for j in reste):
                return self._par_hcph(a, b, manque, TH_SANS_CPH)
            for j in reste:
                bas, haut = bornes.get(j, (0.0, 24.0))
                plus[j] = min(max(moyenne, bas * cph), haut * cph) if j in bornes else moyenne
        return ThBilan(sum(connus.values()) + sum(plus.values()), manque, plus)

    def _par_hcph(self, a: date, b: date, manque: tuple[date, ...], cause: str) -> ThBilan:
        """C8 (version 5 du 29/12/2026) : « une seule conso théorique par site et par période : heures retenues × CPH, identique dans la fiche,
        le tableau et la chaîne terrain ». Prise quand le calcul jour par jour est impossible, et seulement dans ce cas ; répartie également
        sur les jours du bilan. Constat du 29/12 en production : 582 sites sans abaque n'étaient pas certifiables, même avec un relevé."""
        x = self.hcph.get((a, b))
        if x is None:
            self.demandes.add((a, b))
            return ThBilan(None, manque, cause=cause)
        if x.litres is None:
            return ThBilan(None, manque, cause=x.cause or cause)
        if x.litres <= 0 and self.recu(a, b) > 0:
            return ThBilan(None, manque, cause=TH_ZERO)
        return ThBilan(x.litres, manque, {j: x.litres / (b - a).days for j in jours(a, b)}, hcph=True, heures=x.heures)

    def entrees(self, a: date, b: date, finance: bool = False) -> float:
        """Entrées nettes (livraisons + rajouts − retraits) sur ]a ; b]. `finance` : sans les livraisons déjà déclarées
        le mois précédent (transition § 4.7)."""
        return sum(m.signe for m in self.mouvements if a < m.jour <= b and not (finance and m.declaree_mois_precedent))

    def recu(self, a: date, b: date) -> float:
        """Carburant reçu (livraisons et ponctions entrantes) sur ]a ; b], hors livraisons déjà déclarées le mois précédent."""
        return sum(m.litres for m in self.mouvements if a < m.jour <= b and m.nature in ENTREES and not m.declaree_mois_precedent)

    def pertes(self, a: date, b: date, au: date | None) -> float:
        """Pertes qualifiées (au jour `au`) datées dans ]a ; b]."""
        return sum(m.litres for m in self.mouvements if a < m.jour <= b and m.qualifiee(au))


# =====================================================================================================================
# Chaîne terrain (§ 3)
# =====================================================================================================================
def valeur_borne(d: Donnee, capacite_l: float | None) -> tuple[float | None, str | None]:
    """Stock lu dans une donnée ENOC, ou (None, motif de refus). § 3.2, garde-fous physiques (T9, T10) et P1-4 (T31, T32).

    Un ticket refusé ne sert pas de borne ; sa quantité reste une entrée (les flux sont lus à part)."""
    if d.source == REFUELING:
        av, q, ap = d.niveau_avant_l, d.quantite_l, d.niveau_apres_l
        saisi = 0.0 if av is None and d.avant_zero else av    # 0 L sans cm : non saisi, mais il sert au contrôle
        if av is None and ap is None:
            return None, "ticket sans niveau avant ni niveau après"
        if ap is not None:
            v = float(ap)
            if q is not None and saisi is not None and saisi > 0 and abs(saisi - q) < 0.5 and abs(v - q) < 0.5:
                return None, "valeurs identiques (niveau avant = quantité = niveau après)"
            if av is None and q is not None and abs(v - float(q)) < 0.5:
                return None, "niveau après égal à la quantité livrée, niveau avant vide"
            if v < 0 or (saisi is not None and saisi < 0):
                return None, f"niveau négatif ({_fmt(min(v, saisi if saisi is not None else v))})"
            if capacite_l and v > capacite_l:
                return None, f"stock {_fmt(v)} au-dessus de la capacité de la cuve ({_fmt(capacite_l)})"
            if q is not None and saisi is not None:
                ecart = v - (float(saisi) + float(q))
                if abs(ecart) > max(TICKET_TOLERANCE_L, TICKET_TOLERANCE_PCT / 100 * abs(float(q))) + 1e-9:
                    return None, f"niveau après incohérent (écart {_fmt(ecart).replace('-', '−')})"
        elif q is None:
            return None, "niveau après vide et quantité absente"
        elif av < 0:
            return None, f"niveau négatif ({_fmt(av)})"
        else:
            v = float(av) + float(q)
    else:
        if d.stock_l is None:
            return None, "stock absent"
        v = float(d.stock_l)
    if v < 0:
        return None, f"stock négatif ({_fmt(v)})"
    if capacite_l and v > capacite_l:
        return None, f"stock {_fmt(v)} au-dessus de la capacité de la cuve ({_fmt(capacite_l)})"
    return v, None


def borne_de(d: Donnee, v: float) -> Borne:
    return Borne(d.jour, v, d.source, d.ref, d.conversion_incertaine, d.estimee, d.confirmee, d.cloturee)


@dataclass(frozen=True)
class Ticket:
    """Demande de refueling ENOC telle que saisie. `statut` : TERMINEE, VALIDEE ou AUTRE (en attente, rejetée…).
    `type` : LIVRAISON (camion, Carte Total, GE mobile…), RAJOUT (ponction ajout) ou RETRAIT (ponction retrait)."""
    ref: str
    type: str = LIVRAISON
    statut: str = "TERMINEE"
    realise_le: date | None = None
    valide_le: date | None = None
    demande_le: date | None = None
    approuve_l: float | None = None
    realise_l: float | None = None
    avant_l: float | None = None
    avant_zero: bool = False
    apres_l: float | None = None


def lire_ticket(t: Ticket, gel: date, age_max_j: int = TICKET_VALIDE_AGE_MAX_J) -> tuple[Mouvement | None, Donnee | None, str | None]:
    """(flux, borne candidate, motif si le ticket n'est pas compté) — P1-5, P1-13.

    * terminé : quantité réalisée, à la date de réalisation (jamais la date de validation si la réalisation est connue) ;
    * validé, non clôturé : quantité approuvée si la validation a `age_max_j` jours au plus à la date de gel, et le tout est
      marqué « livraison non confirmée » ; au-delà, le ticket n'est pas compté (onglet Contrôle) ;
    * autre statut : jamais compté."""
    if t.statut not in ("TERMINEE", "VALIDEE"):
        return None, None, "demande ni validée ni terminée"
    if t.statut == "TERMINEE":
        q, confirmee = (t.realise_l, True) if t.realise_l is not None else (t.approuve_l, False)
        j = t.realise_le or t.valide_le or t.demande_le
    else:
        q, confirmee = t.approuve_l, False
        base = t.valide_le or t.demande_le
        j = t.realise_le or base
        if base is not None and (gel - base).days > age_max_j:
            return None, None, f"validé depuis {(gel - base).days} jours sans clôture (plus de {age_max_j} jours) : non compté"
    if j is None:
        return None, None, "aucune date de réalisation ni de validation"
    nature = RETRAIT if t.type == RETRAIT or (q is not None and q < 0) else t.type
    q = None if q is None else abs(float(q))
    mv = None if not q else Mouvement(j, q, nature, ref=t.ref, confirmee=confirmee, statut_enoc=t.statut)
    do = Donnee(j, REFUELING, quantite_l=None if q is None else (-q if nature == RETRAIT else q), niveau_avant_l=t.avant_l,
                niveau_apres_l=t.apres_l, ref=t.ref, avant_zero=t.avant_zero, confirmee=confirmee,
                cloturee=not confirmee and t.statut == "TERMINEE")
    return mv, do, None if mv is not None else "quantité absente"


def choisir_fin(donnees: Iterable[Donnee], apres: date, j: date, capacite_l: float | None,
                avant_j: int = FENETRE_AVANT_J, apres_j: int = FENETRE_APRES_J,
                ordre: Sequence[str] | None = None) -> tuple[Borne | None, list[dict]]:
    """Borne de fin du bilan mesuré (§ 3.1) : donnée datée de J, sinon la plus proche de J dans [J − 15 ; J + 5]
    (égalité : celle d'après J) ; le même jour : `ordre_sources()` (relevé ENOC, gardiennage, refueling). Seules les données
    postérieures au début (`apres`) comptent. Renvoie aussi les données refusées (alertes)."""
    rang = {s: i for i, s in enumerate(ordre or ordre_sources())}
    lo, hi = max(j - timedelta(days=avant_j), apres + timedelta(days=1)), j + timedelta(days=apres_j)
    cands = sorted((d for d in donnees if lo <= d.jour <= hi),
                   key=lambda d: (abs((d.jour - j).days), 0 if d.jour >= j else 1, rang.get(d.source, 99), d.ref))
    refus = []
    for d in cands:
        v, motif = valeur_borne(d, capacite_l)
        if v is None:
            refus.append({"jour": d.jour, "source": d.source, "ref": d.ref, "motif": motif})
            continue
        return borne_de(d, v), refus
    return None, refus


def verdict(variation_retenue: float | None, theo: float | None, pertes_l: float, ctx: Contexte,
            debut: Borne, fin: Borne | None, flux_non_confirme: str = "", mois: tuple[int, int] | None = None) -> dict:
    """§ 3.3 et § 15.3 : |écart| ≤ max(50 L ; 5 %), seuil de la règle du mois → certifié sans clic ; sinon à qualifier. Borne estimée ou livraison
    non confirmée : jamais certifiable (P1-5, P1-10), l'écart reste affiché."""
    if fin is None:
        return {"statut": PERIODE_OUVERTE, "ecart_l": None, "seuil_l": None, "reserve": False}
    if variation_retenue is None or theo is None:
        return {"statut": NON_CALCULABLE, "ecart_l": None, "seuil_l": None, "reserve": False,
                "motif": "conso théorique absente sur une partie de la période"}
    ecart = variation_retenue - theo
    seuil = ctx.seuil(theo, mois or (fin.jour.year, fin.jour.month))
    reserve = debut.conversion_incertaine or fin.conversion_incertaine
    motif = debut.motif_non_certifiable or fin.motif_non_certifiable or (flux_non_confirme or None)
    if motif:
        return {"statut": NON_CERTIFIABLE, "ecart_l": _r(ecart), "seuil_l": _r(seuil), "reserve": reserve, "motif": motif}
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
    th: ThBilan | None = None          # jours complétés de la conso théorique
    fige: bool = False                 # bilan d'un mois envoyé, et sa conso théorique enregistrée à l'envoi
    theo_fige: float | None = None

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
        plus = self.th.valeurs if self.th else {}

        def somme(x: date, y: date) -> float | None:
            vals = [plus.get(j, ctx.th_lu_jour(j)) for j in jours(x, y)]
            return None if None in vals else sum(vals)
        tp = self.theo_l and (somme(self.debut.jour, self.fin.jour) if plus else self.theo_l)
        tab = somme(a, b) if tp else None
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
                 refus: list | None = None, mois: tuple[int, int] | None = None, fige: bool = False,
                 theo_fige: float | None = None) -> Bilan:
    """§ 3.3 : variation = S(début) + entrées(]début ; fin]) − S(fin) ; retenue = variation − pertes qualifiées ;
    écart = retenue − Σ th(]début ; fin]), jours sans heures ou sans CPH complétés (§ 2 et § 6, `th_bilan`).
    `fige` : mois déjà envoyé. S'il manque des jours, sa théorique reste celle de l'envoi (`theo_fige`, même absente) : le verdict ne bouge que
    si tous les jours sont réellement connus."""
    if fin is None:
        return Bilan(debut, None, 0.0, 0.0, None, None, None, verdict(None, None, 0, ctx, debut, None), refus or [], mois)
    e = ctx.entrees(debut.jour, fin.jour)
    p = ctx.pertes(debut.jour, fin.jour, au)
    brute = debut.stock_l + e - fin.stock_l
    retenue = brute - p
    th = ctx.th_bilan(debut.jour, fin.jour, au)
    # C9.2 : GE dit à l'arrêt (DBL_0069 : 0,1 h), mais la cuve s'est vidée. Vrai aussi quand chaque jour est lu à 0 h (KLD_2035, ZIG_1292,
    # 31/12/2026) : ces deux sites étaient « À qualifier » contre une théorique de 0 L que l'écran refusait déjà.
    if th.litres is not None and retenue > SEUIL_FIXE_L and (th.litres <= 0 or (th.hcph and th.heures is not None and th.heures < MARCHE_MIN_H)):
        th = ThBilan(None, th.manque or tuple(jours(debut.jour, fin.jour)), cause=TH_NON_FIABLE)
    if th.manque and fige:
        th = ThBilan(None, th.manque, cause=TH_ENVOYE) if theo_fige is None else th._replace(litres=theo_fige, cause="")
    nc = motif_flux(m for m in ctx.mouvements if debut.jour < m.jour <= fin.jour)
    v = verdict(retenue, th.litres, p, ctx, debut, fin, nc, mois)
    if th.cause:
        v["motif"] = f"conso théorique non calculable : {th.cause}"
    elif th.hcph and not v.get("motif"):
        v["motif"] = MOTIF_HCPH
    elif th.manque and not v.get("motif"):
        origine = "les jours connus du bilan" if th.valeurs else "la valeur enregistrée à l'envoi du mois"
        v["motif"] = f"conso théorique : {len(th.manque)} jour(s) sans heures ou sans CPH, complété(s) d'après {origine}"
    return Bilan(debut, fin, e, p, brute, retenue, th.litres, v, refus or [], mois, th)


def premiere_donnee(donnees: Iterable[Donnee], apres: date, jusqu_au: date, capacite_l: float | None,
                    ordre: Sequence[str] | None = None) -> tuple[Borne | None, list[dict]]:
    """Première donnée valide après `apres` (fermeture d'une période ouverte, § 3.4 : « au prochain relevé »)."""
    rang = {s: i for i, s in enumerate(ordre or ordre_sources())}
    refus = []
    for d in sorted((d for d in donnees if apres < d.jour <= jusqu_au), key=lambda d: (d.jour, rang.get(d.source, 99), d.ref)):
        v, motif = valeur_borne(d, capacite_l)
        if v is None:
            refus.append({"jour": d.jour, "source": d.source, "ref": d.ref, "motif": motif})
            continue
        return borne_de(d, v), refus
    return None, refus


def _cumul(a: Iterable[dict], b: Iterable[dict]) -> list[dict]:
    """Données refusées déjà enregistrées et celles du calcul : une période ouverte est relue chaque nuit, chaque refus n'y est qu'une fois."""
    return list({(x["jour"], x.get("source"), x.get("ref"), x["motif"]): x for x in (*a, *b)}.values())


def chaine_terrain(depart: Borne, donnees: Sequence[Donnee], ctx: Contexte, mois: Sequence[tuple[int, int]],
                   au: date | None = None, historique: Sequence[Bilan] = ()) -> list[Bilan]:
    """Bilans mesurés successifs. `historique` = bilans déjà fixés aux clôtures précédentes : leurs bornes ne changent
    plus (seuls leurs chiffres et verdicts sont recalculés, ex. un vol qualifié après coup) ; `mois` = mois à ajouter.

    * Chaînage obligatoire (§ 15.2 E3) : chaque bilan part de la borne de fin du précédent (même relevé, même date).
    * Fin d'un bilan : § 3.1 (J, puis la plus proche dans [J − 15 ; J + 5]). Les données entre deux bornes ne servent
      que de contrôle (T5).
    * Sans donnée dans la fenêtre, le bilan reste **ouvert** ; il se ferme avec la borne de clôture du mois suivant (§ 3.1),
      sinon avec la première donnée valide, et toute la période est contrôlée d'un seul bloc (§ 3.4, T19, T28)."""
    if ctx.sans_cuve:
        return []
    bilans = [bilan_mesure(b.debut, b.fin, ctx, au, b.refus, b.mois, b.fige, b.theo_fige) for b in historique]
    for (a, m) in mois:
        j = dernier_jour(a, m)
        hi = j + timedelta(days=FENETRE_APRES_J)
        while True:
            if bilans and not bilans[-1].ferme:
                o = bilans[-1]
                # borne de clôture du mois (§ 3.1) ; à défaut, le premier relevé valide suivant (§ 3.4 : aucun relevé perdu)
                fin, refus = choisir_fin(donnees, max(o.debut.jour, dernier_jour(*o.mois)), j, ctx.capacite_l)
                if fin is None:
                    fin, refus = premiere_donnee(donnees, dernier_jour(*o.mois), hi, ctx.capacite_l)
                if fin is None:
                    o.refus = _cumul(o.refus, refus)
                    break
                bilans[-1] = bilan_mesure(o.debut, fin, ctx, au, _cumul(o.refus, refus), (a, m))
                continue
            debut = bilans[-1].fin if bilans else depart
            if debut.jour >= j:
                break
            fin, refus = choisir_fin(donnees, debut.jour, j, ctx.capacite_l)
            bilans.append(bilan_mesure(debut, fin, ctx, au, refus, (a, m)))
            break
    return bilans


def etat_theorique(bilans: Sequence[Bilan], ctx: Contexte, j0: date, fin: date) -> dict | None:
    """Jours sans conso théorique des bilans qui touchent le mois, pour l'audit : `jours`, et `cause` si le bilan reste sans théorique.
    Bilan ouvert : contrôlé jusqu'à `fin`, comme si le relevé tombait ce jour-là. Un bilan calculé en heures × CPH n'a pas de jour manquant."""
    ths = [b.th if b.ferme else ctx.th_bilan(b.debut.jour, fin) for b in bilans if (b.fin.jour > j0 if b.ferme else fin > b.debut.jour)]
    ths = [x for x in ths if x and x.manque and not x.hcph]
    if not ths:
        return None
    return {"jours": [j.isoformat() for x in ths for j in x.manque], "cause": next((x.cause for x in ths if x.litres is None), None)}


# =====================================================================================================================
# Conso estimée (§ 6) et confiance (§ 4.4)
# =====================================================================================================================
LIBELLE_CPH_PRECEDENT = "CPH du mois précédent au prorata des jours (aucune théorique sur une partie de la période)"
LIBELLE_HCPH = "temps de marche GE × CPH, au prorata des jours"
LIBELLE_ARRET = "GE à l'arrêt, confirmé par le compteur horaire lu sur site aux deux dates"
LIBELLE_CONTREDIT = "non estimable : une source voit le GE tourner mais le calcul donne 0 L (CPH ou heures à vérifier)"


class CphMois(dict):
    """{(année, mois): litres du mois} ; `repris` : mois sans donnée, dont le taux vient du mois précédent ; `contredits` : mois dont le
    0 L est refusé parce qu'une source voit le GE tourner (P1-3) ; `en_marche` : tous les mois où une source voit le GE tourner ; `arrets` : mois à 0 L
    confirmés par le compteur horaire lu sur site ; `hcph` : mois dont la valeur est le temps de marche retenu × CPH de l'écran (C8)."""
    repris: frozenset = frozenset()
    arrets: frozenset = frozenset()
    hcph: frozenset = frozenset()
    contredits: frozenset = frozenset()
    en_marche: frozenset = frozenset()


TAUX_NUL_L_J = 0.05       # C6 : en dessous, le taux s'affiche 0 L/j (moins de 1,5 L par mois)
RANG_MOIS_PRECEDENT = 5   # 4 reste « non estimable » dans les lignes déjà enregistrées


def conso_estimee(t: date, j: date, ctx: Contexte, bilans: Sequence[Bilan] = (), recu_l: float = 0.0, stock_l: float = 0.0,
                  prec: bool = False, theorique: bool = False) -> dict:
    """Cascade § 6 sur ]t ; J] : temps de marche retenu × CPH du mois au prorata des jours (C8 : la même théorique que l'écran) ; à défaut Σ th(d)
    jour par jour, puis CPH complète du mois ; taux du dernier bilan mesuré certifié (≥ 20 jours, conso ≥ 0) ; conso du mois précédent au prorata
    des jours (C6, projection du stock seulement : `prec`) ; sinon non estimable. `theorique` : heures × CPH seulement, un taux repris d'ailleurs
    n'est jamais une conso théorique (C8).
    `recu_l` ou `stock_l` > 0 (C6) : le site a été ravitaillé ou garde du carburant, 0 L/j est une donnée manquante et non une conso
    nulle ; la méthode suivante est essayée, sinon « non estimable » avec `zero_refuse`. Un 0 L/j vraiment mesuré, sans livraison, reste
    admis (`zero_mesure`) : compteur horaire lu sur site aux deux dates (décision du 14/12/2026), ou dernier bilan certifié à 0 L."""
    n = (j - t).days
    if n <= 0:
        return {"methode": 0, "litres": 0.0, "jours": 0, "libelle": "aucun jour à projeter"}
    zero, nul_max = recu_l > 0 or stock_l > EPS_L, TAUX_NUL_L_J * n
    cph, mois = ctx.cph_mois, {(d.year, d.month) for d in jours(t, j)}
    ok = all(m in cph for m in mois)
    s = sum(cph[(d.year, d.month)] / calendar.monthrange(d.year, d.month)[1] for d in jours(t, j)) if ok else 0.0
    if ok and mois <= getattr(cph, "hcph", frozenset()) and not (zero and s < nul_max):
        return {"methode": 2, "litres": s, "jours": n, "taux_l_j": s / n, "libelle": LIBELLE_HCPH}
    th = ctx.th_periode(t, j)
    if th is not None and not (zero and th < nul_max):
        return {"methode": 1, "litres": th, "jours": n, "taux_l_j": th / n, "libelle": "temps de marche GE × CPH, jour par jour"}
    if ok and zero and recu_l <= 0 and mois <= getattr(cph, "arrets", frozenset()):
        return {"methode": 2, "litres": 0.0, "jours": n, "taux_l_j": 0.0, "zero_mesure": True, "libelle": LIBELLE_ARRET}
    if ok and not (zero and s < nul_max):
        repris = getattr(cph, "repris", ())    # mois sans données : taux du mois précédent, dit dans le libellé
        return {"methode": 2, "litres": s, "jours": n, "taux_l_j": s / n,
                "libelle": LIBELLE_CPH_PRECEDENT if any(m in repris for m in mois) else "CPH complète du mois au prorata des jours"}
    contredit = bool(mois & getattr(cph, "contredits", frozenset()))
    marche = contredit or bool(mois & getattr(cph, "en_marche", frozenset()))
    for b in reversed(bilans):
        if b.ferme and b.certifie and b.fin.jour <= t:
            nj = (b.fin.jour - b.debut.jour).days
            nul = (b.variation_retenue_l or 0) < (TAUX_NUL_L_J * nj if zero else EPS_L)
            contredit = contredit or (nul and marche)      # bilan certifié à 0 L (GE à l'arrêt), puis GE redémarré : taux refusé (P1-3)
            if nj >= TAUX_MIN_JOURS and (b.variation_retenue_l or 0) >= 0 and not (nul and (recu_l > 0 or marche)) and not theorique:
                taux = b.variation_retenue_l / nj
                return {"methode": 3, "litres": taux * n, "jours": n, "taux_l_j": taux, "zero_mesure": nul,
                        "libelle": f"taux du dernier bilan mesuré ({_d(b.debut.jour)} → {_d(b.fin.jour)})"}
            break
    if prec and ctx.taux_prec and ctx.taux_prec[0] >= TAUX_NUL_L_J:
        return {"methode": RANG_MOIS_PRECEDENT, "litres": ctx.taux_prec[0] * n, "jours": n, "taux_l_j": ctx.taux_prec[0], "libelle": ctx.taux_prec[1]}
    nul = (th is not None and th < nul_max) or (ok and s < nul_max)
    if (recu_l > 0 and (nul or contredit)) or (zero and nul and not contredit):
        return {"methode": 4, "litres": None, "jours": n, "zero_refuse": True,
                "libelle": f"non estimable : 0 L/j alors que {f'le site a reçu {_fmt(recu_l)}' if recu_l > 0 else f'la cuve contient {_fmt(stock_l)}'} "
                           "(temps de marche ou CPH manquant), relevé à faire"}
    if contredit:
        return {"methode": 4, "litres": None, "jours": n, "contredit": True, "libelle": LIBELLE_CONTREDIT}
    return {"methode": 4, "litres": None, "jours": n, "libelle": "non estimable"}


def confiance(n_jours: int, methode: int | None = None) -> str:
    """§ 4.4 : ≤ 3 j haute ; 4–7 moyenne ; 8–15 faible (ou méthode 3 au-delà de 7 j) ; > 15 très faible + alerte."""
    n = abs(n_jours)
    if n > 15:
        return "TRES_FAIBLE"
    if n >= 8 or (methode in (3, RANG_MOIS_PRECEDENT) and n > 7):
        return "FAIBLE"
    if n >= 4:
        return "MOYENNE"
    return "HAUTE"


# =====================================================================================================================
# Chaîne comptable (§ 4)
# =====================================================================================================================
def stock_dernier_jour(j: date, bilans: Sequence[Bilan], ctx: Contexte, au: date | None = None,
                       depart: Borne | None = None, fige: Borne | None = None, recu_l: float = 0.0, releve: Borne | None = None) -> dict:
    """SF_c au jour J (R4). a) une période mesurée fermée contient J : prorata (R5) ; b) le dernier relevé réel est
    avant J : projection (cascade § 6).
    `fige` (C1) : SF_c(N−1) figé, à son dernier jour. La projection part de la borne la plus récente entre le dernier relevé réel
    postérieur à ce stock et ce stock lui-même : un relevé antérieur a déjà été corrigé par la clôture. `releve` : dernier relevé
    réel du mois, même trop loin de J pour fermer le bilan mesuré (§ 3.1) ; il ne sert qu'à la projection.
    `recu_l` (C6) : carburant reçu dans le mois par un site sans conso mesurée ; interdit une projection à 0 L/j, comme un stock de départ.
    C2 : un stock estimé ne descend pas sous 0 ; ramené à 0, il est dit « cuve vide probable »."""
    alertes: list[str] = []
    b = next((x for x in bilans if x.couvre(j) and x.variation_retenue_l is not None), None)
    if b is not None:
        e = ctx.entrees(b.debut.jour, j)
        p = ctx.pertes(b.debut.jour, j, au)
        part = b.part_conso(b.debut.jour, j, ctx)
        v = b.debut.stock_l + e - p - part
        n = (b.fin.jour - j).days
        st = RELEVE_REPORTE if n else (RELEVE if b.fin.motif_non_certifiable is None else ESTIME_PROJETE)
        if b.fin.motif_non_certifiable:
            alertes.append(f"{b.fin.libelle} : {b.fin.motif_non_certifiable}")
        phrase = (f"{b.debut.libelle} + {_fmt(e)} d'entrées − {_fmt(p)} de pertes − {_fmt(part)} de conso (part du bilan "
                  f"{_d(b.debut.jour)} → {_d(b.fin.jour)} au prorata de la conso théorique) = {_fmt(v)} au {_d(j)}")
        if n == 0:
            phrase = f"Relevé du {_d(j)} : {_fmt(v)} ({LIBELLE_SOURCE.get(b.fin.source, b.fin.source)})"
        res = {"valeur_l": v, "statut": st, "jours": n, "confiance": confiance(n), "methode": None, "bilan": b,
               "phrase": phrase, "t": b.debut.jour, "base": b.debut.source}
    else:
        # dernière borne réelle ≤ J (fin d'un bilan fermé, ou début d'une période ouverte)
        bornes = [x.fin for x in bilans if x.fin is not None and x.fin.jour <= j]
        bornes += [x.debut for x in bilans if x.debut.jour <= j]
        if depart is not None and depart.jour <= j:
            bornes.append(depart)
        if releve is not None and releve.jour <= j:
            bornes.append(releve)
        if fige is not None and fige.jour <= j:
            bornes = [x for x in bornes if x.jour > fige.jour] or [fige]
        if not bornes:
            return {"valeur_l": None, "statut": NON_CALCULABLE, "jours": None, "confiance": None, "methode": None,
                    "bilan": None, "phrase": "aucun relevé réel au plus tard le " + _d(j), "alertes": [], "t": None}
        t = max(bornes, key=lambda x: x.jour)
        ce = conso_estimee(t.jour, j, ctx, bilans, recu_l, t.stock_l if fige is not None else 0.0, prec=fige is not None)
        e = ctx.entrees(t.jour, j)
        p = ctx.pertes(t.jour, j, au)
        n = (j - t.jour).days
        if ce["litres"] is None:
            return {"valeur_l": None, "statut": NON_CALCULABLE, "jours": -n, "confiance": None, "methode": 4,
                    "bilan": None, "t": t.jour, "base": t.source, "zero_refuse": bool(ce.get("zero_refuse")),
                    "phrase": f"{t.libelle} : conso non estimable jusqu'au {_d(j)}" + (
                        f" ({ce['libelle'].removeprefix('non estimable : ')})" if ce.get("zero_refuse") or ce.get("contredit") else ""),
                    "alertes": [f"relevé à faire : {'site ravitaillé' if recu_l > 0 else 'carburant en cuve'}, conso non estimable"]
                    if ce.get("zero_refuse") else []}
        v = t.stock_l + e - p - ce["litres"]
        st = RELEVE if n == 0 and t.motif_non_certifiable is None else ESTIME_PROJETE
        conf = confiance(n, ce["methode"])
        if t.motif_non_certifiable:
            alertes.append(f"{t.libelle} : {t.motif_non_certifiable}")
        phrase = (f"{t.libelle} + {_fmt(e)} d'entrées − {_fmt(p)} de pertes − {_fmt(ce['litres'])} de conso estimée "
                  f"({ce['libelle']}, {taux_txt(ce.get('taux_l_j', 0))} L/j × {n} j) = {_fmt(v)} au {_d(j)}")
        if conf == "TRES_FAIBLE":
            alertes.append(f"projection sur {n} jours : confiance très faible")
        res = {"valeur_l": v, "statut": st, "jours": -n, "confiance": conf, "methode": ce["methode"], "bilan": None,
               "phrase": phrase, "t": t.jour, "base": t.source, "zero_mesure": bool(ce.get("zero_mesure")),
               "taux_l_j": ce.get("taux_l_j"), "taux_source": ce["libelle"] if n > 0 else None, "stock_base_l": t.stock_l}
    v = res["valeur_l"]
    if v is not None and v < -EPS_L and res["statut"] != RELEVE:     # C2 : une cuve ne descend pas sous 0
        res.update(valeur_l=0.0, cuve_vide=True, brut_l=v, statut=ESTIME_PROJETE,
                   phrase=res["phrase"] + " → ramené à 0 : cuve vide probable, conso limitée au carburant disponible")
        alertes.append(f"cuve vide probable : le calcul donnait {_fmt(v).replace('-', '−')} ; relevé à faire")
        v = 0.0
    if v is not None and (v < 0 or (ctx.capacite_l and v > ctx.capacite_l)):
        alertes.append(f"stock {_fmt(v)} hors des bornes physiques [0 ; {_fmt(ctx.capacite_l)}]")
    res["alertes"] = alertes
    return res


def taux_txt(v: float) -> str:
    """Taux en L/j, virgule française ; deux décimales sous 1 L/j, pour ne jamais écrire « 0 » à la place d'une petite valeur."""
    return f"{round(v, 1 if v >= 1 else 2):g}".replace(".", ",")


def taux_nul(sf: dict, recu_l: float) -> bool:
    """C6 : projection à 0 L/j d'un site qui a du carburant (stock de départ ou reçu) ; contrôle bloquant de l'envoi."""
    taux = sf.get("taux_l_j")
    return bool(taux is not None and taux < TAUX_NUL_L_J and not sf.get("zero_mesure") and (recu_l > 0 or (sf.get("stock_base_l") or 0) > EPS_L))


def releve_depuis(donnees: Iterable[Donnee], apres: date, j: date, capacite_l: float | None) -> Borne | None:
    """C1 : dernier relevé de cuve valable (relevé ENOC, gardiennage) de ]apres ; J]. Une estimation n'est pas un relevé réel ; le
    niveau d'un ticket de livraison ne sert de borne que dans la fenêtre du § 3.1 (jeu SIM-01 : T28, C4, C9)."""
    reels = [d for d in donnees if d.source != REFUELING and not d.estimee]
    return choisir_fin(reels, apres, j, capacite_l, (j - apres).days, 0)[0] if apres < j else None


def libelle_statut(sf: dict) -> str:
    n = sf.get("jours")
    if sf.get("cuve_vide"):
        return "ESTIMÉ — cuve vide probable"
    if sf["statut"] == ESTIME_PROJETE and sf.get("base") == CLOTURE_FIGEE:
        return f"ESTIMÉ PROJETÉ depuis la clôture (−{abs(n or 0)} j)"
    if sf["statut"] == NON_CALCULABLE and sf.get("zero_refuse"):
        return "NON CALCULABLE — conso non estimable"
    return {RELEVE: "RELEVÉ", RELEVE_REPORTE: f"RELEVÉ REPORTÉ (+{n} j)", ESTIME_PROJETE: f"ESTIMÉ PROJETÉ (−{abs(n or 0)} j)",
            NON_CALCULABLE: "NON CALCULABLE", PAS_DE_BILAN: "PAS DE BILAN"}.get(sf["statut"], sf["statut"])


REGUL_TRANSITION, REGUL_R6 = "TRANSITION", "R6"   # C4 : deux sous-totaux séparés


@dataclass
class Transition:
    """Démarrage S5 (§ 4.7) : relevé de la clôture de novembre (CE, CK) et stock figé envoyé à la Finance (CM)."""
    ce: date
    ck_l: float
    cm_l: float


def stock_recalcule(j: date, bilans: Sequence[Bilan], ctx: Contexte, au: date | None,
                    transition: Transition | None = None) -> dict | None:
    """SF*_c(J) (R6) : recalculé quand une période mesurée fermée couvre J, sinon None (pas encore de régularisation).
    Transition (§ 4.7, C4) relevé CE après J : SF* = CM + pertes + conso estimée de ]J ; CE], donc régularisation = − cette conso.
    Les entrées de ]J ; CE] sont déjà dans CM et déjà déclarées : elles n'entrent jamais dans la régularisation."""
    if transition is not None and transition.ce > j:
        p = ctx.pertes(j, transition.ce, au)
        ce = conso_estimee(j, transition.ce, ctx, bilans)
        if ce["litres"] is None:
            return None
        v = transition.cm_l + p + ce["litres"]
        return {"valeur_l": v, "nature": REGUL_TRANSITION, "motif": (
                                         f"transition : relevé du {_d(transition.ce)} ({_fmt(transition.cm_l)}) ramené au "
                                         f"{_d(j)} avec {_fmt(ce['litres'])} de conso du {_d(j + timedelta(days=1))} au "
                                         f"{_d(transition.ce)}")}
    sf = stock_dernier_jour(j, bilans, ctx, au)
    if sf["statut"] not in (RELEVE, RELEVE_REPORTE) and not (sf.get("cuve_vide") and sf.get("bilan")):
        return None
    b = sf["bilan"]
    motif = "relevé réel au dernier jour" if sf["statut"] == RELEVE else (
        f"prorata du bilan {_d(b.debut.jour)} → {_d(b.fin.jour)}")
    if b is not None and b.statut == A_QUALIFIER:
        motif += " ; écart non qualifié réparti au prorata"
    return {"valeur_l": sf["valeur_l"], "nature": REGUL_R6, "motif": motif}


def passage(j0: date, j: date, bilans: Sequence[Bilan], ctx: Contexte, courante: float | None, regul: float, preg: float,
            regul_liv: float = 0.0) -> dict:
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
            "regularisation_livraisons_l": _r(regul_liv),
            "conso_declaree_l": None if courante is None else _r(courante + regul - preg + regul_liv)}


def motif_flux(mvts: Iterable[Mouvement]) -> str:
    """Réserve d'un bilan qui compte des quantités non sûres : un ticket encore ouvert dans ENOC passe avant un ticket clôturé sans quantité."""
    r = {m.reserve for m in mvts} - {None}
    return NON_CONFIRMEE if NON_CONFIRMEE in r else next(iter(r), "")


def cle_flux(m: Mouvement) -> str:
    return m.ref or f"{m.jour.isoformat()}:{m.nature}"


def entrees_comptees(ctx: Contexte, j0: date, j: date) -> list[dict]:
    """Entrées et retraits comptés dans le mois ]J0 ; J] : enregistrés avec la ligne Finance pour repérer, après le gel, une
    livraison confirmée pour une autre quantité, annulée ou saisie en retard (R6, P1-5)."""
    return [{"ref": cle_flux(m), "jour": m.jour.isoformat(), "nature": m.nature, "litres": _r(m.signe), "confirmee": m.confirmee,
             **({"cloturee": True} if m.reserve == SANS_QUANTITE else {})}
            for m in ctx.mouvements if m.signe and j0 < m.jour <= j and not m.declaree_mois_precedent]


def regul_livraisons(ctx: Contexte, periodes: Sequence[tuple[date, date]], deja: Mapping[str, float]) -> list[dict]:
    """Corrections des entrées de mois gelés : valeur connue aujourd'hui − valeur déjà déclarée, demande par demande.
    `periodes` : mois gelés ]J0 ; J] ; `deja` : {n° demande: litres déjà comptés, régularisations comprises}."""
    if not periodes:
        return []
    cur: dict[str, float] = {}
    jours_: dict[str, date] = {}
    for m in ctx.mouvements:
        if m.signe and not m.declaree_mois_precedent and any(a < m.jour <= b for a, b in periodes):
            k = cle_flux(m)
            cur[k] = cur.get(k, 0.0) + m.signe
            jours_[k] = m.jour
    out = []
    for k in sorted(set(cur) | set(deja)):
        delta = cur.get(k, 0.0) - deja.get(k, 0.0)
        if abs(delta) > 0.05:
            out.append({"ref": k, "litres": _r(delta), "jour": jours_[k].isoformat() if k in jours_ else None,
                        "avant_l": _r(deja.get(k, 0.0)), "apres_l": _r(cur.get(k, 0.0))})
    return out


def ligne_finance(annee: int, mois: int, sf_prec: float, bilans: Sequence[Bilan], ctx: Contexte, au: date,
                  gel_prec: date | None = None, base_regul_prec: float | None = None,
                  transition: Transition | None = None, depart: Borne | None = None,
                  corrections: Sequence[dict] = (), donnees: Sequence[Donnee] = ()) -> dict:
    """Ligne de l'export Finance du mois N (§ 8.1).

    conso déclarée = SF_c(N−1) + entrées civiles(N) + régularisation des livraisons − pertes civiles(N) − pertes régularisées
                     − écart d'inventaire(N) − SF_c(N)   (R3)
                   = conso courante + régularisation clôture N−1 + régularisation des livraisons + reclassement
    régularisation clôture N−1 = base − écart d'inventaire(N) − SF*_c(N−1) (base = SF_c(N−1), ou le dernier SF* régularisé)
    régularisation des livraisons = `corrections` (P1-5 : quantité réalisée ≠ quantité comptée avant le gel, saisie tardive)
    écart d'inventaire (P1-8) = stock qui n'existait que dans les comptes : il corrige le stock de départ, hors conso, hors pertes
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
                "regularisation_livraisons_l": 0.0, "ecart_inventaire_l": 0.0,
                "bouclage_l": 0.0, "alertes": [], "verdicts": [], "commentaire_obligatoire": False}
    livr = sum(m.litres for m in ctx.mouvements
               if j0 < m.jour <= j and m.nature == LIVRAISON and not m.declaree_mois_precedent)
    rr = sum(m.signe for m in ctx.mouvements
             if j0 < m.jour <= j and m.nature in (RAJOUT, RETRAIT) and not m.declaree_mois_precedent)     # C4 : comme les livraisons
    pertes = ctx.pertes(j0, j, au)
    preg = sum(m.litres for m in ctx.mouvements
               if m.jour <= j0 and m.qualifiee(au) and gel_prec is not None and m.qualifie_le > gel_prec)
    ei = sum(m.litres for m in ctx.mouvements if m.nature == ECART_INVENTAIRE and j0 < m.jour <= j)
    rl = sum(c["litres"] for c in corrections)
    # C1 : la projection part du stock figé, ou d'un relevé réel postérieur. Relevé de clôture postérieur au 1er (transition) :
    # la clôture (CM) vaut à la date du relevé CE.
    apres = transition is not None and transition.ce > j0
    fige = Borne(transition.ce, transition.cm_l, CLOTURE_CM) if apres else Borne(j0, sf_prec, CLOTURE_FIGEE)
    mesuree = sum(b.part_conso(j0, j, ctx) for b in bilans if b.ferme and b.variation_retenue_l is not None and b.debut.jour < j and b.fin.jour > j0)
    recu = ctx.recu(j0, j) if mesuree <= EPS_L else 0.0     # C6 : aucune conso mesurée dans le mois et du carburant reçu
    sf = stock_dernier_jour(j, bilans, ctx, au, depart, fige, recu, releve_depuis(donnees, fige.jour, j, ctx.capacite_l))
    sfv = sf["valeur_l"]
    star = stock_recalcule(j0, bilans, ctx, au, transition)
    base = sf_prec if base_regul_prec is None else base_regul_prec
    regul = (base - ei - star["valeur_l"]) if star is not None else 0.0
    declaree = None if sfv is None else sf_prec + livr + rr + rl - pertes - preg - ei - sfv
    negative = declaree if declaree is not None and declaree < -EPS_L else None
    if negative is not None:      # C2 : une conso n'est pas négative ; n.d. avec son motif, et contrôle bloquant
        motif = (f"conso négative ({_fmt(negative).replace('-', '−')}) : stock au 1er {_fmt(sf_prec)}, entrées nettes {_fmt(livr + rr + rl)}, stock au "
                 f"{_d(j)} {_fmt(sfv)} ({libelle_statut(sf)}) ; livraison manquante, retrait en trop ou relevé faux à corriger")
        sf = {**sf, "valeur_l": None, "statut": NON_CALCULABLE, "confiance": None, "zero_refuse": False, "cuve_vide": False, "phrase": f"{motif}. {sf['phrase']}",
              "alertes": [*sf["alertes"], motif]}
        sfv = declaree = None
    courante = None if declaree is None else declaree - regul + preg - rl
    verdicts = [{"debut": b.debut.jour.isoformat(), "fin": b.fin.jour.isoformat() if b.fin else None, "statut": b.statut}
                for b in bilans if b.debut.jour <= j and (b.fin is None or b.fin.jour > j0)]
    bouclage = None if declaree is None else sf_prec + livr + rr + rl - pertes - preg - ei - declaree - sfv
    comptees = entrees_comptees(ctx, j0, j)
    non_conf = [x for x in comptees if not x["confirmee"] and not x.get("cloturee")]
    return {
        "mois": f"{annee}-{mois:02d}", "stock_debut_l": _r(sf_prec), "livraisons_l": _r(livr), "rajouts_retraits_l": _r(rr),
        "pertes_l": _r(pertes), "pertes_regularisees_l": _r(preg), "pertes_sites_solaires_l": 0.0,
        "conso_courante_l": _r(courante), "regularisation_cloture_l": _r(regul), "reclassement_l": _r(-preg),
        "motif_regularisation": star["motif"] if star is not None and abs(regul) > 1e-9 else None,
        "stock_recalcule_prec_l": _r(star["valeur_l"]) if star is not None else None,
        "conso_declaree_l": _r(declaree), "stock_fin_l": _r(sfv), "statut_stock": sf["statut"],
        "libelle_statut": libelle_statut(sf), "jours_report": sf["jours"], "confiance": sf["confiance"],
        "methode_estimation": sf["methode"], "phrase": sf["phrase"], "alertes": sf["alertes"],
        "taux_projection_l_j": None if sf.get("taux_l_j") is None else round(sf["taux_l_j"], 3), "taux_projection_source": sf.get("taux_source"),
        "taux_nul": taux_nul(sf, livr + max(rr, 0.0)),
        "bouclage_l": _r(bouclage), "verdicts": verdicts, "passage": passage(j0, j, bilans, ctx, courante, regul, preg, rl),
        "regularisation_livraisons_l": _r(rl), "ecart_inventaire_l": _r(ei), "corrections_livraisons": list(corrections),
        "entrees_comptees": comptees, "livraisons_non_confirmees": non_conf,
        "livraison_non_confirmee": bool(non_conf) or "livraison non confirmée" in " ".join(sf["alertes"]),
        "nature_regularisation": star.get("nature") if star is not None and abs(regul) > 1e-9 else None,
        "cuve_vide": bool(sf.get("cuve_vide")), "zero_refuse": bool(sf.get("zero_refuse")), "conso_negative_l": _r(negative),
        "releve_a_faire": bool(sf.get("cuve_vide") or sf.get("zero_refuse")),
        "commentaire_obligatoire": declaree is not None and any(abs(x) > SEUIL_COMMENTAIRE_REGUL_L for x in (regul, preg, rl)),
    }


def ecarter(ligne: dict, motif: str) -> dict:
    """A7 : site livré alors qu'il n'a ni GE ni cuve : pas de bilan, hors conso déclarée, avec son motif. Un site sans stock garde
    sa ligne « pertes sites pur solaire » (C10) ; un site qui porte un stock devient non calculable."""
    out = {**ligne, "hors_ge": True, "alertes": [*(ligne.get("alertes") or []), motif], "releve_a_faire": False}
    if ligne["statut_stock"] == PAS_DE_BILAN:
        return out
    return {**out, "statut_stock": NON_CALCULABLE, "libelle_statut": "NON CALCULABLE", "confiance": None, "phrase": motif, "verdicts": [],
            "conso_courante_l": None, "conso_declaree_l": None, "stock_fin_l": None, "bouclage_l": None, "regularisation_cloture_l": 0.0,
            "motif_regularisation": None, "nature_regularisation": None, "cuve_vide": False, "zero_refuse": False, "conso_negative_l": None,
            "passage": None, "commentaire_obligatoire": False}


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


def _libelle_borne(b: Borne, d: Donnee | None) -> str:
    if b.source == REFUELING:
        return "Ticket refueling (niveau après)" if d is None or d.niveau_apres_l is not None else "Ticket refueling (niveau avant + quantité)"
    return LIBELLE_SOURCE.get(b.source, b.source)


def _bloc_borne(b: Borne, donnees: Iterable[Donnee], capacite_l: float | None) -> dict:
    """Une borne réelle : sa date, la quantité retenue et ce que donne chaque source ce jour-là (None : rien ce jour-là)."""
    lus: dict[str, tuple[float, Donnee | None]] = {}
    for d in donnees:
        if d.jour == b.jour:
            v, _motif = valeur_borne(d, capacite_l)
            if v is not None and (d.source not in lus or d.ref == b.ref):
                lus[d.source] = (v, d)
    src = lus.get(b.source, (0.0, None))[1]
    if b.source in (RELEVE_ENOC, GARDIENNAGE, REFUELING):
        lus[b.source] = (b.stock_l, src)          # la colonne de la source retenue porte la valeur retenue
    autre = b.source if b.source in (GARDIENNAGE, REFUELING) else GARDIENNAGE if GARDIENNAGE in lus else REFUELING
    val = lambda s: _r(lus[s][0]) if s in lus else None  # noqa: E731
    return {"date": b.jour.isoformat(), "retenue_l": _r(b.stock_l), "source": _libelle_borne(b, src), "ref": b.ref or None,
            "mention": b.motif_non_certifiable, "terrain_l": val(RELEVE_ENOC), "gardiennage_l": val(autre), "jours_ouverts": None, "motif": None}


def bloc_vide(motif: str | None) -> dict:
    return {"date": None, "retenue_l": None, "source": None, "ref": None, "mention": None, "terrain_l": None, "gardiennage_l": None,
            "jours_ouverts": None, "motif": motif}


DEPART_SANS_SUITE = "relevé de départ : aucun relevé valable depuis"      # lu aussi par la vue prête « Relevés prioritaires »


def dernier_releve(debut: Borne, fin: Borne | None, donnees: Iterable[Donnee], capacite_l: float | None, jusqu_au: date, ouvre: date, ferme: date) -> dict:
    """§ 3.4 : dernier relevé réel connu d'un site, à sa date, avec sa source ; pour information. Il ne ferme pas le mois et n'entre dans aucun
    calcul quand il est pris avant la fenêtre [`ouvre` ; `ferme`]. Une estimation ou un ticket refusé n'est pas un relevé réel."""
    if fin is not None:
        b, remarque = fin, None
    else:
        rang = {s: i for i, s in enumerate(ordre_sources())}
        b, remarque = debut, DEPART_SANS_SUITE
        for d in sorted((d for d in donnees if debut.jour < d.jour <= jusqu_au and not d.estimee), key=lambda d: (-d.jour.toordinal(), rang.get(d.source, 99), d.ref)):
            v, _motif = valeur_borne(d, capacite_l)
            if v is not None:
                b = borne_de(d, v)
                remarque = f"trop tôt pour fermer le mois : relevé attendu entre le {_d(ouvre)} et le {_d(ferme)}" if d.jour < ouvre else "non retenu comme relevé de fin"
                break
    src = next((d for d in donnees if d.jour == b.jour and d.source == b.source and d.ref == b.ref), None)
    return {"date": b.jour.isoformat(), "quantite_l": _r(b.stock_l), "source": _libelle_borne(b, src), "ref": b.ref or None,
            "mention": b.motif_non_certifiable, "remarque": remarque, "ferme_le_mois": fin is not None}


def refus_en_texte(liste: Sequence[dict]) -> dict:
    """Tickets refusés comme borne : nombre, liste et motifs, dans le même ordre."""
    j = lambda x: f"{x[8:10]}/{x[5:7]}"  # noqa: E731
    return {"nb": len(liste), "liste": list(liste), "libelle": f"{len(liste)} : " + " ; ".join(f"{x['ref'] or 'ticket sans numéro'} ({j(x['jour'])})" for x in liste) if liste else "0",
            "motifs": " ; ".join(x["motif"] for x in liste) if liste else None, "motif_nd": None}


def vue_bornes(debut: Borne, fin: Borne | None, j: date, donnees: Sequence[Donnee], capacite_l: float | None, au: date, depuis: date) -> dict:
    """C7 : les deux bornes de la chaîne terrain, à leur date et avec leur source réelles, sans aucune quantité projetée. `depuis` : les tickets
    refusés sont ceux de ]depuis ; J + 5]. Même contrôle, donc même motif, que l'onglet « Mouvements ENOC »."""
    lo, hi = j - timedelta(days=FENETRE_AVANT_J), j + timedelta(days=FENETRE_APRES_J)
    dernier = dernier_releve(debut, fin, donnees, capacite_l, min(hi, au), lo, hi)
    if fin is not None:
        final = _bloc_borne(fin, donnees, capacite_l)
    else:
        n = (j - debut.jour).days
        hors = releve_depuis(donnees, debut.jour, lo - timedelta(days=1), capacite_l)
        final = {**bloc_vide(f"aucun relevé valable entre le {_d(lo)} et le {_d(hi)}"
                             + (f" ; dernier relevé lu : {hors.libelle}" if hors else "")),
                 # un relevé plus récent, mais pris trop tôt, est connu : les jours comptés partent du relevé de départ, pas de lui
                 "source": f"PÉRIODE OUVERTE ({n} j depuis le {'dernier relevé' if dernier['date'] == debut.jour.isoformat() else 'relevé de départ'})", "jours_ouverts": n}
    refus, vus = [], set()
    for d in sorted((d for d in donnees if d.source == REFUELING and depuis < d.jour <= min(hi, au)),
                    key=lambda d: (d.jour, d.ref)):
        v, motif = valeur_borne(d, capacite_l)
        if v is None and (d.ref, d.jour) not in vus:
            vus.add((d.ref, d.jour))
            refus.append({"ref": d.ref or None, "jour": d.jour.isoformat(), "motif": motif})
    return {"initial": _bloc_borne(debut, donnees, capacite_l), "final": final, "dernier": dernier, "tickets_refuses": refus_en_texte(refus)}


def vue_terrain(annee: int, mois: int, bilans: Sequence[Bilan], depart: Borne, donnees: Sequence[Donnee], capacite_l: float | None, au: date) -> dict:
    """C7 : bornes du bilan terrain du mois ; premier bilan : relevé de la clôture (CE, CK), ensuite la fin du bilan précédent."""
    j = dernier_jour(annee, mois)
    b = next((x for x in reversed(bilans) if x.mois == (annee, mois)), None) or next((x for x in reversed(bilans) if x.debut.jour < j), None)
    return vue_bornes(b.debut if b else depart, b.fin if b else None, j, donnees, capacite_l, au, date(annee, mois, 1) - timedelta(days=1))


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
    attendu = (sf_demarrage + sum(x["livraisons_l"] + x["rajouts_retraits_l"] + (x.get("regularisation_livraisons_l") or 0)
                                  - x["pertes_l"] - x["pertes_regularisees_l"] - (x.get("ecart_inventaire_l") or 0)
                                  for x in lignes) - (lignes[-1]["stock_fin_l"] or 0)) if lignes else 0.0
    if abs(decl - attendu) > tolerance_l:
        erreurs.append(f"cumul : Σ conso déclarée {decl:.1f} ≠ {attendu:.1f}")
    return {"ok": not erreurs, "erreurs": erreurs, "cumul_declare_l": _r(decl), "cumul_attendu_l": _r(attendu)}


# =====================================================================================================================
# Enchaînement de clôtures successives (sert aux tests de bout en bout et, plus tard, au calcul mensuel)
# =====================================================================================================================
def cloturer(depart: Borne, sf_demarrage: float, donnees: Sequence[Donnee], ctx: Contexte,
             clotures: Sequence[tuple[int, int, date]], transition: Transition | None = None,
             donnees_au: Callable[[date], Sequence[Donnee]] | None = None,
             ctx_au: Callable[[date], Contexte] | None = None, gel_demarrage: date | None = None) -> list[dict]:
    """Clôtures successives : (année, mois, date du gel). Chaque mois est calculé avec les données connues à son gel
    (`donnees_au(gel)` si fourni, sinon toutes les données datées ≤ gel) ; SF_c(N) est figé et devient le stock au 1er
    de N+1 ; la régularisation de N−1 se calcule avec les données du gel de N."""
    out = []
    sf_prec, gel_prec, base = sf_demarrage, gel_demarrage, None
    periodes: list[tuple[date, date]] = []
    deja: dict[str, float] = {}
    bilans: list[Bilan] = []
    for i, (a, m, gel) in enumerate(clotures):
        dn = donnees_au(gel) if donnees_au else [d for d in donnees if d.jour <= gel]
        ctx = ctx_au(gel) if ctx_au else ctx
        bilans = chaine_terrain(depart, dn, ctx, [(a, m)], au=gel, historique=bilans)
        ligne = ligne_finance(a, m, sf_prec, bilans, ctx, gel, gel_prec, base, transition if i == 0 else None, depart,
                              regul_livraisons(ctx, periodes, deja), dn)
        periodes.append((dernier_jour(*mois_precedent(a, m)), dernier_jour(a, m)))
        for x in [*ligne.get("entrees_comptees", ()), *ligne.get("corrections_livraisons", ())]:
            deja[x["ref"]] = deja.get(x["ref"], 0.0) + x["litres"]
        ligne["bilans"] = bilans
        ligne["certification"] = vue_certification(a, m, bilans, ligne, gel)
        out.append(ligne)
        base = None
        sf_prec, gel_prec = ligne["stock_fin_l"], gel
    return out

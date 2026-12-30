"""Contrôle quotidien du Fuel, alertes par mail et bloc « État du Fuel » (lot 2 de l'audit du 29/12/2026).

Chaque matin, après le calcul de la nuit et les relances :

1. calcul du mois ouvert oublié (tâche jamais partie) : relancé ;
2. contrôles : synchronisations, calcul, envoi à la Finance, relances, données manquantes, règles de la clôture. Aucun second calcul : les
   chiffres viennent de la chaîne comptable, de `donnees_manquantes` et de `verifier_corrections_decembre` ;
3. alertes : un problème est annoncé une seule fois, puis une fois quand il est réglé. Un mail par responsable et par matin, au plus.

Panne technique → IT ; donnée manquante → Energy Desk local ; blocage de la clôture → Fuel Manager.

Un contrôle qui n'a pas pu être fait ne règle rien : ses problèmes restent ouverts, « non revérifiés ». La trace est gardée dans le journal
(FuelValidationAudit), sans adresse mail ni message technique. Les données sources ne sont jamais modifiées."""
from __future__ import annotations

import io
import logging
from collections import Counter
from datetime import date, datetime, time, timedelta

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db.models import Max
from django.utils import timezone

logger = logging.getLogger(__name__)

IT, ENERGY_DESK, FUEL_MANAGER = "IT", "ENERGY_DESK", "FUEL_MANAGER"
GROUPES = {IT: "IT", ENERGY_DESK: "Energy Desk", FUEL_MANAGER: "Fuel Manager"}
ACTION_CONTROLE, ACTION_CALCUL = "CONTROLE_QUOTIDIEN", "CALCUL_FUEL"
HEURE_CALCUL, HEURE_CONTROLE = time(4, 23), time(7, 43)       # les mêmes que CELERY_BEAT_SCHEDULE (vérifié par un test)
MARGE_CALCUL, MARGE_CONTROLE = timedelta(minutes=70), timedelta(hours=1)
SITES_CITES = 10
MOIS_FR = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre")

# État du dernier calcul du mois ouvert
OK, EN_COURS, INCOMPLET, ECHEC, EN_RETARD, JAMAIS, ATTENDU, SANS_DEMARRAGE = (
    "OK", "EN_COURS", "INCOMPLET", "ECHEC", "EN_RETARD", "JAMAIS", "ATTENDU", "SANS_DEMARRAGE")
# Mail d'un responsable
ENVOYE, RIEN, SANS_DESTINATAIRE, NON_PRET, MAIL_ECHEC, DESACTIVE, SIMULE = (
    "ENVOYE", "RIEN", "SANS_DESTINATAIRE", "NON_PRET", "ECHEC", "DESACTIVE", "SIMULE")

# Contrôles de l'envoi : qui peut agir, et comment
CLOTURE = {
    "negatifs": (FUEL_MANAGER, "Stock négatif ou conso déclarée négative", "Corriger dans ENOC la livraison manquante, le retrait en trop ou le relevé faux"),
    "commentaires_manquants": (FUEL_MANAGER, "Commentaires de régularisation à écrire", "Suivis Consommations, chaîne comptable du mois : écrire le commentaire de chaque site"),
    "conso_nulle": (FUEL_MANAGER, "Conso projetée à 0 L par jour sur un site qui a du carburant", "Faire un relevé de cuve, ou compléter le CPH du site"),
    "bouclage_ligne": (IT, "Des lignes de la clôture ne bouclent pas", "Relancer le calcul du mois ; prévenir l'équipe EnerTrack si cela reste"),
    "continuite": (IT, "Le stock au 1er ne suit pas le stock figé du mois précédent", "Relancer le calcul du mois ; prévenir l'équipe EnerTrack si cela reste"),
    "cumul": (IT, "Le cumul depuis le démarrage ne boucle pas", "Relancer le calcul du mois ; prévenir l'équipe EnerTrack si cela reste"),
    "bilan": (IT, "Le bilan matière ne boucle pas", "Relancer le calcul du mois ; prévenir l'équipe EnerTrack si cela reste"),
}
# Données manquantes : priorités 1 et 2, fichiers du mois, et ce qui fausse un chiffre. Un relevé de fin absent n'est pas une alerte ici : les
# relances J−3 et J+5 s'en chargent.
GENRES_SIGNALES = ("conso mesurée impossible",)
GENRES_IGNORES = ("relevé reçu depuis le calcul",)
# Contrôles de `verifier_corrections_decembre` déjà faits ici, avec le bon responsable
REGLES_DEJA_DITES = ("C2", "Audit 1", "Audit 2", "Audit 3", "Audit 7")
MOIS_REGLES = "2026-12"      # ses valeurs de référence sont celles de la clôture de novembre 2026 : valable pour décembre seulement


def _cc():
    from fuel_tracking.services import chaine_comptable as CC

    return CC


def _journal():
    from fuel_tracking.models import FuelValidationAudit

    return FuelValidationAudit.objects


def _erreur(e: Exception) -> str:
    """Le type seulement : un message technique peut contenir une adresse ou un identifiant."""
    return f"lecture impossible ({type(e).__name__})"


def _quand(d: datetime | None) -> str:
    return f"{timezone.localtime(d):%d/%m/%Y à %H:%M}" if d else "jamais"


def libelle_mois(mois: str | None) -> str:
    return f"{MOIS_FR[int(mois[5:7]) - 1]} {mois[:4]}" if mois else "n.d."


def _passage(maintenant: datetime, heure: time, marge: timedelta) -> datetime:
    """Dernier passage d'une tâche de nuit qui devrait être terminé à cette heure."""
    loc = timezone.localtime(maintenant)
    prevu = loc.replace(hour=heure.hour, minute=heure.minute, second=0, microsecond=0)
    return prevu if loc >= prevu + marge else prevu - timedelta(days=1)


# ─── Calcul de la nuit ───────────────────────────────────────────────────────────────────────

def noter_calcul(r: dict, debut: datetime, reprise: int = 0, reprise_dans_s: int | None = None) -> None:
    """Trace d'un calcul automatique. Une trace impossible n'arrête jamais le calcul."""
    try:
        _journal().create(utilisateur="calcul automatique", action=ACTION_CALCUL, objet=r.get("mois") or "", apres={
            "statut": r.get("statut"), "motif": r.get("motif"), "debut": debut.isoformat(), "reprise": reprise,
            "reprise_le": (timezone.now() + timedelta(seconds=reprise_dans_s)).isoformat() if reprise_dans_s else None})
    except Exception as e:  # noqa: BLE001
        logger.error("Trace du calcul Fuel non enregistrée (%s)", type(e).__name__)


def etat_calcul(mois: str | None, maintenant: datetime | None = None) -> dict:
    """Le dernier calcul du mois ouvert est-il fait, complet et de cette nuit ? Un calcul réussi depuis (à la main) efface l'échec de la nuit."""
    from django.core.cache import cache

    from fuel_tracking.models import ClotureCarburantMois as C, LigneFinanceSite as L
    from fuel_tracking.tasks import VERROU_CHAINE

    CC = _cc()
    maintenant = maintenant or timezone.now()
    out = {"mois": mois, "statut": SANS_DEMARRAGE, "le": None, "motif": None, "reprise_le": None, "jamais_lance": False}
    if mois is None:
        return {**out, "motif": "clôture de départ pas encore importée"}
    # une reprise de quelques sites (`partiel`) ne prouve pas que le calcul du parc a eu lieu
    le = L.objects.filter(mois=mois).filter(detail__partiel__isnull=True).aggregate(q=Max("calcule_le"))["q"]
    der = _journal().filter(action=ACTION_CALCUL, objet=mois).order_by("-ts").first()
    x = (der.apres or {}) if der and (le is None or der.ts > le) else {}
    out["le"] = le
    try:
        en_cours = bool(cache.get(VERROU_CHAINE))
    except Exception:  # noqa: BLE001 — cache en panne : l'heure du calcul suffit
        en_cours = False
    muettes = CC.sources_bloquantes(CC.dernieres_sources_non_lues(mois))
    attendu = _passage(maintenant, HEURE_CALCUL, MARGE_CALCUL)
    if en_cours:
        return {**out, "statut": EN_COURS, "motif": x.get("motif") if x.get("statut") != "ok" else None}
    if x and x.get("statut") != "ok":
        return {**out, "statut": ECHEC if x.get("statut") == "erreur" else INCOMPLET, "motif": x.get("motif"), "reprise_le": x.get("reprise_le")}
    if muettes:
        return {**out, "statut": INCOMPLET, "motif": " ; ".join(muettes)}
    if le is not None and le >= attendu:
        return {**out, "statut": OK}
    if le is None and C.objects.filter(envoye_le__gte=attendu).exists():      # mois précédent envoyé depuis : le suivant se calcule cette nuit
        return {**out, "statut": ATTENDU, "motif": "premier calcul du mois la nuit prochaine"}
    return {**out, "statut": JAMAIS if le is None else EN_RETARD, "jamais_lance": der is None or der.ts < attendu,
            "motif": "mois pas encore calculé" if le is None else f"pas de calcul depuis le {_quand(le)}"}


def _relancer_calcul(c: dict) -> str | None:
    """La tâche de la nuit n'est jamais partie (serveur arrêté) : elle est lancée maintenant. Une tâche partie a déjà ses propres reprises."""
    if c["statut"] not in (JAMAIS, EN_RETARD) or not c["jamais_lance"]:
        return None
    from fuel_tracking.tasks import chaine_comptable_quotidienne

    try:
        chaine_comptable_quotidienne.apply_async()
        return "relancé automatiquement"
    except Exception as e:  # noqa: BLE001 — file de tâches injoignable : dit dans l'alerte
        logger.error("Relance du calcul Fuel impossible (%s)", type(e).__name__)
        return "relance automatique impossible"


# ─── Contrôles ───────────────────────────────────────────────────────────────────────────────

class _Passage:
    """Un passage du contrôle : ce qui est trouvé, et ce qui n'a pas pu être vérifié."""

    def __init__(self, mois: str | None, au: date, relance: str | None = None):
        self.mois, self.au, self.relance = mois, au, relance
        self.problemes: list[dict] = []
        self.non_lues: set[str] = set()              # familles non vérifiées : leurs problèmes restent ouverts
        self.pannes: dict[str, tuple[str, str]] = {}  # famille → (libellé, motif), à signaler à l'IT
        self.avertissements: list[str] = []
        self.donnees: dict | None = None
        self.famille = ""

    def signaler(self, cle, groupe, titre, detail="", action="", nb=None, sites=(), famille=None, du_mois=True):
        self.problemes.append({"cle": f"{self.mois}:{cle}" if du_mois and self.mois else cle, "famille": famille or self.famille, "groupe": groupe, "titre": titre,
                               "detail": detail or None, "action": action or None, "nb": nb, "sites": list(sites)[:SITES_CITES], "mois": self.mois if du_mois else None})

    def a_des_lignes(self) -> bool:
        from fuel_tracking.models import LigneFinanceSite as L

        return bool(self.mois) and L.objects.filter(mois=self.mois).exists()


def _synchros(p: _Passage) -> None:
    from core.sync_freshness import A_JOUR, JAMAIS as JAMAIS_RECUE, sync_freshness

    for s in sync_freshness()["sources"]:
        if s["cle"].startswith("fuel_") and s["etat"] != A_JOUR:
            err = (s["derniere_execution"] or {}).get("statut") == "FAILED"
            p.signaler(f"synchro:{s['cle']}", IT, f"Synchronisation en retard : {s['libelle']}", du_mois=False,
                       detail="jamais réussie" if s["etat"] == JAMAIS_RECUE else f"dernier succès le {_quand(s['dernier_succes'])}, prévue {s['planification']}"
                              + (" ; dernière exécution en échec" if err else ""),
                       action="Vérifier la source et le worker des synchronisations Fuel")


def _calcul(p: _Passage) -> None:
    c = etat_calcul(p.mois)
    if c["statut"] == EN_COURS:
        if c["motif"]:      # un essai a déjà échoué cette nuit : le nouveau, encore en cours, ne règle rien
            p.signaler("calcul", IT, "Le calcul de la nuit a échoué", f"{c['motif']} ; nouvel essai en cours", "Aucune si ce nouvel essai réussit ; sinon vérifier le worker")
        else:
            p.non_lues.add(p.famille)
        return
    titres = {SANS_DEMARRAGE: "Clôture de départ pas importée", ECHEC: "Le calcul de la nuit a échoué", INCOMPLET: "Calcul de la nuit incomplet : une source n'a pas répondu",
              EN_RETARD: "Le calcul de la nuit n'a pas eu lieu", JAMAIS: "Le mois n'a jamais été calculé"}
    if c["statut"] in titres:
        suite = p.relance or (f"nouvel essai prévu le {_quand(datetime.fromisoformat(c['reprise_le']))}" if c["reprise_le"] else None)
        p.signaler("calcul", IT, titres[c["statut"]], " ; ".join(x for x in (c["motif"], suite) if x),
                   "Aucune si la reprise réussit ; sinon vérifier le worker, puis « Recalculer maintenant »" if suite else "Vérifier ENOC, Snowflake et le worker, puis « Recalculer maintenant »")


def _mails(p: _Passage) -> None:
    from core.mail import motif_mail_non_pret
    from fuel_tracking.services import cloture_mois as CL

    motif = motif_mail_non_pret()
    if motif:
        p.signaler("mail:serveur", IT, "Serveur mail non réglé", "aucune alerte, relance ni clôture ne peut partir", "Renseigner les réglages EMAIL_* du serveur", du_mois=False)
    if not CL.destinataires():
        p.signaler("mail:finance", IT, "Aucune adresse mail pour la Finance", "l'envoi de la clôture ne partirait à personne", "Renseigner FUEL_FINANCE_DESTINATAIRES", du_mois=False)
    for g, lib in GROUPES.items():
        if not destinataires(g):
            p.signaler(f"mail:{g}", IT, f"Aucune adresse mail pour les alertes « {lib} »", "ses alertes sont seulement visibles à l'écran",
                       "Renseigner FUEL_ALERTES_IT_DESTINATAIRES" if g == IT else f"Donner le rôle Fuel « {lib} » à un compte qui a une adresse mail", du_mois=False)


def _relances(p: _Passage) -> None:
    from fuel_tracking.services import relances_periodes_ouvertes as R

    for e in R.etat_relances(p.mois, p.au)["etapes"] if p.mois else ():
        if e["statut"] in ("non_partie", "manquee"):
            p.signaler(f"relance:{e['etape']}", IT, f"Relance des relevés {e['etape'].upper()} " + ("jamais partie" if e["statut"] == "manquee" else "pas encore partie"),
                       e["motif"] or "", "Régler le mail : la relance est réessayée chaque matin" if e["statut"] == "non_partie" else "Envoyer la liste à la main (Suivis Consommations, relances)")


def _cloture(p: _Passage) -> None:
    if not p.a_des_lignes():      # déjà dit par le contrôle du calcul
        p.non_lues.add(p.famille)
        return
    k = _cc().resume(p.mois)["controles"]
    for cle, (groupe, titre, action) in CLOTURE.items():
        x = k[cle]
        if not x["ok"]:
            litres = x.get("ecart_l")
            p.signaler(f"cloture:{cle}", groupe, titre, f"écart de {litres} L" if cle in ("cumul", "bilan") else f"{x.get('nb')} site(s) ; l'envoi à la Finance est bloqué",
                       action, x.get("nb"), x.get("sites") or ())


def _commandes(p: _Passage) -> None:
    from fuel_tracking.models import FuelCommandeCycle
    from fuel_tracking.services import commande_cycle as C

    for c in FuelCommandeCycle.objects.filter(gelee=False):
        motif = C.recalcul_requis(c)
        if motif:
            p.signaler(f"commande:{c.mois}", FUEL_MANAGER, f"Commande de {libelle_mois(c.mois)} à recalculer", motif, "Page Commande : recalculer avant de valider", du_mois=False)


def _donnees(p: _Passage) -> None:
    from fuel_tracking.services import donnees_manquantes as DM
    from fuel_tracking.services import relances_periodes_ouvertes as R

    if not p.a_des_lignes():      # sans ligne enregistrée, l'audit referait tout le calcul
        p.non_lues.add(p.famille)
        return
    r = DM.collecter(p.mois, p.au)
    p.donnees = r
    p.avertissements += r["avertissements"]
    groupes = {DM.FM: FUEL_MANAGER, DM.ADMIN: IT}
    # sites déjà cités parmi les relevés à faire : les points « heures de marche » en donnent la cause, ce ne sont pas des sites en plus
    a_relever = {x["site_id"] for x in r["lignes"] if (x["theme"] == DM.RELEVES and x["genre"].startswith("relevé absent, conso non calculable"))
                 or (x["theme"] == DM.ENOC and x["genre"].startswith("Relevé à faire"))}
    for s in r["sections"]:
        fam = f"{p.famille}/{s['cle']}"
        if s["nd"]:
            p.non_lues.add(fam)
            p.pannes[fam] = (s["titre"], s["nd"])
            continue
        if s["cle"] == DM.BLOCAGES:
            continue
        for g in s["genres"]:
            fichier = s["cle"] == DM.FICHIERS and g["priorite"] <= 3 and not g["genre"].startswith("Synchronisation")
            if g["genre"] in GENRES_IGNORES or not (g["priorite"] <= 2 or fichier or g["genre"] in GENRES_SIGNALES):
                continue
            if g["genre"].startswith("Fichier de gardiennage") and p.au < R.bornes(p.mois)[0]:
                continue      # il arrive en fin de mois : attendu à partir de J−3, comme la relance des relevés
            ls = [x for x in r["lignes"] if x["theme"] == s["cle"] and x["genre"] == g["genre"]]

            def commun(k, ls=ls):
                return next((v for v, _n in Counter(x[k] for x in ls if x[k]).most_common(1)), "")

            qui = commun("qui")
            tete = commun("detail") if fichier else f"{g['sites']} site(s)" + (f", {g['litres']:,.0f} L".replace(",", " ") if g["litres"] else "")
            deja = len({x["site_id"] for x in ls} & a_relever) if s["cle"] == DM.THEORIQUE else 0
            redite = "" if not deja else "déjà comptés dans les relevés à faire" if deja == g["sites"] else f"dont {deja} déjà comptés dans les relevés à faire"
            detail = " ; ".join(x for x in (tete, redite, commun("consequence")) if x)
            p.signaler(f"donnee:{s['cle']}:{g['genre']}", groupes.get(qui, ENERGY_DESK), g["genre"][:1].upper() + g["genre"][1:], detail,
                       commun("ou") + (f" (avec : {qui})" if qui == DM.DATA else ""), g["sites"] or None, g["exemples"], fam)


def _regles(p: _Passage) -> None:
    """Contrôles de la clôture de décembre 2026, lancés comme en ligne de commande : une règle demandée par le Fuel Manager qui ne passe plus."""
    if p.mois != MOIS_REGLES or not p.a_des_lignes():
        if p.mois == MOIS_REGLES:
            p.non_lues.add(p.famille)
        return
    from fuel_tracking.management.commands.verifier_corrections_decembre import Command

    ko: list[tuple[str, str, str]] = []
    c = Command(stdout=io.StringIO(), stderr=io.StringIO(), no_color=True)

    def dire(ok, ref, lib, det=""):
        c.n["INFO" if ok is None else "OK" if ok else "KO"] += 1
        if ok is False and ref.strip() not in REGLES_DEJA_DITES:
            ko.append((ref.strip(), lib, det))

    c.dire = dire
    try:
        c.handle(mois=p.mois, fin_analyse="2026-12-09", csv_ge_arret=None)
    except SystemExit:      # sa façon de dire « au moins un KO »
        pass
    for ref, lib, det in ko:
        # « Contrôle interrompu » : le détail est un message d'erreur, jamais recopié
        p.signaler(f"regle:{ref}:{lib}", IT, f"Contrôle de la clôture en échec : {lib}", "contrôle interrompu, voir le journal du serveur" if ref == "—" else det[:300],
                   "Prévenir l'équipe EnerTrack : une règle de la clôture n'est plus respectée")


CONTROLES = (("synchros", "Synchronisations", _synchros), ("calcul", "Calcul de la nuit", _calcul), ("mails", "Adresses mail", _mails),
             ("relances", "Relances des relevés", _relances), ("cloture", "Envoi à la Finance", _cloture), ("commandes", "Commandes", _commandes),
             ("donnees", "Données manquantes", _donnees), ("regles", "Règles de la clôture", _regles))


def controler(mois: str | None, au: date, relance: str | None = None) -> _Passage:
    """Tous les contrôles, chacun à part : une panne n'arrête pas les autres et ne règle aucun problème."""
    p = _Passage(mois, au, relance)
    for i, (code, lib, f) in enumerate(CONTROLES):
        p.famille, n = code, len(p.problemes)
        try:
            f(p)
        except SoftTimeLimitExceeded:
            del p.problemes[n:]
            reste = CONTROLES[i:]
            p.non_lues |= {c for c, _l, _f in reste}
            p.pannes[code] = (" ; ".join(x for _c, x, _f in reste), "temps maximal dépassé")
            break
        except Exception as e:  # noqa: BLE001
            logger.error("Contrôle quotidien Fuel, %s : %s", code, type(e).__name__)
            del p.problemes[n:]
            p.non_lues.add(code)
            p.pannes[code] = (lib, _erreur(e))
    p.famille = "controle"
    for fam, (lib, motif) in p.pannes.items():
        p.signaler(f"controle:{fam}", IT, f"Contrôle impossible : {lib}", motif, "Voir le journal du serveur ; les problèmes déjà connus restent ouverts")
    return p


# ─── Suivi d'un jour à l'autre ───────────────────────────────────────────────────────────────

def dernier() -> tuple[datetime | None, dict]:
    o = _journal().filter(action=ACTION_CONTROLE).order_by("-ts").first()
    return (o.ts, o.apres or {}) if o else (None, {})


def fusionner(avant: dict, p: _Passage) -> tuple[list[dict], list[dict]]:
    """(problèmes ouverts, problèmes réglés à annoncer). Un problème garde la date où il est apparu et celle de son mail."""
    auj = p.au.isoformat()
    connus = {x["cle"]: x for x in avant.get("problemes") or []}
    # réglé hier mais mail non parti : si le problème revient, il n'a jamais été dit réglé, il est donc resté ouvert pour son responsable
    attente = {x["cle"]: x for x in avant.get("regles") or [] if x.get("signale_le") and not x.get("dit")}
    ouverts, vus = [], set()
    for x in p.problemes:
        if x["cle"] in vus:
            continue
        vus.add(x["cle"])
        y = connus.get(x["cle"]) or attente.get(x["cle"]) or {}
        ouverts.append({**x, "depuis": y.get("depuis") or auj, "signale_le": y.get("signale_le"), "non_verifie": False})
    regles = [x for c, x in attente.items() if c not in vus]
    for c, x in connus.items():
        if c in vus:
            continue
        clos = x.get("mois") and x["mois"] != p.mois           # le mois ouvert a changé : l'ancien est parti à la Finance
        if not clos and any(x["famille"] == f or x["famille"].startswith(f + "/") for f in p.non_lues):
            ouverts.append({**x, "non_verifie": True})
        else:
            regles.append({**x, "regle_le": auj, "dit": False, "fin": "mois envoyé à la Finance" if clos else "réglé"})
    return ouverts, regles


# ─── Mails ───────────────────────────────────────────────────────────────────────────────────

def destinataires(groupe: str) -> list[str]:
    """IT : adresses réglées dans l'environnement. Les autres : comptes actifs du rôle Fuel, sinon les destinataires des relances."""
    if groupe == IT:
        return list(getattr(settings, "FUEL_ALERTES_IT_DESTINATAIRES", []) or [])
    from django.contrib.auth import get_user_model

    from fuel_tracking import droits_fuel as DF

    role = DF.FUEL_MANAGER if groupe == FUEL_MANAGER else DF.ENERGY_DESK_LOCAL
    comptes = get_user_model().objects.filter(is_active=True, role_fuel=role).exclude(email="").values_list("email", flat=True)
    return sorted({e for e in comptes if e}) or list(getattr(settings, "FUEL_RELANCE_DESTINATAIRES", []) or [])


def _ligne(x: dict) -> list[str]:
    out = [f"- {x['titre']}" + (f" : {x['detail']}" if x.get("detail") else "")]
    if x.get("sites"):
        reste = (x.get("nb") or len(x["sites"])) - len(x["sites"])
        out.append(f"  Sites : {', '.join(x['sites'])}" + (f" et {reste} autre(s)" if reste > 0 else ""))
    if x.get("action"):
        out.append(f"  À faire : {x['action']}")
    return out


def message(groupe: str, nouveaux: list[dict], regles: list[dict], deja: int, mois: str | None, au: date, joint: bool = False) -> tuple[str, str]:
    quoi = [f"{len(nouveaux)} point(s) à traiter"] if nouveaux else []
    quoi += [f"{len(regles)} réglé(s)"] if regles else []
    corps = ["Bonjour,", "", f"Contrôle du Fuel du {au:%d/%m/%Y}" + (f", mois de {libelle_mois(mois)}." if mois else "."), ""]
    if nouveaux:
        corps += ["À traiter :", *(y for x in nouveaux for y in _ligne(x)), ""]
    if regles:
        corps += ["Réglé :", *(f"- {x['titre']}" + (f" ({x['fin']})" if x.get("fin") not in (None, "réglé") else "") for x in regles), ""]
    if deja:
        corps += [f"{deja} autre(s) point(s) déjà signalé(s) restent ouverts.", ""]
    if joint:
        corps += ["Le classeur joint donne la liste complète des données manquantes, site par site.", ""]
    corps += [f"État complet : {(getattr(settings, 'FRONTEND_URL', '') or '').rstrip('/')}/modules/suivi-carburant/configuration", "",
              "Un point est signalé une seule fois, puis une fois quand il est réglé. Message automatique EnerTrack."]
    return f"[EnerTrack] Fuel : {', '.join(quoi)}", "\n".join(corps)


def alerter(ouverts: list[dict], regles: list[dict], p: _Passage, envoyer: bool = True) -> dict:
    """Un mail par responsable, s'il a du nouveau. Un problème n'est marqué « signalé » que si le mail est parti ; sinon il repart demain."""
    from django.core.mail import EmailMessage

    from core.mail import motif_mail_non_pret

    non_pret, auj, out = motif_mail_non_pret(), p.au.isoformat(), {}
    for g in GROUPES:
        miens = [x for x in ouverts if x["groupe"] == g]
        nouveaux = [x for x in miens if not x.get("signale_le")]
        finis = [x for x in regles if x["groupe"] == g and x.get("signale_le") and not x.get("dit")]
        dest = destinataires(g)
        r = {"statut": RIEN, "nouveaux": len(nouveaux), "regles": len(finis), "destinataires": len(dest), "motif": None}
        out[g] = r
        if not nouveaux and not finis:
            continue
        if not getattr(settings, "FUEL_ALERTES_MAIL_ACTIF", True):
            r.update(statut=DESACTIVE, motif="alertes par mail arrêtées (FUEL_ALERTES_MAIL_ACTIF)")
        elif not dest:
            r.update(statut=SANS_DESTINATAIRE, motif="aucune adresse mail pour ce responsable")
        elif non_pret:
            r.update(statut=NON_PRET, motif=non_pret)
        elif not envoyer:
            r.update(statut=SIMULE)
        else:
            classeur = None
            if g != IT and p.donnees and any(x["famille"].startswith("donnees/") for x in nouveaux):
                try:
                    from fuel_tracking.services import donnees_manquantes as DM

                    classeur = DM.excel(p.donnees)
                except Exception as e:  # noqa: BLE001 — l'alerte part quand même
                    logger.error("Classeur des données manquantes non joint (%s)", type(e).__name__)
            sujet, corps = message(g, nouveaux, finis, len(miens) - len(nouveaux), p.mois, p.au, classeur is not None)
            m = EmailMessage(sujet, corps, settings.DEFAULT_FROM_EMAIL, dest)
            if classeur:
                m.attach(f"enertrack_donnees_manquantes_{p.mois}.xlsx", classeur, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            try:
                m.send(fail_silently=False)
            except Exception as e:  # noqa: BLE001 — réessayé demain ; le texte de l'erreur peut contenir des adresses
                logger.error("Alerte Fuel non partie (%s) : %s", g, type(e).__name__)
                r.update(statut=MAIL_ECHEC, motif=f"le serveur mail a refusé l'envoi ({type(e).__name__})")
                continue
            r["statut"] = ENVOYE
            for x in nouveaux:
                x["signale_le"] = auj
            for x in finis:
                x["dit"] = True
    return out


# ─── Passage du matin et écran ───────────────────────────────────────────────────────────────

def executer(au: date | None = None, enregistrer: bool = True) -> dict:
    """Contrôle complet. `enregistrer=False` : essai à blanc, ni mail, ni relance du calcul, ni trace."""
    debut = timezone.now()
    au = au or timezone.localdate()
    mois = _cc().mois_ouvert()
    relance = _relancer_calcul(etat_calcul(mois)) if enregistrer else None
    p = controler(mois, au, relance)
    ouverts, regles = fusionner(dernier()[1], p)
    mails = alerter(ouverts, regles, p, enregistrer)
    ordre = {g: i for i, g in enumerate(GROUPES)}
    r = {"le": au.isoformat(), "mois": mois, "duree_s": round((timezone.now() - debut).total_seconds()), "relance_calcul": relance,
         "problemes": sorted(ouverts, key=lambda x: (ordre[x["groupe"]], x["depuis"], x["cle"])), "regles": regles, "mails": mails,
         "avertissements": p.avertissements, "non_verifies": sorted(p.non_lues)}
    if enregistrer:
        _journal().create(utilisateur="contrôle quotidien", action=ACTION_CONTROLE, objet=mois or "", apres=r)
    return r


def etat() -> dict:
    """Bloc « État du Fuel » : calcul, synchronisations et envoi lus maintenant, points ouverts du dernier contrôle. Lecture seule."""
    from core.mail import motif_mail_non_pret
    from core.sync_freshness import A_JOUR, sync_freshness
    from fuel_tracking.services import cloture_mois as CL

    maintenant = timezone.now()
    mois = _cc().mois_ouvert()
    autorise, blocages = CL.envoi_autorise(mois) if mois else (False, ["clôture de départ pas encore importée"])
    blocages = [b for b in blocages if not b.startswith(CL.ENVOI_TROP_TOT)]      # la date a son champ : ce n'est pas un point à régler
    sources = [{"cle": s["cle"], "libelle": s["libelle"], "a_jour": s["etat"] == A_JOUR, "dernier_succes": s["dernier_succes"], "planification": s["planification"]}
               for s in sync_freshness(maintenant)["sources"] if s["cle"].startswith("fuel_")]
    ts, x = dernier()
    prevu = _passage(maintenant, HEURE_CONTROLE, timedelta(0)) + timedelta(days=1)
    mails = x.get("mails") or {}
    return {
        "genere_le": maintenant, "mois": mois, "mois_libelle": libelle_mois(mois), "calcul": etat_calcul(mois, maintenant), "sources": sources,
        "envoi": {"autorise": autorise, "blocages": blocages, "possible_le": CL.date_gel_finance(mois) + timedelta(days=1) if mois else None},
        "mail": {"pret": motif_mail_non_pret() is None, "motif": motif_mail_non_pret(), "actif": bool(getattr(settings, "FUEL_ALERTES_MAIL_ACTIF", True)),
                 "groupes": [{"code": g, "libelle": lib, "destinataires": len(destinataires(g)), "statut": (mails.get(g) or {}).get("statut"),
                              "motif": (mails.get(g) or {}).get("motif")} for g, lib in GROUPES.items()]},
        "controle": {"le": ts, "prochain_le": prevu, "en_retard": ts is not None and ts < _passage(maintenant, HEURE_CONTROLE, MARGE_CONTROLE),
                     "problemes": x.get("problemes") or [], "regles": [y for y in x.get("regles") or [] if y.get("regle_le") == x.get("le")],
                     "avertissements": x.get("avertissements") or []}}

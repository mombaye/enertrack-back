"""Données manquantes d'un mois (demande du 29/12/2026) : pour chaque site, ce qu'il manque pour calculer et certifier la conso du
mois, la dernière valeur connue, la conséquence sur le chiffre, où la saisir et quel rôle s'en charge.

LECTURE SEULE. Aucun second calcul : les chiffres et les motifs viennent de la chaîne comptable (lignes Finance du mois), des règles
de borne du moteur (`valeur_borne`, `lire_ticket`) et de l'onglet « Contrôle des données ENOC ». Si le mois n'a pas encore été
calculé, il l'est ici sans rien enregistrer. Aucune requête Snowflake, aucune synchronisation lancée ; ENOC n'est lu que par les
fonctions qui le lisent déjà.

Une source illisible donne « n.d. » avec son motif, jamais une liste vide présentée comme « rien ne manque »."""
from __future__ import annotations

import io
import logging
import math
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import date, timedelta
from unittest import mock

from django.db.models import Count, Max, Q
from django.utils import timezone

from fuel_tracking.services import chaines_stock as cs

logger = logging.getLogger(__name__)

BLOCAGES, RELEVES, DEPART, THEORIQUE, CUVES, ENOC, PERTES, REFERENTIEL, FICHIERS = (
    "blocages", "releves", "depart", "theorique", "cuves", "enoc", "pertes", "referentiel", "fichiers")
THEMES = {
    BLOCAGES: "Ce qui bloque l'envoi à la Finance",
    RELEVES: "Relevé de fin de mois et certification",
    DEPART: "Stock de départ",
    THEORIQUE: "Heures de marche et conso théorique",
    CUVES: "Capacité de cuve absente",
    ENOC: "Anomalies à corriger dans ENOC",
    PERTES: "Vols, vidanges et écarts déclarés",
    REFERENTIEL: "Référentiel du site",
    FICHIERS: "Fichiers et synchronisations",
}
PRIORITES = {1: "bloque l'envoi à la Finance", 2: "site non calculable ou absent du calcul", 3: "conso estimée, incomplète ou non certifiable", 4: "information"}
COLONNES = (("priorite", "Priorité"), ("theme_libelle", "Thème"), ("site_id", "Site"), ("site_name", "Nom"), ("region", "Région"),
            ("donnee", "Donnée manquante"), ("derniere_valeur", "Dernière valeur connue"), ("derniere_date", "Date"),
            ("anciennete_j", "Ancienneté (jours)"), ("litres", "Litres concernés"), ("consequence", "Conséquence sur le chiffre du mois"),
            ("ou", "Où la saisir / quoi demander"), ("qui", "À qui (rôle)"), ("detail", "Détail"))

ED_LOCAL, FM, ADMIN, DATA = "Energy Desk local", "Fuel Manager", "Administrateur EnerTrack", "Équipe data (supervision des sites)"
OU_RELEVE = "ENOC : relevé de terrain ou relevé de gardien (ou fichier de gardiennage, page Configuration)"
OU_CUVE = "Configuration → cuves du site, ou prochain fichier « Base cuves »"
OU_GE = "Configuration → référentiel des GE, ou prochain fichier « Base GE »"
FICHIERS_SUIVIS = ("LOLIFORCE", "SCSS", "CLOSING", "BASE_GE", "BASE_CUVES", "FIABILITE_CAPTEURS", "TARGET_FUEL", "TERRAIN_MENSUEL")
GARDIENNAGE = {"LOLIFORCE": "Loliforce", "SCSS": "SCSS"}
RETARD_RECEPTION_J = 5      # jours récents pas reçus au complet pour le parc : au-delà, l'audit le dit en tête
RETARD_SNOWFLAKE_J = 2      # heures de marche : au-delà, le retard est signalé (la synchro relit la veille)
MESURES_MAX = 3             # mesures non retenues citées par site
CALCUL = "python manage.py calculer_chaine_comptable --mois"


def _cc():
    from fuel_tracking.services import chaine_comptable as CC

    return CC


def _j(d: date | None) -> str:
    return "n.d." if d is None else f"{d:%d/%m/%Y}"


def _dates(js) -> str:
    """Jours regroupés : « 05/12 au 08/12, 10/12 »."""
    groupes: list[list[date]] = []
    for j in sorted(js):
        if groupes and (j - groupes[-1][1]).days == 1:
            groupes[-1][1] = j
        else:
            groupes.append([j, j])
    txt = [f"{a:%d/%m}" if a == b else f"{a:%d/%m} au {b:%d/%m}" for a, b in groupes]
    return ", ".join(txt[:6]) + (f" et {len(txt) - 6} autre(s) période(s)" if len(txt) > 6 else "")


@contextmanager
def _sans_appel_externe():
    """Calcul à blanc : ni synchronisation Snowflake lancée, ni targets lus dans Snowflake (mêmes neutralisations que les commandes de
    diagnostic). `targets_sf` entière est remplacée, pour ne pas garder un résultat vide dans le cache des écrans ; le target n'entre
    pas dans la conso. Pour la commande seulement : le remplacement vaut pour tout le processus."""
    from fuel_tracking.services import stock_initial_sources as SI

    with mock.patch.object(SI, "request_fact_days", lambda days: None), mock.patch.object(SI, "targets_sf", lambda mois: ({}, None)):
        yield


def _erreur(e: Exception) -> str:
    """Motif affichable d'une panne : le type seulement (un message technique peut contenir une adresse ou un identifiant)."""
    return f"lecture impossible ({type(e).__name__})"


def _journal(quoi: str, e: Exception) -> None:
    """Le lieu et le type de l'erreur seulement : ni son message, ni la pile, qui peuvent citer un identifiant de connexion."""
    tb = e.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    logger.error("Audit des données manquantes, %s : %s (%s:%s)", quoi, type(e).__name__,
                 tb.tb_frame.f_code.co_filename.rsplit("/", 1)[-1] if tb else "?", tb.tb_lineno if tb else "?")


class _Audit:
    def __init__(self, mois: str, au: date):
        CC = _cc()
        self.mois, self.au = mois, au
        a, m = CC._am(mois)
        self.d0, self.fin = date(a, m, 1), cs.dernier_jour(a, m)
        self.lo = self.fin - timedelta(days=cs.FENETRE_AVANT_J)      # fenêtre du relevé de fin de mois (§ 3.1)
        self.hi = self.fin + timedelta(days=cs.FENETRE_APRES_J)
        self.lignes: list[dict] = []
        self.sections = {k: {"cle": k, "titre": v, "resume": [], "nd": None} for k, v in THEMES.items()}
        self.avertissements: list[str] = []
        self.fiches: dict[str, dict] = {}
        self.finance: list[dict] = []
        self.resume_mois: dict = {}
        self.calcul: dict = {"calculable": False, "origine": None, "motif": None}
        self.enoc: dict | None = None
        self.heures_au: date | None = None
        self.completes: set[str] = set()            # jours sans conso théorique (`_sans_litres`) : complétés par le calcul,
        self.refus: dict[str, str] = {}             # refusés avec leur cause,
        self.incertains: dict[str, str] = {}        # ou en attente d'heures

    # ── outils ──
    def ajouter(self, theme, site, donnee, priorite, consequence="", ou="", qui="", valeur=None, jour=None, detail=None, litres=None, genre=None):
        f = self.fiches.get(site) or {}
        self.lignes.append({
            "theme": theme, "theme_libelle": THEMES[theme], "genre": genre or donnee, "site_id": site,
            "site_name": (f.get("nom") if site else "Tout le parc") or None, "region": f.get("region") or None, "donnee": donnee,
            "derniere_valeur": valeur, "derniere_date": jour.isoformat() if jour else None,
            "anciennete_j": (self.au - jour).days if jour else None, "litres": None if litres is None else round(float(litres), 1),
            "consequence": consequence, "ou": ou, "qui": qui, "priorite": priorite, "detail": detail or None})

    def dire(self, theme, texte):
        self.sections[theme]["resume"].append(texte)

    def etape(self, theme, f):
        """Une source en panne rend son thème « n.d. » avec le motif ; les autres thèmes sont quand même donnés."""
        n = len(self.lignes)
        try:
            f()
        except Exception as e:  # noqa: BLE001 — une panne est dite, jamais remplacée par une liste vide ou à moitié remplie
            _journal(theme, e)
            del self.lignes[n:]
            self.sections[theme].update(nd=_erreur(e), resume=[])
            self.avertissements.append(f"{THEMES[theme]} : n.d., {_erreur(e)}")

    # ── données communes ──
    def charger(self):
        from core.models import Site
        from fuel_tracking.models import DemarrageChaineStock as Dem, LigneFinanceSite as L

        CC = _cc()
        self.dems = {d.site_id: d for d in Dem.objects.all()}
        self.base_ge = CC.sites_base_ge()
        zones = dict(Site.ZONE_CHOICES)
        for s, nom, z in Site.objects.values_list("site_id", "name", "zone"):
            self.fiches[s.upper()] = {"nom": nom, "region": zones.get(z), "zone": zones.get(z)}
        for s, d in self.dems.items():
            f = self.fiches.setdefault(s, {"zone": None})
            f["nom"], f["region_cloture"] = d.site_name or f.get("nom"), d.region or None
            f["region"] = d.region or f.get("region")
        self._relire_gardiens()
        try:
            quand = L.objects.filter(mois=self.mois).aggregate(q=Max("calcule_le"))["q"]
            if quand is not None:
                r = CC.resume(self.mois, limite=None)
                origine = f"lignes Finance enregistrées, calculées le {timezone.localtime(quand):%d/%m/%Y à %H:%M}"
            else:
                with _sans_appel_externe():
                    r = CC.calculer_mois(self.mois, au=self.au, persister=False)
                r = CC.resume(self.mois, r["lignes"], limite=None)
                origine = "mois pas encore calculé : calculé maintenant, rien n'est enregistré"
        except CC.ChaineIndisponible as e:
            self.calcul["motif"] = str(e)
            return
        except Exception as e:  # noqa: BLE001
            _journal("calcul du mois", e)
            self.calcul["motif"] = _erreur(e)
            return
        self.enregistre, self.calcule_le = quand is not None, quand
        self.finance, self.resume_mois = r["lignes"], r
        self.calcul = {"calculable": True, "origine": origine, "motif": None}
        # sites suivis par le calcul : ni « sans cuve », ni écartés (livraison sur un site sans GE ni cuve)
        self.suivis = {x["site_id"]: x for x in self.finance if x.get("statut_stock") != cs.PAS_DE_BILAN and not x.get("hors_ge")}
        self.caps = CC._capacites(set(self.suivis))
        self.gel = max(self.au, CC.gel_de(self.mois))
        for s, x in self.suivis.items():        # bilans du site qui touchent le mois : (relevé de départ, relevé de fin ou None)
            c = x.get("certification") or {}
            self.bilans[s] = [(date.fromisoformat(b["debut"]), date.fromisoformat(b["fin"])) for b in (x.get("passage") or {}).get("bilans") or []] + (
                [(self.fin - timedelta(days=c["jours"]), None)] if c.get("statut") == cs.PERIODE_OUVERTE else [])
        try:
            from fuel_tracking.services.sites_boostes import sites_boostes

            self.boostes = sites_boostes(self.d0, min(self.fin, self.au))
        except Exception as e:  # noqa: BLE001
            _journal("sites boostés", e)
            self.avertissements.append(f"Sites boostés (GE mobile) : n.d., {_erreur(e)} ; ils peuvent apparaître à tort comme à déclarer.")

    def _relire_gardiens(self):
        """Relevés de gardien saisis depuis la dernière lecture : ENOC est relu pour les jours récents gardés vides."""
        from fuel_tracking.services import stock_initial_sources as SI

        CC = _cc()
        try:
            self.gardiens_non_relus = bool(SI.relire_gardiens_vides({s for s, d in self.dems.items() if not CC.sans_cuve(d) or s in self.base_ge}, self.au))
        except Exception as e:  # noqa: BLE001
            _journal("relevés de gardien", e)
            self.gardiens_non_relus = True

    def nc(self, x) -> bool:
        return x.get("conso_declaree_l") is None

    def sans_theo(self, s) -> bool:
        x = self.suivis.get(s) or {}
        return self.nc(x) and x.get("conso_theorique_mois_l") is None

    def fin_lue(self, s) -> date | None:
        """Jour du relevé de fin retenu par le calcul, ou reçu depuis."""
        return self.arrives[s].jour if s in self.arrives else max((f for _d, f in self.bilans.get(s, ()) if f), default=None)

    def limite_second(self, s) -> date | None:
        """Site sans heures ni CPH, déjà relevé avant le dernier jour du mois : dernier jour où un second relevé le remplace encore."""
        f = self.fin_lue(s)
        return min(self.fin + (self.fin - f), self.hi) if self.sans_theo(s) and f and f < self.fin else None

    def quand_relever(self, s) -> str:
        """Dates utiles du relevé demandé. Sans heures ni CPH, les jours jusqu'au dernier du mois ne s'estiment pas : il faut un relevé ce
        jour-là ou après. Un second relevé ne remplace le premier que s'il est au moins aussi proche du dernier jour (`choisir_fin`)."""
        f, limite = self.fin_lue(s), self.limite_second(s)
        if limite:
            if self.au > limite:
                return f"trop tard pour un second relevé (il fallait le faire au plus tard le {limite:%d/%m})"
            return (f"second relevé {f'le {self.fin:%d/%m}, sinon' if self.au <= self.fin else 'dès que possible,'} au plus tard le {limite:%d/%m} "
                    f"(après, celui du {f:%d/%m} reste retenu)")
        if self.au > self.hi:
            return f"fenêtre du mois terminée le {self.hi:%d/%m} : prochain relevé possible du niveau de cuve"
        q = "niveau de cuve (cm et litres) et compteur horaire, relevés "
        if self.sans_theo(s):
            return q + (f"le {self.fin:%d/%m}, sinon au plus tôt après, jusqu'au {self.hi:%d/%m} ; un relevé fait avant le {self.fin:%d/%m} ne suffit pas"
                        if self.au <= self.fin else f"au plus tôt, jusqu'au {self.hi:%d/%m}")
        return q + f"entre le {max(self.lo, self.au):%d/%m} et le {self.hi:%d/%m}"

    def anomalies(self):
        from fuel_tracking.services import controle_enoc as K

        try:
            self.enoc = K.anomalies(self.mois, self.au)      # pas la copie d'une heure de l'écran : la collecte est en cours
        except Exception as e:  # noqa: BLE001
            _journal("contrôle ENOC", e)
            self.enoc_nd = _erreur(e)
            self.sections[ENOC]["nd"] = self.enoc_nd
            self.avertissements.append(f"{THEMES[ENOC]} : n.d., {self.enoc_nd}")
            return
        self.avertissements += self.enoc["avertissements"]
        self.sections[ENOC]["resume"] += self.enoc.get("notes") or []

    # ── 0. ce qui bloque l'envoi ──
    def blocages(self):
        k = self.resume_mois["controles"]
        par = {x["site_id"]: x for x in self.finance}
        for x in self.finance:
            neg = next((x[c] for c in ("conso_negative_l", "conso_declaree_l", "stock_fin_l", "stock_debut_l") if (x.get(c) or 0) < -cs.EPS_L), None)
            if neg is None and x.get("conso_negative_l") is None:
                continue
            # stock au 1er + entrées nettes déjà négatif : aucun relevé de fin ne peut lever le blocage
            sans_releve = sum(x.get(c) or 0 for c in ("stock_debut_l", "livraisons_l", "rajouts_retraits_l")) < -cs.EPS_L
            self.ajouter(BLOCAGES, x["site_id"], "Livraison ou retrait à corriger (conso négative)" if sans_releve else "Livraison ou relevé à corriger (conso négative)",
                         1, "conso du mois n.d., envoi à la Finance bloqué" + (" ; un relevé de cuve ne suffit pas" if sans_releve else ""),
                         "ENOC : saisir la livraison du mois oubliée, ou rejeter (sans le supprimer) le retrait faux" if sans_releve
                         else "ENOC : vérifier les livraisons du mois et le relevé de fin", ED_LOCAL, valeur=f"calcul : {cs._fmt(neg).replace('-', '−')}",
                         litres=neg, detail=(x.get("phrase") or "").split(". ")[0])
        for cle, donnee, ou, qui in (
                ("conso_nulle", "Heures de marche ou relevé (projection à 0 L/j sur un site qui a du carburant)", OU_RELEVE, ED_LOCAL),
                ("commentaires_manquants", "Commentaire de régularisation (plus de 50 L)", "Suivi Conso → Chaîne comptable, ligne du site", FM),
                ("bouclage_ligne", "Ligne Finance qui ne boucle pas", "relancer le calcul du mois", ADMIN),
                ("continuite", "Stock au 1er différent du stock figé", "relancer le calcul du mois", ADMIN)):
            c = k[cle]
            for s in c["sites"]:
                x = par.get(s) or {}
                self.ajouter(BLOCAGES, s, donnee, 1, "envoi à la Finance bloqué", ou, qui, litres=x.get("regularisation_cloture_l")
                             if cle == "commentaires_manquants" else None)
        for cle, lib in (("cumul", "cumul depuis le démarrage"), ("bilan", "bilan matière")):
            if not k[cle]["ok"]:
                self.ajouter(BLOCAGES, None, f"Contrôle « {lib} » en écart", 1, "envoi à la Finance bloqué", "relancer le calcul du mois", ADMIN,
                             litres=k[cle]["ecart_l"])

    # ── 1. relevé de stock réel ──
    def _mesures(self, sites: set[str]) -> tuple[dict, dict]:
        """({site: dernière mesure valable du mois}, {site: [(jour, texte, vraie mesure ?)] non retenus, avec le motif du moteur}).
        `arrives` reçoit les relevés de fin que le moteur retiendrait aujourd'hui (`choisir_fin`) : ils sont arrivés depuis le calcul."""
        from fuel_tracking.models import FuelStockObservation as Obs
        from fuel_tracking.services import stock_initial_sources as SI

        CC = _cc()
        d1 = min(self.hi, self.au)
        dernier: dict[str, cs.Borne] = {}
        refus: dict[str, list] = defaultdict(list)
        if not sites or d1 < self.d0:
            return dernier, refus
        for s, lst in CC._donnees_terrain(sites, self.d0, d1, self.gel).items():
            fin, _r = cs.choisir_fin(lst, self.bilans[s][-1][0], self.fin, self.caps.get(s))
            if fin is not None:
                self.arrives[s] = fin
            for d in lst:
                v, motif = cs.valeur_borne(d, self.caps.get(s))
                src = " ".join(x for x in (cs.LIBELLE_SOURCE.get(d.source, d.source), d.ref) if x)
                if v is None:
                    refus[s].append((d.jour, f"{src} : {motif}", any(z is not None for z in (d.stock_l, d.niveau_avant_l, d.niveau_apres_l))))
                    continue
                if s not in dernier or d.jour > dernier[s].jour:
                    dernier[s] = cs.borne_de(d, v)
                if d.jour < self.lo:
                    refus[s].append((d.jour, f"{src} : {cs._fmt(v)}, valable mais avant la fenêtre du {self.lo:%d/%m} au {self.hi:%d/%m}", True))
        for s, brut, t in CC.tickets_enoc(sites):
            jr = t.realise_le or t.valide_le or t.demande_le
            if s not in sites or jr is None or not self.d0 <= jr <= d1:
                continue
            _mv, do, motif = cs.lire_ticket(t, self.gel, CC.age_max_ticket())
            niveau = t.avant_l is not None or t.apres_l is not None
            if do is None:
                cause = str(brut["non_integration_cause"] or "").replace("_", " ").lower()
                refus[s].append((jr, f"Ticket {t.ref or 'sans numéro'} : {motif}" + (f" (ENOC : {cause})" if cause else ""), niveau))
            elif not t.ref:
                refus[s].append((jr, "Ticket sans numéro de demande ENOC : non lu par le calcul", niveau))
        for s, quand, cm, val, unite, etat, conv, raison in (
                Obs.objects.filter(source_type__in=("ENOC_TERRAIN", *GARDIENNAGE), site_id__in=sites, observation_datetime__date__range=(self.d0, d1))
                .filter(Q(validation_status="REJECTED") | Q(level_liters__isnull=True, declared_liters__isnull=True, estimated_liters__isnull=True))
                .values_list("site_id", "observation_datetime", "level_cm", "level_value", "level_unit", "validation_status", "conversion_message",
                             "validation_reason")):
            h = cm if cm is not None else val if unite == "CM" else None
            if etat == "REJECTED":
                refus[s.upper()].append((CC._jour(quand), f"Relevé rejeté : {(raison or 'motif non précisé')[:90]}", h is not None or val is not None))
            elif h is not None:
                refus[s.upper()].append((CC._jour(quand), f"Relevé : {float(h):g} cm non convertis en litres ({(conv or 'cuve à référencer')[:90]})", True))
                self.cm_sans_cuve.add(s.upper())
        gardes, err = SI._guard_readings({(s, j) for s in sites for j in CC._jours(self.d0, d1)}, False)     # cache seulement : déjà lus ci-dessus
        for (s, jr), g in (gardes or {}).items():
            if (g or {}).get("cm_sans_litres"):
                refus[str(s).upper()].append((jr, f"Relevé de gardien : {float(g['cm_sans_litres']):g} cm mesurés mais 0 L saisi", True))
        self.gardiens_non_lus = bool(err)
        return dernier, refus

    def releves(self):
        from fuel_tracking.models import FuelSiteDailyFacts as F
        from fuel_tracking.services import certification_terrain as CT
        from fuel_tracking.services import controle_enoc as K

        ouverts = {s: x for s, x in self.suivis.items() if (x.get("certification") or {}).get("statut") == cs.PERIODE_OUVERTE}
        dernier, refus = self._mesures(set(ouverts))
        capteur = {}
        for s, jr, v in (F.objects.filter(site_id__in=ouverts, fms_level_l__isnull=False, date__lte=self.au).order_by("site_id", "-date")
                         .distinct("site_id").values_list("site_id", "date", "fms_level_l")):
            capteur[s.upper()] = (jr, float(v))
        estime, absents = 0.0, []
        for s, x in ouverts.items():
            c = x["certification"]
            if s in self.arrives:
                a = self.arrives[s]
                self.ajouter(RELEVES, s, "Relevé de fin reçu depuis le calcul : calcul à relancer", 4, "conso encore estimée, ou n.d., tant que le calcul n'est "
                             "pas relancé", f"{CALCUL} {self.mois}", ADMIN, valeur=a.libelle.split(", ", 1)[-1], jour=a.jour, genre="relevé reçu depuis le calcul")
                continue
            absents.append(s)
            self.demandes.add(s)
            b = dernier.get(s)
            jr = b.jour if b else self.fin - timedelta(days=c["jours"])
            lib = b.libelle if b else c.get("dernier_releve") or ""
            if self.nc(x):
                p, cons = 2, f"conso du mois non calculable : {(x.get('phrase') or 'motif non précisé').split('. ')[0]}"
            else:
                p, cons = 3, (f"stock au {self.fin:%d/%m} estimé à {cs._fmt(x.get('stock_fin_l'))} et conso estimée à {cs._fmt(c.get('conso_estimee_l'))}, "
                              "non certifiés" + (" ; cuve vide probable" if x.get("cuve_vide") else ""))
                estime += c.get("conso_estimee_l") or 0
            det = []
            r = sorted(refus.get(s, ()), key=lambda y: y[0], reverse=True)
            for mesure, lib_r in ((True, "mesure trouvée mais non retenue"), (False, "livraison ou demande sans niveau saisi")):
                lot = [y for y in r if y[2] is mesure]
                if lot:
                    det.append(f"{lib_r} : " + " ; ".join(f"{y[0]:%d/%m} {y[1]}" for y in lot[:MESURES_MAX])
                               + (f" ; et {len(lot) - MESURES_MAX} autre(s)" if len(lot) > MESURES_MAX else ""))
            if s in capteur:
                det.append(f"Fuel Sensor : {cs._fmt(capteur[s][1])} le {_j(capteur[s][0])} (pour information, non utilisé par la règle)")
            self.ajouter(RELEVES, s, "Relevé de stock réel de fin de mois", p, cons, f"{OU_RELEVE} : {self.quand_relever(s)}", ED_LOCAL,
                         valeur=lib.split(", ", 1)[-1] or None, jour=jr, litres=None if self.nc(x) else c.get("conso_estimee_l"), detail=" · ".join(det),
                         genre="relevé absent, conso non calculable" if p == 2 else "relevé absent, conso estimée non certifiée")
        self.dire(RELEVES, f"{len(absents)} sites sur {len(self.suivis)} sans relevé réel entre le {self.lo:%d/%m} et le {min(self.hi, self.au):%d/%m} ; "
                           f"conso estimée non certifiée : {cs._fmt(estime)}")
        if absents:
            n_r = sum(1 for s in absents if any(y[2] for y in refus.get(s, ())))
            n_s = sum(1 for s in absents if refus.get(s) and not any(y[2] for y in refus[s]))
            self.dire(RELEVES, f"parmi eux : {n_r} ont une mesure dans le mois, mais non retenue (motif dans le détail) ; {n_s} ont seulement une livraison ou "
                               f"une demande sans niveau saisi ; {sum(1 for s in absents if s in capteur)} ont un niveau Fuel Sensor, donné pour "
                               "information : la règle ne l'utilise pas")
            n_t = sum(1 for s in absents if self.sans_theo(s))
            if n_t and self.au <= self.fin:
                self.dire(RELEVES, f"{n_t} site(s) sans heures ni CPH : relevé à faire le {self.fin:%d/%m} ou juste après, pas avant (sinon conso toujours n.d.)")
            muets = {y["site_id"] for y in (self.enoc or {}).get("lignes", ()) if y["type"] == K.MUET}
            if muets:
                self.dire(RELEVES, f"{len(muets)} sites avec GE n'ont aucune donnée ENOC depuis le {self.lo:%d/%m} (liste de relance)")
        if self.arrives:
            self.dire(RELEVES, f"{len(self.arrives)} relevé(s) reçu(s) depuis le calcul du {timezone.localtime(self.calcule_le):%d/%m à %H:%M}, pas encore "
                               f"compté(s) : relancer `{CALCUL} {self.mois}`" if self.calcule_le else f"{len(self.arrives)} relevé(s) à recalculer")
        if not self.enregistre:
            self.dire(RELEVES, "certification et relevés de fin estimés : n.d. tant que le calcul du mois n'est pas enregistré")
            return
        # relevé présent, mais estimé ou lié à une livraison non confirmée : la période est fermée, jamais certifiable
        bilans = list(CT.bilans_du_mois(self.mois))
        for b in bilans:
            if b.site_id in self.suivis and b.fin_jour and b.fin_non_certifiable:
                self.ajouter(RELEVES, b.site_id, "Relevé réel de fin (le relevé retenu n'est pas certifiable)", 3, "conso mesurée mais non certifiable",
                             OU_RELEVE if "estim" in b.fin_non_certifiable else "ENOC : clôturer la demande avec la quantité réalisée", ED_LOCAL,
                             valeur=cs._fmt(float(b.fin_stock_l)), jour=b.fin_jour, detail=b.fin_non_certifiable, genre="relevé retenu non certifiable")
        self.statuts = CT.statuts_par_site(self.mois)
        for b in bilans:
            if CT.statut_effectif(b) == (self.statuts.get(b.site_id) or {}).get("statut"):
                self.motifs[b.site_id] = " · ".join(x for x in (
                    f"bilan du {b.debut_jour:%d/%m} au {b.fin_jour:%d/%m}" if b.fin_jour else None,
                    f"écart {cs._fmt(float(b.ecart_l)).replace('-', '−')}, seuil {cs._fmt(float(b.seuil_l))}" if b.ecart_l is not None and b.seuil_l is not None else None,
                    b.motif) if x)
        self._impossibles(bilans)
        ou = "Suivi Conso, bilan du site : "
        for s, st in self.statuts.items():
            d = {CT.VARIATION_NEGATIVE: ("Livraison manquante dans ENOC, ou relevé à refaire", f"{ou}la cuve finit plus haut que tout ce qui y est entré",
                                         "variation de stock négative"),
                 cs.A_QUALIFIER: ("Décision sur l'écart du bilan", f"{ou}qualifier l'écart (vol, vidange, fuite ou erreur de relevé)", "écart à qualifier"),
                 cs.A_VALIDER_RESERVE: ("Validation du relevé converti en litres avec une cuve proposée",
                                        f"{ou}certifier avec réserve ou refuser ; ou valider la cuve dans Configuration", "conversion à valider (cuve proposée)"),
                 CT.A_RECERTIFIER: ("Nouvelle décision : les chiffres ont changé depuis", f"{ou}reprendre la décision", "bilan à recertifier")}.get(st["statut"])
            if d and s in self.suivis:
                self.ajouter(RELEVES, s, d[0], 3, "conso mesurée, mais pas encore certifiée", d[1], FM, detail=self.motifs.get(s), genre=d[2])

    def _impossibles(self, bilans):
        """Conso mesurée entre deux relevés plus forte que celle du GE en marche 24 h/24 : un relevé ou un mouvement est faux, ou du carburant a disparu."""
        total, sites = 0.0, set()
        for b in bilans:
            cph = ((self.suivis.get(b.site_id) or {}).get("theorique_hcph") or {}).get("cph_l_h")
            if not cph or not b.fin_jour or b.variation_retenue_l is None:
                continue
            v, plafond = float(b.variation_retenue_l), float(cph) * 24 * (b.fin_jour - b.debut_jour).days
            if v <= max(plafond, cs.SEUIL_FIXE_L):
                continue
            total, sites = total + v, sites | {b.site_id}
            self.ajouter(RELEVES, b.site_id, "Relevé ou mouvement à vérifier (conso mesurée impossible)", 3, "la conso du mois compte ces litres",
                         "ENOC : vérifier les niveaux et les quantités des tickets ; sinon, déclarer la perte", ED_LOCAL, valeur=cs._fmt(v), jour=b.fin_jour, litres=v,
                         detail=f"du {b.debut_jour:%d/%m} ({cs._fmt(float(b.debut_stock_l))}) au {b.fin_jour:%d/%m} ({cs._fmt(float(b.fin_stock_l))}), entrées "
                                f"{cs._fmt(float(b.entrees_l or 0)).replace('-', '−')} ; le GE en marche 24 h/24 prendrait {cs._fmt(plafond)} au plus", genre="conso mesurée impossible")
        if sites:
            self.dire(RELEVES, f"{len(sites)} site(s) avec une conso mesurée plus forte que le GE en marche 24 h/24 : {cs._fmt(total)}, à vérifier dans ENOC en priorité")

    # ── 2. stock de départ ──
    def depart(self):
        from fuel_tracking.models import FuelEnocQualifiedMovement as EQ

        CC = _cc()
        dem = CC.mois_demarrage()
        d1 = min(self.fin, self.au)
        # mêmes entrées que le moteur (`lire_ticket`) : livraisons, cartes et ponctions reçues ; un retrait n'est pas une livraison
        hors = {s for s in EQ.objects.exclude(execution_state="REJETEE").exclude(site_id_resolved__isnull=True).values_list("site_id_resolved", flat=True)
                .distinct() if s and s.upper() not in self.dems}
        livres, attente = Counter(), Counter()
        for s, _brut, t in CC.tickets_enoc(hors) if hors else ():
            mv = cs.lire_ticket(t, self.gel, CC.age_max_ticket())[0]
            if mv is not None and t.ref and mv.nature in cs.ENTREES and self.d0 <= mv.jour <= d1:
                livres[s] += mv.litres
                attente[s] += 0 if mv.confirmee else mv.litres
        absents = (self.base_ge | set(livres)) - set(self.dems)
        for s in sorted(absents):
            q = livres.get(s)
            if s in self.boostes and s not in self.base_ge:
                self.ajouter(DEPART, s, f"Stock au {dem} (site absent de la clôture)", 4, "GE mobile ou site boosté : sa conso est suivie à part",
                             "rien à saisir si le GE est mobile", FM, litres=q, genre="site boosté, absent de la clôture")
                continue
            self.ajouter(DEPART, s, f"Stock de clôture {dem} (site absent de l'import S5)", 2,
                         "site hors du calcul : ni stock, ni conso" + (f" ; {cs._fmt(q)} livrés ce mois-ci ne sont comptés nulle part" if q else ""),
                         "fichier de clôture (import S5) : ajouter la ligne du site avec son stock relevé et sa date", FM, litres=q,
                         detail=("site présent dans la Base GE" if s in self.base_ge else "site livré dans le mois, absent de la Base GE")
                         + (f" · dont {cs._fmt(attente[s])} de livraison non confirmée" if attente[s] else ""),
                         genre="site absent de la clôture de départ")
        for x in self.finance:      # contradiction entre les deux fichiers : un GE sans cuve ni stock n'a ni conso, ni relevé
            if x.get("statut_stock") == cs.PAS_DE_BILAN and x["site_id"] in self.base_ge:
                self.ajouter(DEPART, x["site_id"], "Cuve et stock du site (GE dans la Base GE, « sans cuve » dans la clôture)", 3,
                             "site compté sans stock ni conso", "relevé de niveau et dimensions de la cuve ; ou retirer le GE de la Base GE", ED_LOCAL,
                             genre="GE déclaré, mais « sans cuve » dans la clôture")
        for s, x in self.suivis.items():
            if self.nc(x) and "non figé" in (x.get("phrase") or ""):
                self.ajouter(DEPART, s, "Stock comptable figé du mois précédent", 2, "conso du mois non calculable", "relancer l'import de la clôture (S5)",
                             ADMIN, detail=x.get("phrase"))
            d = x.get("demarrage")
            if not d:
                continue
            jr = date.fromisoformat(d["ce"])
            vieux = d["age_ck_j"] > cs.CK_AGE_ALERTE_J
            if d["ck_estimee"]:
                self.ajouter(DEPART, s, "Relevé réel de départ (la valeur de la clôture est estimée)", 3, "le premier bilan ne peut pas être certifié",
                             OU_RELEVE, ED_LOCAL, valeur=cs._fmt(d["ck_l"]), jour=jr, genre="relevé de départ estimé",
                             detail=f"relevé vieux de {d['age_ck_j']} jours au départ" if vieux else None)
            elif vieux:
                self.ajouter(DEPART, s, f"Relevé de départ de moins de {cs.CK_AGE_ALERTE_J} jours", 3, "confiance très faible sur le début du mois",
                             "à compenser par un relevé réel de fin de mois", ED_LOCAL, valeur=cs._fmt(d["ck_l"]), jour=jr,
                             detail=f"relevé vieux de {d['age_ck_j']} jours au départ", genre="relevé de départ trop ancien")
        self.dire(DEPART, f"{len(self.dems)} sites dans la clôture de {dem} ; {len(absents)} sites de la Base GE ou livrés ce mois-ci n'y sont pas")

    # ── 3. conso théorique ──
    def _heures(self, sites: set[str]) -> dict[str, dict]:
        """Jours avec des heures de marche lisibles en base (0 h compris), jours de marche et jours avec une puissance, par site suivi.
        `heures_au` : dernier jour reçu pour la plupart des sites ; un jour livré pour quelques sites seulement ne compte pas encore."""
        from fuel_tracking.models import FuelSiteDailyFacts as F, FuelSiteInventory as INV
        from fuel_tracking.services.cph_engine import is_off_grid

        hors_reseau = {s.upper() for s, g in INV.objects.filter(site_id__in=sites).values_list("site_id", "grid_supply") if is_off_grid(g)}
        lo = min([self.d0 - timedelta(days=8)] + [d for bs in self.bilans.values() for d, _f in bs])
        jours: dict[str, set] = defaultdict(set)
        marche, puissance = defaultdict(set), set()
        for s, j, dse, dg, tr, red, *kw in F.objects.filter(site_id__in=sites, date__range=(lo, self.au - timedelta(days=1))).values_list(
                "site_id", "date", "dse_runtime_h", "dg_on_runtime_h", "tracker_runtime_h", "rectifier_slots", "rect_power_median_kw", "load_dc_w",
                "ge5_median_kw", "dg_production_kwh"):
            s = s.upper()
            lues = [v for v in (dse, dg, tr) if v is not None and 0 <= v <= 24]
            if (lues or ((red or 0) > 0 and s in hors_reseau)) and j not in jours[s]:
                jours[s].add(j)
            if self.d0 <= j <= self.fin:
                if any(lues):
                    marche[s].add(j)
                if any((v or 0) > 0 for v in kw):
                    puissance.add(s)
        self.heures_au = _cc().jours_attendus(self.au)[0]        # même jour que le calcul
        if self.heures_au is None:
            return {}
        rec = _cc().reception_heures(self.au)
        attente = list(cs.jours(self.heures_au, self.au - timedelta(days=1)))
        for j in attente[-3:]:
            x = rec["jours"].get(j, (0, 0))
            self.dire(THEORIQUE, f"{j:%d/%m} : heures reçues pour {x[0]} site(s), dont {x[1]} avec le rapport du GE ; il en faut {math.ceil(rec['seuils'][0])} "
                                 f"et {math.ceil(rec['seuils'][1])} : jour pas encore compté")
        if len(attente) > RETARD_RECEPTION_J:
            self.avertissements.append(f"Heures de marche : aucun jour reçu au complet depuis le {self.heures_au:%d/%m/%Y}, soit {len(attente)} jours. "
                                       "Les bilans avec un jour manquant restent en attente : vérifier la synchronisation Snowflake.")
        b = min(self.fin, self.heures_au)
        return {s: {"jours": sum(1 for j in js if self.d0 <= j <= b), "marche": sum(1 for j in marche[s] if j <= b), "puissance": s in puissance,
                    "dernier": max(js), "dates": js} for s, js in jours.items() if js}

    def _sans_litres(self) -> dict[str, list[date]]:
        """Jours sans conso théorique des bilans du mois, tels que le calcul les a vus (`cs.etat_theorique`), et ce qu'il en a fait :
        `completes`, `refus` avec sa cause, `incertains` s'il attend encore des heures. Les derniers jours, pas encore reçus pour tout le
        parc, ne sont pas un manque du site."""
        out = {}
        for s, x in self.suivis.items():
            e = x.get("theorique")
            js = sorted({j for j in map(date.fromisoformat, (e or {}).get("jours", ())) if self.heures_au and j <= self.heures_au})
            if not js:
                continue
            out[s] = js
            if e["cause"] == cs.TH_ATTENTE:
                self.incertains[s] = e["cause"]
            elif e["cause"]:
                self.refus[s] = e["cause"]
            else:
                self.completes.add(s)
        return out

    def _maillons(self, sites: set[str], h: dict) -> dict[str, str]:
        """Pourquoi les litres ne se calculent pas malgré des heures : maillons vides (type de GE, puissance, courbe) et motif du moteur CPH."""
        from fuel_tracking.services.cph_service import compute_period
        from fuel_tracking.services.ge_info import sites_info

        if not sites or self.heures_au is None or self.heures_au < self.d0:
            return {}
        ge = sites_info(sites)
        motifs = {str(r["site_id"]).upper(): (r.get("motif_cph") or {}).get("detail") for r in
                  compute_period(self.d0, min(self.fin, self.heures_au), site_ids=sorted(sites), include_out_of_scope=False)}
        out = {}
        for s in sites:
            g = ge.get(s) or {}
            m = []
            if not g.get("type_ge"):
                m.append("type de GE")
            else:
                if not g.get("prp_kw"):
                    m.append("puissance du GE (kVA)")
                elif len(g["prp_kw"]) > 1:
                    m.append(f"{len(g['prp_kw'])} GE sur le site : GE en service à préciser")
                if not any(g.get("courbes_cph") or ()):
                    m.append("courbe CPH du modèle")
            if not (h.get(s) or {}).get("puissance"):
                m.append("puissance appelée (redresseur, load DC ou GE)")
            det = f"manque : {', '.join(m)}" if m else "type, puissance et courbe présents : à vérifier dans le contrôle CPH"
            mot = motifs.get(s) if s in motifs else "site absent de l'inventaire des GE (Snowflake)"
            out[s] = det + (f" · moteur CPH : {mot}" if mot else "")
        return out

    def theorique(self):
        from fuel_tracking.models import FuelSiteDailyFacts as F

        h = self._heures(set(self.suivis))
        if self.heures_au is None:
            self.sections[THEORIQUE]["nd"] = "aucune heure de marche en base pour les sites suivis"
            self.avertissements.append(f"{THEMES[THEORIQUE]} : n.d., {self.sections[THEORIQUE]['nd']}")
        ecoules = max((min(self.fin, self.heures_au) - self.d0).days + 1, 0) if self.heures_au else 0
        trous = self._sans_litres()
        cas: dict[str, tuple] = {}
        for s, x in self.suivis.items():
            if self.nc(x) and "non figé" in (x.get("phrase") or ""):
                continue        # le stock de départ manque : thème précédent
            meth, v = x.get("conso_theorique_methode") or "", x.get("conso_theorique_mois_l")
            jours = (h.get(s) or {}).get("jours", 0)
            if v is None and "voit le GE tourner" in meth:
                cas[s] = ("contredit", "Heures de marche ou CPH fiables (GE vu en marche, mais 0 L calculé)")
            elif v is None and ("alors que le site a reçu" in meth or "alors que la cuve contient" in meth):
                cas[s] = ("zero", "Heures de marche ou CPH (carburant en cuve ou livré, mais 0 L calculé)")
            elif v is None and not jours:
                cas[s] = ("sans_heures", "Heures de marche du GE (aucune source ce mois-ci)")
            elif v is None:
                cas[s] = ("sans_cph", "CPH du GE (les heures sont là, pas les litres)")
            elif s in self.refus:           # bloque la certification : dit avant une simple reprise de taux
                cas[s] = ("trou", f"Heures de marche ou CPH de {len(trous[s])} jour(s)")
            elif meth == cs.LIBELLE_CPH_PRECEDENT:
                cas[s] = ("repris", "Heures de marche du mois (taux du mois précédent repris)")
            elif meth.startswith("taux du dernier bilan"):
                cas[s] = ("taux", "Heures de marche ou CPH (taux du dernier bilan mesuré repris)")
            elif s in trous:
                cas[s] = ("incertain" if s in self.incertains else "complete", f"Heures de marche ou CPH de {len(trous[s])} jour(s)")
            elif self.heures_au and jours < ecoules:
                cas[s] = ("jours", "Jours d'heures de marche")
        muets = {s for s in cas if not (h.get(s) or {}).get("dernier")}
        avant = {s.upper(): d for s, d in F.objects.filter(site_id__in=muets, date__lte=self.au).filter(
            Q(dse_runtime_h__isnull=False) | Q(dg_on_runtime_h__isnull=False) | Q(tracker_runtime_h__isnull=False)).values("site_id")
            .annotate(d=Max("date")).values_list("site_id", "d")} if muets else {}
        # jours manquants : les heures y sont-elles (il manque alors le CPH ou l'inventaire), ou pas ?
        lus = {s: [j for j in js if j in (h.get(s) or {}).get("dates", ())] for s, js in trous.items()}
        sans_litres = {s for s, (c, _d) in cas.items() if c not in ("jours", "sans_heures") and (c not in ("trou", "complete", "incertain") or lus[s])}
        try:
            pourquoi = self._maillons(sans_litres, h)
        except Exception as e:  # noqa: BLE001
            _journal("motifs CPH", e)
            pourquoi = {}
            self.dire(THEORIQUE, f"motif CPH par site : n.d., {_erreur(e)}")
        genres = {"contredit": "GE vu en marche mais 0 L", "zero": "site ravitaillé mais 0 L", "sans_heures": "aucune heure de marche",
                  "sans_cph": "heures présentes, CPH impossible", "repris": "taux du mois précédent repris", "taux": "taux du dernier bilan repris",
                  "trou": "jours sans heures ou sans CPH : bilan non certifiable même avec un relevé",
                  "complete": "jours sans heures ou sans CPH, complétés par le calcul : ne bloquent plus la certification",
                  "incertain": "jours sans heures ou sans CPH : effet sur la certification n.d.", "jours": "jours d'heures manquants"}
        for s, (c, donnee) in cas.items():
            x, hs = self.suivis[s], h.get(s) or {}
            jours = hs.get("jours", 0)
            cov = f"{jours} jour(s) sur {ecoules} avec des heures" + (f", dont {hs['marche']} en marche" if hs.get("marche") else "") if self.heures_au else None
            if c == "jours":
                p, cons = 4, f"{ecoules - jours} jour(s) sans heures : conso théorique ramenée au mois à partir des jours connus"
            elif c == "complete":
                p, cons = 4, f"{len(trous[s])} jour(s) complété(s) par le calcul : conso théorique moins précise, la certification n'est plus bloquée"
            elif c == "incertain":
                p, cons = 4, f"effet sur la certification n.d. : {self.incertains[s]}"
            elif c == "trou":
                p, cons = 3, f"bilan non certifiable, même avec un relevé de fin : {self.refus.get(s, cs.TH_PEU)}"
            elif self.nc(x):
                f = self.fin_lue(s)
                if s in self.arrives and f >= self.fin:
                    p, cons = 3, f"relevé du {f:%d/%m} reçu depuis le calcul : conso calculable après un nouveau calcul, mais pas certifiable"
                elif self.limite_second(s):
                    p, cons = 2, f"relevé du {f:%d/%m} reçu, mais les jours jusqu'au {self.fin:%d/%m} ne sont pas estimables : conso du mois non calculable"
                elif "non estimable" in (x.get("phrase") or ""):
                    p, cons = 2, "conso du mois non calculable : ni relevé de fin, ni conso théorique"
                else:
                    p, cons = 2, f"conso du mois non calculable : {(x.get('phrase') or 'motif non précisé').split('. ')[0]}"
            elif x.get("conso_theorique_mois_l") is None and x.get("taux_projection_source") and not self.fin_lue(s):
                p, cons = 3, f"conso projetée avec le {x['taux_projection_source']}, en attendant un relevé ; écart avec la théorique non mesurable"
            elif x.get("conso_theorique_mois_l") is None:
                p, cons = 3, ("conso théorique du mois n.d. ; celle du bilan est complétée par le calcul" if s in self.completes
                              else "écart avec la théorique non mesurable : la conso ne peut pas être certifiée")
            else:
                p, cons = 3, f"conso théorique du mois ({cs._fmt(x['conso_theorique_mois_l'])}) reprise d'une autre période"
            compteur = "relever le compteur horaire du GE dans ENOC (relevé de terrain ou de gardien)"
            ou, qui = ((f"supervision du site à rétablir (Snowflake) ; en attendant, {compteur}", DATA) if c in ("sans_heures", "jours", "repris", "taux")
                       else (OU_GE, "Energy Desk Manager local"))
            if c in ("trou", "complete", "incertain"):
                ou, qui = (OU_GE, "Energy Desk Manager local") if len(lus[s]) == len(trous[s]) else (
                    "supervision du site : heures de ces jours à renvoyer dans Snowflake", DATA)
            if p == 2 and self.limite_second(s):
                ou, qui = f"ENOC : {self.quand_relever(s)} ; ou {ou}", f"{ED_LOCAL} ; {qui}"
            elif p == 2 and c == "zero":      # même consigne que la Vue d'ensemble : seul un relevé dit si le GE a tourné
                ou, qui = f"{OU_RELEVE} : {self.quand_relever(s)} ; vérifier aussi les heures de marche et le CPH du GE", ED_LOCAL
            der = hs.get("dernier") or avant.get(s)
            manque = [j for j in trous.get(s, ()) if j not in lus[s]]
            jrs = None if c == "sans_heures" else " ; ".join(y for y in (
                f"sans heures : {_dates(manque)}" if manque else None, f"heures sans litres : {_dates(lus[s])}" if lus.get(s) else None) if y)
            self.ajouter(THEORIQUE, s, donnee, p, cons, ou, qui, valeur="heures de marche" if der else "aucune heure en base", jour=der,
                         detail=" · ".join(y for y in (jrs, cov, pourquoi.get(s)) if y), genre=genres[c])
        if any("theorique" not in x for x in self.suivis.values()):
            self.avertissements.append("Mois calculé avec une version précédente : jours sans conso théorique n.d. Relancer "
                                       "calculer_chaine_comptable, puis l'audit.")
        if trous:
            n_h = sum(len(js) - len(lus[s]) for s, js in trous.items())
            n_l = sum(map(len, lus.values()))
            self.dire(THEORIQUE, f"{len(trous)} site(s) ont des jours sans conso théorique : {n_h} jour(s) sans heures, {n_l} jour(s) avec des heures mais "
                                 f"sans litres ; {len(self.completes)} site(s) complétés par le calcul, {len(self.refus)} non"
                                 + (f", {len(self.incertains)} n.d. pour l'instant" if self.incertains else ""))
            for cause, k in Counter([*self.refus.values(), *self.incertains.values()]).most_common():
                self.dire(THEORIQUE, f"pourquoi : {cause} : {k} site(s)")
        limites = [d for d in map(self.limite_second, cas) if d and d >= self.au]
        if limites:
            self.dire(THEORIQUE, f"{len(limites)} site(s) sans heures ni CPH relevé(s) avant le {self.fin:%d/%m} : second relevé à faire, au plus tard le "
                                 f"{min(limites):%d/%m} pour les plus pressés (date de chaque site dans le classeur)")
        if self.heures_au:
            pleins = sum(1 for s in self.suivis if (h.get(s) or {}).get("jours", 0) >= ecoules)
            self.dire(THEORIQUE, f"heures en base jusqu'au {_j(self.heures_au)} : "
                                 + (f"{pleins} sites sur {len(self.suivis)} ont leurs {ecoules} jours" if ecoules else "aucun jour du mois reçu au complet"))

    # ── 4. cuves ──
    def cuves(self):
        sans = [s for s in self.suivis if not self.caps.get(s)]
        for s in sans:
            cm = s in self.cm_sans_cuve
            self.ajouter(CUVES, s, "Capacité et dimensions de la cuve", 3 if cm else 4,
                         ("un relevé en cm de ce mois n'a pas pu être converti en litres" if cm else
                          "un relevé impossible (au-dessus de la capacité) n'est pas détecté ; un relevé en cm ne donne pas de litres"),
                         f"{OU_CUVE} : capacité de la plaque, dimensions", ED_LOCAL, genre="relevé en cm non converti" if cm else "capacité absente")
        self.dire(CUVES, f"{len(self.suivis) - len(sans)} sites sur {len(self.suivis)} ont une capacité de cuve")

    # ── 5. anomalies ENOC ──
    def anomalies_enoc(self):
        from fuel_tracking.services import controle_enoc as K

        ici = {  # type → (priorité, conséquence, où)
            K.REFUSE: (4, "le niveau du ticket ne sert pas de relevé ; la quantité livrée est comptée", "ENOC : corriger les niveaux avant et après"),
            K.RECENT: (3, "quantité approuvée comptée, conso non certifiable", "ENOC : clôturer la demande avec la quantité réalisée"),
            K.ANCIEN: (3, "livraison non comptée : la conso peut être sous-estimée", "ENOC : clôturer ou rejeter la demande"),
            K.NON_INTEGRE: (3, "livraison non comptée : la conso peut être sous-estimée", "ENOC : corriger la cause indiquée"),
            K.SANS_REF: (3, "mouvement non compté", "ENOC : numéro de demande"),
            K.APRES_CLOTURE: (4, "peut manquer aux livraisons de novembre reçues par la Finance", "à vérifier dans la clôture de novembre"),
            K.PONCTION: (4, "ajout compté sans retrait en face : total du parc à vérifier", "ENOC : demande « Ponction retrait » du site source"),
            K.COMPTEUR: (4, "heures de marche de terrain non fiables", "ENOC : relire le compteur horaire"),
            K.CONTREDIT: (3, "relevé non retenu", "ENOC : corriger les litres du relevé"),
            K.FUTUR: (3, "donnée datée après aujourd'hui, non utilisée", "ENOC : corriger la date"),
            K.RELEVE: (3, "stock ramené à 0 ou conso non estimable", OU_RELEVE),
        }
        nb, litres, sites, vus_ailleurs = Counter(), Counter(), defaultdict(set), 0
        for y in self.enoc["lignes"]:
            nb[y["type"]] += 1
            litres[y["type"]] += abs(y["quantite_l"] or 0)
            sites[y["type"]].add(y["site_id"])
            if y["type"] not in ici:
                continue            # négatifs : thème « blocages » ; sans mois : pertes ; sans GE ni cuve : référentiel ; muets : relevés
            p, cons, ou = ici[y["type"]]
            if y["type"] == K.RELEVE and y["site_id"] in self.suivis:
                if y["site_id"] in self.arrives or y["site_id"] in self.demandes:
                    vus_ailleurs += 1
                    continue        # relevé reçu depuis le calcul, ou déjà demandé au thème « relevés »
                p = 2 if self.nc(self.suivis[y["site_id"]]) else 3
                ou = f"{OU_RELEVE} : {self.quand_relever(y['site_id'])}"
            self.ajouter(ENOC, y["site_id"], K.TYPES[y["type"]].split(" : ")[0], p, cons, ou, ED_LOCAL, valeur=y["valeur"],
                         jour=date.fromisoformat(y["jour"]) if y["jour"] else None, litres=y["quantite_l"],
                         detail=" · ".join(z for z in (y["ref"], y["motif"]) if z), genre=K.TYPES[y["type"]])
        self.par_type = [{"type": t, "libelle": lib, "nombre": nb[t], "sites": len(sites[t]), "litres": round(litres[t], 1), "exemples": sorted(sites[t])[:20],
                          "bloque_envoi": t == K.NEGATIF} for t, lib in K.TYPES.items()]
        if not getattr(self, "enregistre", True):
            self.dire(ENOC, "calcul du mois pas encore enregistré : les types « stock ou conso négatif », « relevé à faire » et « sans GE ni cuve » sont "
                            "comptés dans leurs thèmes, pas ici")
        ailleurs = vus_ailleurs + sum(v for k, v in nb.items() if k not in ici)
        self.dire(ENOC, f"{sum(nb.values())} lignes dans l'onglet Contrôle ENOC" + (f", dont {ailleurs} détaillées aux points 0, 1, 6 et 7" if ailleurs else "")
                        + f" ; un seul type bloque l'envoi : « {K.TYPES[K.NEGATIF].split(' : ')[0]} » "
                        f"({nb[K.NEGATIF]})")

    # ── 6. pertes déclarées ──
    def pertes(self):
        from fuel_tracking.services import controle_enoc as K
        from fuel_tracking.services import declarations_cloture as DC

        CC = _cc()
        if self.enoc is None:
            self.dire(PERTES, f"déclarations sans mois concerné : n.d., {self.enoc_nd}")
        for y in (self.enoc or {}).get("lignes", ()):
            if y["type"] == K.SANS_MOIS:
                self.ajouter(PERTES, y["site_id"], "Mois concerné de la déclaration", 3, "ni comptée en perte, ni en conso : écart inexpliqué possible",
                             "ENOC : champ « Mois concerné » de la déclaration", ED_LOCAL, valeur=y["nature"], litres=y["quantite_l"], detail=y["ref"],
                             genre="déclaration sans mois concerné")
        for y in DC.liste(self.mois)["lignes"]:
            if y["famille"] == "VOL" and y["compte"] and y["statut"] not in ("VALIDATED", "CLOSED"):
                self.ajouter(PERTES, y["site_id"], "Décision sur le vol ou la vidange déclaré", 3, "à instruire : pas encore déduit du stock comme perte",
                             "Suivi Conso → vols et vidanges du mois : valider ou rejeter", FM, valeur=y["nature"], litres=y["litres"],
                             jour=date.fromisoformat(y["detecte_le"]) if y["detecte_le"] else None, detail=y["code"], genre="vol ou vidange à instruire")
        v = CC.vols_a_instruire(self.mois)
        self.dire(PERTES, f"à instruire pour le mois : {v['declarations']} déclaration(s), {cs._fmt(v['litres'])}")

    # ── 7. référentiel ──
    def referentiel(self):
        from fuel_tracking.models import FuelSiteTarget
        from fuel_tracking.services.sites_boostes import A_REFERENTIEL
        from fuel_tracking.services.fuel_targets_calc import MOTIF_NON_FACTUREE, targets_for

        t = targets_for(self.mois)
        if t is None:
            self.dire(REFERENTIEL, "target fuel par site : n.d., aucun fichier « Fuel & Grid Targets » applicable au mois")
        else:
            autres = {s.upper() for s in FuelSiteTarget.objects.filter(is_active=True).values_list("site_id", flat=True)}
            non_fact = 0
            for s in self.suivis:
                p = t["sites"].get(s)
                if (p or {}).get("target_mensuel_l") is not None or s in autres:
                    continue
                if (p or {}).get("motif") == MOTIF_NON_FACTUREE:
                    non_fact += 1
                    continue
                self.ajouter(REFERENTIEL, s, "Target fuel du mois", 4, "comparaison avec le target n.d. ; la conso du mois n'est pas touchée",
                             "fichier « Fuel & Grid Targets » (page Configuration)", FM,
                             detail=(p or {}).get("motif") or f"site absent du fichier {t['fichier']}", genre="target absent")
            self.dire(REFERENTIEL, f"targets lus dans {t['fichier']} ; {non_fact} sites sans target attendu (redevance fuel non facturée)")
        for s, x in self.suivis.items():
            if not (x.get("region") or "").strip():
                z = (self.fiches.get(s) or {}).get("zone")
                self.ajouter(REFERENTIEL, s, "Région du site", 4, "site hors des totaux par région", "référentiel des sites, ou clôture (import S5)", ADMIN,
                             valeur=z, detail="région connue au référentiel des sites, absente de la clôture" if z else None, genre="région absente")
            if self.base_ge and s not in self.base_ge:
                self.ajouter(REFERENTIEL, s, "GE du site dans la Base GE", 4, "site calculé, mais hors du parc GE : type et puissance du GE inconnus", OU_GE,
                             "Energy Desk Manager local", genre="GE absent de la Base GE")
        if not self.base_ge:
            self.dire(REFERENTIEL, "GE absents de la Base GE : n.d., aucun fichier Base GE importé")
        n = tot = 0
        for x in self.finance:
            if not x.get("hors_ge"):
                continue
            q = sum(y["litres"] or 0 for y in x.get("mouvements") or [] if (y["litres"] or 0) > 0)
            n, tot = n + 1, tot + q
            boost = self.boostes.get(x["site_id"])
            if boost and A_REFERENTIEL not in boost["anomalies"] and not self.nc(x):
                self.ajouter(REFERENTIEL, x["site_id"], "Site boosté (GE mobile), sans GE ni cuve", 4, "conso suivie à part, dans les sites boostés",
                             "rien à saisir si le GE est mobile", FM, litres=q, detail=x.get("phrase"), genre="site boosté : conso suivie à part")
                continue
            self.ajouter(REFERENTIEL, x["site_id"], "GE ou cuve du site (livré, mais « sans GE ni cuve »)", 2 if self.nc(x) else 3,
                         "carburant reçu hors de la conso déclarée tant que la Base GE ne confirme pas un GE", OU_GE + " ; ou GE mobile à déclarer",
                         "Energy Desk Manager local", litres=q, detail=x.get("phrase"), genre="site sans GE ni cuve ravitaillé")
        if n:
            self.dire(REFERENTIEL, f"{n} sites « sans GE ni cuve » ont reçu {cs._fmt(tot)}")

    # ── 8. fichiers, imports, synchronisations ──
    def fichiers(self):
        from fuel_tracking.models import FuelImportBatch as B
        from fuel_tracking.services import sources_fuel as SF

        CC = _cc()
        s5 = SF.cloture_s5()
        prec = CC._mois(*cs.mois_precedent(*CC._am(self.mois)))
        if s5 is None:
            self.ajouter(FICHIERS, None, "Clôture de novembre (import S5)", 1, "aucun stock de départ : aucun chiffre du mois n'est calculable",
                         "commande importer_cloture_s5, avec le fichier de clôture reçu par la Finance", ADMIN)
        else:
            self.dire(FICHIERS, f"clôture de {s5['mois']} : importée le {timezone.localtime(s5['recu_le']):%d/%m/%Y}, {s5['sites']} sites, conso du mois sur "
                                f"{s5['sites_conso']}")
            if not s5["complet"] and prec == s5["mois"]:
                self.ajouter(FICHIERS, None, f"Conso de {s5['mois']} par site (colonne K de la clôture)", 4, "comparaison avec le mois précédent n.d. sur ces sites",
                             "réimporter la clôture S5 avec cette colonne", ADMIN, detail=f"{s5['sites'] - s5['sites_conso']} site(s) sans valeur")
        oct_ = CC._mois(*cs.mois_precedent(*CC._am(s5["mois"]))) if s5 else CC._mois(*cs.mois_precedent(*CC._am(prec)))
        c = SF.closings_par_mois().get(oct_)
        if c:
            self.dire(FICHIERS, f"clôture de {oct_} (comparaison) : {c['fichier']}")
        else:
            self.ajouter(FICHIERS, None, f"Clôture de {oct_}", 4, f"comparaison de {s5['mois'] if s5 else prec} avec {oct_} n.d.", "page Configuration → Closing", FM)
        types = dict(B.SourceType.choices)
        lots = list(B.objects.filter(source_type__in=FICHIERS_SUIVIS).exclude(status__in=("REJECTED", "FAILED")).order_by("source_type", "-received_at")
                    .distinct("source_type"))
        derniers = {b.source_type: b for b in lots}
        self.sources = []
        for t in FICHIERS_SUIVIS:
            b = derniers.get(t)
            self.sources.append({"source": types[t].split(" — ")[0].split(" (")[0], "type": "fichier", "derniere_date": CC._jour(b.received_at).isoformat() if b else None,
                                 "couvre": f"{_j(b.declared_period_start)} → {_j(b.declared_period_end)}" if b and b.declared_period_end else None,
                                 "sites_mois": None, "detail": f"{b.file_name} ({b.get_status_display().lower()})" if b else "aucun fichier"})
        for t, lib in (("BASE_GE", "Base GE"), ("BASE_CUVES", "Base cuves"), ("TARGET_FUEL", "Targets fuel par site")):
            if t not in derniers:
                self.ajouter(FICHIERS, None, f"Fichier « {lib} »", 4 if t == "TARGET_FUEL" else 3,
                             {"BASE_GE": "type et puissance des GE inconnus, parc GE non vérifiable", "BASE_CUVES": "relevés en cm non convertibles",
                              "TARGET_FUEL": "comparaison avec le target n.d."}[t], "page Configuration", FM)
        self._donnees_en_base(derniers)
        self.recus = [{"type": types.get(b.source_type, b.source_type).split(" — ")[0].split(" (")[0], "fichier": b.file_name, "recu_le": CC._jour(b.received_at).isoformat(),
                       "statut": b.get_status_display(), "lignes": b.rows_total, "acceptees": b.rows_accepted, "rejetees": b.rows_rejected}
                      for b in B.objects.filter(received_at__date__range=(self.d0, self.au)).exclude(source_type="ENOC").order_by("-received_at")]
        self.dire(FICHIERS, f"{len(self.recus)} fichier(s) importé(s) depuis le {_j(self.d0)}")
        self._synchros()

    def _donnees_en_base(self, derniers: dict) -> None:
        """Dernière date de chaque source enregistrée, et nombre de sites avec une donnée dans le mois. Les dates futures sont écartées."""
        from fuel_tracking.models import (FuelEnocQualifiedMovement as EQ, FuelMovement as MV, FuelSiteDailyFacts as F, FuelStockObservation as Obs)
        from fuel_tracking.services import declarations_pertes_enoc as DP

        CC = _cc()
        lim = min(self.fin, self.au)
        obs = Obs.objects.exclude(validation_status="REJECTED")
        for lib, qs, champ, site in (
                ("Tickets ENOC réalisés", EQ.objects.exclude(execution_state="REJETEE"), "actual_operation_at", "site_id_resolved"),
                ("Relevés de terrain ENOC", obs.filter(source_type="ENOC_TERRAIN"), "observation_datetime", "site_id"),
                *((f"Relevés de gardiennage {nom} (fichier)", obs.filter(source_type=t), "observation_datetime", "site_id") for t, nom in GARDIENNAGE.items()),
                ("Vols et vidanges déclarés dans ENOC", MV.objects.filter(source_type="ENOC", source_event_id__startswith=DP.PREFIXE).exclude(status="REJECTED"),
                 "movement_datetime", "site_id"),
                ("Heures de marche (Snowflake)", F.objects.filter(Q(dse_runtime_h__isnull=False) | Q(dg_on_runtime_h__isnull=False)), "date", "site_id"),
                ("Niveaux Fuel Sensor (Snowflake, information)", F.objects.filter(fms_level_l__isnull=False), "date", "site_id")):
            x = {"source": lib, "type": "base", "derniere_date": None, "couvre": None, "sites_mois": None, "detail": None}
            suf = "" if champ == "date" else "__date"
            try:
                a = qs.filter(**{f"{champ}{suf}__lte": self.au}).aggregate(d=Max(champ), n=Count(site, distinct=True, filter=Q(
                    **{f"{champ}{suf}__gte": self.d0, f"{champ}{suf}__lte": lim})))
            except Exception as e:  # noqa: BLE001
                x["detail"] = f"n.d. : {_erreur(e)}"
                self.avertissements.append(f"{lib} : n.d., {_erreur(e)}")
                self.sources.append(x)
                continue
            jr = CC._jour(a["d"])
            x.update(derniere_date=jr.isoformat() if jr else None, sites_mois=a["n"], detail=None if jr else "aucune donnée en base")
            self.sources.append(x)
            if champ == "date" and "Heures" in lib and jr and (self.au - jr).days > RETARD_SNOWFLAKE_J and jr < self.fin:
                self.ajouter(FICHIERS, None, "Heures de marche récentes (Snowflake)", 3, "les derniers jours manquent à la conso théorique de tous les sites",
                             "relancer la synchronisation des faits journaliers", ADMIN, valeur="dernier jour reçu", jour=jr)
        for t, nom in GARDIENNAGE.items():
            x = next((x for x in self.sources if x["type"] == "base" and f"gardiennage {nom} " in x["source"]), {})
            b = derniers.get(t)
            if x.get("sites_mois") == 0:
                # le dernier relevé lu, pas la période du fichier : une date mal saisie (2027) la rendait fausse
                fin_lot = b.declared_period_end if b and b.declared_period_end and b.declared_period_end <= self.au else None
                der = date.fromisoformat(x["derniere_date"]) if x.get("derniere_date") else fin_lot
                self.ajouter(FICHIERS, None, f"Fichier de gardiennage {nom} du mois", 3 if b else 4, "aucun relevé de cette société dans le mois",
                             f"page Configuration : fichier {nom} de {self.mois}", FM, valeur=b.file_name if b else "aucun fichier reçu",
                             jour=(der or CC._jour(b.received_at)) if b else None,
                             detail=(f"dernier relevé lu : {_j(der)}" if der else f"fichier reçu le {_j(CC._jour(b.received_at))}, sans relevé lu") if b else None)
        self.sources.append({"source": "Relevés de gardien ENOC", "type": "direct", "derniere_date": None, "couvre": None, "sites_mois": None,
                             "detail": "lus dans ENOC, gardés jusqu'à 24 h (jours récents relus par cet audit) ; pas de copie en base"})

    def _synchros(self) -> None:
        from core.sync_freshness import A_JOUR, JAMAIS, sync_freshness

        for s in sync_freshness()["sources"]:
            if not s["cle"].startswith("fuel_"):
                continue
            q = s["dernier_succes"]
            self.sources.append({"source": s["libelle"], "type": "synchronisation", "derniere_date": timezone.localtime(q).date().isoformat() if q else None,
                                 "couvre": None, "sites_mois": None, "detail": f"{s['planification']} · " + {A_JOUR: "à jour", JAMAIS: "jamais réussie"}.get(
                                     s["etat"], "en retard")})
            if s["etat"] != A_JOUR:
                self.ajouter(FICHIERS, None, f"Synchronisation « {s['libelle']} »", 3, "données récentes absentes du calcul", "relancer la synchronisation",
                             ADMIN, valeur="dernier succès" if q else "jamais réussie", jour=timezone.localtime(q).date() if q else None)

    def _non_certifies(self) -> None:
        """Aucun site mesuré et non certifié sans explication (statuts du compteur unique)."""
        from fuel_tracking.services import certification_terrain as CT

        dits = {x["site_id"] for x in self.lignes if x["priorite"] <= 3}
        for s, st in self.statuts.items():
            if st["certifie"] or s in dits or s in self.incertains or s not in self.suivis or st["statut"] == cs.PERIODE_OUVERTE:
                continue
            if st["statut"] == CT.NON_CERTIFIE:
                p, donnee, cons, genre = 4, "Rien : décision déjà prise", "bilan refusé ou contesté par le validateur", "non certifié par décision"
            elif st["statut"] == cs.NON_CALCULABLE and self.heures_au and (self.fin_lue(s) or self.fin) > self.heures_au:
                p, donnee, cons, genre = 4, "Heures de marche des derniers jours", "bilan contrôlé dès que ces heures arrivent", "heures des derniers jours attendues"
            else:
                p, donnee, cons, genre = 3, "Donnée à identifier (site non certifié)", "conso mesurée, mais non certifiable", "non certifié, autre motif"
            self.ajouter(RELEVES, s, donnee, p, cons, "rien à saisir" if p == 4 else "Suivi Conso, bilan du site", FM, detail=self.motifs.get(s), genre=genre)

    # ── ensemble ──
    def tout(self) -> dict:
        from fuel_tracking.services.cloture_mois import envoi_autorise
        from fuel_tracking.models import ClotureCarburantMois

        self.cm_sans_cuve: set[str] = set()
        self.suivis, self.sources, self.recus, self.par_type, self.enoc_nd = {}, [], [], [], None
        self.enregistre, self.calcule_le, self.gardiens_non_lus, self.gardiens_non_relus = False, None, False, False
        self.bilans: dict[str, list] = {}
        self.arrives: dict[str, cs.Borne] = {}
        self.demandes: set[str] = set()
        self.boostes: dict[str, dict] = {}
        self.statuts: dict[str, dict] = {}
        self.motifs: dict[str, str] = {}
        self.charger()
        if self.calcul["calculable"]:
            self.anomalies()
            for theme, f in ((BLOCAGES, self.blocages), (RELEVES, self.releves), (DEPART, self.depart), (THEORIQUE, self.theorique), (CUVES, self.cuves)):
                self.etape(theme, f)
            if self.enoc is not None:
                self.etape(ENOC, self.anomalies_enoc)
            for theme, f in ((PERTES, self.pertes), (REFERENTIEL, self.referentiel)):
                self.etape(theme, f)
        else:
            for t in THEMES:
                if t != FICHIERS:
                    self.sections[t]["nd"] = self.calcul["motif"]
            self.avertissements.append(f"Mois non calculable : {self.calcul['motif']}")
        self.etape(FICHIERS, self.fichiers)
        dits = {x["site_id"] for x in self.lignes if x["priorite"] <= 2}
        for s, x in self.suivis.items():        # aucun site non calculable sans explication
            if self.nc(x) and s not in dits:
                self.ajouter(RELEVES, s, "Donnée à identifier (site non calculable)", 2, "conso du mois non calculable", f"{OU_RELEVE} : {self.quand_relever(s)}",
                             ED_LOCAL, detail=x.get("phrase"), genre="non calculable, autre motif")
        self._non_certifies()
        if not any("relevés de gardien non lus" in a for a in self.avertissements):      # déjà dit par le contrôle ENOC
            if self.gardiens_non_lus:
                self.avertissements.append("Relevés de gardien ENOC non lus : un site relevé seulement par son gardien peut apparaître à tort sans relevé.")
            elif self.gardiens_non_relus:
                self.avertissements.append("ENOC n'a pas répondu : les relevés de gardien saisis depuis la dernière lecture peuvent manquer.")
        try:
            envoye = ClotureCarburantMois.objects.filter(mois=self.mois).first()
            motifs = [] if envoye else envoi_autorise(self.mois)[1]
        except Exception as e:  # noqa: BLE001
            envoye, motifs = None, [f"n.d. : {_erreur(e)}"]
        ordre = list(THEMES)
        self.lignes.sort(key=lambda x: (x["priorite"], ordre.index(x["theme"]), x["site_id"] or "", x["donnee"]))
        sections = []
        for k, sec in self.sections.items():
            ls = [x for x in self.lignes if x["theme"] == k]
            genres: dict[str, dict] = {}
            for x in ls:
                g = genres.setdefault(x["genre"], {"genre": x["genre"], "priorite": x["priorite"], "lignes": 0, "sites": set(), "litres": 0.0})
                g["lignes"] += 1
                g["priorite"] = min(g["priorite"], x["priorite"])
                g["litres"] += abs(x["litres"] or 0)
                if x["site_id"]:
                    g["sites"].add(x["site_id"])
            sections.append({**sec, "lignes": len(ls), "sites": len({x["site_id"] for x in ls if x["site_id"]}), "genres": sorted(
                ({**g, "sites": len(g["sites"]), "litres": round(g["litres"], 1), "exemples": sorted(g["sites"])} for g in genres.values()),
                key=lambda g: (g["priorite"], -g["lignes"]))})
        manquants = {x["site_id"] for x in self.lignes if x["site_id"] and x["priorite"] <= 3} | set(self.arrives)
        en_cours = self.d0 <= self.au <= self.fin
        r = self.resume_mois
        nc = r["controles"]["non_calculables"] if r else {"nb": None, "sites": []}
        certif = {**r["certification"], "par_statut": dict(Counter(x["libelle"] for x in self.statuts.values()).most_common())} if self.statuts else None
        return {
            "synthese": {
                "mois": self.mois, "au": self.au.isoformat(), "en_cours": en_cours, "jour": (self.au - self.d0).days + 1 if en_cours else None,
                "jours_mois": self.fin.day, "termine": self.au > self.fin, "heures_au": self.heures_au.isoformat() if self.heures_au else None,
                "releves_du": self.lo.isoformat(), "releves_au": self.hi.isoformat(), **self.calcul,
                "sites_chaine": len(self.finance) if self.calcul["calculable"] else None, "sites_suivis": len(self.suivis) if self.calcul["calculable"] else None,
                "sites_calcules": r.get("sites_calcules"), "sites_non_calculables": nc["nb"],
                "sites_non_calculables_sans_ge": sum(1 for s in nc["sites"] if s not in self.suivis), "releves_depuis_calcul": len(self.arrives),
                "sites_complets": len(set(self.suivis) - manquants - set(self.incertains)) if r else None,
                "conso_declaree_l": (r.get("totaux") or {}).get("conso_declaree_l"), "certification": certif,
                "envoye": bool(envoye), "blocages_envoi": motifs,
                "par_priorite": {p: {"libelle": lib, "lignes": sum(1 for x in self.lignes if x["priorite"] == p),
                                     "sites": len({x["site_id"] for x in self.lignes if x["priorite"] == p and x["site_id"]})} for p, lib in PRIORITES.items()}},
            "sections": sections, "lignes": self.lignes, "sources": self.sources, "fichiers_du_mois": self.recus, "enoc_par_type": self.par_type,
            "avertissements": list(dict.fromkeys(self.avertissements))}


def collecter(mois: str, au: date | None = None) -> dict:
    """{synthese, sections, lignes, sources, fichiers_du_mois, enoc_par_type, avertissements} ; rien n'est écrit en base."""
    return _Audit(mois, au or timezone.localdate()).tout()


# ── Exports ──
def _sur(v):
    """Texte venu d'ENOC ou d'un fichier : ni caractère invisible refusé par Excel, ni formule."""
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

    if not isinstance(v, str):
        return v
    v = ILLEGAL_CHARACTERS_RE.sub("", v)
    return "'" + v if v[:1] in ("=", "+", "-", "@") else v


def certification(s: dict) -> str:
    c = s["certification"]
    if not c:
        return "Certification : n.d. (aucun bilan enregistré pour ce mois)"
    return f"Certification : {c['sites_certifies']} site(s) certifié(s) sur {c['sites']} (" + " ; ".join(f"{k} : {n}" for k, n in c["par_statut"].items()) + ")"


def excel(r: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    s = r["synthese"]
    gras, blanc, bleu = Font(bold=True), Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F3864")
    wb = Workbook()
    ws = wb.active
    ws.title = "Résumé"

    def entete(f, rang, cols):
        for i, lib in enumerate(cols, 1):
            c = f.cell(rang, i, lib)
            c.font, c.fill, c.alignment = blanc, bleu, Alignment(wrap_text=True, vertical="center")

    ws.append([f"Données manquantes : {s['mois']} (au {date.fromisoformat(s['au']):%d/%m/%Y})"])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append([f"Mois en cours : jour {s['jour']} sur {s['jours_mois']}" if s["en_cours"] else "Mois terminé" if s["termine"] else "Mois pas encore commencé"])
    ws.append([_sur(s["origine"] or f"Mois non calculable : {s['motif']}")])
    for lib, k in (("Sites suivis (avec cuve)", "sites_suivis"), ("Sites avec une conso", "sites_calcules"), ("Sites non calculables", "sites_non_calculables"),
                   ("   dont sites sans GE ni cuve", "sites_non_calculables_sans_ge"), ("Relevés reçus depuis le calcul (à recalculer)", "releves_depuis_calcul"),
                   ("Sites sans aucun manque de priorité 1 à 3", "sites_complets"), ("Conso déclarée provisoire (L)", "conso_declaree_l")):
        ws.append([lib, "n.d." if s[k] is None or not s["calculable"] else s[k]])
    ws.append([])
    c = s["certification"]
    ws.append(["Certification (compteur unique)", "Sites"])
    entete(ws, ws.max_row, ("Certification (compteur unique)", "Sites"))
    if c:
        ws.append([f"Sites certifiés, sur {c['sites']}", c["sites_certifies"]])
        for lib, n in c["par_statut"].items():
            ws.append([f"   {lib}", n])
    else:
        ws.append(["n.d. : aucun bilan enregistré pour ce mois"])
    ws.append([])
    ws.append(["Envoi à la Finance"])
    ws.cell(ws.max_row, 1).font = gras
    for m in (["mois déjà envoyé"] if s["envoye"] else s["blocages_envoi"] or ["aucun blocage"]):
        ws.append([_sur(m)])
    ws.append([])
    ws.append(["Priorité", "Lignes", "Sites"])
    entete(ws, ws.max_row, ("Priorité", "Lignes", "Sites"))
    for p, x in s["par_priorite"].items():
        ws.append([f"{p} : {x['libelle']}", x["lignes"], x["sites"]])
    ws.append([])
    ws.append([])
    entete(ws, ws.max_row + 1, ("Thème", "Lignes", "Sites", "À savoir"))
    for x in r["sections"]:
        ws.append([x["titre"], "n.d." if x["nd"] else x["lignes"], "n.d." if x["nd"] else x["sites"], _sur(" ; ".join([*([x["nd"]] if x["nd"] else []), *x["resume"]]))])
    if r["avertissements"]:
        ws.append([])
        ws.append(["Avertissements"])
        ws.cell(ws.max_row, 1).font = gras
        for a in r["avertissements"]:
            ws.append([_sur(a)])
    ws.append([])
    ws.append(["« À collecter » : priorités 1 à 3. Les informations (priorité 4) sont dans les feuilles par thème. n.d. = donnée absente, jamais 0."])
    for c, w in (("A", 58), ("B", 14), ("C", 12), ("D", 110)):
        ws.column_dimensions[c].width = w

    def feuille(titre, lignes, cols):
        f = wb.create_sheet(titre[:31])
        f.append([""] * len(cols))
        entete(f, 1, [lib for _, lib in cols])
        for x in lignes:
            f.append([_sur(x.get(k)) for k, _ in cols])
        for i, (k, lib) in enumerate(cols, 1):
            f.column_dimensions[get_column_letter(i)].width = {"consequence": 60, "ou": 60, "detail": 70, "donnee": 46, "site_name": 24, "theme_libelle": 32}.get(
                k, max(12, min(30, len(lib) + 3)))
        f.freeze_panes = "A2"
        f.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{max(f.max_row, 1)}"

    feuille("À collecter", [x for x in r["lignes"] if x["priorite"] <= 3], COLONNES)
    titres = {BLOCAGES: "Blocages envoi", RELEVES: "Relevés et certification", DEPART: "Stock de départ", THEORIQUE: "Heures et CPH", CUVES: "Cuves",
              ENOC: "Anomalies ENOC", PERTES: "Pertes déclarées", REFERENTIEL: "Référentiel", FICHIERS: "Fichiers manquants"}
    cols = [c for c in COLONNES if c[0] != "theme_libelle"]
    for k, t in titres.items():
        feuille(t, [x for x in r["lignes"] if x["theme"] == k], cols)
    feuille("Sources", r["sources"], (("source", "Source"), ("type", "Type"), ("derniere_date", "Dernière date"), ("couvre", "Dates couvertes"),
                                       ("sites_mois", "Sites avec une donnée dans le mois"), ("detail", "Détail")))
    feuille("Fichiers du mois", r["fichiers_du_mois"], (("type", "Type"), ("fichier", "Fichier"), ("recu_le", "Reçu le"), ("statut", "Statut"),
                                                        ("lignes", "Lignes"), ("acceptees", "Acceptées"), ("rejetees", "Rejetées")))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

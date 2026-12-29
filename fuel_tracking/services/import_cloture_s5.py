"""Import de démarrage des deux chaînes de stock — addendum v1.2.1 § 4.7, lot S5.

Lit `Import_S5_cloture_novembre_2026.xlsx` (une ligne par site, colonnes repérées par leur en-tête, jamais par leur lettre) :
* CE (date du relevé final) et CK (stock à cette date) → borne terrain de départ (DemarrageChaineStock) ;
* CM (stock au dernier jour envoyé à la Finance) → SF_c figé (StockComptableFige), importé **tel quel**, jamais corrigé ;
* BG, « relevé postérieur », livraisons du 1er au CE déjà déclarées, état de fiabilisation.

Ré-import : sans effet si rien ne change ; les colonnes autres que CM peuvent être rafraîchies (ex. livraisons déjà
déclarées, à rafraîchir avec la version finale du suivi refueling) ; un CM différent d'un stock déjà figé fait
**refuser tout l'import** (la correction passe par une régularisation R6). Annulation possible tant que le mois suivant
n'a pas été envoyé à la Finance.

Clôture Excel du mois suivant (ex. décembre, si l'Excel reste officiel) : elle remplace le départ des chaînes. Les bilans et
lignes provisoires de ce mois sont retirés dans la même opération, sinon le mois d'après ne se calcule pas ; la conso par site
et les décisions retirées restent dans le journal (FuelValidationAudit). Un fichier incomplet est refusé."""
from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from fuel_tracking.services.chaines_stock import dernier_jour, mois_suivant

COLONNES = {  # clé → fragments d'en-tête (sans accents, minuscules), tous requis
    "site_id": ("site id",),
    "site_name": ("nom du site",),
    "region": ("region",),
    "ce": ("date de releve finale",),
    "ck": ("(ck)",),
    "cm": ("(cm)",),
    "bg": ("(bg)",),
    "posterieur": ("posterieur",),
    "declarees": ("deja declarees",),
    "etat": ("fiabilisation",),
    "fb": ("(fb)",),
}
# Bloc Finance du fichier reçu par la Finance (« Esco Senegal - Synthèse Conso Fuel Novembre 2026_Final »), donné par l'Energy
# Desk dans la demande de corrections du 28/12/2026 (P1-1). Conso et stock de fin sont recoupés avec les colonnes FB et CM.
SOURCE_FINANCE = "Esco Senegal - Synthèse Conso Fuel Novembre 2026_Final (demande de corrections du 28/12/2026, P1-1)"
LIGNES_FINANCE_CLOTUREES = {"2026-11": (
    ("estimation_conso_mois_l", "Estimation Conso Fuel NOVEMBRE 2026 Sites ESCO", 123054),
    ("estimation_stock_fin_l", "Estimation Stock fin NOVEMBRE 2026", 215457),
    ("estimation_stock_fin_prec_l", "Estimation Stock fin OCTOBRE 2026", 221298),
    ("estimation_livraison_l", "Estimation Livraison Fuel NOVEMBRE 2026", 192625),
    ("ecart_theorique_l", "Écart d'inventaire (Ecart Conso Théorique Vs Conso Variation de Stock)", 31584),
    ("vol_probable_l", "Probable Quantité volée (investigations à mener)", 35403))}
A_FIABILISER = "stock de fuel a fiabiliser"
OBLIGATOIRES = ("site_id", "ce", "ck", "cm")
SANS_CUVE = "site sans ge et sans cuve"
ACTION_DEPART = "DEPART_REMPLACE"      # journal : départ remplacé par la clôture du mois suivant (objet = mois remplacé)
MANQUANTS_AFFICHES = 100


class ImportS5Erreur(Exception):
    pass


def _norm(s) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return " ".join(s.lower().split())


def _num(v) -> float | None:
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace("\u202f", "").replace(" ", "").replace(",", "."))
    except ValueError:
        return None


def _date(v) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, str):
        for f in ("%d/%m/%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(v.strip()[:10], f).date()
            except ValueError:
                pass
    return None


def _dec(v: float | None) -> Decimal | None:
    return None if v is None else Decimal(str(round(v, 3)))


@dataclass
class Ligne:
    site_id: str
    site_name: str
    region: str
    ce: date
    ck: float
    cm: float
    bg: float | None
    posterieur: bool
    declarees: float
    etat: str
    fb: float | None = None

    @property
    def sans_cuve(self) -> bool:
        return _norm(self.etat) == SANS_CUVE


@dataclass
class Lecture:
    lignes: list[Ligne] = field(default_factory=list)
    erreurs: list[str] = field(default_factory=list)
    doublons_ignores: list[str] = field(default_factory=list)


def lire(chemin: str) -> Lecture:
    """Lit l'onglet « Import_S5 » (à défaut le premier). Erreurs bloquantes : colonne obligatoire absente, site en double,
    CE/CK/CM vides ou illisibles (jamais remplacés par 0)."""
    import openpyxl

    wb = openpyxl.load_workbook(chemin, read_only=True, data_only=True)
    ws = wb["Import_S5"] if "Import_S5" in wb.sheetnames else wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    entete = [_norm(c) for c in next(rows, ())]
    idx = {}
    for k, frags in COLONNES.items():
        i = next((i for i, h in enumerate(entete) if all(f in h for f in frags)), None)
        if i is not None:
            idx[k] = i
    out = Lecture()
    manquantes = [k for k in OBLIGATOIRES if k not in idx]
    if manquantes:
        out.erreurs.append(f"colonnes absentes : {', '.join(manquantes)}")
        return out
    vus: dict[str, tuple] = {}
    for n, r in enumerate(rows, start=2):
        g = lambda k: (r[idx[k]] if k in idx and idx[k] < len(r) else None)  # noqa: E731
        sid = str(g("site_id") or "").strip().upper()
        if not sid:
            continue
        ce, ck, cm = _date(g("ce")), _num(g("ck")), _num(g("cm"))
        cle = (ce, ck, cm, _num(g("bg")), _num(g("declarees")) or 0.0)
        if sid in vus:
            if vus[sid] == cle:   # copie à l'identique (ex. identifiant suivi d'une tabulation) : ignorée, signalée
                out.doublons_ignores.append(f"ligne {n} : {sid}")
            else:
                out.erreurs.append(f"ligne {n} : site {sid} en double avec d'autres valeurs")
            continue
        vus[sid] = cle
        manque = [x for x, v in (("CE", ce), ("CK", ck), ("CM", cm)) if v is None]
        if manque:
            out.erreurs.append(f"ligne {n} ({sid}) : {', '.join(manque)} vide ou illisible")
            continue
        out.lignes.append(Ligne(sid, str(g("site_name") or "").strip(), str(g("region") or "").strip(), ce, ck, cm,
                                _num(g("bg")), _norm(g("posterieur")) == "oui", _num(g("declarees")) or 0.0,
                                str(g("etat") or "").strip(), _num(g("fb"))))
    return out


def ck_estimee(dem) -> bool:
    """CK d'un site « Stock de Fuel à fiabiliser » : stock non confirmé dans la clôture, donc borne estimée (P1-10)."""
    return _norm(getattr(dem, "etat_fiabilisation", "")) == A_FIABILISER


def verrouiller_lignes_finance(mois: str, lignes: list[Ligne], user=None) -> dict:
    """Enregistre une fois le bloc Finance du mois clôturé. Une ligne déjà enregistrée n'est jamais modifiée."""
    from fuel_tracking.models import LigneFinanceCloture as LC

    attendues = LIGNES_FINANCE_CLOTUREES.get(mois, ())
    deja = set(LC.objects.filter(mois=mois).values_list("cle", flat=True))
    sommes = {"estimation_stock_fin_l": sum(x.cm for x in lignes)}
    if any(x.fb is not None for x in lignes):
        sommes["estimation_conso_mois_l"] = sum(x.fb or 0 for x in lignes)
    ecarts = [f"{lib} : {v} L, somme des sites du fichier {sommes[c]:.1f} L" for c, lib, v in attendues
              if c in sommes and abs(sommes[c] - v) > 1]
    if attendues and all(x.fb is None for x in lignes):
        ecarts.append("conso de novembre par site absente du fichier (colonne K, FB) : ancienne version, importer celle du 28/12/2026")
    n = 0
    for i, (c, lib, v) in enumerate(attendues):
        if c not in deja:
            LC.objects.create(mois=mois, cle=c, libelle=lib, valeur_l=Decimal(v), source=SOURCE_FINANCE, ordre=i, importe_par=user)
            n += 1
    return {"creees": n, "deja_verrouillees": len(deja), "ecarts": ecarts}


def sha256(chemin: str) -> str:
    h = hashlib.sha256()
    with open(chemin, "rb") as f:
        for b in iter(lambda: f.read(1 << 16), b""):
            h.update(b)
    return h.hexdigest()


def _controles_enoc(lignes: list[Ligne], j: date) -> dict:
    """Recoupement avec les livraisons ENOC (lecture seule) :
    * relevé après J : livraisons ENOC de ]J ; CE] comparées à la colonne « déjà déclarées » ;
    * relevé avant J : livraisons ENOC de ]CE ; J] — ni dans le total livré du mois (période de relevés close à CE) ni
      dans les livraisons du mois suivant (R2) : elles ressortiront en régularisation ; à vérifier avec le Fuel Manager."""
    try:
        from fuel_tracking.services.stock_projection import _tickets
    except Exception:  # noqa: BLE001
        return {"disponible": False}
    ids = {x.site_id for x in lignes if x.ce != j}
    if not ids:
        return {"disponible": True, "apres_j": [], "avant_j": []}
    try:
        t = _tickets(ids, min(min(x.ce for x in lignes), j), max(max(x.ce for x in lignes), j))
    except Exception as e:  # noqa: BLE001 — base ENOC illisible : le contrôle est signalé, l'import continue
        return {"disponible": False, "motif": str(e)[:200]}
    apres, avant = [], []
    for x in lignes:
        tk = t.get(x.site_id, [])
        if x.ce > j:
            enoc = sum(k.quantite_l for k in tk if j < k.jour <= x.ce and k.quantite_l > 0)
            if abs(enoc - x.declarees) > 0.5:
                apres.append({"site_id": x.site_id, "ce": x.ce.isoformat(), "fichier_l": x.declarees, "enoc_l": round(enoc, 1)})
        elif x.ce < j:
            enoc = sum(k.quantite_l for k in tk if x.ce < k.jour <= j and k.quantite_l > 0)
            if enoc > 0:
                avant.append({"site_id": x.site_id, "ce": x.ce.isoformat(), "livraisons_ce_j_l": round(enoc, 1)})
    return {"disponible": True, "apres_j": apres, "avant_j": avant}


def _nom(mois: str) -> str:
    from fuel_tracking.services.chaine_comptable import MOIS_FR

    return f"{MOIS_FR[int(mois[5:7]) - 1]} {mois[:4]}"


def _controler_changement_depart(mois: str, dem: str, lignes: list[Ligne], anciens: set[str]) -> None:
    """La chaîne peut-elle repartir de cette clôture ? Sinon refus, avec la solution : un départ à moitié changé bloque les calculs."""
    from fuel_tracking.models import ClotureCarburantMois as C

    if mois < dem:
        raise ImportS5Erreur(f"La chaîne démarre à la clôture de {_nom(dem)} : celle de {_nom(mois)} ne peut plus être importée. Pour y revenir, "
                             f"retirer d'abord l'import de {_nom(dem)} (importer_cloture_s5 --mois {dem} --annuler).")
    envoyes = list(C.objects.filter(mois__gt=dem).order_by("mois").values_list("mois", flat=True))
    if mois in envoyes:
        raise ImportS5Erreur(f"{_nom(mois).capitalize()} a déjà été envoyé à la Finance depuis EnerTrack : sa clôture Excel ne peut plus être "
                             "importée. Une correction passe par une régularisation du mois suivant (R6).")
    if envoyes:
        raise ImportS5Erreur(f"{_nom(envoyes[-1]).capitalize()} a été envoyé à la Finance depuis EnerTrack : ses bilans sont figés, la chaîne ne "
                             f"peut plus repartir d'une clôture Excel. Clôturer {_nom(mois)} dans EnerTrack.")
    suivant = "%04d-%02d" % mois_suivant(int(dem[:4]), int(dem[5:7]))
    if mois > suivant:
        raise ImportS5Erreur(f"La clôture de {_nom(suivant)} manque : l'importer avant celle de {_nom(mois)}.")
    manquants = sorted(anciens - {x.site_id for x in lignes})
    if manquants:
        a, m = int(mois[:4]), int(mois[5:7])
        reste = len(manquants) - MANQUANTS_AFFICHES
        raise ImportS5Erreur(
            f"{len(manquants)} site(s) de la clôture de {_nom(dem)} absent(s) du fichier : {', '.join(manquants[:MANQUANTS_AFFICHES])}"
            + (f" et {reste} autre(s)" if reste > 0 else "") + f". Rien n'est enregistré : sans eux, la chaîne resterait sur {_nom(dem)} et "
            f"{_nom('%04d-%02d' % mois_suivant(a, m))} ne pourrait pas être calculé. Solution : ajouter ces sites au fichier avec leur date de relevé (CE), "
            f"leur stock relevé (CK) et leur stock au {dernier_jour(a, m):%d/%m/%Y} (CM), tels que dans la clôture envoyée à la Finance, puis relancer.")


def _retirer_provisoire(mois: str, sites: list[str]) -> dict:
    """Bilans et lignes Finance provisoires du mois importé : retirés, pour que la chaîne reparte de la nouvelle borne. Les décisions
    du validateur et les commentaires perdus avec eux sont rendus, pour le rapport et le journal."""
    from fuel_tracking.models import BilanTerrain, LigneFinanceSite as L

    bilans = BilanTerrain.objects.filter(site_id__in=sites, bornes_figees=False)
    lignes = L.objects.filter(site_id__in=sites, mois=mois, fige=False)
    decisions = [{"site_id": b.site_id, "debut": b.debut_jour.isoformat(), "fin": b.fin_jour.isoformat() if b.fin_jour else None,
                  "decision": b.decision or None, "motif": b.decision_motif or None, "nature": b.qualification_nature or None,
                  "litres": None if b.qualification_l is None else float(b.qualification_l),
                  "par": getattr(b.decision_par, "username", None), "le": b.decision_le.isoformat() if b.decision_le else None}
                 for b in bilans.select_related("decision_par").exclude(decision="", qualification_nature="")]
    commentaires = [{"site_id": s, "commentaire": c} for s, c in
                    lignes.exclude(commentaire_regularisation="").values_list("site_id", "commentaire_regularisation")]
    return {"bilans_retires": bilans.delete()[0], "lignes_retirees": lignes.delete()[0], "decisions_retirees": decisions,
            "commentaires_retires": commentaires}


def conso_depart_remplace(mois: str) -> dict[str, float | None]:
    """Conso par site (colonne FB) d'un mois de départ remplacé depuis par la clôture du mois suivant, gardée dans le journal."""
    from fuel_tracking.models import FuelValidationAudit

    avant = FuelValidationAudit.objects.filter(action=ACTION_DEPART, objet=mois).values_list("avant", flat=True).first()
    return (avant or {}).get("conso_finance_l") or {}


def importer(chemin: str, mois: str = "2026-11", user=None, dry_run: bool = False, controle_enoc: bool = True) -> dict:
    """Voir `_importer`. Changement de départ : aucun calcul de la chaîne pendant l'import, il réécrirait les bilans provisoires juste
    après leur retrait."""
    from fuel_tracking.services import chaine_comptable as CC

    if dry_run or CC.mois_demarrage() in (None, mois):
        return _importer(chemin, mois, user, dry_run, controle_enoc)
    try:
        with CC.seul_sur_la_chaine():
            return _importer(chemin, mois, user, False, controle_enoc)
    except CC.CalculEnCours as e:
        raise ImportS5Erreur("Un calcul de la chaîne comptable est en cours : relancer l'import dans quelques minutes.") from e


def _importer(chemin: str, mois: str, user, dry_run: bool, controle_enoc: bool) -> dict:
    """Importe le fichier S5 pour le mois de démarrage `mois` (AAAA-MM). Tout ou rien."""
    from django.db import transaction
    from django.utils import timezone

    from core.models import Site
    from fuel_tracking.models import ClotureCarburantMois, DemarrageChaineStock as Dem, FuelValidationAudit, StockComptableFige as Fig
    from fuel_tracking.services import chaine_comptable as CC
    from fuel_tracking.services.chaine_comptable import mois_demarrage

    a, m = int(mois[:4]), int(mois[5:7])
    j = dernier_jour(a, m)
    lu = lire(chemin)
    if lu.erreurs:
        raise ImportS5Erreur("Fichier refusé : " + " ; ".join(lu.erreurs[:20]))
    if not lu.lignes:
        raise ImportS5Erreur("Fichier refusé : aucune ligne de site.")
    if ClotureCarburantMois.objects.filter(mois="%04d-%02d" % mois_suivant(a, m)).exists():
        raise ImportS5Erreur("Le mois suivant est déjà envoyé à la Finance : l'import de démarrage n'est plus modifiable.")
    existants = {d.site_id: d for d in Dem.objects.all()}
    dem = mois_demarrage()
    nouveau_depart = dem is not None and mois != dem
    if nouveau_depart:
        _controler_changement_depart(mois, dem, lu.lignes, set(existants))
    empreinte = sha256(chemin)
    figes = dict(Fig.objects.filter(mois=mois).values_list("site_id", "stock_fin_l"))
    conflits = [f"{x.site_id} : figé {figes[x.site_id]} L, fichier {round(x.cm, 3)} L" for x in lu.lignes
                if x.site_id in figes and figes[x.site_id] != _dec(x.cm)]
    if conflits:
        raise ImportS5Erreur(f"{len(conflits)} stock(s) au {j:%d/%m/%Y} déjà figé(s) avec une autre valeur (correction "
                             "par régularisation R6, jamais par ré-import) : " + " ; ".join(conflits[:10]))
    sites = {s.upper(): (c, n) for s, c, n in Site.objects.values_list("site_id", "capacite_cuves_l", "nb_cuves")}
    alertes, inconnus = [], []
    for x in lu.lignes:
        if x.site_id not in sites:
            inconnus.append(x.site_id)
        cap = sites.get(x.site_id, (None, None))[0]
        for nom, v in (("CK", x.ck), ("CM", x.cm)):
            if v < 0:
                alertes.append(f"{x.site_id} : {nom} négatif ({v:.1f} L), importé tel quel")
            elif cap and v > float(cap) * 1.05:
                alertes.append(f"{x.site_id} : {nom} {v:.1f} L au-dessus de la capacité ({float(cap):.0f} L), importé tel quel")
        if x.sans_cuve and (x.cm or x.ck):
            alertes.append(f"{x.site_id} : « sans GE et sans cuve » mais CM {x.cm:.1f} L / CK {x.ck:.1f} L : calculé comme un site avec cuve")
        if x.ce > j + timedelta(days=15) or x.ce < j - timedelta(days=45):
            alertes.append(f"{x.site_id} : relevé du {x.ce:%d/%m/%Y} loin du {j:%d/%m/%Y}")
    cr = {"crees": 0, "mis_a_jour": 0, "inchanges": 0, "figes_crees": 0}
    depart = None
    with transaction.atomic():
        CC.verrouiller_ecritures()
        if nouveau_depart:
            depart = {"mois_remplace": dem, **_retirer_provisoire(mois, [x.site_id for x in lu.lignes])}
            FuelValidationAudit.objects.create(
                utilisateur=getattr(user, "username", None) or "import de clôture", action=ACTION_DEPART, objet=dem,
                avant={"conso_finance_l": {s: None if d.conso_finance_l is None else float(d.conso_finance_l) for s, d in existants.items()},
                       "decisions_retirees": depart["decisions_retirees"], "commentaires_retires": depart["commentaires_retires"]},
                apres={"mois": mois, "fichier": chemin.rsplit("/", 1)[-1], "fichier_sha256": empreinte,
                       "bilans_retires": depart["bilans_retires"], "lignes_retirees": depart["lignes_retirees"]})
        for x in lu.lignes:
            valeurs = {"site_name": x.site_name, "region": x.region, "mois_cloture": mois, "date_releve": x.ce,
                       "stock_releve_l": _dec(x.ck), "stock_fige_l": _dec(x.cm), "livraisons_mois_l": _dec(x.bg),
                       "releve_posterieur": x.ce > j, "livraisons_declarees_l": _dec(x.declarees),
                       "etat_fiabilisation": x.etat[:64], "sans_cuve": x.sans_cuve}
            if x.fb is not None or nouveau_depart:     # colonne absente d'une ancienne version du même mois : la valeur déjà lue est gardée
                valeurs["conso_finance_l"] = _dec(x.fb)
            d = existants.get(x.site_id)
            if d is None:
                Dem.objects.create(site_id=x.site_id, fichier=chemin.rsplit("/", 1)[-1][:255], fichier_sha256=empreinte,
                                   importe_par=user, **valeurs)
                cr["crees"] += 1
            elif any(getattr(d, k) != v for k, v in valeurs.items()):
                for k, v in valeurs.items():
                    setattr(d, k, v)
                if nouveau_depart:       # date d'arrêt de la nouvelle clôture (contrôle « ticket clôturé après l'Excel »), pas celle de novembre
                    d.importe_le = timezone.now()
                d.fichier, d.fichier_sha256, d.importe_par = chemin.rsplit("/", 1)[-1][:255], empreinte, user
                d.save()
                cr["mis_a_jour"] += 1
            else:
                cr["inchanges"] += 1
            if x.site_id not in figes:
                Fig.objects.create(site_id=x.site_id, mois=mois, stock_fin_l=_dec(x.cm), statut="IMPORT_CLOTURE",
                                   origine=Fig.Origine.IMPORT_CLOTURE, fige_par=user,
                                   phrase=f"Stock au {j:%d/%m/%Y} envoyé à la Finance (clôture Excel, colonne CM)")
                cr["figes_crees"] += 1
        finance = verrouiller_lignes_finance(mois, lu.lignes, user) if len(lu.lignes) >= 1000 else {}   # fichier complet seulement
        if dry_run:
            transaction.set_rollback(True)
    if depart and depart["decisions_retirees"]:     # une seule alerte, en tête : jamais coupée par la limite d'affichage de la commande
        alertes.insert(0, f"{len(depart['decisions_retirees'])} décision(s) du validateur retirée(s) avec les bilans provisoires de {_nom(mois)} : "
                       + " ; ".join(f"{d['site_id']} du {d['debut']} au {d['fin'] or '…'}, {d['decision'] or d['nature']} par {d['par'] or 'auteur inconnu'}"
                                    for d in depart["decisions_retirees"]))
    L = lu.lignes
    rapport = {
        "mois": mois, "dry_run": dry_run, "fichier_sha256": empreinte, "lignes": len(L), **cr,
        "total_cm_l": round(sum(x.cm for x in L), 1), "total_ck_l": round(sum(x.ck for x in L), 1),
        "total_fb_l": round(sum(x.fb or 0 for x in L), 1) if any(x.fb is not None for x in L) else None,
        "lignes_finance": finance, "sites_ck_a_fiabiliser": sum(_norm(x.etat) == A_FIABILISER for x in L),
        "total_bg_l": round(sum(x.bg or 0 for x in L), 1), "total_declarees_l": round(sum(x.declarees for x in L), 1),
        "releves_avant_j": sum(x.ce < j for x in L), "releves_au_j": sum(x.ce == j for x in L),
        "releves_apres_j": sum(x.ce > j for x in L),
        "sites_avec_stock_ou_flux": sum(bool(x.ck or x.cm or x.bg) for x in L),
        "sites_sans_cuve": sum(x.sans_cuve for x in L),
        "sites_inconnus_referentiel": inconnus, "alertes": alertes, "doublons_ignores": lu.doublons_ignores,
        "depart_remplace": depart,
    }
    if controle_enoc:
        rapport["controle_enoc"] = _controles_enoc(L, j)
    return rapport


def annuler(mois: str = "2026-11") -> dict:
    """Retire l'import de démarrage du mois, tant que le mois suivant n'est pas envoyé à la Finance."""
    from django.db import transaction

    from fuel_tracking.models import LigneFinanceCloture, ClotureCarburantMois, DemarrageChaineStock as Dem, StockComptableFige as Fig

    from fuel_tracking.services.chaine_comptable import mois_demarrage

    a, m = int(mois[:4]), int(mois[5:7])
    if ClotureCarburantMois.objects.filter(mois="%04d-%02d" % mois_suivant(a, m)).exists():
        raise ImportS5Erreur("Le mois suivant est déjà envoyé à la Finance : annulation impossible.")
    dem = mois_demarrage()
    if dem and mois < dem:       # sinon les stocks figés de novembre partiraient alors que la chaîne démarre en décembre
        raise ImportS5Erreur(f"La chaîne démarre à la clôture de {_nom(dem)} : celle de {_nom(mois)} est gardée, elle ne s'annule plus.")
    with transaction.atomic():
        nf = Fig.objects.filter(mois=mois, origine=Fig.Origine.IMPORT_CLOTURE).delete()[0]
        nd = Dem.objects.filter(mois_cloture=mois).delete()[0]
        LigneFinanceCloture.objects.filter(mois=mois).delete()
    return {"figes_supprimes": nf, "demarrages_supprimes": nd}

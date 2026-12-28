"""
A7 (note grid v2 du 22/12/2026, décision du 23/12) : circuit de validation de la provision par le Grid Manager.

    CALCULE → EN_REVUE_GM → VALIDE → TRANSMIS_COMPTA      (A_VALIDER d'abord si S brut est hors bornes, A3)

* Décision par site : VALIDE (garder), AJUSTE (nouvelle valeur kWh ou FCFA, commentaire obligatoire), REVUE_TERRAIN
  (estimation gardée en attendant). Auteur, date, commentaire, valeurs avant et après : JournalProvision, en ajout seul.
* Provision validée = Σ montants calculés + Σ ajustements, figée à la validation.
* Validation refusée tant qu'un site n'a pas de montant (jamais dérogeable), que S est à valider, ou qu'un garde-fou
  bloquant n'est ni corrigé ni levé par une dérogation motivée.
* Un lot validé ne se recalcule plus ; il peut être rouvert (motif obligatoire) tant qu'il n'est pas transmis.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from ..models import EstimationBatch, EstimationResult, JournalProvision
from . import fiabilite as F

D0 = Decimal("0")
P = EstimationBatch.Provision
DEC = EstimationResult.Decision
DEROGEABLES = ("HORS_NORME", "SITES_ABSENTS")


class CircuitErreur(Exception):
    """Action refusée ; ``str(e)`` est le message affiché. ``statut`` = code HTTP."""

    def __init__(self, message: str, statut: int = 409):
        super().__init__(message)
        self.statut = statut


def nom(user) -> str:
    return (user.get_full_name() or getattr(user, "email", "")) if user else ""


def est_admin(user) -> bool:
    return bool(getattr(user, "is_superuser", False) or getattr(user, "role", "") == "admin")


def peut_valider(user) -> bool:
    """Rôle ESCO ayant « Validation » sur l'Énergie dans la matrice (Grid Manager), ou administrateur."""
    from esco.droits import V, peut
    return est_admin(user) or peut(getattr(user, "role_esco", ""), "ENERGIE", V)


def exiger_grid_manager(user) -> None:
    if not peut_valider(user):
        raise CircuitErreur("Action réservée au Grid Manager ou à un administrateur.", 403)


def _journal(batch, action, user, commentaire="", site=None, avant=None, apres=None):
    return JournalProvision.objects.create(batch=batch, site=site, action=action, auteur=user, auteur_nom=nom(user),
                                           commentaire=commentaire or "", valeur_avant=avant or {}, valeur_apres=apres or {})


def _num(v):
    return None if v is None else float(v)


# ─────────────────────────────────────────────────────────────────────────────
# Totaux et garde-fous
# ─────────────────────────────────────────────────────────────────────────────

def _perimetre(batch):
    return batch.results.exclude(etape="0")


def totaux(batch) -> dict:
    calculee = validee = ajust = D0
    n = {"sites": 0, "sans_montant": 0, "gardes": 0, "ajustes": 0, "revue_terrain": 0, "sans_decision_cd": 0}
    for est, val, dec, cl in _perimetre(batch).values_list("montant_estime", "montant_valide", "decision_gm", "classe_fiabilite"):
        n["sites"] += 1
        calculee += est or D0
        retenu = val if val is not None else est
        if retenu is None:
            n["sans_montant"] += 1
        else:
            validee += retenu
            ajust += retenu - (est or D0)
        n["gardes"] += dec == DEC.VALIDE
        n["ajustes"] += dec == DEC.AJUSTE
        n["revue_terrain"] += dec == DEC.REVUE_TERRAIN
        n["sans_decision_cd"] += (not dec and cl in ("C", "D"))
    return {"calculee": float(calculee), "ajustements": float(ajust), "validee": float(validee), **n}


def controle_formules(batch, tolerance=Decimal("0.01")) -> dict:
    """
    A9 : points conformes à ne pas casser — étape 1/3 = mesure × K, étape 2 = historique (S inclus), montant = somme
    des composantes, K ≤ plafond et ≥ plancher, drapeaux C27 aux seuils. {règle: {"population", "ecarts", "exemples"}}.
    """
    params = F._params_lot(batch)
    kmax = Decimal(str(params["K_SITE_MAX"]))
    sous, sur = Decimal(str(params["C27_SEUIL_SOUS_MESURE"])), Decimal(str(params["C27_SEUIL_SUR_MESURE"]))
    out = {k: {"population": 0, "ecarts": 0, "exemples": []} for k in
           ("etape_1_3", "etape_2", "montant", "k_bornes", "c27")}

    def noter(regle, ok, r):
        o = out[regle]
        o["population"] += 1
        if not ok:
            o["ecarts"] += 1
            if len(o["exemples"]) < 5:
                o["exemples"].append(r.site.site_id if r.site else "?")

    def proche(a, b):
        return abs(a - b) <= max(Decimal("0.5"), abs(b) * tolerance)

    for r in _perimetre(batch).select_related("site"):
        if r.etape in ("1", "3") and None not in (r.grid_conso_kwh, r.k_utilise, r.conso_estimee_kwh):
            noter("etape_1_3", proche(r.conso_estimee_kwh, r.grid_conso_kwh * r.k_utilise), r)
            plancher = batch.k_reseau if r.k_source == "SITE" else None
            noter("k_bornes", r.k_utilise <= kmax and (plancher is None or r.k_utilise >= plancher - Decimal("0.000001")), r)
        if r.etape in ("2a", "2b") and None not in (r.histo_kwh, r.conso_estimee_kwh):
            noter("etape_2", proche(r.conso_estimee_kwh, r.histo_kwh), r)
        if r.montant_estime is not None and r.montant_cosphi is not None:      # avant le moteur 1.2.0 : non décomposé
            somme = sum((x or D0 for x in (r.montant_nrj, r.montant_abonnement, r.montant_cosphi, r.montant_redevance,
                                           r.montant_tco)), D0)
            noter("montant", abs(somme - r.montant_estime) <= 1, r)
        if r.c27_ecart is not None:
            flags = " ".join(r.indicateurs or [])
            marge = Decimal("0.0001")                                            # c27_ecart est arrondi à 4 décimales
            ok = not ((r.c27_ecart > sous + marge and "METER_UNDER" not in flags)
                      or (r.c27_ecart < -sur - marge and "METER_OVER" not in flags)
                      or (-sur + marge < r.c27_ecart < sous - marge and "METER_" in flags.replace("ZERO_METER", "")))
            noter("c27", ok, r)
    return out


def sites_absents(batch) -> list[dict]:
    """Sites attendus (IN_SCOPE, facturés sur 6 mois, lot M−1) sans aucune ligne dans le lot, avec le motif d'attente."""
    from ..tasks import perimetre_batch

    presents = set(batch.results.exclude(site__isnull=True).values_list("site_id", flat=True))
    p = perimetre_batch(batch.year, batch.month)
    return sorted(({"site_id": s.site_id, "nom": s.name, "attendu_par": motif} for pk, (s, motif) in p["sites"].items()
                   if pk not in presents), key=lambda x: x["site_id"])


def garde_fous(batch) -> list[dict]:
    """Les contrôles de la maquette, écran 2. etat : BLOQUANT, A_TRAITER, VIGILANCE, CONFORME ou LEVE (dérogation)."""
    params = F._params_lot(batch)
    res = F.resultats_notes(batch, params)
    out = []

    def ajouter(code, titre, etat, sites, constat, montant=None, dero=False, filtre=None):
        d = (batch.derogations or {}).get(code)
        if d and etat == "BLOQUANT" and dero:
            etat = "LEVE"
        out.append({"code": code, "titre": titre, "etat": etat, "sites": sites, "montant": montant, "constat": constat,
                    "derogeable": dero and etat == "BLOQUANT", "derogation": d if etat == "LEVE" else None, "filtre": filtre})

    hn = [r for r in res if F.hors_norme(r, params) and not r.decision_gm]
    ajouter("HORS_NORME", "Estimations hors norme", "BLOQUANT" if hn else "CONFORME", len(hn),
            "Plus de 3 fois la conso théorique, sans décision du Grid Manager" if hn else
            "Aucune estimation au-dessus de 3 fois la conso théorique sans décision",
            float(sum((r.montant_estime or D0 for r in hn), D0)), dero=True, filtre={"motif": "HORS_NORME"})
    abs_ = sites_absents(batch)
    ajouter("SITES_ABSENTS", "Sites ESCO absents du lot", "BLOQUANT" if abs_ else "CONFORME", len(abs_),
            "Sites attendus sans aucune ligne dans le lot : " + ", ".join(x["site_id"] for x in abs_[:8])
            + ("…" if len(abs_) > 8 else "") if abs_ else "Tous les sites attendus ont une ligne dans le lot", dero=True)
    a_valider = batch.s_hors_bornes and not batch.s_valide_le
    histo = sum(1 for r in res if r.etape in ("2a", "2b"))
    ajouter("S_HORS_BORNES", "Coefficient saisonnier S", "BLOQUANT" if a_valider else "CONFORME", histo if a_valider else 0,
            (f"S brut {batch.s_brut} hors bornes : à valider par l'Energy Desk" if a_valider else
             "S hors bornes, validé par l'Energy Desk" if batch.s_hors_bornes else f"S = {f'{batch.s_saison:.4f}'.replace('.', ',') if batch.s_saison else 'n.d.'}, dans ses bornes"))
    sm = [r for r in res if r.montant_provision is None]
    ajouter("SANS_MONTANT", "Sites sans montant", "BLOQUANT" if sm else "CONFORME", len(sm),
            "NC, tarif inconnu ou conso nulle : montant à saisir par le Grid Manager" if sm else "Tous les sites ont un montant",
            filtre={"sans_montant": "1"})
    d = [r for r in res if r.classe_fiabilite == "D" and not r.decision_gm]
    ajouter("CLASSE_D", "Sites de classe D sans décision", "A_TRAITER" if d else "CONFORME", len(d),
            "Garder, ajuster ou demander une revue terrain" if d else "Chaque site de classe D a une décision",
            float(sum((r.montant_estime or D0 for r in d), D0)), filtre={"classe": "D"})
    kc = [r for r in res if "K_CAP" in (r.indicateurs or [])]
    ajouter("K_CAP", "K brut au-dessus du plafond 1,25", "VIGILANCE" if kc else "CONFORME", len(kc),
            "Mesure FMS écartée, estimation reprise sur l'historique : compteur à contrôler" if kc else "Aucun site concerné",
            float(sum((r.montant_estime or D0 for r in kc), D0)), filtre={"indicateur": "K_CAP"})
    z = [r for r in res if "ZERO_METER" in (r.indicateurs or [])]
    ajouter("ZERO_METER", "Compteur FMS à zéro", "VIGILANCE" if z else "CONFORME", len(z),
            "Mesure inexploitable, estimation reprise sur l'historique" if z else "Aucun site concerné",
            float(sum((r.montant_estime or D0 for r in z), D0)), filtre={"indicateur": "ZERO_METER"})
    cf = controle_formules(batch)
    ko = sum(v["ecarts"] for v in cf.values())
    ajouter("FORMULES", "Formules du moteur", "A_TRAITER" if ko else "CONFORME", ko,
            "Écarts : " + ", ".join(f"{k} {v['ecarts']}" for k, v in cf.items() if v["ecarts"]) if ko else
            "Étapes 1 à 3, montant, bornes de K et alertes C27 appliqués à 100 %")
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Actions
# ─────────────────────────────────────────────────────────────────────────────

def _verrou(batch_id: int) -> EstimationBatch:
    b = EstimationBatch.objects.select_for_update().get(pk=batch_id)
    if b.status != EstimationBatch.Status.DONE:
        raise CircuitErreur("Le lot n'est pas terminé.")
    return b


def _dec(v, champ: str):
    if v in (None, ""):
        return None
    try:
        x = Decimal(str(v).replace(" ", "").replace(",", "."))
    except InvalidOperation:
        raise CircuitErreur(f"{champ} : nombre attendu.", 400)
    if not x.is_finite() or x < 0:
        raise CircuitErreur(f"{champ} : valeur positive attendue.", 400)
    return x


@transaction.atomic
def decider(result: EstimationResult, user, decision: str, kwh=None, montant=None, commentaire: str = "") -> EstimationResult:
    exiger_grid_manager(user)
    batch = _verrou(result.batch_id)
    if batch.statut_provision != P.EN_REVUE_GM:
        raise CircuitErreur("Ouvrez d'abord la revue du lot." if not batch.verrouille else
                            "La provision est validée : rouvrez le lot pour changer une décision.")
    r = EstimationResult.objects.select_for_update().select_related(None).get(pk=result.pk)
    if r.etape == "0":
        raise CircuitErreur("Site hors périmètre : aucune décision à prendre.")
    commentaire = (commentaire or "").strip()
    avant = {"decision": r.decision_gm, "kwh": _num(r.valeur_validee_kwh if r.valeur_validee_kwh is not None else r.conso_estimee_kwh),
             "montant": _num(r.montant_provision)}
    if decision == DEC.AJUSTE:
        kwh, montant = _dec(kwh, "kWh"), _dec(montant, "Montant")
        if not commentaire:
            raise CircuitErreur("Un commentaire est obligatoire pour ajuster la valeur.", 400)
        if kwh is None and montant is None:
            raise CircuitErreur("Saisissez une valeur en kWh ou en FCFA.", 400)
        if montant is None:
            montant = _chiffrer(r, batch, kwh)
        r.valeur_validee_kwh = kwh if kwh is not None else r.conso_estimee_kwh
        r.montant_valide = montant
    elif decision in (DEC.VALIDE, DEC.REVUE_TERRAIN):
        if r.montant_estime is None:
            raise CircuitErreur("Ce site n'a pas de montant : saisissez-le avec « Ajuster ».", 400)
        r.valeur_validee_kwh, r.montant_valide = r.conso_estimee_kwh, r.montant_estime
    else:
        raise CircuitErreur("Décision inconnue : VALIDE, AJUSTE ou REVUE_TERRAIN.", 400)
    r.decision_gm, r.decision_auteur, r.decision_date, r.decision_commentaire = decision, user, timezone.now(), commentaire
    r.save(update_fields=["valeur_validee_kwh", "montant_valide", "decision_gm", "decision_auteur", "decision_date",
                          "decision_commentaire"])
    _journal(batch, f"SITE_{decision}", user, commentaire, site=r.site, avant=avant,
             apres={"decision": decision, "kwh": _num(r.valeur_validee_kwh), "montant": _num(r.montant_valide)})
    return r


def _chiffrer(r, batch, kwh: Decimal) -> Decimal:
    """Montant HTVA d'une conso ajustée, par le même moteur que l'estimation."""
    from datetime import date

    from ..tasks import _compute_montant_from_conso, _nb_jours_mois

    if kwh == 0:
        raise CircuitErreur("Conso à 0 kWh : saisissez aussi le montant (prime fixe et redevance restent dues).", 400)
    m = _compute_montant_from_conso(r.site, kwh, _nb_jours_mois(batch.year, batch.month), date(batch.year, batch.month, 1),
                                    part_k2=r.part_k2)
    if m.get("error"):
        raise CircuitErreur(f"Montant non calculable ({m['error']}) : saisissez aussi le montant en FCFA.", 400)
    return m["montant_estime"]


@transaction.atomic
def changer_statut(batch_id: int, user, action: str, commentaire: str = "") -> EstimationBatch:
    """action : OUVRIR_REVUE, VALIDER, ROUVRIR, TRANSMETTRE."""
    exiger_grid_manager(user)
    b = _verrou(batch_id)
    avant, commentaire, champs = b.statut_provision, (commentaire or "").strip(), ["statut_provision"]
    apres = {}
    if action == "OUVRIR_REVUE":
        if b.s_hors_bornes and not b.s_valide_le:
            raise CircuitErreur("S brut hors bornes : l'Energy Desk doit d'abord le valider.")
        if avant not in (P.CALCULE, P.A_VALIDER):
            raise CircuitErreur("La revue est déjà ouverte ou terminée.")
        a_noter = [F.noter(r, b) for r in _perimetre(b).filter(score_fiabilite__isnull=True)]      # lot antérieur à A7
        EstimationResult.objects.bulk_update(a_noter, ["score_fiabilite", "classe_fiabilite", "motifs_fiabilite"], batch_size=500)
        b.statut_provision = P.EN_REVUE_GM
    elif action == "VALIDER":
        if avant != P.EN_REVUE_GM:
            raise CircuitErreur("Le lot n'est pas en revue.")
        bloquants = [g for g in garde_fous(b) if g["etat"] == "BLOQUANT"]
        if bloquants:
            raise CircuitErreur("Validation impossible : " + " ; ".join(f"{g['titre']} ({g['sites']})" for g in bloquants))
        t = totaux(b)
        b.statut_provision, b.valide_par, b.valide_le = P.VALIDE, user, timezone.now()
        b.provision_validee = Decimal(str(t["validee"]))
        champs += ["valide_par", "valide_le", "provision_validee"]
        apres = {"calculee": t["calculee"], "ajustements": t["ajustements"], "validee": t["validee"]}
    elif action == "ROUVRIR":
        if avant != P.VALIDE:
            raise CircuitErreur("Seul un lot validé et non transmis peut être rouvert.")
        if not commentaire:
            raise CircuitErreur("Indiquez pourquoi le lot est rouvert.", 400)
        b.statut_provision, b.valide_par, b.valide_le, b.provision_validee = P.EN_REVUE_GM, None, None, None
        champs += ["valide_par", "valide_le", "provision_validee"]
    elif action == "TRANSMETTRE":
        if avant != P.VALIDE:
            raise CircuitErreur("Seul un lot validé peut être transmis en comptabilité.")
        b.statut_provision, b.transmis_par, b.transmis_le = P.TRANSMIS_COMPTA, user, timezone.now()
        champs += ["transmis_par", "transmis_le"]
    else:
        raise CircuitErreur("Action inconnue : OUVRIR_REVUE, VALIDER, ROUVRIR ou TRANSMETTRE.", 400)
    b.save(update_fields=champs)
    _journal(b, action, user, commentaire, avant={"statut": avant}, apres={"statut": b.statut_provision, **apres})
    return b


@transaction.atomic
def lever_garde_fou(batch_id: int, user, code: str, motif: str) -> EstimationBatch:
    exiger_grid_manager(user)
    b = _verrou(batch_id)
    motif = (motif or "").strip()
    if b.statut_provision != P.EN_REVUE_GM:
        raise CircuitErreur("Le lot n'est pas en revue.")
    if code not in DEROGEABLES:
        raise CircuitErreur("Ce garde-fou ne se lève pas par dérogation : il faut corriger.", 400)
    if not motif:
        raise CircuitErreur("Le motif de la dérogation est obligatoire.", 400)
    b.derogations = {**(b.derogations or {}), code: {"motif": motif, "auteur": nom(user), "date": timezone.now().isoformat()}}
    b.save(update_fields=["derogations"])
    _journal(b, f"DEROGATION_{code}", user, motif)
    return b


def reinitialiser_pour_recalcul(batch, user) -> None:
    """Appelé avant un recalcul (lot non verrouillé) : le journal garde la trace des décisions effacées."""
    n = batch.results.exclude(decision_gm="").count()
    if n or batch.statut_provision == P.EN_REVUE_GM:
        _journal(batch, "RECALCUL", user, f"{n} décision(s) effacée(s) par le recalcul", avant={"statut": batch.statut_provision},
                 apres={"statut": P.CALCULE})
    batch.statut_provision = P.CALCULE
    batch.provision_validee = batch.valide_par = batch.valide_le = batch.transmis_par = batch.transmis_le = None
    batch.derogations = {}


# ─────────────────────────────────────────────────────────────────────────────
# Lecture : écran et export
# ─────────────────────────────────────────────────────────────────────────────

def etat(batch, user=None) -> dict:
    gf = garde_fous(batch)
    precedent = (EstimationBatch.objects.filter(status=EstimationBatch.Status.DONE)
                 .filter(Q(year__lt=batch.year) | Q(year=batch.year, month__lt=batch.month)).order_by("-year", "-month").first())
    return {
        "batch_id": batch.id, "label": batch.label,
        "statut": batch.statut_provision, "statut_libelle": batch.get_statut_provision_display(),
        "valide_par": nom(batch.valide_par), "valide_le": batch.valide_le,
        "transmis_par": nom(batch.transmis_par), "transmis_le": batch.transmis_le,
        "provision_validee": _num(batch.provision_validee),
        "peut_valider": peut_valider(user) if user else False,
        "totaux": totaux(batch),
        "mois_precedent": {"label": precedent.label, "provision": totaux(precedent)["validee"]} if precedent else None,
        "garde_fous": gf, "bloquants": sum(g["etat"] == "BLOQUANT" for g in gf),
        "journal": [ligne_journal(j) for j in batch.journal.filter(site__isnull=True)[:30]],
    }


def ligne_journal(j) -> dict:
    return {"id": j.id, "action": j.action, "auteur": j.auteur_nom, "date": j.date, "commentaire": j.commentaire,
            "avant": j.valeur_avant, "apres": j.valeur_apres}


def export_excel(batch) -> bytes:
    """Provision du lot, une ligne par site : calcul, composantes, décomposition, fiabilité, décision du Grid Manager."""
    import io

    from openpyxl import Workbook
    from openpyxl.styles import Font

    from ..serializers import code_motif_nc

    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Provision")
    deco = ["police", "part_k2", "kwh_t1", "pu_t1", "montant_t1", "kwh_t2", "pu_t2", "montant_t2", "kwh_t3", "pu_t3", "montant_t3",
            "ma_k1_kwh", "ma_k2_kwh", "montant_prime_fixe", "penalite_depassement", "puissance_reelle_kw", "montant_ttc"]
    from openpyxl.cell import WriteOnlyCell

    def entete(feuille, titres):
        cells = []
        for t in titres:
            c = WriteOnlyCell(feuille, value=t)
            c.font = Font(bold=True)
            cells.append(c)
        feuille.append(cells)

    entete(ws, ["Site", "Nom", "Périmètre", "Étape", "Motif NC", "Indicateurs", "Mesure FMS (kWh)", "Historique (kWh)", "K brut",
                "K utilisé", "Source K", "F", "Source F", "Conso théorique (kWh)", "Conso estimée (kWh)", "Énergie", "Abonnement",
                "Cos φ", "Source cos φ", "Redevance", "TCO", "Montant calculé HT", *deco, "Score", "Classe", "Décision GM",
                "kWh validés", "Montant validé HT", "Ajustement HT", "Auteur", "Date", "Commentaire"])
    for r in batch.results.exclude(etape="0").select_related("site", "decision_auteur").order_by("site__site_id"):
        if r.score_fiabilite is None:
            F.noter(r, batch)
        d = r.decomposition or {}
        fin = r.montant_provision
        ws.append([r.site.site_id if r.site else "", r.site.name if r.site else "", r.perimetre, r.etape, code_motif_nc(r.motif_nc),
                   " · ".join(r.indicateurs or []), *(_num(x) for x in (r.grid_conso_kwh, r.histo_kwh, r.k_brut, r.k_utilise)),
                   r.k_source, _num(r.f_utilise), r.f_source, _num(r.theorique_conso_kwh), _num(r.conso_estimee_kwh),
                   *(_num(x) for x in (r.montant_nrj, r.montant_abonnement, r.montant_cosphi)), r.cosphi_source,
                   *(_num(x) for x in (r.montant_redevance, r.montant_tco, r.montant_estime)), *(d.get(k) for k in deco),
                   r.score_fiabilite, r.classe_fiabilite, r.get_decision_gm_display() if r.decision_gm else "",
                   _num(r.valeur_validee_kwh), _num(fin), _num(fin - (r.montant_estime or D0)) if fin is not None else None,
                   nom(r.decision_auteur), r.decision_date.replace(tzinfo=None) if r.decision_date else None,
                   r.decision_commentaire])
    t = totaux(batch)
    w2 = wb.create_sheet("Synthèse")
    for ligne in (("Lot", batch.label), ("Statut", batch.get_statut_provision_display()), ("Provision calculée HT", t["calculee"]),
                  ("Ajustements HT", t["ajustements"]), ("Provision après revue HT", t["validee"]), ("Sites", t["sites"]),
                  ("Sites sans montant", t["sans_montant"]), ("Validé par", nom(batch.valide_par)),
                  ("Validé le", batch.valide_le.replace(tzinfo=None) if batch.valide_le else ""),
                  ("Algorithme / moteur", f"{batch.version_algo} / {batch.version_moteur}")):
        w2.append(ligne)
    w3 = wb.create_sheet("Journal")
    entete(w3, ["Date", "Site", "Action", "Auteur", "Commentaire", "kWh avant", "Montant avant", "kWh après", "Montant après"])
    for j in batch.journal.select_related("site").order_by("date", "id"):
        w3.append([j.date.replace(tzinfo=None), j.site.site_id if j.site else "", j.action, j.auteur_nom, j.commentaire,
                   j.valeur_avant.get("kwh"), j.valeur_avant.get("montant"), j.valeur_apres.get("kwh"), j.valeur_apres.get("montant")])
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()

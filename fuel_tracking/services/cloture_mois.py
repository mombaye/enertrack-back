"""Clôture carburant d'un mois — vue Direction de Suivis Consommations (décisions du user du 23/12/2026).

- Qui envoie : role_fuel FUEL_MANAGER, rôle ESCO CARBURANT, ou admin plateforme.
- Envoi : gèle les chiffres du tableau Finance et les statuts de certification par site, puis mail avec l'Excel aux adresses
  FUEL_FINANCE_DESTINATAIRES (réglées par l'IT). Sans destinataire, le mois est gelé et l'Excel reste téléchargeable.
- Sites non validés : l'envoi reste possible ; leur nombre est enregistré avec l'envoi.
- Continuité : si le mois précédent a été envoyé et que ses chiffres ont changé depuis, l'envoi demande une justification.
- Export ERP : Excel générique, une ligne par site (stock fin, prix du litre FUEL_PRIX_LITRE_FCFA, valeur, certification).
Aucune règle de calcul n'est ajoutée : les chiffres sont ceux que l'écran affiche. Lecture seule sur les sources.
"""
from __future__ import annotations

import io
from datetime import date, timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

# Lignes du tableau Finance (mêmes clés que closing_kpis.table_kpis), dans l'ordre de la vue Direction.
LIGNES_FINANCE = [
    ("nb_jours", "Nbre de jour Mois actuel"),
    ("ecart_theorique_l", "Ecart Conso Théorique Vs Conso Variation de Stock"),
    ("vol_probable_l", "Probable Quantité volée (Investigations à mener)"),
    ("estimation_conso_mois_l", "Estimation Conso Fuel Sites ESCO (Litres)"),
    ("estimation_conso_prec_l", "Estimation Conso Fuel du mois précédent Sites ESCO (Litres)"),
    ("estimation_stock_fin_l", "Estimation Stock fin de mois"),
    ("estimation_stock_fin_prec_l", "Estimation Stock fin du mois précédent"),
    ("estimation_livraison_l", "Estimation Livraison Fuel du mois"),
]
# Mois de la chaîne comptable (P1-2, P1-8) : plus de « base de projection » ; écart d'inventaire, vols et régularisations à part.
LIGNES_CHAINE = [
    ("estimation_stock_fin_prec_l", "Stock au 1er jour, figé (stock fin du mois précédent)"),
    ("estimation_livraison_l", "Livraisons Fuel du mois"),
    ("rajouts_retraits_l", "Rajouts et retraits du mois"),
    ("regularisation_livraisons_l", "Régularisation des livraisons du mois précédent"),
    ("pertes_l", "Vols et vidanges qualifiés du mois"),
    ("pertes_regularisees_l", "Pertes régularisées du mois précédent"),
    ("ecart_theorique_l", "Écart d'inventaire"),
    ("estimation_conso_mois_l", "Conso Fuel du mois Sites ESCO (Litres)"),
    ("regularisation_cloture_l", "dont régularisation clôture du mois précédent"),
    ("estimation_stock_fin_l", "Stock fin de mois"),
    ("estimation_conso_prec_l", "Conso Fuel du mois précédent Sites ESCO (Litres)"),
    ("vol_probable_l", "Probable quantité volée (investigations à mener)"),
]


def lignes_du_mois(mois: str) -> list[tuple[str, str]]:
    from fuel_tracking.services import chaine_comptable as CC

    pm = CC.premier_mois()
    return LIGNES_CHAINE if pm and mois >= pm else LIGNES_FINANCE


# Ce que le mois envoyé (M-1) doit retrouver dans le tableau du mois : clé envoyée → clé « mois précédent » d'aujourd'hui.
CONTINUITE = [("estimation_conso_mois_l", "estimation_conso_prec_l", "Conso du mois précédent"),
              ("estimation_stock_fin_l", "estimation_stock_fin_prec_l", "Stock fin du mois précédent")]
TOLERANCE_L = 1.0


class ClotureRefusee(Exception):
    def __init__(self, message: str, status: int = 400, **extra):
        super().__init__(message)
        self.status, self.extra = status, extra


def bornes(mois: str) -> tuple[date, date]:
    try:
        d0 = date(int(mois[:4]), int(mois[5:7]), 1)
    except (TypeError, ValueError):
        raise ClotureRefusee("Mois attendu au format AAAA-MM.")
    if len(mois) != 7 or mois[4] != "-":
        raise ClotureRefusee("Mois attendu au format AAAA-MM.")
    d1 = (d0.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return d0, d1


def mois_precedent(mois: str) -> str:
    d0, _ = bornes(mois)
    return (d0 - timedelta(days=1)).strftime("%Y-%m")


def jours_gel() -> int:
    """Nombre de jours après la fin du mois avant l'envoi Finance (FUEL_GEL_FINANCE_JOURS, J+5 par défaut)."""
    try:
        return max(0, int(getattr(settings, "FUEL_GEL_FINANCE_JOURS", 5)))
    except (TypeError, ValueError):
        return 5


def date_gel_finance(mois: str) -> date:
    """date_gel_finance (addendum v1.2.1 E1) : J + FUEL_GEL_FINANCE_JOURS ; l'envoi est possible le lendemain."""
    return bornes(mois)[1] + timedelta(days=jours_gel())


def peut_envoyer(user) -> bool:
    return bool(user and (getattr(user, "role", None) == "admin" or getattr(user, "role_fuel", "") == "FUEL_MANAGER"
                          or getattr(user, "role_esco", "") == "CARBURANT"))


def prix_litre() -> float | None:
    from fuel_tracking.services.stock_projection import prix_litre as P

    return P()


def destinataires() -> list[str]:
    return list(getattr(settings, "FUEL_FINANCE_DESTINATAIRES", []) or [])


def _nom(u) -> str | None:
    return (u.get_full_name() or u.username) if u else None


# ─── Données de l'écran (mois entier, sans filtre) ─────────────────────────

def donnees_ecran(d0: date, d1: date) -> dict:
    """Mêmes calculs que GET /consommations/ sur le mois entier sans filtre : chiffres Finance, certification, sites."""
    from fuel_tracking.services import stock_initial_sources as S
    from fuel_tracking.views_comparison import _cached_build, _cached_totals

    p = {"date_debut": d0.isoformat(), "date_fin": d1.isoformat()}
    rows = _cached_build(d0, d1, p)["rows"]
    _tot, synth = _cached_totals(d0, d1, p, rows)
    synth = dict(synth or {})
    vue = synth.pop("_vue", None) or {}
    synth.pop("_analyse", None)
    chiffres = {k: {"libelle": lib, "valeur": (synth.get(k) or {}).get("valeur")} for k, lib in LIGNES_FINANCE}
    sites = []
    for r in S.enriched_copy(rows):
        if r.get("boost"):
            continue
        cert = ((r.get("analyse_variation") or {}).get("certification") or {})
        sites.append({"site_id": r.get("site_id"), "site_name": r.get("site_name"), "zone": r.get("zone"),
                      "stock_fin_l": (r.get("stock_final_sources") or {}).get("retenue_l"),
                      "variation_l": ((r.get("analyse_variation") or {}) if r.get("moteur") else (r.get("stock") or {})).get("variation_l"),
                      "certification": cert.get("statut"), "valeur_certifiee_l": (r.get("certification") or {}).get("valeur_l")})
    nc = ((vue.get("certification") or {}).get("non_certifies") or {}).get("total")
    return {"chiffres": chiffres, "sites": sites, "sites_non_traites": nc, "vue": vue}


def ecarts_m1(mois: str, chiffres_du_mois: dict) -> list[dict]:
    """Écarts entre ce qui a été envoyé pour M-1 et ce que le tableau du mois affiche aujourd'hui pour M-1."""
    from fuel_tracking.models import ClotureCarburantMois as C

    prec = C.objects.filter(mois=mois_precedent(mois)).first()
    if prec is None:
        return []
    out = []
    for cle_envoyee, cle_m1, lib in CONTINUITE:
        a = (prec.chiffres.get(cle_envoyee) or {}).get("valeur")
        b = (chiffres_du_mois.get(cle_m1) or {}).get("valeur")
        if a is not None and b is not None and abs(float(a) - float(b)) > TOLERANCE_L:
            out.append({"libelle": lib, "envoye_l": a, "aujourd_hui_l": b, "ecart_l": round(float(b) - float(a), 1)})
    return out


# ─── État affiché par le calendrier de clôture ─────────────────────────────

def etat(mois: str, user=None) -> dict:
    from fuel_tracking.models import ClotureCarburantMois as C

    bornes(mois)
    c = C.objects.select_related("envoye_par", "export_erp_par").filter(mois=mois).first()
    prix = prix_litre()
    autorise, blocages = envoi_autorise(mois, c)
    return {
        "envoi_autorise": autorise, "blocages_envoi": blocages,
        "mois": mois, "gele": c is not None, "peut_envoyer": peut_envoyer(user),
        "jours_gel": jours_gel(), "date_gel_finance": date_gel_finance(mois),
        "envoi_possible_le": date_gel_finance(mois) + timedelta(days=1),
        "destinataires_configures": len(destinataires()), "prix_litre": prix,
        "envoi": None if c is None else {
            "par": _nom(c.envoye_par), "le": c.envoye_le, "sites_non_traites": c.sites_non_traites, "justification": c.justification or None,
            "ecarts_m1": c.ecarts_m1, "mail_statut": c.mail_statut, "mail_libelle": c.get_mail_statut_display(), "mail_detail": c.mail_detail or None,
            "nb_destinataires": c.nb_destinataires, "chiffres": c.chiffres},
        "export_erp": None if c is None or c.export_erp_le is None else {"par": _nom(c.export_erp_par), "le": c.export_erp_le, "nb": c.export_erp_nb},
    }


def envoi_autorise(mois: str, c=None) -> tuple[bool, list[str]]:
    """P1-7 : bouton « Envoyer à la Finance » actif seulement sur un mois terminé, après J+5, les 3 contrôles passés."""
    from fuel_tracking.services import chaine_comptable as CC

    if c is not None:
        return False, ["mois déjà envoyé et figé"]
    motifs = []
    dem = CC.mois_demarrage()
    if dem and mois <= dem:
        return False, ["mois clôturé dans l'Excel et déjà reçu par la Finance"]
    gel = date_gel_finance(mois)
    if gel >= timezone.localdate():
        motifs.append(f"envoi possible à partir du {gel + timedelta(days=1):%d/%m/%Y} (après J+{jours_gel()})")
    if CC.premier_mois() and mois >= CC.premier_mois():
        ok, motif = CC.mois_calculable(mois)
        if not ok:
            motifs.append(motif)
        else:
            r = CC.resume(mois)
            k = r["controles"]
            if not r["lignes"]:
                motifs.append("lignes Finance pas encore calculées")
            for cle, lib in (("bouclage_ligne", "bouclage des lignes"), ("continuite", "continuité avec le stock figé"), ("cumul", "cumul depuis le démarrage"),
                             ("commentaires_manquants", "commentaires de régularisation manquants")):
                if not k[cle]["ok"]:
                    motifs.append(f"{lib} : " + (f"{k[cle]['ecart_l']} L" if cle == "cumul" else f"{k[cle]['nb']} site(s)"))
    return not motifs, motifs


# ─── Envoi à la Finance ────────────────────────────────────────────────────

def envoyer(mois: str, user, justification: str = "") -> dict:
    from fuel_tracking.models import ClotureCarburantMois as C

    if not peut_envoyer(user):
        raise ClotureRefusee("Envoi réservé au Fuel Manager (ou rôle ESCO Carburant) et aux administrateurs.", 403)
    d0, d1 = bornes(mois)
    if d1 >= timezone.localdate():
        raise ClotureRefusee("Le mois n'est pas terminé : l'envoi à la Finance se fait après la fin du mois.")
    gel = date_gel_finance(mois)
    if gel >= timezone.localdate():
        raise ClotureRefusee(f"Envoi à la Finance après J+{jours_gel()} : possible à partir du "
                             f"{gel + timedelta(days=1):%d/%m/%Y} (relevés jusqu'au {gel:%d/%m/%Y} attendus).")
    from fuel_tracking.services import chaine_comptable as CC

    if CC.mois_demarrage() and mois <= CC.mois_demarrage():
        raise ClotureRefusee("Ce mois est clôturé dans l'Excel et déjà reçu par la Finance : ses chiffres sont verrouillés.", 409)
    if C.objects.filter(mois=mois).exists():
        raise ClotureRefusee("Ce mois a déjà été envoyé à la Finance : il est gelé.", 409)
    chaine = _chaine_finale(mois)
    d = donnees_ecran(d0, d1)
    if chaine is not None:
        _chiffres_chaine(d["chiffres"], chaine)
        ecarts = []   # continuité garantie par la chaîne comptable (SF_c figé, contrôle bloquant de continuité)
    else:
        ecarts = ecarts_m1(mois, d["chiffres"])
    justification = (justification or "").strip()
    if ecarts and not justification:
        raise ClotureRefusee("Les chiffres du mois précédent ont changé depuis leur envoi : justifiez l'écart avant d'envoyer.", 409,
                             ecarts_m1=ecarts)
    prix = prix_litre()
    with transaction.atomic():
        c = C.objects.create(mois=mois, envoye_par=user, chiffres=d["chiffres"], sites=d["sites"], sites_non_traites=d["sites_non_traites"],
                             justification=justification, ecarts_m1=ecarts, prix_litre=prix)
        if chaine is not None:
            CC.figer(mois, user)   # R1 : SF_c(N) figé, lignes et bornes des bilans figées
    _envoyer_mail(c)
    return etat(mois, user)


def _chaine_finale(mois: str) -> dict | None:
    """Chaîne comptable (addendum v1.2.1) : calcul final du mois avant l'envoi et contrôles bloquants (§ 8.3) : bouclage de
    chaque ligne, continuité avec le stock figé, cumul, commentaire sur toute régularisation au-delà de 50 L. Mois hors
    chaîne (avant le démarrage S5) : None, l'envoi garde son ancien fonctionnement."""
    from fuel_tracking.services import chaine_comptable as CC

    ok, _motif = CC.mois_calculable(mois)
    if not ok:
        if CC.premier_mois() and mois > CC.premier_mois():
            raise ClotureRefusee(f"Chaîne comptable : {_motif}.", 409)
        return None
    r = CC.calculer_mois(mois, persister=True)
    if r["bloquant"]:
        k = r["controles"]
        raise ClotureRefusee(
            "Contrôles bloquants de l'envoi Finance non respectés : "
            f"bouclage {k['bouclage_ligne']['nb']} site(s), continuité {k['continuite']['nb']} site(s), "
            f"cumul {k['cumul']['ecart_l']} L, commentaires de régularisation manquants {k['commentaires_manquants']['nb']} site(s).",
            409, controles=k)
    return r


def _chiffres_chaine(chiffres: dict, r: dict) -> None:
    """E4 : pour un mois de la chaîne comptable, la conso et le stock envoyés à la Finance sont ceux de la chaîne (somme des
    lignes par site), plus le taux × jours de l'écran."""
    from fuel_tracking.models import LigneFinanceSite as L

    t = r["totaux"]
    from fuel_tracking.services import chaine_comptable as CC

    lib = lambda k: dict(LIGNES_CHAINE).get(k) or dict(LIGNES_FINANCE).get(k)  # noqa: E731
    chiffres.pop("nb_jours", None)
    for k, v, src in (("estimation_conso_mois_l", t["conso_declaree_l"], "chaîne comptable (addendum v1.2.1)"),
                      ("estimation_stock_fin_l", t["stock_fin_l"], "SF_c(N)"),
                      ("estimation_stock_fin_prec_l", t["stock_debut_l"], "SF_c(N−1) figé"),
                      ("estimation_livraison_l", t["livraisons_l"], "livraisons datées du mois (R2)"),
                      ("rajouts_retraits_l", t["rajouts_retraits_l"], "ponctions datées du mois (R2)"),
                      ("regularisation_livraisons_l", t["regularisation_livraisons_l"], "régularisation (R6)"),
                      ("pertes_l", t["pertes_l"], "pertes validées, datées du mois"),
                      ("pertes_regularisees_l", t["pertes_regularisees_l"], "pertes du mois précédent validées après son gel (R6)"),
                      ("regularisation_cloture_l", t["regularisation_cloture_l"], "comprise dans la conso du mois (§ 4.7)"),
                      ("ecart_theorique_l", t["ecart_inventaire_l"], "écarts d'inventaire du mois (P1-8)"),
                      ("vol_probable_l", CC.vols_a_instruire(r["mois"])["litres"], "vols et vidanges déclarés, non validés (P1-8)")):
        chiffres[k] = {"libelle": lib(k), "valeur": v, "source": src}
    prec = L.objects.filter(mois=mois_precedent(r["mois"]))
    if mois_precedent(r["mois"]) == CC.mois_demarrage():   # conso de novembre reçue par la Finance, verrouillée
        d_ = CC.chiffres_ecran(CC.mois_demarrage())
        chiffres["estimation_conso_prec_l"] = {"libelle": lib("estimation_conso_prec_l"), "source": "clôture reçue par la Finance",
                                               "valeur": d_ and d_["conso_declaree_l"]}
    elif prec.exists():
        chiffres["estimation_conso_prec_l"] = {"libelle": lib("estimation_conso_prec_l"), "source": "chaîne comptable N−1",
                                               "valeur": round(sum(float(v or 0) for v in prec.values_list("conso_declaree_l", flat=True)), 1)}
    chiffres["chaine_comptable"] = {"libelle": "Chaîne comptable", "valeur": None, "totaux": t,
                                    "controles": {k: {"ok": v.get("ok"), "nb": v.get("nb")} for k, v in r["controles"].items()},
                                    "certification": r.get("certification"), "periodes_ouvertes": r.get("periodes_ouvertes")}


def _envoyer_mail(c) -> None:
    from django.core.mail import EmailMessage

    dest = destinataires()
    c.nb_destinataires = len(dest)
    if not dest:
        c.mail_statut, c.mail_detail = c.Mail.NON_CONFIGURE, "FUEL_FINANCE_DESTINATAIRES vide : mois gelé, Excel à télécharger."
        c.save(update_fields=["nb_destinataires", "mail_statut", "mail_detail"])
        return
    nom, contenu = fichier_finance(c)
    d0, _ = bornes(c.mois)
    corps = [f"Bonjour,", "", f"Chiffres carburant de {d0:%m/%Y} envoyés depuis EnerTrack par {_nom(c.envoye_par) or 'n.d.'}.", ""]
    for k, lib in lignes_du_mois(c.mois):
        v = (c.chiffres.get(k) or {}).get("valeur")
        corps.append(f"- {lib} : {'n.d.' if v is None else f'{v:,.0f}'.replace(',', ' ')}")
    if c.sites_non_traites:
        corps += ["", f"Attention : {c.sites_non_traites} site(s) non certifié(s) au moment de l'envoi."]
    if c.justification:
        corps += ["", f"Écart avec le mois précédent justifié : {c.justification}"]
    corps += ["", "Détail par site dans le fichier joint."]
    try:
        m = EmailMessage(f"[EnerTrack] Clôture carburant {d0:%m/%Y}", "\n".join(corps), settings.DEFAULT_FROM_EMAIL, dest)
        m.attach(nom, contenu, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        m.send(fail_silently=False)
        c.mail_statut, c.mail_detail = c.Mail.ENVOYE, ""
    except Exception as e:  # noqa: BLE001 — le gel reste acquis ; l'échec est affiché et l'Excel reste téléchargeable
        c.mail_statut, c.mail_detail = c.Mail.ECHEC, f"{type(e).__name__}: {e}"[:500]
    c.save(update_fields=["nb_destinataires", "mail_statut", "mail_detail"])


# ─── Fichiers Excel ────────────────────────────────────────────────────────

def _classeur():
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    entete = (Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F3864"))
    return wb, entete


def _feuille(ws, entete, colonnes: list[str], lignes: list[list]):
    ws.append(colonnes)
    for cell in ws[1]:
        cell.font, cell.fill = entete
    for l in lignes:
        ws.append(l)
    for i, col in enumerate(colonnes, start=1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = max(12, min(60, len(col) + 4))


def _octets(wb) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def fichier_finance(c) -> tuple[str, bytes]:
    wb, entete = _classeur()
    ws = wb.active
    ws.title = "Finance"
    _feuille(ws, entete, ["Ligne du tableau Finance", "Litres"],
             [[lib, (c.chiffres.get(k) or {}).get("valeur")] for k, lib in lignes_du_mois(c.mois)])
    ws.append([])
    ws.append(["Envoyé le", timezone.localtime(c.envoye_le).strftime("%d/%m/%Y %H:%M") if c.envoye_le else None])
    ws.append(["Envoyé par", _nom(c.envoye_par)])
    ws.append(["Sites non certifiés à l'envoi", c.sites_non_traites])
    if c.justification:
        ws.append(["Justification écart M-1", c.justification])
    _feuille(wb.create_sheet("Sites"), entete,
             ["Site", "Nom", "Zone", "Stock fin (L)", "Variation de stock (L)", "Certification", "Valeur certifiée (L)"],
             [[s.get("site_id"), s.get("site_name"), s.get("zone"), s.get("stock_fin_l"), s.get("variation_l"), s.get("certification"),
               s.get("valeur_certifiee_l")] for s in c.sites])
    _feuilles_chaine(wb, entete, c.mois)
    return f"cloture_carburant_{c.mois}_finance.xlsx", _octets(wb)


COLONNES_FINANCE = [  # § 8.1 : une ligne par site et par mois
    ("site_id", "Site"), ("site_name", "Nom"), ("region", "Région"), ("stock_debut_l", "Stock au 1er jour (L)"),
    ("livraisons_l", "Livraisons du mois civil (L)"), ("rajouts_retraits_l", "Rajouts / retraits (L)"),
    ("pertes_l", "Vols / vidanges qualifiés (L)"), ("conso_courante_l", "Conso courante (L)"),
    ("regularisation_cloture_l", "Régularisation clôture N−1 (L)"), ("pertes_regularisees_l", "Pertes régularisées N−1 (L)"),
    ("regularisation_livraisons_l", "Régularisation des livraisons N−1 (L)"), ("ecart_inventaire_l", "Écart d'inventaire (L)"),
    ("reclassement_l", "Reclassement (L)"), ("conso_declaree_l", "Conso déclarée (L)"), ("stock_fin_l", "Stock au dernier jour (L)"),
    ("libelle_statut", "Statut du stock au dernier jour"), ("confiance", "Confiance"), ("verdicts", "Verdict des bilans mesurés"),
    ("livraison_non_confirmee", "Livraison non confirmée"), ("alertes", "Alertes"),
    ("pertes_sites_solaires_l", "Pertes sites pur solaire (L)"), ("bouclage_l", "Bouclage (L)"),
    ("commentaire_regularisation", "Commentaire de régularisation"), ("phrase", "Calcul du stock au dernier jour"),
]


def _cellule(x: dict, k: str):
    v = x.get(k)
    if k == "verdicts":
        return " ; ".join(f"{b['debut']} → {b['fin'] or 'ouvert'} : {b['statut']}" for b in (v or [])) or None
    if k == "livraison_non_confirmee":
        return "oui" if v else None
    if k == "alertes":
        return " ; ".join(str(a) for a in (v or [])) or None
    return v


def _feuilles_chaine(wb, entete, mois: str) -> None:
    """Export Finance par site (§ 8.1) et tableau de passage (§ 8.2), si le mois est dans la chaîne comptable."""
    from fuel_tracking.services import chaine_comptable as CC

    r = CC.resume(mois)
    if not r["lignes"]:
        return
    lignes = sorted(r["lignes"], key=lambda x: x["site_id"])
    _feuille(wb.create_sheet("Export Finance par site"), entete, [lib for _, lib in COLONNES_FINANCE],
             [[_cellule(x, k) for k, _ in COLONNES_FINANCE] for x in lignes]
             + [["Total", None, None] + [r["totaux"].get(k) if k in r["totaux"] else None for k, _ in COLONNES_FINANCE[3:]]])
    _feuille(wb.create_sheet("Tableau de passage"), entete,
             ["Site", "Part mesurée (bilans, R5) (L)", "Part estimée (projection, reprise N−1) (L)", "Régularisation N−1 (L)",
              "Reclassement (L)", "Conso déclarée (L)", "Bilans mesurés concernés"],
             [[x["site_id"], p.get("mesure_l"), p.get("estime_l"), p.get("regularisation_l"), p.get("reclassement_l"),
               p.get("conso_declaree_l"), " ; ".join(f"{b['debut']} → {b['fin']} ({b['statut']}) : {b['part_l']} L" for b in p.get("bilans", []))]
              for x in lignes for p in [x.get("passage") or {}]])
    _feuille(wb.create_sheet("Mouvements"), entete, ["Site", "N° de demande ENOC", "Date", "Nature", "Litres", "Statut"],
             [[x["site_id"], m.get("ref"), m.get("jour"), m.get("nature"), m.get("litres"), m.get("statut")]
              for x in lignes for m in (x.get("mouvements") or [])])
    k = r["controles"]
    ws = wb.create_sheet("Contrôles")
    _feuille(ws, entete, ["Contrôle (§ 8.3)", "Résultat", "Détail"], [
        ["Bouclage de chaque ligne", "OK" if k["bouclage_ligne"]["ok"] else "KO", f"{k['bouclage_ligne']['nb']} site(s) en écart"],
        ["Continuité avec le stock figé N−1", "OK" if k["continuite"]["ok"] else "KO", f"{k['continuite']['nb']} site(s) en écart"],
        ["Cumul depuis le démarrage", "OK" if k["cumul"]["ok"] else "KO",
         f"déclaré {k['cumul'].get('declare_l')} L, attendu {k['cumul'].get('attendu_l')} L ; dont mesuré {k['cumul'].get('mesure_l')} L, "
         f"estimé {k['cumul'].get('estime_l')} L"],
        ["Commentaires de régularisation (> 50 L)", "OK" if k["commentaires_manquants"]["ok"] else "KO",
         f"{k['commentaires_manquants']['nb']} manquant(s)"],
        ["Sites non calculables", None, f"{k['non_calculables']['nb']} site(s)"],
        ["Périodes ouvertes (estimé, non certifié)", None,
         f"{r['periodes_ouvertes']['sites']} site(s), {r['periodes_ouvertes']['conso_estimee_non_certifiee_l']} L"],
    ])
    # § 3.4 : liste résiduelle à J + 5 jointe à la clôture, avec la conso projetée non certifiée
    from fuel_tracking.services import relances_periodes_ouvertes as R

    res = R.liste_residuelle(mois)
    _feuille(wb.create_sheet("Périodes ouvertes"), entete, [lib for _, lib in R.COLONNES["j+5"]],
             [[("oui" if x.get(k) else "non") if isinstance(x.get(k), bool) else x.get(k) for k, _ in R.COLONNES["j+5"]] for x in res])


def export_erp(mois: str, user) -> tuple[str, bytes]:
    """Stock valorisé au dernier prix : instantané gelé si le mois est envoyé, sinon chiffres actuels de l'écran (provisoire)."""
    from fuel_tracking.models import ClotureCarburantMois as C

    if not peut_envoyer(user):
        raise ClotureRefusee("Export ERP réservé au Fuel Manager (ou rôle ESCO Carburant) et aux administrateurs.", 403)
    d0, d1 = bornes(mois)
    c = C.objects.filter(mois=mois).first()
    if c is None:
        raise ClotureRefusee("Envoyez d'abord le mois à la Finance : l'export ERP part du mois gelé.", 409)
    prix = prix_litre()
    wb, entete = _classeur()
    ws = wb.active
    ws.title = "Stock valorisé"
    from fuel_tracking.models import LigneFinanceSite as L

    lf = list(L.objects.filter(mois=mois, fige=True).order_by("site_id"))
    if lf:   # chaîne comptable : stock au dernier jour = SF_c(N) figé (addendum v1.2.1)
        sites = [{"site_id": o.site_id, "site_name": o.site_name, "zone": o.region,
                  "stock_fin_l": None if o.stock_fin_l is None else float(o.stock_fin_l), "certification": o.libelle_statut} for o in lf]
    else:
        sites = c.sites
    lignes = []
    for s in sites:
        st = s.get("stock_fin_l")
        lignes.append([mois, s.get("site_id"), s.get("site_name"), s.get("zone"), st, prix,
                       None if st is None or prix is None else round(float(st) * prix), s.get("certification")])
    _feuille(ws, entete, ["Mois", "Site", "Nom", "Zone", "Stock fin de mois (L)", "Prix du litre (FCFA/L)", "Valeur (FCFA)", "Certification"], lignes)
    valorises = [l[6] for l in lignes if l[6] is not None]
    ws.append([])
    ws.append(["Total", None, None, None, sum(float(l[4]) for l in lignes if l[4] is not None) or None, prix, sum(valorises) if valorises else None])
    C.objects.filter(pk=c.pk).update(export_erp_par=user, export_erp_le=timezone.now(), export_erp_nb=c.export_erp_nb + 1)
    return f"export_erp_stock_{mois}.xlsx", _octets(wb)


def mois_gele(mois: str) -> bool:
    from fuel_tracking.models import ClotureCarburantMois as C

    return C.objects.filter(mois=mois).exists()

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
                      "variation_l": (r.get("stock") or {}).get("variation_l"),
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
    return {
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
    if C.objects.filter(mois=mois).exists():
        raise ClotureRefusee("Ce mois a déjà été envoyé à la Finance : il est gelé.", 409)
    d = donnees_ecran(d0, d1)
    ecarts = ecarts_m1(mois, d["chiffres"])
    justification = (justification or "").strip()
    if ecarts and not justification:
        raise ClotureRefusee("Les chiffres du mois précédent ont changé depuis leur envoi : justifiez l'écart avant d'envoyer.", 409,
                             ecarts_m1=ecarts)
    prix = prix_litre()
    chaine = _chaine_finale(mois)
    with transaction.atomic():
        c = C.objects.create(mois=mois, envoye_par=user, chiffres=d["chiffres"], sites=d["sites"], sites_non_traites=d["sites_non_traites"],
                             justification=justification, ecarts_m1=ecarts, prix_litre=prix)
        if chaine is not None:
            from fuel_tracking.services import chaine_comptable as CC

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
    for k, lib in LIGNES_FINANCE:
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
             [[lib, (c.chiffres.get(k) or {}).get("valeur")] for k, lib in LIGNES_FINANCE])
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
    return f"cloture_carburant_{c.mois}_finance.xlsx", _octets(wb)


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
    lignes = []
    for s in c.sites:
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

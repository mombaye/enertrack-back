"""Relances pour réduire les périodes ouvertes (addendum v1.2.1 § 3.4), la clôture étant remise après J + 5.

* J − 3 : liste des sites GE sans donnée ENOC (relevé, gardiennage, ticket) depuis J − 15 et sans refueling planifié avant
  J + 5. Envoyée au Fuel Manager pour un relevé de gardiennage ou de technicien entre J et J + 5.
* J + 5 : liste résiduelle (sites encore en période ouverte au dernier jour du mois), avec le volume de conso projeté non
  certifié ; jointe aussi au fichier de clôture (feuille « Périodes ouvertes »).
* Au-delà de 45 jours de période ouverte : alerte au Fuel Manager et à l'Energy Desk local, une fois par période ; la
  projection est alors en confiance « très faible » (§ 4.4).

Destinataires : FUEL_RELANCE_DESTINATAIRES (réglage) sinon les utilisateurs actifs Fuel Manager et Energy Desk local.
Aucune donnée n'est inventée : un site sans relevé connu affiche « aucun relevé » (n.d.)."""
from __future__ import annotations

import io
import logging
from datetime import date, timedelta

from django.conf import settings
from django.utils import timezone

from fuel_tracking.services import chaines_stock as cs

logger = logging.getLogger(__name__)

J_MOINS = 3
DEPUIS_J = 15
STATUTS_ANNULES = ("cancel", "reject", "refus", "annul")


def _chaine():
    from fuel_tracking.services import chaine_comptable as CC

    return CC


def bornes(mois: str) -> tuple[date, date, date]:
    """(J − 3, J, J + 5) du mois."""
    CC = _chaine()
    j = cs.dernier_jour(*CC._am(mois))
    return j - timedelta(days=J_MOINS), j, j + timedelta(days=cs.FENETRE_APRES_J)


def _sites_ge() -> dict:
    from fuel_tracking.models import DemarrageChaineStock as Dem

    from types import SimpleNamespace

    from fuel_tracking.services.base_ge import latest_sites

    CC = _chaine()
    tous = {d.site_id: d for d in Dem.objects.all()}
    out = {s: d for s, d in tous.items() if not CC.sans_cuve(d)}
    # A5 : le parc GE est celui de la Base GE en vigueur ; un site qui y a un GE est relancé même s'il est « sans cuve » dans la
    # clôture de novembre, ou s'il n'y était pas encore
    if tous:
        for s, nom in latest_sites().items():
            if s not in out:
                out[s] = tous.get(s) or SimpleNamespace(site_id=s, site_name=nom, region=None)
    return out


def _refuelings_planifies(sites: set[str], d0: date, d1: date) -> set[str]:
    """Sites avec un ticket ENOC planifié (date prévue) entre d0 et d1, ni annulé ni refusé."""
    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ

    CC = _chaine()
    out = set()
    for sid, planned, st in (EQ.objects.filter(site_id_resolved__in=list(sites), planned_at__isnull=False)
                             .exclude(type_family="PONCTION").values_list("site_id_resolved", "planned_at", "raw_status")):
        j = CC._jour(planned)
        if j and d0 <= j <= d1 and not any(x in str(st or "").lower() for x in STATUTS_ANNULES):
            out.add((sid or "").upper())
    return out


def liste_j_moins_3(mois: str, au: date | None = None) -> list[dict]:
    """Sites GE sans donnée ENOC depuis J − 15 et sans refueling planifié avant J + 5 (§ 3.4)."""
    from fuel_tracking.models import LigneFinanceSite as L

    CC = _chaine()
    _jm3, j, jp5 = bornes(mois)
    au = au or timezone.localdate()
    dems = _sites_ge()
    if not dems:
        return []
    depuis = j - timedelta(days=DEPUIS_J)
    donnees = CC._donnees_terrain(set(dems), j - timedelta(days=120), min(au, jp5))
    planifies = _refuelings_planifies(set(dems), depuis, jp5)
    lignes_fin = {o.site_id: o for o in L.objects.filter(mois=mois)}
    out = []
    for sid, dem in sorted(dems.items()):
        valides = [d for d in donnees.get(sid, []) if cs.valeur_borne(d, None)[0] is not None]
        recent = [d for d in valides if d.jour >= depuis]
        if recent or sid in planifies:
            continue
        dernier = max(valides, key=lambda d: d.jour, default=None)
        lf = lignes_fin.get(sid)
        out.append({
            "site_id": sid, "site_name": dem.site_name, "region": dem.region,
            "dernier_releve": dernier.jour.isoformat() if dernier else None,
            "source": cs.LIBELLE_SOURCE.get(dernier.source, dernier.source) if dernier else None,
            "jours_sans_releve": (au - dernier.jour).days if dernier else None,
            "stock_projete_l": float(lf.stock_fin_l) if lf and lf.stock_fin_l is not None else None,
            "confiance": (lf.confiance or None) if lf else None,
            "action": f"relevé de gardiennage ou de technicien entre le {j:%d/%m} et le {jp5:%d/%m}",
        })
    return out


def liste_residuelle(mois: str) -> list[dict]:
    """J + 5 : sites encore en période ouverte au dernier jour du mois, avec la conso projetée non certifiée."""
    from fuel_tracking.models import LigneFinanceSite as L

    out = []
    for o in L.objects.filter(mois=mois).order_by("site_id"):
        c = (o.detail or {}).get("certification") or {}
        if c.get("statut") != cs.PERIODE_OUVERTE:
            continue
        out.append({"site_id": o.site_id, "site_name": o.site_name, "region": o.region, "statut": c.get("libelle"),
                    "dernier_releve": c.get("dernier_releve"), "stock_estime_l": c.get("stock_estime_l"),
                    "conso_projetee_non_certifiee_l": c.get("conso_estimee_l"), "confiance": c.get("confiance"),
                    "alerte_45j": bool(c.get("alerte")), "phrase": c.get("phrase")})
    return out


def periodes_ouvertes_45j(au: date | None = None, seulement_nouvelles: bool = True):
    """Bilans terrain ouverts depuis plus de 45 jours (non encore signalés si `seulement_nouvelles`)."""
    from fuel_tracking.models import BilanTerrain

    au = au or timezone.localdate()
    qs = BilanTerrain.objects.filter(fin_jour__isnull=True, debut_jour__lt=au - timedelta(days=cs.ALERTE_PERIODE_OUVERTE_J))
    if seulement_nouvelles:
        qs = qs.filter(alerte_45j_le__isnull=True)
    return qs.order_by("debut_jour", "site_id")


# ── Fichier Excel et envoi ──────────────────────────────────────────────────────────────────────────────────────────────
COLONNES = {
    "j-3": [("site_id", "Site"), ("site_name", "Nom"), ("region", "Région"), ("dernier_releve", "Dernier relevé"),
            ("source", "Source"), ("jours_sans_releve", "Jours sans relevé"), ("stock_projete_l", "Stock projeté fin de mois (L)"),
            ("confiance", "Confiance"), ("action", "Action demandée")],
    "j+5": [("site_id", "Site"), ("site_name", "Nom"), ("region", "Région"), ("statut", "Statut"), ("dernier_releve", "Dernier relevé réel"),
            ("stock_estime_l", "Stock estimé au dernier jour, non certifiable (L)"),
            ("conso_projetee_non_certifiee_l", "Conso projetée non certifiée (L)"), ("confiance", "Confiance"),
            ("alerte_45j", "Plus de 45 jours"), ("phrase", "Calcul")],
    "45j": [("site_id", "Site"), ("debut", "Dernier relevé réel"), ("stock_l", "Stock au dernier relevé (L)"), ("source", "Source"),
            ("jours", "Jours de période ouverte")],
}
TITRES = {"j-3": "Relance J−3 : sites sans donnée ENOC depuis J−15", "j+5": "Périodes ouvertes à J+5 (jointes à la clôture)",
          "45j": "Périodes ouvertes depuis plus de 45 jours"}


def lignes_45j(qs, au: date | None = None) -> list[dict]:
    au = au or timezone.localdate()
    return [{"site_id": b.site_id, "debut": b.debut_jour.isoformat(), "stock_l": float(b.debut_stock_l),
             "source": cs.LIBELLE_SOURCE.get(b.debut_source, b.debut_source), "jours": (au - b.debut_jour).days, "id": b.pk} for b in qs]


def excel(etape: str, mois: str, lignes: list[dict]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = {"j-3": "Relance J-3", "j+5": "Périodes ouvertes", "45j": "Plus de 45 jours"}[etape]
    ws.append([f"{TITRES[etape]} — {mois}"])
    ws["A1"].font = Font(bold=True, size=12)
    ws.append([f"Calculé le {timezone.localtime():%d/%m/%Y %H:%M} · {len(lignes)} site(s) · n.d. = donnée absente (jamais 0)"])
    cols = COLONNES[etape]
    ws.append([lib for _, lib in cols])
    for c in ws[3]:
        c.font = Font(bold=True)
    for x in lignes:
        ws.append([("oui" if x.get(k) else "non") if isinstance(x.get(k), bool) else ("n.d." if x.get(k) is None else x.get(k))
                   for k, _ in cols])
    for i, (_, lib) in enumerate(cols, 1):
        ws.column_dimensions[ws.cell(3, i).column_letter].width = max(12, min(60, len(lib) + 4))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def destinataires() -> list[str]:
    conf = list(getattr(settings, "FUEL_RELANCE_DESTINATAIRES", []) or [])
    if conf:
        return conf
    from django.contrib.auth import get_user_model

    from fuel_tracking import droits_fuel as DF

    return sorted({e for e in get_user_model().objects.filter(is_active=True, role_fuel__in=[DF.FUEL_MANAGER, DF.ENERGY_DESK_LOCAL])
                   .exclude(email="").values_list("email", flat=True) if e})


def envoyer(etape: str, mois: str, lignes: list[dict]) -> dict:
    """Mail + Excel au Fuel Manager et à l'Energy Desk local. Sans destinataire : rien n'est envoyé (statut renvoyé)."""
    from django.core.mail import EmailMessage

    dest = destinataires()
    if not lignes:
        return {"statut": "rien_a_envoyer", "sites": 0}
    if not dest:
        return {"statut": "non_configure", "sites": len(lignes),
                "detail": "Aucun destinataire : FUEL_RELANCE_DESTINATAIRES vide et aucun Fuel Manager / Energy Desk local avec e-mail."}
    corps = [f"{TITRES[etape]} — {mois}", "", f"{len(lignes)} site(s) : détail dans le fichier joint.", "",
             "Addendum v1.2.1 § 3.4 : un relevé réel entre J et J+5 ferme la période ; sinon le stock du dernier jour reste projeté "
             "(non certifiable).", "", "Message automatique EnerTrack."]
    m = EmailMessage(f"[EnerTrack] {TITRES[etape]} — {mois}", "\n".join(corps), settings.DEFAULT_FROM_EMAIL, dest)
    m.attach(f"enertrack_{etape.replace('+', 'plus').replace('-', 'moins')}_{mois}.xlsx", excel(etape, mois, lignes),
             "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    m.send(fail_silently=False)
    return {"statut": "envoye", "sites": len(lignes), "destinataires": len(dest)}


def tache_du_jour(au: date | None = None, envoyer_mails: bool = True) -> dict:
    """Appelée chaque matin : J − 3 du mois en cours, J + 5 du mois précédent, alertes 45 jours (une fois par période)."""
    CC = _chaine()
    au = au or timezone.localdate()
    out: dict = {"au": au.isoformat()}
    if CC.premier_mois() is None:
        return {**out, "statut": "sans_demarrage"}
    mois = f"{au.year}-{au.month:02d}"
    prec = CC._mois(*cs.mois_precedent(au.year, au.month))
    if au == bornes(mois)[0] and mois >= CC.premier_mois():
        lg = liste_j_moins_3(mois, au)
        out["j-3"] = envoyer("j-3", mois, lg) if envoyer_mails else {"sites": len(lg)}
    if au == bornes(prec)[2] and prec >= CC.premier_mois():
        lg = liste_residuelle(prec)
        out["j+5"] = envoyer("j+5", prec, lg) if envoyer_mails else {"sites": len(lg)}
    qs = list(periodes_ouvertes_45j(au))
    if qs:
        lg = lignes_45j(qs, au)
        r = envoyer("45j", mois, lg) if envoyer_mails else {"statut": "simulation", "sites": len(lg)}
        if r.get("statut") == "envoye":
            from fuel_tracking.models import BilanTerrain

            BilanTerrain.objects.filter(pk__in=[b.pk for b in qs]).update(alerte_45j_le=timezone.now())
        out["45j"] = r
    return out

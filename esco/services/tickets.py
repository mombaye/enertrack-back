"""Moteur « anomalie → ticket » (MVP0, module pilote : marge GRID négative + certification).

Règles (décisions du 21/12/2026) :
  - création automatique : une anomalie détectée sans ticket → ticket OUVERT, responsable = rôle métier de la source,
    échéance = aujourd'hui + délai de la source (réglage ESCO_TICKET_DELAIS_JOURS) ;
  - mise à jour : anomalie toujours présente → le montant suit la source (événement tracé s'il change) ;
  - fermeture automatique : l'anomalie a disparu de la source → CLOS / AUTO (le gain reste à valider par une personne) ;
  - réouverture : une anomalie qui revient sur un ticket clos AUTOMATIQUEMENT le rouvre ; un ticket clos par une personne
    (résolu ou sans suite) n'est jamais rouvert par la machine ;
  - « Récupéré / économisé » = somme des gains validés des tickets clos (jamais estimé).
Lecture seule sur les sources ; seules les tables esco_* sont écrites.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from esco.models import Ticket, TicketEvenement as E

DELAIS_DEFAUT = {Ticket.Source.MARGE_NOK: 15, Ticket.Source.CERTIFICATION: 10}
CERTIF_FENETRE_JOURS = 180   # factures dont la période se termine dans les 6 derniers mois


def _delai(source: str) -> int:
    from esco.services.tickets_mvp1 import DELAIS_MVP1

    defaut = DELAIS_DEFAUT.get(source, DELAIS_MVP1.get(source, 15))
    return int(getattr(settings, "ESCO_TICKET_DELAIS_JOURS", {}).get(source, defaut))


def _f(v):
    return None if v is None else float(v)


def _fmt(v) -> str:
    return "n.d." if v is None else f"{float(v):,.0f}".replace(",", " ") + " F"


def synchroniser_source(source: str, anomalies: dict[str, dict], encore_valables, aujourd_hui: date | None = None) -> dict:
    """anomalies : cle_source → champs du ticket (site, site_code, site_nom, periode, probleme, montant_en_jeu,
    montant_libelle, responsable_role, donnees). encore_valables(cles) → ensemble des clés de tickets ouverts dont
    l'anomalie existe encore dans la source (les autres sont fermés automatiquement)."""
    aujourd_hui = aujourd_hui or timezone.localdate()
    st = {"crees": 0, "mis_a_jour": 0, "clos_auto": 0, "rouverts": 0}
    existants = {t.cle_source: t for t in Ticket.objects.filter(source=source, cle_source__in=list(anomalies))}
    with transaction.atomic():
        for cle, a in anomalies.items():
            t = existants.get(cle)
            if t is None:
                t = Ticket.objects.create(source=source, cle_source=cle, echeance=aujourd_hui + timedelta(days=_delai(source)), **a)
                E.objects.create(ticket=t, action=E.Action.CREATION, detail=a["probleme"],
                                 apres={"montant_en_jeu": _f(a.get("montant_en_jeu"))})
                st["crees"] += 1
                continue
            if t.statut == Ticket.Statut.CLOS:
                if t.cloture != Ticket.Cloture.AUTO:
                    continue   # décision humaine : jamais rouvert par la machine
                t.statut, t.cloture, t.clos_le = Ticket.Statut.OUVERT, "", None
                t.echeance = aujourd_hui + timedelta(days=_delai(source))
                E.objects.create(ticket=t, action=E.Action.REOUVERTURE, detail="L'anomalie est de nouveau présente dans la source.",
                                 apres={"reclame_senelec": False})
                st["rouverts"] += 1
            avant = t.montant_en_jeu
            nouveau = a.get("montant_en_jeu")
            if (avant is None) != (nouveau is None) or (avant is not None and abs(Decimal(avant) - Decimal(nouveau)) >= 1):
                E.objects.create(ticket=t, action=E.Action.MISE_A_JOUR, avant={"montant_en_jeu": _f(avant)},
                                 apres={"montant_en_jeu": _f(nouveau)})
                st["mis_a_jour"] += 1
            for k in ("montant_en_jeu", "montant_libelle", "probleme", "donnees", "site", "site_nom", "periode"):
                setattr(t, k, a.get(k, getattr(t, k)))
            t.save()
        ouverts = list(Ticket.objects.filter(source=source).exclude(statut=Ticket.Statut.CLOS).exclude(cle_source__in=list(anomalies))
                       .exclude(cle_source__startswith="manuel:"))   # ouverts à la main : fermés par une personne
        valables = encore_valables([t.cle_source for t in ouverts]) if ouverts else set()
        maintenant = timezone.now()
        for t in ouverts:
            if t.cle_source in valables:
                continue
            t.statut, t.cloture, t.clos_le = Ticket.Statut.CLOS, Ticket.Cloture.AUTO, maintenant
            t.save(update_fields=["statut", "cloture", "clos_le", "maj_le"])
            E.objects.create(ticket=t, action=E.Action.CLOTURE_AUTO, detail="Anomalie disparue de la source (recalcul ou décision).")
            st["clos_auto"] += 1
    return st


# ── Source 1 : marge GRID négative (Évaluation financière) ────────────────────────────────────────────────────────────────

ROLE_OWNER_BO = {"Grid Manager": Ticket.Role.GRID_MANAGER, "O&M": Ticket.Role.OM}


def _mois_evalues(nb: int = 2) -> list[tuple[int, int]]:
    from financial.models import FinancialEvaluation as FE

    reels = (FE.CalculationSource.PAID_INVOICE, FE.CalculationSource.RAW_UNPAID_INVOICE)
    return list(FE.objects.filter(calculation_source__in=reels).values_list("year", "month").distinct()
                .order_by("-year", "-month")[:nb])


def anomalies_marge(mois: list[tuple[int, int]]) -> dict[str, dict]:
    """Sites en marge GRID négative sur factures réelles (payées, sinon non payées) : jamais sur une estimation seule, ni sur un load pas
    encore confirmé (mesuré, dernier connu ou facturé) : la redevance peut encore changer à l'import des loads du mois."""
    from django.db.models import Q

    from bo_analysis.models import BOMarginSnapshot
    from financial.models import FinancialEvaluation as FE
    from financial.services.loads import CONFIRMES

    reels = (FE.CalculationSource.PAID_INVOICE, FE.CalculationSource.RAW_UNPAID_INVOICE)
    owners = dict(BOMarginSnapshot.objects.exclude(action_owner="").exclude(site__isnull=True)
                  .values_list("site__site_id", "action_owner"))
    out = {}
    for y, m in mois:
        for ev in (FE.objects.select_related("site").filter(Q(load_origine__isnull=True) | Q(load_origine__in=CONFIRMES), year=y, month=m,
                                                            marge_statut=FE.MargeStatut.NOK, calculation_source__in=reels)):
            s = ev.site
            per = f"{y:04d}-{m:02d}"
            rec = f" — {ev.recurrence_mois_nok} mois NOK consécutifs" if (ev.recurrence_mois_nok or 0) >= 3 else ""
            out[f"{s.site_id}:{per}"] = {
                "site": s, "site_code": s.site_id, "site_nom": s.name or "", "periode": per,
                "probleme": (f"Marge GRID négative {per} : redevance {_fmt(ev.redevance)} − facture Sénélec HT "
                             f"{_fmt(ev.montant_base_calcul)} = {_fmt(ev.marge)}{rec}"
                             + (" (factures non payées, provisoire)" if ev.is_provisional else "")),
                "montant_en_jeu": -Decimal(ev.marge) if ev.marge is not None else None,
                "montant_libelle": "Perte de marge du mois (redevance − facture HT)",
                "responsable_role": ROLE_OWNER_BO.get(owners.get(s.site_id, ""), Ticket.Role.NRJ_DESK),
                "donnees": {"redevance": _f(ev.redevance), "facture_ht": _f(ev.montant_base_calcul), "marge": _f(ev.marge),
                            "source_calcul": ev.calculation_source, "provisoire": ev.is_provisional,
                            "recurrence_mois_nok": ev.recurrence_mois_nok},
            }
    return out


def marge_encore_nok(cles: list[str]) -> set[str]:
    """Clés « SITE:AAAA-MM » dont l'évaluation est toujours NOK, ou pas encore recalculée (on ne ferme pas sans preuve)."""
    from financial.models import FinancialEvaluation as FE

    garder = set()
    for cle in cles:
        site, per = cle.rsplit(":", 1)
        y, m = map(int, per.split("-"))
        ev = FE.objects.filter(site__site_id=site, year=y, month=m).values_list("marge_statut", flat=True).first()
        if ev is None or ev == FE.MargeStatut.NOK:
            garder.add(cle)
    return garder


# ── Source 2 : factures en anomalie (certification) ───────────────────────────────────────────────────────────────────────

def _derniers_resultats(aujourd_hui: date):
    """Dernier résultat de certification de chaque facture dont la période se termine dans la fenêtre."""
    from certification.models import CertificationResult as CR

    depuis = aujourd_hui - timedelta(days=CERTIF_FENETRE_JOURS)
    vus, out = set(), []
    for r in (CR.objects.select_related("invoice", "site").filter(invoice__date_fin_periode__gte=depuis)
              .order_by("invoice_id", "-cert_batch_id")):
        if r.invoice_id in vus:
            continue
        vus.add(r.invoice_id)
        out.append(r)
    return out


def _en_anomalie(r) -> bool:
    from certification.services.suivi import CATEGORIES

    return r.decision_validation is None and r.status in CATEGORIES["ANOMALIE"] + CATEGORIES["ALERTE_MESURE"]


def anomalies_certification(aujourd_hui: date | None = None) -> dict[str, dict]:
    aujourd_hui = aujourd_hui or timezone.localdate()
    out = {}
    for r in _derniers_resultats(aujourd_hui):
        if not _en_anomalie(r) or r.site is None:
            continue
        f = r.invoice
        per = f.date_fin_periode.strftime("%Y-%m") if f.date_fin_periode else ""
        var = f" ; montant {float(r.variation_montant_pct):+.0f} % vs historique" if r.variation_montant_pct is not None else ""
        out[f"facture:{f.pk}"] = {
            "site": r.site, "site_code": r.site.site_id, "site_nom": r.site.name or "", "periode": per,
            "probleme": f"Facture {f.numero_facture} : {r.get_status_display()}{var}",
            "montant_en_jeu": f.montant_ttc, "montant_libelle": "TTC de la facture en anomalie",
            "responsable_role": Ticket.Role.CERTIFICATION,
            "donnees": {"facture": f.numero_facture, "statut_certification": r.status, "resultat_id": r.pk,
                        "campagne": r.cert_batch_id, "variation_montant_pct": _f(r.variation_montant_pct),
                        "periode": [str(f.date_debut_periode or ""), str(f.date_fin_periode or "")]},
        }
    return out


def certification_encore_en_anomalie(cles: list[str]) -> set[str]:
    from certification.models import CertificationResult as CR

    garder = set()
    for cle in cles:
        r = CR.objects.filter(invoice_id=int(cle.split(":")[1])).order_by("-cert_batch_id").first()
        if r is None or _en_anomalie(r):
            garder.add(cle)
    return garder


def generer_tickets(aujourd_hui: date | None = None) -> dict:
    """Passe complète (tâche de nuit, après le recalcul de la marge) : sources pilotes + sources du 23/12/2026."""
    from esco.services.tickets_mvp1 import generer_tickets_mvp1

    return {
        "marge": synchroniser_source(Ticket.Source.MARGE_NOK, anomalies_marge(_mois_evalues()), marge_encore_nok, aujourd_hui),
        "certification": synchroniser_source(Ticket.Source.CERTIFICATION, anomalies_certification(aujourd_hui),
                                             certification_encore_en_anomalie, aujourd_hui),
        **generer_tickets_mvp1(aujourd_hui),
    }


# ── Actions humaines (toutes tracées) ────────────────────────────────────────────────────────────────────────────────────

class ActionRefusee(Exception):
    pass


def _evt(t, action, user, detail="", avant=None, apres=None):
    E.objects.create(ticket=t, action=action, par=user if getattr(user, "is_authenticated", False) else None,
                     detail=detail or "", avant=avant, apres=apres)


def agir(t: Ticket, action: str, user, donnees: dict) -> Ticket:
    """Actions : prendre, affecter, echeance, commenter, reclamer, clore, rouvrir. Un ticket clos n'accepte que « rouvrir » et
    « commenter ». La clôture « résolu » peut porter un gain validé (FCFA ≥ 0) ; « sans suite » n'en porte jamais."""
    from datetime import date as _date
    from django.contrib.auth import get_user_model

    commentaire = (donnees.get("commentaire") or "").strip()
    clos = t.statut == Ticket.Statut.CLOS
    if clos and action not in ("rouvrir", "commenter"):
        raise ActionRefusee("Ticket clos : rouvrez-le d'abord.")
    with transaction.atomic():
        if action == "prendre":
            avant = t.responsable_id
            t.responsable, t.statut = user, Ticket.Statut.EN_COURS
            _evt(t, E.Action.PRISE_EN_CHARGE, user, commentaire, {"responsable": avant}, {"responsable": user.pk})
        elif action == "affecter":
            avant = {"role": t.responsable_role, "responsable": t.responsable_id}
            role = donnees.get("responsable_role") or t.responsable_role
            if role not in Ticket.Role.values:
                raise ActionRefusee("Rôle inconnu.")
            uid = donnees.get("responsable_id")
            t.responsable_role = role
            t.responsable = get_user_model().objects.filter(pk=uid, is_active=True).first() if uid else None
            if uid and t.responsable is None:
                raise ActionRefusee("Utilisateur introuvable ou inactif.")
            _evt(t, E.Action.AFFECTATION, user, commentaire, avant, {"role": role, "responsable": t.responsable_id})
        elif action == "echeance":
            try:
                nouvelle = _date.fromisoformat(str(donnees.get("echeance")))
            except ValueError:
                raise ActionRefusee("Échéance attendue au format AAAA-MM-JJ.")
            _evt(t, E.Action.ECHEANCE, user, commentaire, {"echeance": str(t.echeance) if t.echeance else None},
                 {"echeance": str(nouvelle)})
            t.echeance = nouvelle
        elif action == "commenter":
            if not commentaire:
                raise ActionRefusee("Commentaire vide.")
            _evt(t, E.Action.COMMENTAIRE, user, commentaire)
        elif action == "reclamer":   # réclamé à Sénélec (ou réclamation annulée) : trace seule, voir esco/services/colonnes.py
            from esco.services.colonnes import RECLAME
            oui = donnees.get("reclame", True) not in (False, "false", "0", 0)
            texte = "Réclamé à Sénélec" if oui else "Réclamation à Sénélec annulée"
            _evt(t, E.Action.COMMENTAIRE, user, f"{texte}{' : ' + commentaire if commentaire else ''}", None, {RECLAME: oui})
            if oui and t.statut == Ticket.Statut.OUVERT:
                t.statut = Ticket.Statut.EN_COURS
        elif action == "clore":
            motif = donnees.get("cloture")
            if motif not in (Ticket.Cloture.RESOLU, Ticket.Cloture.SANS_SUITE):
                raise ActionRefusee("Motif de clôture attendu : RESOLU ou SANS_SUITE.")
            if not commentaire:
                raise ActionRefusee("Un commentaire est obligatoire pour clore un ticket.")
            gain = donnees.get("gain_valide")
            if gain not in (None, ""):
                if motif == Ticket.Cloture.SANS_SUITE:
                    raise ActionRefusee("Un ticket classé sans suite ne porte pas de gain.")
                try:
                    gain = Decimal(str(gain).replace(" ", "").replace(",", "."))
                except Exception:
                    raise ActionRefusee("Gain invalide.")
                if gain < 0:
                    raise ActionRefusee("Le gain validé ne peut pas être négatif.")
                t.gain_valide, t.gain_valide_par, t.gain_valide_le = gain, user, timezone.now()
                _evt(t, E.Action.GAIN, user, commentaire, None, {"gain_valide": float(gain)})
            t.statut, t.cloture, t.clos_le = Ticket.Statut.CLOS, motif, timezone.now()
            _evt(t, E.Action.CLOTURE, user, commentaire, None, {"cloture": motif})
        elif action == "rouvrir":
            if not clos:
                raise ActionRefusee("Le ticket n'est pas clos.")
            if not commentaire:
                raise ActionRefusee("Un commentaire est obligatoire pour rouvrir un ticket.")
            avant = {"cloture": t.cloture, "gain_valide": _f(t.gain_valide)}
            t.statut, t.cloture, t.clos_le = Ticket.Statut.EN_COURS, "", None
            t.gain_valide = t.gain_valide_par = t.gain_valide_le = None
            _evt(t, E.Action.REOUVERTURE, user, commentaire, avant, {"reclame_senelec": False})
        else:
            raise ActionRefusee("Action inconnue.")
        t.save()
    return t

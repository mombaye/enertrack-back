# certification/services/controles_v11.py
"""
Contrôles de certification ajoutés par le dossier Améliorations v1.1
(validés le 09/12/2026). Un résultat par contrôle : OK, KO ou NON_EVALUABLE
(donnée absente, jamais assimilée à OK).

  C01  unicité du numéro de facture                              (CE-20)
  C03  complétude des champs obligatoires                        (CE-20)
  C04  durée de période plausible : 20–70 j spécial, 45–100 j général (CE-20)
  C08  continuité du calendrier : trou chiffré en jours et en HT  (CE-21)
  C15  conso ≤ Pmax × 24 × N — bloquant                          (CE-24)
  C16  facteur de charge conso / (Pmax × 24 × N) dans [5 % ; 95 %] (CE-24)
  C22  PS facturée = PS du contrat (code tarif et comptage : DA-05) (CE-27)
  C27  concordance FMS / SENELEC : > +15 % sous-mesure, < −10 % sur-mesure,
       _PERSISTENT si la facture précédente est du même côté      (CE-30)

Seul C15 en KO change le statut (une facture certifiée passe en revue) :
le dossier le qualifie d'impossible physiquement. Les autres sont des signaux.
"""
from __future__ import annotations

from decimal import Decimal

OK, KO, NE = "OK", "KO", "NON_EVALUABLE"

DEFAULT_PARAMS_CONTROLES = {
    "CTRL_DUREE_SPECIAL_JOURS": [20, 70],
    "CTRL_DUREE_GENERAL_JOURS": [45, 100],
    "CTRL_FACTEUR_CHARGE_BORNES": ["0.05", "0.95"],
}


def _d(x):
    return None if x is None else Decimal(str(x))


def _c(code, resultat, message="", **valeurs):
    out = {"code": code, "resultat": resultat, "message": message}
    out.update({k: (float(v) if isinstance(v, Decimal) else v) for k, v in valeurs.items()})
    return out


def _params(invoice):
    from billing.senelec_engine import get_params
    from estimation.algo_v1 import DEFAULT_PARAMS_ESTIMATION
    return get_params(invoice.date_debut_periode,
                      extra_defaults={**DEFAULT_PARAMS_ESTIMATION, **DEFAULT_PARAMS_CONTROLES})


def _segment(invoice, params):
    from billing import senelec_engine as engine
    police = engine.normalize_police(invoice.type_de_tarif)
    return engine.segment(police, params) if police else None


def c01_unicite(invoice):
    from billing.models import SonatelInvoice
    autres = list(SonatelInvoice.objects.filter(numero_facture=invoice.numero_facture)
                  .exclude(pk=invoice.pk)
                  .exclude(payment_status=SonatelInvoice.PaymentStatus.CANCELLED)
                  .values_list("numero_compte_contrat", flat=True)[:5])
    if autres:
        return _c("C01", KO, f"Numéro de facture présent {len(autres) + 1} fois (contrats {', '.join(sorted(set(autres)))})")
    return _c("C01", OK)


CHAMPS_COMMUNS = {"date_debut_periode": "date de début", "date_fin_periode": "date de fin",
                  "type_de_tarif": "code tarif", "nb_jour_facturation": "nombre de jours",
                  "conso_facturee": "consommation"}
CHAMPS_SPECIAL = {"ancien_index_k1": "ancien index K1", "nouvel_index_k1": "nouvel index K1",
                  "ancien_index_k2": "ancien index K2", "nouvel_index_k2": "nouvel index K2",
                  "puissance_souscrite": "PS", "puissance_max_relevee": "Pmax", "valeur_cosinus_phi": "cos φ"}
CHAMPS_GENERAL = {"ai_cg": "ancien index", "ni_cg": "nouvel index"}


def c03_completude(invoice, segment):
    champs = dict(CHAMPS_COMMUNS)
    if segment == "SPECIAL":
        champs.update(CHAMPS_SPECIAL)
    elif segment == "GENERAL":
        champs.update(CHAMPS_GENERAL)
    manquants = [lib for f, lib in champs.items() if getattr(invoice, f, None) in (None, "")]
    if manquants:
        return _c("C03", KO, "Champs vides : " + ", ".join(manquants), manquants=manquants)
    if segment is None:
        return _c("C03", NE, "Segment client inconnu : index, PS, Pmax et cos φ non vérifiés")
    return _c("C03", OK)


def c04_duree(invoice, segment, params):
    d1, d2 = invoice.date_debut_periode, invoice.date_fin_periode
    if not d1 or not d2:
        return _c("C04", NE, "Dates de période absentes")
    if segment is None:
        return _c("C04", NE, "Segment client inconnu")
    n = (d2 - d1).days + 1
    lo, hi = params["CTRL_DUREE_SPECIAL_JOURS" if segment == "SPECIAL" else "CTRL_DUREE_GENERAL_JOURS"]
    if lo <= n <= hi:
        return _c("C04", OK, jours=n)
    return _c("C04", KO, f"Période de {n} jours hors bornes {lo}–{hi} j", jours=n)


def c08_continuite(invoice):
    from billing.models import SonatelInvoice
    d1, d2 = invoice.date_debut_periode, invoice.date_fin_periode
    if not d1 or not d2:
        return _c("C08", NE, "Dates de période absentes")
    prev = (SonatelInvoice.objects
            .filter(numero_compte_contrat=invoice.numero_compte_contrat, date_fin_periode__lt=d1)
            .exclude(numero_facture=invoice.numero_facture)
            .exclude(payment_status=SonatelInvoice.PaymentStatus.CANCELLED)
            .order_by("-date_fin_periode", "-id").first())
    if prev is None:
        return _c("C08", NE, "Aucune facture précédente pour ce contrat")
    trou = (d1 - prev.date_fin_periode).days - 1
    if trou <= 0:
        return _c("C08", OK)
    n = (d2 - d1).days + 1
    ht = _d(invoice.montant_hors_tva)
    montant = (ht * trou / n).quantize(Decimal("1")) if ht is not None and n > 0 else None
    conso = _d(invoice.conso_facturee)
    kwh = (conso * trou / n).quantize(Decimal("1")) if conso is not None and n > 0 else None
    msg = (f"Trou de {trou} jours après la facture {prev.numero_facture} "
           f"(fin {prev.date_fin_periode:%d/%m/%Y})")
    if montant is not None:
        msg += f" : provision manquante estimée {montant:,.0f} FCFA HT".replace(",", " ")
    return _c("C08", KO, msg, jours=trou, montant_estime_ht=montant, kwh_estime=kwh,
              facture_precedente=prev.numero_facture)


def c15_c16(invoice, params):
    pmax, conso = _d(invoice.puissance_max_relevee), _d(invoice.conso_facturee)
    d1, d2 = invoice.date_debut_periode, invoice.date_fin_periode
    if pmax is None or pmax <= 0 or conso is None or not d1 or not d2:
        msg = "Pmax, consommation ou dates absentes"
        return [_c("C15", NE, msg), _c("C16", NE, msg)]
    n = (d2 - d1).days + 1
    borne = pmax * 24 * n
    fc = conso / borne
    c15 = (_c("C15", OK, borne_kwh=borne) if conso <= borne else
           _c("C15", KO, f"Consommation {conso:,.0f} kWh > Pmax × 24 h × {n} j = {borne:,.0f} kWh : impossible"
              .replace(",", " "), borne_kwh=borne))
    lo, hi = (Decimal(str(b)) for b in params["CTRL_FACTEUR_CHARGE_BORNES"])
    c16 = (_c("C16", OK, facteur_charge=fc.quantize(Decimal("0.0001"))) if lo <= fc <= hi else
           _c("C16", KO, f"Facteur de charge {fc:.1%} hors [{lo:.0%} ; {hi:.0%}]",
              facteur_charge=fc.quantize(Decimal("0.0001"))))
    return [c15, c16]


def c22_conformite(invoice):
    from billing.models import ContractSiteLink
    ps = _d(invoice.puissance_souscrite)
    link = ContractSiteLink.objects.filter(numero_compte_contrat=invoice.numero_compte_contrat).first()
    ps_contrat = _d(link.puissance_contractuelle) if link else None
    if ps is None or ps_contrat is None:
        return _c("C22", NE, "PS facturée ou PS du contrat absente")
    if ps == ps_contrat:
        return _c("C22", OK, ps_facturee=ps, ps_contrat=ps_contrat)
    return _c("C22", KO, f"PS facturée {ps:g} kW ≠ PS du contrat {ps_contrat:g} kW", ps_facturee=ps,
              ps_contrat=ps_contrat)


def _paire_c27(result):
    """(facture, FMS grid) d'un résultat ; jamais l'ACM de repli (il inclut l'énergie du groupe)."""
    if not result.fms_available or result.acm_available or result.conso_fms_periode is None:
        return None
    return (result.conso_facturee_periode, result.conso_fms_periode)


def c27_concordance(result, params):
    from certification.models import CertificationResult
    from estimation.algo_v1 import c27

    cur = _paire_c27(result)
    if cur is None or not cur[0]:
        return _c("C27", NE, "Mesure du compteur grid FMS absente sur la période")
    paires = [cur]
    inv = result.invoice
    if inv.date_debut_periode:
        prev = (CertificationResult.objects
                .filter(invoice__numero_compte_contrat=inv.numero_compte_contrat,
                        invoice__date_fin_periode__lt=inv.date_debut_periode)
                .exclude(invoice__numero_facture=inv.numero_facture)
                .order_by("-invoice__date_fin_periode", "-id").first())
        p = _paire_c27(prev) if prev else None
        if p and p[0]:
            paires.append(p)
    flag, ecart = c27(paires, params)
    if ecart is None:
        return _c("C27", NE, "Énergies trop faibles pour comparer (< 100 kWh)")
    if flag is None:
        return _c("C27", OK, ecart=ecart.quantize(Decimal("0.0001")))
    cause = "sous-mesure FMS" if flag.startswith("METER_UNDER") else "sur-mesure FMS"
    persist = " sur 2 périodes consécutives" if flag.endswith("_PERSISTENT") else ""
    return _c("C27", KO, f"{flag} : écart {ecart:+.1%} ({cause}{persist})", indicateur=flag,
              ecart=ecart.quantize(Decimal("0.0001")))


def evaluer(result) -> list[dict]:
    """Tous les contrôles v1.1 d'un résultat de certification (lecture seule)."""
    invoice = result.invoice
    params = _params(invoice)
    segment = _segment(invoice, params)
    out = [c01_unicite(invoice), c03_completude(invoice, segment), c04_duree(invoice, segment, params),
           c08_continuite(invoice)]
    out += c15_c16(invoice, params)
    out += [c22_conformite(invoice), c27_concordance(result, params)]
    return out

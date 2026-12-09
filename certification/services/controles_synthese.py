# certification/services/controles_synthese.py
"""Synthèse, pour une campagne, des contrôles v1.1 stockés dans CertificationResult.controles.

Lecture seule : rien n'est recalculé. Une facture certifiée avant le dossier v1.1
n'a pas de contrôles : elle est comptée à part (« non contrôlées »), jamais comme OK.
"""
from __future__ import annotations

from .controles_v11 import KO, NE, OK

LIBELLES = {
    "C01": "Numéro de facture unique",
    "C03": "Champs obligatoires renseignés",
    "C04": "Durée de période plausible",
    "C08": "Continuité du calendrier",
    "C15": "Conso ≤ Pmax × 24 × jours (bloquant)",
    "C16": "Facteur de charge 5 %–95 %",
    "C22": "PS facturée = PS du contrat",
    "C27": "Concordance FMS / SENELEC",
}
MAX_ANOMALIES = 1000


def synthese_controles(batch) -> dict:
    rows = (batch.results.select_related("invoice", "site")
            .order_by("id")
            .values_list("id", "status", "controles", "site__site_id",
                         "invoice__numero_facture", "invoice__numero_compte_contrat"))
    par_code = {code: {"code": code, "libelle": lib, OK: 0, KO: 0, NE: 0} for code, lib in LIBELLES.items()}
    anomalies, nb, nb_controlees, nb_avec_ko = [], 0, 0, 0
    for rid, status, controles, site_id, num, contrat in rows:
        nb += 1
        if not controles:
            continue
        nb_controlees += 1
        ko = False
        for c in controles:
            code, res = c.get("code"), c.get("resultat")
            ligne = par_code.setdefault(code, {"code": code, "libelle": code, OK: 0, KO: 0, NE: 0})
            if res in (OK, KO, NE):
                ligne[res] += 1
            if res == KO:
                ko = True
                if len(anomalies) < MAX_ANOMALIES:
                    anomalies.append({"result_id": rid, "site_id": site_id, "numero_facture": num,
                                      "numero_compte_contrat": contrat, "status": status,
                                      "code": code, "message": c.get("message", "")})
        nb_avec_ko += ko
    return {
        "batch_id": batch.id,
        "echeance_year": batch.echeance_year,
        "echeance_month": batch.echeance_month,
        "nb_resultats": nb,
        "nb_controles": nb_controlees,
        "nb_non_controles": nb - nb_controlees,
        "nb_avec_anomalie": nb_avec_ko,
        "par_code": [{"code": l["code"], "libelle": l["libelle"], "ok": l[OK], "ko": l[KO],
                      "non_evaluable": l[NE]} for l in par_code.values()],
        "anomalies": anomalies,
        "anomalies_tronquees": sum(l[KO] for l in par_code.values()) > len(anomalies),
    }

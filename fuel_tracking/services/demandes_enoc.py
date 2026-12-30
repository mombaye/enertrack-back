"""Toutes les demandes ENOC d'un mois, retenues ou exclues de la chaîne comptable, avec le motif (C5, 28/12/2026).

Le motif vient des mêmes fonctions que le calcul (chaines_stock.lire_ticket, valeur_borne, chaine_comptable.marquer_declarees) : la liste
dit exactement ce que le calcul a fait. Lecture seule."""
from __future__ import annotations

from datetime import date, datetime

from django.utils import timezone

from fuel_tracking.services import chaines_stock as cs

COLONNES = (("site_id", "Site"), ("site_name", "Nom"), ("ref", "N° de demande ENOC"), ("jour", "Date"), ("nature", "Nature"),
            ("statut_enoc", "Statut ENOC"), ("quantite_l", "Quantité de la demande (L)"), ("compte_l", "Litres comptés dans le mois"),
            ("decision", "Retenue ou exclue"), ("motif", "Motif"), ("borne", "Niveau utilisé comme borne"))
NATURES = {cs.LIVRAISON: "Livraison", cs.RAJOUT: "Ponction, ajout", cs.RETRAIT: "Ponction, retrait", cs.VOL: "Vol", cs.VIDANGE: "Vidange / fuite",
           cs.ECART_INVENTAIRE: "Écart d'inventaire"}


def _j(iso: str) -> str:
    return f"{iso[8:10]}/{iso[5:7]}"


def quand(ligne: dict | None) -> str:
    """« du JJ/MM HH:MM » : heure du calcul qui a écrit la ligne du site ; « du mois » si elle n'est pas connue."""
    v = (ligne or {}).get("calcule_a")
    return f"du {timezone.localtime(datetime.fromisoformat(v)):%d/%m %H:%M}" if v else "du mois"


def change(mv: cs.Mouvement, c: dict) -> bool:
    """La demande lue maintenant dans ENOC n'est plus celle que le calcul a comptée (date, litres ou clôture)."""
    return (mv.jour.isoformat(), round(mv.litres, 1), mv.reserve or "confirmé") != (c["jour"], round(abs(c["litres"]), 1), c["statut"])


def pas_comptee(mv: cs.Mouvement, cloturees, ligne: dict | None, depuis: date | None) -> str:
    """D9 (version 6) : pourquoi une demande valable n'est pas dans le calcul. Un seul motif par demande."""
    from fuel_tracking.services.chaine_comptable import doublon_de

    if not mv.confirmee and (depuis is None or mv.jour < depuis):
        return "validée, pas clôturée dans ENOC : non comptée"
    d = doublon_de(mv, cloturees)
    if d is not None:
        return f"doublon de {d.ref} (livraison clôturée du {d.jour:%d/%m})"
    if (ligne or {}).get("fige"):
        return "arrivé après l'envoi du mois à la Finance : régularisé le mois suivant"
    return f"arrivé après le calcul {quand(ligne)}, repris au prochain calcul"


def liste(mois: str, lignes: list[dict] | None = None, au: date | None = None) -> list[dict]:
    """Une ligne par demande datée du mois (réalisation, sinon validation, sinon demande). `lignes` : lignes Finance du mois."""
    from fuel_tracking.models import DemarrageChaineStock as Dem, FuelEnocQualifiedMovement as EQ
    from fuel_tracking.services import chaine_comptable as CC
    from fuel_tracking.services.stock_initial_sources import enoc_validees_depuis

    a, m = CC._am(mois)
    d0, j = date(a, m, 1), cs.dernier_jour(a, m)
    au = au or timezone.localdate()
    gel = CC.gel_de(mois) if CC.L_fige(mois) else max(au, CC.gel_de(mois))
    if lignes is None:
        lignes = CC.resume(mois)["lignes"]
    par = {x["site_id"]: x for x in lignes}
    comptees = {(s, m_["ref"]): m_ for s, x in par.items() for m_ in (x.get("mouvements") or []) if m_.get("ref") and d0.isoformat() <= m_["jour"] <= j.isoformat()}
    depuis = enoc_validees_depuis()
    dems = {d.site_id: d for d in Dem.objects.all()}
    caps = CC._capacites(set(dems))
    out, vues = [], set()
    lues, cloturees = [], {}
    for q in EQ.objects.order_by("site_id_resolved", "pk").values(*dict.fromkeys((*CC.CHAMPS_TICKET, "execution_state", "site_id"))):
        t = CC.ticket_de(q)
        site = (q["site_id_resolved"] or "").upper()
        lu = cs.lire_ticket(t, gel, CC.age_max_ticket())
        rejetee = q["execution_state"] == "REJETEE"
        lues.append((q, t, site, *lu, rejetee))
        if not rejetee and site and t.ref and lu[0] is not None and lu[0].confirmee and lu[0].nature == cs.LIVRAISON:
            cloturees.setdefault(site, []).append(lu[0])
    for q, t, site, mv, do, motif, rejetee in lues:
        jour = (mv.jour if mv else None) or t.realise_le or t.valide_le or t.demande_le
        if jour is None:
            continue
        hors = None
        if not d0 <= jour <= j:      # A8 : demande du mois, réalisée un autre mois : montrée, avec son motif, jamais comptée ici
            if not (any(x and d0 <= x <= j for x in (t.demande_le, t.valide_le)) and t.realise_le == jour):
                continue
            hors = f"exclue, réalisée en {CC.NOMS_MOIS[jour.month - 1]}" + ("" if jour < d0 else " : comptée ce mois-là")
        qte = t.realise_l if t.realise_l is not None else t.approuve_l
        x = {"site_id": site or None, "site_name": q["site_name"] or getattr(dems.get(site), "site_name", None), "ref": t.ref or None, "jour": jour.isoformat(),
             "nature": "Carte Total" if q["type_family"] == "TOTAL_CARD" else NATURES.get(t.type, t.type), "statut_enoc": q["raw_status"] or None,
             "quantite_l": qte, "compte_l": 0.0, "decision": "Exclue", "motif": None, "borne": None}
        c = comptees.get((site, t.ref))
        ligne = par.get(site)
        if rejetee:
            x["motif"] = "demande rejetée dans ENOC"
        elif hors:
            x["motif"] = hors
        elif not site:
            x["motif"] = f"site non reconnu dans EnerTrack (saisi dans ENOC : « {q['site_id'] or q['site_name'] or 'rien'} »)"
        elif site not in dems:
            x["motif"] = "site connu, mais absent de la clôture de démarrage"
        elif not t.ref:
            x["motif"] = "demande sans numéro ENOC"
        elif t.statut == "AUTRE":
            cause = str(q["non_integration_cause"] or "").replace("_", " ").lower()
            x["motif"] = "terminée mais non comptée : " + cause if cause and t.realise_l else "demande ni validée ni terminée" + (f" ({cause})" if cause else "")
        elif mv is None:
            x["motif"] = motif
        elif c is not None and c["statut"] == "déclarée en novembre":
            x["motif"] = "déjà comprise dans la clôture de novembre (avant ou à la date du relevé de clôture)"
        elif ligne is not None and ligne.get("statut_stock") == cs.PAS_DE_BILAN:
            x["motif"] = f"{CC.MOTIF_HORS_GE} : hors bilan et hors conso" if ligne.get("hors_ge") else "site sans cuve : hors bilan"
        elif c is None:
            x["motif"] = pas_comptee(mv, cloturees.get(site, ()), ligne, depuis)
        else:
            x.update(compte_l=c["litres"], decision="Retenue", motif="quantité réalisée, à sa date" if mv.confirmee else f"quantité approuvée, {mv.reserve}")
            if change(mv, c):
                x["motif"] += (f" ; modifiée dans ENOC après le calcul {quand(ligne)} (comptée au {_j(c['jour'])}, {c['statut']}), reprise au prochain calcul")
            if ligne.get("conso_declaree_l") is None:
                x["motif"] += f" ; {CC.MOTIF_HORS_GE} : hors conso, compté à part" if ligne.get("hors_ge") else " ; site non calculable, compté à part"
        if do is not None and not rejetee and site in dems:
            v, refus = cs.valeur_borne(do, caps.get(site))
            x["borne"] = f"oui ({cs._fmt(v)})" if v is not None else f"non : {refus}"
        vues.add((site, t.ref))
        out.append(x)
    for (site, ref), c in sorted(comptees.items()):     # pertes et écarts d'inventaire : déclarations ENOC, pas des demandes de refueling
        if (site, ref) in vues or c["nature"] not in (*cs.PERTES, cs.ECART_INVENTAIRE):
            continue
        out.append({"site_id": site, "site_name": par[site].get("site_name"), "ref": ref, "jour": c["jour"], "nature": NATURES[c["nature"]],
                    "statut_enoc": c["statut"], "quantite_l": abs(c["litres"]), "compte_l": c["litres"], "decision": "Retenue",
                    "motif": "écart d'inventaire : ni conso, ni perte" if c["nature"] == cs.ECART_INVENTAIRE else "perte qualifiée (validée)", "borne": None})
    return sorted(out, key=lambda x: (x["site_id"] or "~", x["jour"], x["ref"] or ""))

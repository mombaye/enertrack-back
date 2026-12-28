"""Calcul mensuel des deux chaînes de stock sur les données EnerTrack (addendum v1.2.1, lots S1 à S4).

Le calcul lui-même est dans `chaines_stock` (fonctions pures, testées sur T1–T30 / C1–C12) ; ce module ne fait que :
* lire les données (lecture seule des sources) :
  - bornes terrain admises (§ 2) : relevés de terrain ENOC, relevés de gardiennage (ENOC « relevé de gardien », fichiers
    Loliforce / SCSS), tickets de refueling ENOC (niveau après, sinon niveau avant + quantité approuvée ; vide ≠ 0).
    Ni le fichier Excel ni le Fuel Sensor FMS ne sont admis ;
  - flux datés au jour près (R2) : livraisons ENOC clôturées (date comptable, sinon réelle ; quantité intégrée), tickets
    validés non clôturés (option G, quantité approuvée, date de validation), ponctions (rajout / retrait), vols et vidanges ENOC.
    Un vol / une vidange ne compte que validé(e) (statut ENOC validé ou clôturé) : c'est la « perte qualifiée » ;
  - conso théorique journalière th(d) = heures GE × CPH (moteur CPH, jour par jour ; jour non calculé = absent, jamais 0) ;
  - capacité de cuve (référentiel site, à défaut Base cuves) ;
* enregistrer les bilans terrain (chaînés) et les lignes Finance du mois (provisoires, puis figées à l'envoi) ;
* figer SF_c(N) à l'envoi Finance (R1).

Départ : l'import S5 (DemarrageChaineStock, StockComptableFige du mois de démarrage). Le premier mois calculable est le mois
suivant le démarrage (décembre 2026) ; ensuite, un mois n'est calculable que si le précédent a été envoyé à la Finance."""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from fuel_tracking.services import chaines_stock as cs

logger = logging.getLogger(__name__)

MOVE_NATURE = {"TRANSFERT_INTERSITE_ENTRANT": cs.RAJOUT, "TRANSFERT_INTERSITE_SORTANT": cs.RETRAIT, "THEFT": cs.VOL, "DRAIN": cs.VIDANGE}
PERTE_QUALIFIEE = {"validated", "done", "closed", "valide", "validé", "validee", "validée", "termine", "terminé", "terminee", "terminée"}


class ChaineIndisponible(Exception):
    pass


def _f(v) -> float | None:
    return None if v is None else float(v)


def _dec(v) -> Decimal | None:
    return None if v is None else Decimal(str(round(float(v), 3)))


def _mois(a: int, m: int) -> str:
    return f"{a:04d}-{m:02d}"


def _am(mois: str) -> tuple[int, int]:
    try:
        a, m = int(mois[:4]), int(mois[5:7])
        date(a, m, 1)
    except (TypeError, ValueError):
        raise ChaineIndisponible("Mois attendu au format AAAA-MM.")
    return a, m


def _jour(dt) -> date | None:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        return timezone.localtime(dt).date() if timezone.is_aware(dt) else dt.date()
    return dt


def mois_demarrage() -> str | None:
    from fuel_tracking.models import DemarrageChaineStock as Dem

    return Dem.objects.order_by("mois_cloture").values_list("mois_cloture", flat=True).first()


def premier_mois() -> str | None:
    d = mois_demarrage()
    return _mois(*cs.mois_suivant(*_am(d))) if d else None


def mois_calculable(mois: str) -> tuple[bool, str | None]:
    """Un mois est calculable s'il suit le démarrage et que le mois précédent est envoyé (ou est le démarrage)."""
    from fuel_tracking.models import ClotureCarburantMois as C

    p = premier_mois()
    if p is None:
        return False, "import de démarrage (clôture de novembre, lot S5) non fait"
    if mois < p:
        return False, f"chaîne comptable démarrée en {p} : mois antérieur hors chaîne"
    prec = _mois(*cs.mois_precedent(*_am(mois)))
    if mois > p and not C.objects.filter(mois=prec).exists():
        return False, f"le mois précédent ({prec}) n'est pas encore envoyé à la Finance"
    return True, None


# ─── Lecture des données ─────────────────────────────────────────────────────────────────────────────────────────────

def _jours(d0: date, d1: date) -> list[date]:
    return [d0 + timedelta(days=i) for i in range((d1 - d0).days + 1)]


def _donnees_terrain(sites: set[str], d0: date, d1: date) -> dict[str, list[cs.Donnee]]:
    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ
    from fuel_tracking.services import releves_terrain_enoc as TE
    from fuel_tracking.services import stock_initial_sources as SI

    out: dict[str, list[cs.Donnee]] = {s: [] for s in sites}
    for (sid, j), r in TE.releves(sites, d0, d1).items():
        if sid in out and r.get("litres") is not None:
            out[sid].append(cs.Donnee(j, cs.RELEVE_ENOC, stock_l=r["litres"], ref=str(r.get("ref") or ""),
                                      conversion_incertaine=bool(r.get("estime"))))
    pairs = {(s, j) for s in sites for j in _jours(d0, d1)}
    try:
        guards, _err = SI._guard_readings(pairs)
    except Exception as e:  # noqa: BLE001 — ENOC injoignable : relevés de gardien absents, jamais inventés
        logger.warning("Relevés de gardien ENOC non lus : %s", e)
        guards = {}
    for (sid, j), g in (guards or {}).items():
        s = str(sid).upper()
        if s in out and (g or {}).get("litres") is not None:
            out[s].append(cs.Donnee(j, cs.GARDIENNAGE, stock_l=float(g["litres"]), ref="ENOC relevé de gardien"))
    for (sid, j), lst in SI.guard_file_readings(pairs).items():
        s = str(sid).upper()
        for g in lst:
            if s in out and g.get("litres") is not None:
                out[s].append(cs.Donnee(j, cs.GARDIENNAGE, stock_l=float(g["litres"]), ref=str(g.get("ref") or ""),
                                        conversion_incertaine=str(g.get("type", "")).endswith("_estime")))
    qs = (EQ.objects.filter(site_id_resolved__in=list(sites)).exclude(execution_state="REJETEE")
          .values("site_id_resolved", "enoc_reference", "actual_operation_at", "approved_at", "requested_at", "actual_quantity_l",
                  "approved_quantity_l", "tank_level_before_l", "tank_level_before_cm", "tank_level_after_l"))
    for m in qs:
        j = _jour(m["actual_operation_at"] or m["approved_at"] or m["requested_at"])
        s = (m["site_id_resolved"] or "").upper()
        if j is None or not (d0 <= j <= d1) or s not in out:
            continue
        av, cm, ap = _f(m["tank_level_before_l"]), _f(m["tank_level_before_cm"]), _f(m["tank_level_after_l"])
        avant = av if av is not None and (av > 0 or (cm or 0) > 0) else None     # vide ou 0 L sans cm : non saisi (E7)
        apres = ap if ap is not None and ap > 0 else None
        q = _f(m["actual_quantity_l"]) if m["actual_quantity_l"] is not None else _f(m["approved_quantity_l"])
        out[s].append(cs.Donnee(j, cs.REFUELING, quantite_l=q, niveau_avant_l=avant, niveau_apres_l=apres,
                                ref=str(m["enoc_reference"] or "")))
    return out


def _mouvements(sites: set[str], d0: date, d1: date) -> dict[str, list[tuple[cs.Mouvement, int | None, bool]]]:
    """site → [(mouvement, id du mouvement registre pour une perte, perte validée ?)]."""
    from fuel_tracking.models import FuelEnocQualifiedMovement as EQ, FuelMovement as MV
    from fuel_tracking.services import declarations_pertes_enoc as DP
    from fuel_tracking.services import stock_initial_sources as SI
    from fuel_tracking.services.stock_enoc import check_transfer_balance

    out: dict[str, list] = {s: [] for s in sites}
    livrees: dict[str, list[date]] = {}
    for sid, acc, real, qty, ref in (EQ.objects.filter(site_id_resolved__in=list(sites), integration_status="INTEGRE")
                                     .exclude(type_family="PONCTION")
                                     .values_list("site_id_resolved", "accounting_at", "actual_operation_at", "integrated_quantity_l",
                                                  "enoc_reference")):
        j, s = _jour(acc or real), (sid or "").upper()
        if j and d0 <= j <= d1 and qty is not None and s in out:
            out[s].append((cs.Mouvement(j, abs(float(qty)), cs.LIVRAISON, ref=ref or ""), None, False))
            livrees.setdefault(s, []).append(j)
    depuis, ndbl = SI.enoc_validees_depuis(), SI.enoc_validees_doublon_jours()
    if depuis:
        for sid, appr_at, qty, ref in (EQ.objects.filter(site_id_resolved__in=list(sites), integration_status="NON_INTEGRABLE",
                                                         non_integration_cause="DEMANDE_NON_EXECUTEE", raw_status__iexact="validated",
                                                         approved_quantity_l__gt=0, approved_at__isnull=False)
                                       .exclude(type_family="PONCTION").exclude(type_family__isnull=True)
                                       .values_list("site_id_resolved", "approved_at", "approved_quantity_l", "enoc_reference")):
            j, s = _jour(appr_at), (sid or "").upper()
            if not j or j < depuis or not (d0 <= j <= d1) or s not in out:
                continue
            if ndbl and any(abs((j - x).days) <= ndbl for x in livrees.get(s, ())):
                continue
            out[s].append((cs.Mouvement(j, abs(float(qty)), cs.LIVRAISON, ref=ref or ""), None, False))
    try:
        desequilibres = {b["transfer_id"] for b in check_transfer_balance()}
    except Exception:  # noqa: BLE001
        desequilibres = set()
    faites = SI.ponctions_faites_seulement()
    dem = mois_demarrage()
    jdem = cs.dernier_jour(*_am(dem)) if dem else None
    lo = timezone.make_aware(datetime.combine(d0, datetime.min.time()))
    hi = timezone.make_aware(datetime.combine(d1 + timedelta(days=1), datetime.min.time()))
    for pk, sid, mtype, when, qty, impact, tid, st, statut, evt in (
            DP.filtrer(MV.objects).filter(source_type="ENOC", site_id__in=list(sites), movement_type__in=list(MOVE_NATURE), retained_in_stock=True,
                              movement_datetime__gte=lo, movement_datetime__lt=hi).exclude(status="REJECTED")
            .values_list("pk", "site_id", "movement_type", "movement_datetime", "quantity_l", "impact_stock_l", "transfer_id",
                         "source_status", "status", "source_event_id")):
        nat, j, s = MOVE_NATURE[mtype], _jour(when), (sid or "").upper()
        if evt.startswith(DP.PREFIXE) and nat == cs.VIDANGE and jdem and j and j <= jdem:
            continue   # perte / écart d'un mois antérieur à la chaîne : déjà dans le stock de clôture de démarrage
        if s not in out or j is None:
            continue
        if nat in (cs.RAJOUT, cs.RETRAIT):
            if tid in desequilibres or (faites and str(st or "").strip().lower() not in SI.PONCTION_FAITE):
                continue
            v = impact if impact is not None else qty
            if v is None:
                continue
            out[s].append((cs.Mouvement(j, abs(float(v)), nat), None, False))
        elif qty is not None:
            valide = statut in ("VALIDATED", "CLOSED") or str(st or "").strip().lower() in PERTE_QUALIFIEE
            out[s].append((cs.Mouvement(j, abs(float(qty)), nat), pk, valide))
    return out


def _th(sites: set[str], d0: date, d1: date) -> dict[str, dict[date, float | None]]:
    """site → {jour: conso théorique du jour (heures GE × CPH)} ; jour non calculé : absent (None)."""
    from fuel_tracking.services.cph_service import compute_period

    if not sites or d1 < d0:
        return {}
    out: dict[str, dict] = {}
    try:
        rows = compute_period(d0, d1, site_ids=sorted(sites), include_out_of_scope=False, max_jours=400)
    except Exception as e:  # noqa: BLE001 — moteur CPH indisponible : th absente (cascade § 6)
        logger.warning("Conso théorique journalière indisponible : %s", e)
        return {}
    for r in rows:
        dd = out.setdefault(str(r.get("site_id") or "").upper(), {})
        for x in r.get("daily") or []:
            j = x.get("date")
            j = date.fromisoformat(j[:10]) if isinstance(j, str) else j
            dd[j] = _f(x.get("conso_l"))
    return out


def _capacites(sites: set[str]) -> dict[str, float]:
    from core.models import Site
    from fuel_tracking.services.stock_initial_sources import tank_capacities

    out = {k.upper(): float(v) for k, v in Site.objects.filter(site_id__in=list(sites), capacite_cuves_l__gt=0)
           .values_list("site_id", "capacite_cuves_l")}
    try:
        for k, v in tank_capacities(sites).items():
            out.setdefault(str(k).upper(), float(v))
    except Exception:  # noqa: BLE001
        pass
    return out


def sans_cuve(dem) -> bool:
    """Site « sans GE et sans cuve » dans la clôture. S'il porte pourtant un stock (CM ou CK ≠ 0 : 21 sites, 3 935,6 L dans
    la clôture de novembre), il est calculé comme un site avec cuve : sinon son stock figé disparaîtrait de la chaîne
    (stock au 1er ≠ SF_c figé, contrôle de continuité KO)."""
    return bool(dem.sans_cuve) and not float(dem.stock_fige_l or 0) and not float(dem.stock_releve_l or 0)


# ─── Calcul d'un mois ────────────────────────────────────────────────────────────────────────────────────────────────

def _bilan_engine(b) -> cs.Bilan:
    deb = cs.Borne(b.debut_jour, float(b.debut_stock_l), b.debut_source, b.debut_ref, b.reserve_conversion)
    fin = (cs.Borne(b.fin_jour, float(b.fin_stock_l), b.fin_source, b.fin_ref, b.reserve_conversion)
           if b.fin_jour is not None and b.fin_stock_l is not None else None)
    return cs.Bilan(deb, fin, 0.0, 0.0, None, None, None, {"statut": b.statut}, list(b.donnees_refusees or []), _am(b.mois))


def calculer_mois(mois: str, site_ids=None, au: date | None = None, persister: bool = True) -> dict:
    """Calcule (et enregistre, si `persister`) les bilans terrain et les lignes Finance du mois. Un mois déjà figé n'est
    jamais réécrit : ses lignes sont relues telles quelles."""
    from fuel_tracking.models import (BilanTerrain, ClotureCarburantMois as C, DemarrageChaineStock as Dem, LigneFinanceSite as L,
                                      StockComptableFige as Fig)

    a, m = _am(mois)
    if C.objects.filter(mois=mois).exists():
        return resume(mois)
    ok, motif = mois_calculable(mois)
    if not ok:
        raise ChaineIndisponible(motif)
    j = cs.dernier_jour(a, m)
    j0 = cs.dernier_jour(*cs.mois_precedent(a, m))
    prec = _mois(*cs.mois_precedent(a, m))
    au = au or timezone.localdate()
    prem = mois == premier_mois()
    filtre = {str(s).upper() for s in site_ids} if site_ids else None
    dems = {d.site_id: d for d in Dem.objects.all() if filtre is None or d.site_id in filtre}
    sites = set(dems)
    figes = {k.upper(): float(v) for k, v in Fig.objects.filter(mois=prec, site_id__in=sites).values_list("site_id", "stock_fin_l")}
    cl_prec = C.objects.filter(mois=prec).first()
    gel_prec = _jour(cl_prec.envoye_le) if cl_prec else None
    hist: dict[str, list] = {}
    for b in BilanTerrain.objects.filter(site_id__in=sites, bornes_figees=True).order_by("site_id", "debut_jour"):
        hist.setdefault(b.site_id, []).append(_bilan_engine(b))
    d0 = min([d.date_releve for d in dems.values()] + [x[0].debut.jour for x in hist.values() if x] or [j0])
    d0 = max(d0, j - timedelta(days=360))
    d1 = min(j + timedelta(days=cs.FENETRE_APRES_J), au)
    actifs = {s for s, d in dems.items() if not sans_cuve(d)}
    donnees = _donnees_terrain(actifs, d0, d1) if actifs else {}
    mvts = _mouvements(sites, d0, max(d1, j))
    for sid, pk, fj, nat, litres in (BilanTerrain.objects.filter(site_id__in=sites, decision="QUALIFIE", qualification_l__gt=0,
                                                                  fin_jour__isnull=False)
                                     .values_list("site_id", "pk", "fin_jour", "qualification_nature", "qualification_l")):
        # § 15.3-3 / T23 : écart qualifié par le validateur dans EnerTrack → perte qualifiée, datée de la fin du bilan
        mvts.setdefault(sid, []).append((cs.Mouvement(fj, float(litres), cs.VOL if nat == "VOL" else cs.VIDANGE,
                                                      ref=f"qualification bilan {pk}"), f"BT{pk}", True))
    th = _th(actifs, d0, min(d1, au - timedelta(days=1)))
    caps = _capacites(actifs)
    deja = set()
    for x in L.objects.filter(fige=True, site_id__in=sites).values_list("detail", flat=True):
        deja.update((x or {}).get("pertes_ids", []))
    jdem = cs.dernier_jour(*_am(mois_demarrage()))

    lignes, bilans_out = [], {}
    for sid, dem in sorted(dems.items()):
        mv = []
        ids_pertes_mois = []
        for mo, pk, valide in mvts.get(sid, []):
            if mo.nature in cs.PERTES:
                if not valide:
                    continue
                if mo.jour <= jdem or pk in deja or mo.jour > j0 or gel_prec is None:
                    q = mo.jour
                else:
                    q = gel_prec + timedelta(days=1)   # perte d'un mois gelé, qualifiée après son gel : reclassement (R6)
                mo = cs.Mouvement(mo.jour, mo.litres, mo.nature, qualifie_le=q, ref=str(pk))
                if (j0 < mo.jour <= j) or (mo.jour <= j0 and q > (gel_prec or q)):
                    ids_pertes_mois.append(pk)
            elif prem and dem.releve_posterieur and mo.nature == cs.LIVRAISON and j0 < mo.jour <= dem.date_releve:
                mo = cs.Mouvement(mo.jour, mo.litres, mo.nature, declaree_mois_precedent=True, ref=mo.ref)
            mv.append(mo)
        ctx = cs.Contexte(mouvements=mv, th=th.get(sid), capacite_l=caps.get(sid), sans_cuve=sans_cuve(dem))
        depart = cs.Borne(dem.date_releve, float(dem.stock_releve_l), "CLOTURE_NOV", "colonne CK")
        bilans = cs.chaine_terrain(depart, donnees.get(sid, []), ctx, [(a, m)], au=au, historique=hist.get(sid, []))
        sf_prec = figes.get(sid)
        if sf_prec is None:
            ligne = {"mois": mois, "statut_stock": cs.NON_CALCULABLE, "libelle_statut": "NON CALCULABLE",
                     "phrase": f"stock comptable au {j0:%d/%m/%Y} non figé pour ce site", "alertes": [], "verdicts": []}
        else:
            tr = cs.Transition(dem.date_releve, float(dem.stock_releve_l), float(dem.stock_fige_l)) if prem else None
            ligne = cs.ligne_finance(a, m, sf_prec, bilans, ctx, au, gel_prec, None, tr, depart)
        ligne["certification"] = cs.vue_certification(a, m, bilans, ligne, au) if sf_prec is not None else {"statut": None}
        ligne.update(site_id=sid, site_name=dem.site_name, region=dem.region, pertes_ids=ids_pertes_mois)
        lignes.append(ligne)
        bilans_out[sid] = bilans
    if persister:
        _persister(mois, lignes, bilans_out)
        try:
            journaliser_estimations(mois, lignes, bilans_out)
        except Exception:  # noqa: BLE001 — le journal ne bloque jamais le calcul
            logger.exception("Journal des estimations (§ 6) impossible pour %s", mois)
        return resume(mois)          # relu en base : commentaires de régularisation compris
    coms = dict(L.objects.filter(mois=mois).values_list("site_id", "commentaire_regularisation"))
    for x in lignes:
        x["commentaire_regularisation"] = coms.get(x["site_id"], "")
    return resume(mois, lignes)


def _persister(mois: str, lignes: list[dict], bilans: dict) -> None:
    from fuel_tracking.models import BilanTerrain, LigneFinanceSite as L

    champs = ("stock_debut_l", "livraisons_l", "rajouts_retraits_l", "pertes_l", "pertes_regularisees_l", "pertes_sites_solaires_l",
              "conso_courante_l", "regularisation_cloture_l", "reclassement_l", "conso_declaree_l", "stock_fin_l", "bouclage_l")
    with transaction.atomic():
        for sid, bl in bilans.items():
            garder = set()
            for b in bl:
                v = b.as_dict()
                vals = {"mois": _mois(*b.mois) if b.mois else mois, "debut_stock_l": _dec(b.debut.stock_l), "debut_source": b.debut.source,
                        "debut_ref": b.debut.ref[:128], "fin_jour": b.fin.jour if b.fin else None,
                        "fin_stock_l": _dec(b.fin.stock_l) if b.fin else None, "fin_source": b.fin.source if b.fin else "",
                        "fin_ref": (b.fin.ref if b.fin else "")[:128],
                        "reserve_conversion": b.debut.conversion_incertaine or bool(b.fin and b.fin.conversion_incertaine),
                        "statut": b.statut, "entrees_l": _dec(b.entrees_l), "pertes_qualifiees_l": _dec(b.pertes_l),
                        "variation_brute_l": _dec(b.variation_brute_l), "variation_retenue_l": _dec(b.variation_retenue_l),
                        "conso_theorique_l": _dec(b.theo_l), "ecart_l": _dec(v.get("ecart_l")), "seuil_l": _dec(v.get("seuil_l")),
                        "donnees_refusees": v["donnees_refusees"]}
                obj = BilanTerrain.objects.filter(site_id=sid, debut_jour=b.debut.jour).first()
                if obj is None:
                    obj = BilanTerrain(site_id=sid, debut_jour=b.debut.jour)
                for k, x in vals.items():
                    setattr(obj, k, x)
                obj.save()
                garder.add(b.debut.jour)
            BilanTerrain.objects.filter(site_id=sid, bornes_figees=False).exclude(debut_jour__in=garder).delete()
        for x in lignes:
            obj = L.objects.filter(mois=mois, site_id=x["site_id"]).first() or L(mois=mois, site_id=x["site_id"])
            if obj.fige:
                continue
            for k in champs:
                setattr(obj, k, _dec(x.get(k)))
            obj.site_name, obj.region = x.get("site_name", "")[:255], x.get("region", "")[:128]
            obj.statut_stock, obj.libelle_statut = x.get("statut_stock") or "", (x.get("libelle_statut") or "")[:40]
            obj.confiance = x.get("confiance") or ""
            obj.detail = {k: x.get(k) for k in ("phrase", "motif_regularisation", "stock_recalcule_prec_l", "jours_report",
                                                 "methode_estimation", "alertes", "verdicts", "commentaire_obligatoire",
                                                 "certification", "pertes_ids", "passage")}
            obj.save()


def journaliser_estimations(mois: str, lignes: list[dict], bilans: dict) -> int:
    """§ 6 « suivi de la fiabilité » : quand un vrai relevé permet de recalculer le stock du dernier jour du mois
    précédent (SF*_c), et que ce stock figé était une estimation (projeté, reporté, ou importé de la clôture Excel),
    l'écart estimation − recalculé est enregistré, avec la méthode, la confiance et le nombre de jours de projection."""
    from fuel_tracking.models import JournalEstimationReleve as J, LigneFinanceSite as L, StockComptableFige as Fig

    prec = _mois(*cs.mois_precedent(*_am(mois)))
    j0 = cs.dernier_jour(*_am(prec))
    figes = {f.site_id: f for f in Fig.objects.filter(mois=prec)}
    anciens = {o.site_id: o for o in L.objects.filter(mois=prec)}
    n = 0
    for x in lignes:
        sid, star = x["site_id"], x.get("stock_recalcule_prec_l")
        f = figes.get(sid)
        if star is None or f is None or f.statut == cs.RELEVE:
            continue
        ancien = (anciens[sid].detail or {}) if sid in anciens else {}
        releve = next((b.fin.jour for b in bilans.get(sid, []) if b.ferme and b.debut.jour < j0 <= b.fin.jour), None)
        J.objects.update_or_create(site_id=sid, mois=prec, defaults={
            "jour": j0, "statut_estimation": f.statut or f.origine, "methode": ancien.get("methode_estimation"),
            "confiance": f.confiance or "", "jours_projection": ancien.get("jours_report"),
            "estimation_l": f.stock_fin_l, "recalcule_l": _dec(star), "ecart_l": _dec(float(f.stock_fin_l) - star),
            "releve_jour": releve})
        n += 1
    return n


def journal_estimations(mois: str | None = None) -> dict:
    """Synthèse du journal par méthode et par confiance (écart moyen absolu, part dans le seuil max(50 L ; 5 %))."""
    from fuel_tracking.models import JournalEstimationReleve as J

    qs = J.objects.all() if mois is None else J.objects.filter(mois=mois)
    groupes: dict[str, dict] = {}
    for o in qs:
        for cle in (f"methode {o.methode or 'import'}", f"confiance {o.confiance or 'n.d.'}"):
            g = groupes.setdefault(cle, {"n": 0, "abs": 0.0, "dans_seuil": 0})
            e, est = abs(float(o.ecart_l)), abs(float(o.estimation_l))
            g["n"] += 1
            g["abs"] += e
            g["dans_seuil"] += e <= max(cs.SEUIL_FIXE_L, cs.SEUIL_PCT / 100 * est)
    return {"mois": mois, "lignes": qs.count(), "groupes": {k: {"n": g["n"], "ecart_moyen_abs_l": round(g["abs"] / g["n"], 1),
                                                                 "pct_dans_seuil": round(100 * g["dans_seuil"] / g["n"])}
                                                             for k, g in sorted(groupes.items())}}


def _ligne_db(o) -> dict:
    d = {k: _f(getattr(o, k)) for k in ("stock_debut_l", "livraisons_l", "rajouts_retraits_l", "pertes_l", "pertes_regularisees_l",
                                        "pertes_sites_solaires_l", "conso_courante_l", "regularisation_cloture_l", "reclassement_l",
                                        "conso_declaree_l", "stock_fin_l", "bouclage_l")}
    return {**d, **(o.detail or {}), "mois": o.mois, "site_id": o.site_id, "site_name": o.site_name, "region": o.region,
            "statut_stock": o.statut_stock, "libelle_statut": o.libelle_statut, "confiance": o.confiance or None, "fige": o.fige,
            "commentaire_regularisation": o.commentaire_regularisation}


TOTAUX = ("stock_debut_l", "livraisons_l", "rajouts_retraits_l", "pertes_l", "pertes_regularisees_l", "pertes_sites_solaires_l",
          "conso_courante_l", "regularisation_cloture_l", "reclassement_l", "conso_declaree_l", "stock_fin_l")


def resume(mois: str, lignes: list[dict] | None = None) -> dict:
    """Totaux, compteurs et contrôles bloquants (§ 8.3) du mois ; lignes relues en base si non fournies."""
    from fuel_tracking.models import LigneFinanceSite as L, StockComptableFige as Fig

    if lignes is None:
        lignes = [_ligne_db(o) for o in L.objects.filter(mois=mois)]
    prec = _mois(*cs.mois_precedent(*_am(mois)))
    figes = {k: float(v) for k, v in Fig.objects.filter(mois=prec).values_list("site_id", "stock_fin_l")}
    tot = {k: round(sum(x.get(k) or 0 for x in lignes), 1) for k in TOTAUX}
    compte = lambda k: {v: sum(1 for x in lignes if (x.get(k) or "") == v) for v in sorted({x.get(k) or "" for x in lignes})}  # noqa: E731
    bouclage = [x["site_id"] for x in lignes if x.get("bouclage_l") is not None and abs(x["bouclage_l"]) > 0.5]
    continuite = [x["site_id"] for x in lignes if x.get("stock_debut_l") is not None and x["site_id"] in figes
                  and abs(x["stock_debut_l"] - figes[x["site_id"]]) > 0.5]
    non_calc = [x["site_id"] for x in lignes if x.get("conso_declaree_l") is None and x.get("statut_stock") != cs.PAS_DE_BILAN]
    sans_commentaire = [x["site_id"] for x in lignes if x.get("commentaire_obligatoire") and not (x.get("commentaire_regularisation") or "").strip()]
    cumul = cumul_depuis_demarrage(mois, lignes)
    cumul_ecart = round(sum((x.get("stock_debut_l") or 0) + (x.get("livraisons_l") or 0) + (x.get("rajouts_retraits_l") or 0)
                            - (x.get("pertes_l") or 0) - (x.get("pertes_regularisees_l") or 0) - (x.get("conso_declaree_l") or 0)
                            - (x.get("stock_fin_l") or 0) for x in lignes if x.get("conso_declaree_l") is not None), 1)
    from fuel_tracking.services.certification_terrain import compteurs

    certifs = compteurs(mois)   # compteur unique (§ 15.3, T21)
    ouvertes = [x for x in lignes if (x.get("certification") or {}).get("statut") == cs.PERIODE_OUVERTE]
    return {
        "mois": mois, "sites": len(lignes), "totaux": tot,
        "statuts_stock": compte("statut_stock"), "confiance": compte("confiance"), "certification": certifs,
        "periodes_ouvertes": {"sites": len(ouvertes), "conso_estimee_non_certifiee_l": round(sum(
            (x["certification"].get("conso_estimee_l") or 0) for x in ouvertes), 1),
            "alertes_45j": sum(1 for x in ouvertes if x["certification"].get("alerte"))},
        "controles": {
            "bouclage_ligne": {"ok": not bouclage, "sites": bouclage[:50], "nb": len(bouclage)},
            "continuite": {"ok": not continuite, "sites": continuite[:50], "nb": len(continuite)},
            "cumul": {"ok": abs(cumul_ecart) <= 0.5 and abs(cumul["ecart_l"]) <= 0.5, "ecart_l": cumul_ecart, **cumul},
            "non_calculables": {"nb": len(non_calc), "sites": non_calc[:50]},
            "commentaires_manquants": {"ok": not sans_commentaire, "sites": sans_commentaire[:50], "nb": len(sans_commentaire)},
        },
        "bloquant": bool(bouclage or continuite or sans_commentaire or abs(cumul_ecart) > 0.5 or abs(cumul["ecart_l"]) > 0.5),
        "lignes": lignes,
    }


def cumul_depuis_demarrage(mois: str, lignes: list[dict]) -> dict:
    """§ 8.3-3 : depuis le démarrage, Σ conso déclarée = SF_c(démarrage) + Σ entrées − Σ pertes − SF_c(N), sur les sites
    calculés ce mois-ci. L'écart avec la part mesurée (bilans fermés) vient des bornes encore estimées : affiché."""
    from fuel_tracking.models import LigneFinanceSite as L, StockComptableFige as Fig

    sites = {x["site_id"] for x in lignes if x.get("conso_declaree_l") is not None and x.get("statut_stock") != cs.PAS_DE_BILAN}
    dem = mois_demarrage()
    if not sites or not dem:
        return {"declare_l": 0.0, "attendu_l": 0.0, "ecart_l": 0.0, "mesure_l": 0.0, "estime_l": 0.0}
    sf0 = sum(float(v) for v in Fig.objects.filter(mois=dem, site_id__in=sites).values_list("stock_fin_l", flat=True))
    hist = [_ligne_db(o) for o in L.objects.filter(mois__lt=mois, mois__gt=dem, site_id__in=sites)]
    tout = hist + [x for x in lignes if x["site_id"] in sites]
    g = lambda x, k: x.get(k) or 0  # noqa: E731
    decl = sum(g(x, "conso_declaree_l") for x in tout)
    att = sf0 + sum(g(x, "livraisons_l") + g(x, "rajouts_retraits_l") - g(x, "pertes_l") - g(x, "pertes_regularisees_l") for x in tout) \
        - sum(g(x, "stock_fin_l") for x in lignes if x["site_id"] in sites)
    mes = sum(((x.get("passage") or {}).get("mesure_l") or 0) for x in tout)
    return {"declare_l": round(decl, 1), "attendu_l": round(att, 1), "ecart_l": round(decl - att, 1), "mesure_l": round(mes, 1),
            "estime_l": round(decl - mes, 1)}


def figer(mois: str, user=None) -> None:
    """Envoi Finance (R1) : lignes et bornes des bilans figées, SF_c(N) enregistré (jamais modifié ensuite). Appelé par
    cloture_mois.envoyer, après le calcul final et les contrôles bloquants, dans sa transaction."""
    from fuel_tracking.models import BilanTerrain, LigneFinanceSite as L, StockComptableFige as Fig

    with transaction.atomic():
        L.objects.filter(mois=mois).update(fige=True)
        BilanTerrain.objects.filter(mois__lte=mois).update(bornes_figees=True)
        for o in L.objects.filter(mois=mois, stock_fin_l__isnull=False):
            Fig.objects.get_or_create(site_id=o.site_id, mois=mois, defaults={
                "stock_fin_l": o.stock_fin_l, "statut": o.statut_stock, "confiance": o.confiance,
                "phrase": (o.detail or {}).get("phrase") or "", "origine": Fig.Origine.CLOTURE, "fige_par": user})


def commenter(mois: str, site_id: str, texte: str) -> None:
    """Commentaire de régularisation (obligatoire au-delà de 50 L avant l'envoi, R6)."""
    from fuel_tracking.models import LigneFinanceSite as L

    o = L.objects.filter(mois=mois, site_id=site_id.upper()).first()
    if o is None:
        raise ChaineIndisponible("Ligne introuvable : lancer le calcul du mois.")
    if o.fige:
        raise ChaineIndisponible("Mois envoyé à la Finance : ligne figée.")
    o.commentaire_regularisation = (texte or "").strip()
    o.save(update_fields=["commentaire_regularisation", "calcule_le"])


def mois_ouvert() -> str | None:
    """Premier mois de la chaîne pas encore envoyé à la Finance (calcul quotidien provisoire)."""
    from fuel_tracking.models import ClotureCarburantMois as C

    m = premier_mois()
    if m is None:
        return None
    while C.objects.filter(mois=m).exists():
        m = _mois(*cs.mois_suivant(*_am(m)))
    return m


# ─── Chiffre unique sur les écrans (addendum v1.2.1 § 15.5, T20) ──────────────────────────────────────────────────────

def chiffres_ecran(mois: str, site_ids: set[str] | None = None) -> dict | None:
    """Stock au 1er, livraisons, conso déclarée et stock au dernier jour du mois selon la chaîne comptable, pour remplacer
    sur les écrans les estimations « taux × jours ». None si le mois est hors chaîne.

    * mois de démarrage (novembre 2026) : seul le stock au dernier jour est connu (CM figé, 215 457 L) ;
    * mois suivants : sommes des lignes Finance (provisoires, puis figées). Un total dont un site calculable n'a pas de valeur
      est n.d. (jamais une somme partielle présentée comme complète) ; le nombre de sites manquants est donné.
    `site_ids` : sites de l'écran quand un filtre est appliqué (None = tout le parc, comme l'export Finance)."""
    from fuel_tracking.models import LigneFinanceSite as L, StockComptableFige as Fig

    dem = mois_demarrage()
    if not dem or mois < dem:
        return None
    filtre = (lambda qs: qs.filter(site_id__in=site_ids)) if site_ids is not None else (lambda qs: qs)  # noqa: E731
    if mois == dem:
        vals = list(filtre(Fig.objects.filter(mois=mois)).values_list("stock_fin_l", flat=True))
        if not vals:
            return None
        return {"mois": mois, "demarrage": True, "sites": len(vals), "stock_fin_l": round(sum(float(v) for v in vals), 1),
                "stock_debut_l": None, "livraisons_l": None, "conso_declaree_l": None, "conso_prec_l": None, "manquants": 0,
                "gele": True, "source": f"clôture de {mois} importée (stock figé envoyé à la Finance)"}
    lignes = list(filtre(L.objects.filter(mois=mois)).values_list("stock_debut_l", "livraisons_l", "conso_declaree_l", "stock_fin_l",
                                                                  "statut_stock", "fige"))
    if not lignes:
        return None
    calc = [x for x in lignes if x[4] != cs.PAS_DE_BILAN]
    manquants = sum(1 for x in calc if x[2] is None or x[3] is None)
    s = lambda i: round(sum(float(x[i] or 0) for x in lignes), 1)  # noqa: E731
    prec = _mois(*cs.mois_precedent(*_am(mois)))
    lp = list(filtre(L.objects.filter(mois=prec)).values_list("conso_declaree_l", flat=True))
    return {"mois": mois, "demarrage": False, "sites": len(lignes), "manquants": manquants,
            "stock_debut_l": s(0), "livraisons_l": s(1),
            "conso_declaree_l": None if manquants else s(2), "stock_fin_l": None if manquants else s(3),
            "conso_prec_l": round(sum(float(v) for v in lp), 1) if lp and all(v is not None for v in lp) else None,
            "gele": all(x[5] for x in lignes),
            "source": "chaîne comptable : lignes Finance du mois" + (" (figées, envoyées à la Finance)" if all(x[5] for x in lignes) else " (provisoires)")}


def chiffres_plusieurs_mois(mois: list[str], site_ids: set[str] | None = None) -> dict | None:
    """§ 5.1 : addition des mois pleins (lignes Finance telles qu'envoyées, ou provisoires), sans recalcul."""
    from fuel_tracking.services import periode_chaines as PC

    pm = premier_mois()
    if pm is None or mois[0] < pm:
        return None
    a = PC.agreger(mois, site_ids)
    if not a["sites"]:
        return None
    t = a["totaux"]
    prov = a["provisoires"]
    return {"mois": f"{mois[0]} → {mois[-1]}", "demarrage": False, "sites": a["sites"], "manquants": a["sites_incomplets"],
            "stock_debut_l": t["stock_debut_l"], "livraisons_l": t["livraisons_l"], "conso_declaree_l": t["conso_declaree_l"],
            "stock_fin_l": t["stock_fin_l"], "conso_prec_l": None, "gele": not prov,
            "source": "chaîne comptable : somme des mois " + ", ".join(mois)
                      + (f" (PROVISOIRE : {', '.join(prov)} non envoyé(s))" if prov else " (tels qu'envoyés à la Finance)")}


def version_ecran() -> str:
    """Change dès qu'une ligne Finance ou un stock figé change (clé du cache des totaux de l'écran)."""
    from django.db.models import Count, Max

    from fuel_tracking.models import LigneFinanceSite as L, StockComptableFige as Fig

    a = L.objects.aggregate(n=Count("id"), m=Max("calcule_le"))
    b = Fig.objects.aggregate(n=Count("id"), m=Max("fige_le"))
    return f"{a['n']}-{a['m']}-{b['n']}-{b['m']}"


def aligner_lignes_finance(kp: dict, d_from: date, d_to: date, site_ids: set[str] | None = None) -> dict:
    """§ 15.5 : sur un mois entier de la chaîne, les lignes « Estimation » de l'écran (stock fin, stock fin N−1, conso,
    livraisons) prennent la valeur de la chaîne comptable : un seul chiffre par grandeur, le même que l'export Finance.
    Chaque ligne porte le nom de sa chaîne (`chaine`). Les autres lignes ne changent pas."""
    from fuel_tracking.services import periode_chaines as PC

    try:
        t, liste = PC.type_periode(d_from, d_to)
    except ValueError:
        return kp
    if t == PC.ANALYSE:
        return kp
    try:
        c = chiffres_ecran(liste[0], site_ids) if t == PC.MOIS else chiffres_plusieurs_mois(liste, site_ids)
    except Exception:  # noqa: BLE001 — chaîne indisponible : l'écran garde ses estimations
        logger.exception("Chiffres de la chaîne comptable indisponibles pour l'écran")
        return kp
    if c is None:
        return kp
    note = (f" ; {c['manquants']} site(s) sans stock au dernier jour (mois en cours ou donnée manquante) : total n.d."
            if c.get("manquants") else "")

    def poser(cle: str, valeur, operation: str):
        ligne = dict(kp.get(cle) or {})
        ancien = ligne.get("valeur")
        ligne.update(valeur=valeur, chaine="comptable")
        ligne["detail"] = {**(ligne.get("detail") or {}), "source": c["source"] + note, "operation": operation,
                           "composantes": [{"libelle": "Chaîne comptable (L)", "valeur": valeur},
                                           {"libelle": "Ancienne estimation de l'écran, non retenue (L)", "valeur": ancien},
                                           {"libelle": "Sites", "valeur": c["sites"]}]}
        kp[cle] = ligne

    poser("estimation_stock_fin_l", c["stock_fin_l"], "Σ stock comptable au dernier jour du mois, SF_c(N) (R4).")
    if not c["demarrage"]:
        poser("estimation_stock_fin_prec_l", c["stock_debut_l"], "Σ stock au 1er jour = SF_c(N−1) figé à l'envoi du mois précédent (R1).")
        poser("estimation_conso_mois_l", c["conso_declaree_l"], "Σ conso déclarée = stock au 1er + entrées − pertes − stock au dernier jour (R3).")
        poser("estimation_livraison_l", c["livraisons_l"], "Σ livraisons datées du mois civil (R2).")
        if c["conso_prec_l"] is not None:
            poser("estimation_conso_prec_l", c["conso_prec_l"], "Σ conso déclarée du mois précédent (chaîne comptable).")
        else:
            kp.setdefault("estimation_conso_prec_l", {})["chaine"] = "ecran"
        sav = kp.get("savings_l")
        if sav is not None:
            a, b = (kp.get("estimation_conso_prec_l") or {}), (kp.get("estimation_conso_mois_l") or {})
            ok = a.get("chaine") == "comptable" and a.get("valeur") is not None and b.get("valeur") is not None
            kp["savings_l"] = {**sav, "valeur": round(a["valeur"] - b["valeur"], 1) if ok else None,
                               "chaine": "comptable" if ok else "ecran"}
    return kp

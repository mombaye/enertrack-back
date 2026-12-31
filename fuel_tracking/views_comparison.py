# fuel_tracking/views_comparison.py
"""
« Suivis Consommations » — tableau unique, période unique.

  GET /api/fuel-tracking/consommations/                 KPI + tableau (pagination serveur) + facettes + période par défaut
  GET /api/fuel-tracking/consommations/periodes/        périodes disposant d'un bilan (+ défaut)
  GET /api/fuel-tracking/consommations/export/<kind>/   controle_complet | anomalies_fuel | bilan_certification (CSV)
Paramètres : date_debut, date_fin (AAAA-MM-JJ, jours entiers 00:00:00 → 23:59:59), filtres pays, zone, site, typologie, configuration,
typologie_energie, statut_bilan, statut_certification, source_stock, source_runtime, source_puissance, source_target, qualite (reserve|sans_reserve|anomalie), tri, tri_colonne (bloc.champ:asc|desc), page, page_size.
"""
from __future__ import annotations

from django.http import HttpResponse
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from fuel_tracking.services import conso_column_filters as CF
from fuel_tracking.services import conso_comparison as C
from fuel_tracking.services.period_utils import available_periods, previous_month_period, to_day


def _period(p):
    d_from, d_to = to_day(p.get("date_debut") or p.get("start")), to_day(p.get("date_fin") or p.get("end"))
    if d_from and d_to:
        if d_to < d_from:
            raise ValueError("date_fin est antérieure à date_debut.")
        from fuel_tracking.services import cph_engine as E

        if (d_to - d_from).days + 1 > E.MAX_PERIOD_DAYS_CONSO:   # 23/12/2026 : simulation sur toute période, 12 mois au plus
            raise ValueError(f"Période limitée à {E.MAX_PERIOD_DAYS_CONSO} jours.")
        return d_from, d_to, False
    dflt = periode_defaut()   # mois en cours (29/12/2026)
    if dflt is None:
        return None, None, True
    return dflt[0], dflt[1], True


class ConsommationsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        p = request.query_params
        try:
            d_from, d_to, is_default = _period(p)
        except ValueError as e:
            return Response({"detail": str(e)}, status=400)
        if d_from is None:
            return Response({"detail": "Aucun bilan de stock calculé : lancez le calcul des bilans.", "rows": [], "total": 0, "periode": None}, status=200)
        try:
            data = _cached_build(d_from, d_to, p)
        except CalculEnCours as e:
            return Response(e.reponse(), status=202)
        rows = rows_filtrables = data.pop("rows")
        cf = CF.parse(p.get(CF.PARAM))
        if cf:   # filtres de colonnes « comme Excel » : sur les valeurs affichées, avant pagination
            idx = _cached_index(d_from, d_to, p, rows)
            rows = [r for r in rows if CF.keep(idx, cf, r["site_id"])]
        from fuel_tracking.services import moteur_unique as MU

        unique = MU.concerne(d_to)      # décembre 2026 et après : statuts, écart au target et actions viennent du moteur unique
        if unique:
            rows = _filtre_statut(data, rows, p, d_from, d_to)
        tri = CF.parse_tri(p.get(CF.TRI))
        if tri:   # F4 : tri d'une colonne sur tous les sites du filtre, avant la pagination
            rows = CF.trier(rows, _cached_index(d_from, d_to, p, rows_filtrables), tri)
        try:
            size = max(1, min(int(p.get("page_size", 50)), 1000))   # « Tous les sites » côté interface
            page = max(1, int(p.get("page", 1)))
        except ValueError:
            size, page = 50, 1
        data["total"] = len(rows)
        data["page"], data["page_size"] = page, size
        data["totaux"], synth = _cached_totals(d_from, d_to, p, rows)   # ligne de totaux : tous les sites du filtre
        face_target = None
        if synth:   # synthèse du mois = totaux du tableau (décision du 25/11/2026)
            synth = dict(synth)
            analyse = synth.pop("_analyse", None)   # synthèse de l'analyse variation de stock Vs estimation théorique
            data["totaux_lignes"] = synth.pop("_totaux_lignes", None)   # C11 : Total, sites boostés, sites hors tableau, ensemble du parc
            data["vue_ensemble"] = synth.pop("_vue", None)   # vue Analyste « Vue d'ensemble » (refonte, 17/12/2026)
            face_target = synth.pop("_kpis_target", None)
            prev = data.get("kpis_closing") or {"mois": d_from.strftime("%Y-%m"), "debut": d_from.isoformat(), "fin": d_to.isoformat()}
            data["kpis_closing"] = {**prev, "source": "TABLEAU_SUIVI_CONSO", "fichier": None, "kpis": {**(prev.get("kpis") or {}), **synth},
                                    "analyse": analyse}
        if unique:   # totaux illisibles : n.d. avec son motif, jamais l'ancien écart
            data["kpis"]["target"] = {**data["kpis"]["target"], **(face_target or MU.kpis_target([], "totaux du tableau indisponibles"))}
        data["rows"] = rows[(page - 1) * size: page * size]
        # Blocs « INVENTAIRE », « DONNÉES DE STOCK INITIAL » et « RAVITAILLEMENT » pour la page affichée seulement.
        # Les valeurs Snowflake / ENOC déjà en cache s'affichent tout de suite ; celles qui manquent sont lues EN TÂCHE DE FOND
        # (au-delà de SYNC_MAX paires) : la page ne reste jamais bloquée sur une source externe lente.
        data["avertissement_sources"], data["sources_en_attente"] = _enrich_page(data["rows"], **_seuils(p))
        from fuel_tracking.services.stock_initial_sources import (seuils_alerte_options, seuils_mensuels_options,
                                                                    seuils_target_options)

        regle = MU.regle_affichee(data["rows"], d_to) if unique else None
        data["seuil_alerte"] = seuils_alerte_options(p.get("seuil"), regle)   # liste déroulante « Seuil de tolérance Alerte »
        data["seuil_alerte_target"] = seuils_target_options(p.get("seuil_target"), regle)   # liste déroulante du bloc Vs TARGET
        data["seuil_alerte_mensuel"] = seuils_mensuels_options(p.get("seuil_mensuel"), regle)   # liste du bloc Vs mois précédent
        from fuel_tracking.services.stock_initial_sources import monthly_labels

        data["analyse_mensuelle"] = monthly_labels(d_from, d_to)   # mois N / N-1 des en-têtes (jamais figés)
        from fuel_tracking.services.lecture_tableau import seuils_jours

        data["seuils_urgence_j"] = dict(zip(("ambre", "rouge"), seuils_jours()))   # F6 : jours sans relevé réel
        data["periode"]["par_defaut"] = is_default
        return Response(data)


def _garder_statut(rows, p, d_from, d_to):
    """(lignes du statut choisi, nombre de lignes par statut avant ce choix), avec les statuts de la colonne Statut (moteur unique)."""
    from collections import Counter

    from fuel_tracking.services import moteur_unique as MU

    codes = MU.statuts_bilan(rows, d_from, d_to)
    voulu = p.get("statut_bilan")
    return [r for r in rows if not voulu or codes[r["site_id"]] == voulu], dict(Counter(codes[r["site_id"]] for r in rows))


def _sans_filtre(p, sauf=()) -> bool:
    """Aucun filtre de lignes : ni filtre du haut, ni filtre de colonne (un seuil ou un tri ne retire aucune ligne)."""
    params = p.dict() if hasattr(p, "dict") else dict(p)
    return not {k for k, v in params.items() if v not in (None, "") and k not in ("date_debut", "date_fin", "start", "end", "colonne", "tri", CF.TRI, "seuil", "seuil_target",
                                                                                  "seuil_mensuel", "page", "page_size", *sauf)}


def _filtre_statut(data, rows, p, d_from, d_to):
    """Menu « Statut du bilan » à partir de décembre 2026 : le calcul en cache ne connaît que l'ancien statut, le filtre passe donc ici, après
    les autres filtres et avant les totaux et la pagination. Compteur d'un statut = lignes obtenues en le choisissant + sites hors tableau (dits à part)."""
    from fuel_tracking.services import moteur_unique as MU

    out, n = _garder_statut(rows, p, d_from, d_to)
    libs = MU.libelles_statuts()
    # D4 : mêmes nombres que la vue Direction et l'export. Sans autre filtre, les sites de la chaîne sans ligne dans le tableau comptent aussi, et sont dits à part.
    hors = MU.statuts_hors_tableau(rows, d_from, d_to) if _sans_filtre(p, sauf=("statut_bilan",)) else {}
    data["facettes"].update(statuts_bilan=list(libs), statuts_compte={k: n.get(k, 0) + len(hors.get(k, ())) for k in {*n, *hors}}, statuts_libelles=libs,
                            statuts_hors_tableau={k: {"sites": len(v), "ids": v[:50]} for k, v in hors.items()})
    if p.get("statut_bilan"):
        data["kpis"] = C.bloc_kpis(out, d_from, d_to, data["kpis"]["sans_ge_exclus"], data["kpis"]["sans_correspondance"]["base_closing_sites"])
        data["kpis_closing"] = C._closing_kpis(d_from, d_to, {r["site_id"].upper() for r in out if r["correspondance"]["utilise"]})
    return out


def mois_en_cours(auj):
    """(1er jour, dernier jour) du mois d'aujourd'hui si la chaîne comptable peut le calculer, sinon None."""
    from fuel_tracking.services import chaine_comptable as CC
    from fuel_tracking.services.chaines_stock import dernier_jour

    return (auj.replace(day=1), dernier_jour(auj.year, auj.month)) if CC.mois_calculable(f"{auj:%Y-%m}")[0] else None


def periode_defaut(auj=None):
    """Période d'ouverture des pages Fuel (demande du 29/12/2026, remplace le mois N-1 du 16/12) : le mois en cours. Tant qu'il ne peut pas être
    calculé (mois précédent pas encore envoyé à la Finance), le mois précédent, plutôt qu'une page vide."""
    auj = auj or timezone.localdate()
    try:
        cur = mois_en_cours(auj)
    except Exception:  # noqa: BLE001 — chaîne absente : mois précédent, comme avant
        cur = None
    return cur or previous_month_period(auj)


class ConsommationsPeriodesView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        dflt = periode_defaut()   # mois en cours (29/12/2026)
        periodes = available_periods(50)
        # P1-7 : les mois de la chaîne comptable sont toujours proposés en mois entier, même sans ancien bilan ; le mois en cours
        # l'est aussi (28/12/2026), marqué « en_cours » (stock de fin projeté), dès que la chaîne peut le calculer
        from fuel_tracking.services import chaine_comptable as CC
        from fuel_tracking.services.chaines_stock import dernier_jour

        try:
            pm, m = CC.mois_demarrage(), timezone.localdate()     # mois clôturé importé compris
            a, b = (int(x) for x in pm.split("-")) if pm else (None, None)
            deja = {(x["debut"], x["fin"]) for x in periodes}
            cur = mois_en_cours(m)
            while a and (dernier_jour(a, b) < m or (cur and dernier_jour(a, b) == cur[1])):
                d, f = dernier_jour(a, b).replace(day=1), dernier_jour(a, b)
                if (d.isoformat(), f.isoformat()) not in deja:
                    periodes.append({"debut": d.isoformat(), "fin": f.isoformat(), "sites": 0, "calculables": 0, "certifiables": 0,
                                     "libelle": f"{d:%d/%m/%Y} 00:00:00 → {f:%d/%m/%Y} 23:59:59"})
                a, b = (a, b + 1) if b < 12 else (a + 1, 1)
            for x in periodes:
                x["en_cours"] = bool(cur) and (x["debut"], x["fin"]) == (cur[0].isoformat(), cur[1].isoformat())
            periodes.sort(key=lambda x: (x["fin"], x["debut"]), reverse=True)
        except Exception:  # noqa: BLE001 — chaîne absente : anciennes périodes seules
            pass
        return Response({"periodes": periodes, "defaut": {"debut": dflt[0].isoformat(), "fin": dflt[1].isoformat()} if dflt else None})


class ConsommationsExportView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, kind):
        if kind not in C.EXPORTS:
            return Response({"detail": "Export inconnu.", "exports": C.EXPORTS}, status=404)
        try:
            d_from, d_to, _ = _period(request.query_params)
        except ValueError as e:
            return Response({"detail": str(e)}, status=400)
        if d_from is None:
            return Response({"detail": "Aucun bilan de stock calculé."}, status=404)
        from fuel_tracking.services import moteur_unique as MU

        pre, statut = None, bool(request.query_params.get("statut_bilan")) and MU.concerne(d_to)
        if kind != "rapport_imports" and (statut or (d_to - d_from).days + 1 > JOURS_CALCUL_DIRECT):   # période longue : résultat de la simulation
            try:
                pre = _cached_build(d_from, d_to, request.query_params)
            except CalculEnCours as e:
                return Response(e.reponse(), status=409)
            if statut:      # mêmes lignes que l'écran
                pre["rows"] = _garder_statut(pre["rows"], request.query_params, d_from, d_to)[0]
        name, content, n = C.export_csv(kind, d_from, d_to, request.query_params.dict(), data=pre)
        r = HttpResponse(content, content_type="text/csv; charset=utf-8")
        r["Content-Disposition"] = f'attachment; filename="{name}"'
        r["X-Row-Count"] = str(n)
        return r


def _data_version() -> str:
    """Empreinte des données de l'écran : tout recalcul de bilan, import de fichier, synchro Snowflake / CPH change la clé."""
    from django.db.models import Count, Max

    from fuel_tracking.models import FuelImportBatch, FuelStockBalance
    from fuel_tracking.services.cph_service import data_version

    b = FuelStockBalance.objects.aggregate(n=Count("id"), m=Max("calculated_at"))
    i = FuelImportBatch.objects.aggregate(n=Count("id"), m=Max("received_at"))
    from fuel_tracking.models import FuelStockObservation

    t = FuelStockObservation.objects.filter(source_type="ENOC_TERRAIN").aggregate(n=Count("id"), m=Max("created_at"))   # relevés de terrain ENOC
    from fuel_tracking.models import FuelMovement
    from fuel_tracking.services import declarations_pertes_enoc as DP

    d = FuelMovement.objects.filter(source_type="ENOC", source_event_id__startswith=DP.PREFIXE).aggregate(n=Count("id"), m=Max("updated_at"))
    decl = f"{d['n']}|{d['m']}|{int(DP.active())}"   # vols et pertes déclarés dans ENOC, règle active ou non
    return f"{b['n']}|{b['m']}|{i['n']}|{i['m']}|{t['n']}|{t['m']}|{decl}|{data_version()}"


SYNC_MAX = 0           # aucune lecture Snowflake / ENOC pendant l'affichage : toujours en tâche de fond (la page ne bloque jamais)
BUILD_TTL = 6 * 3600   # la clé contient la version des données : un recalcul ou un import la change (jamais servi périmé)


def _seuils(p) -> dict:
    """Seuils de tolérance choisis à l'écran : variation de stock (seuil), bloc Vs TARGET (seuil_target) et bloc
    Vs mois précédent (seuil_mensuel)."""
    return {"seuil": p.get("seuil"), "seuil_target": p.get("seuil_target"), "seuil_mensuel": p.get("seuil_mensuel")}


def _enrich_page(rows, seuil: str | None = None, seuil_target: str | None = None,
                 seuil_mensuel: str | None = None) -> tuple[str | None, int]:
    """(message sources, nombre de sites dont les valeurs Snowflake / ENOC sont en cours de lecture)."""

    from fuel_tracking.services import stock_initial_sources as S

    from fuel_tracking.services import ge_info as G

    ge_pending = 0
    if G.is_stale(G.cached()):
        G.request_refresh()                      # fabricant / type de GE : relus en tâche de fond (toutes les 6 h au plus)
        ge_pending = 0 if G.cached() else len(rows)
    miss = S.missing_pairs(S.row_pairs(rows))
    if len(miss) <= SYNC_MAX:
        return S.enrich(rows, seuil=seuil, seuil_target=seuil_target, seuil_mensuel=seuil_mensuel), ge_pending
    try:
        from fuel_tracking.tasks import warm_stock_initial_sources

        new = S.claim_pairs(miss)   # seulement les paires dont aucune lecture n'est déjà en cours
        for i in range(0, len(new), S.WARM_CHUNK):   # par paquets : chaque lecture reste courte (11/12/2026)
            warm_stock_initial_sources.delay([[s, d.isoformat()] for s, d in new[i:i + S.WARM_CHUNK]])
    except Exception:  # noqa: BLE001 — pas de file Celery : lecture directe (comportement d'avant)
        return S.enrich(rows, seuil=seuil, seuil_target=seuil_target, seuil_mensuel=seuil_mensuel), 0
    # valeurs déjà en cache affichées tout de suite ; le reste arrive au prochain rafraîchissement (l'interface relance seule)
    return S.enrich(rows, fetch=False, seuil=seuil, seuil_target=seuil_target, seuil_mensuel=seuil_mensuel), max(ge_pending, len(S.missing_pairs(S.row_pairs(rows))))


def warm_cache(months: int = 2) -> list[dict]:
    """Préchauffe l'écran Suivi Conso : calcul de la période par défaut et des `months` derniers mois complets, puis valeurs
    Snowflake / ENOC de tous leurs sites. Appelé après chaque calcul des bilans et périodiquement (Celery)."""
    from datetime import timedelta

    from django.utils import timezone

    from fuel_tracking.services import stock_initial_sources as S

    periods = []
    dflt = periode_defaut()   # mois en cours (29/12/2026)
    if dflt:
        periods.append((dflt[0], dflt[1]))
    first = timezone.localdate().replace(day=1)
    for _ in range(months):
        last = first - timedelta(days=1)
        first = last.replace(day=1)
        periods.append((first, last))
    cur = mois_en_cours(timezone.localdate())   # mois en cours : proposé dans la liste, donc prêt lui aussi
    if cur:
        periods.append(cur)
    from fuel_tracking.services import ge_info as G

    done = [{"ge": G.refresh()}] if G.is_stale(G.cached()) else []
    for a, b in dict.fromkeys(periods):
        rows = _cached_build(a, b, {"date_debut": a.isoformat(), "date_fin": b.isoformat()})["rows"]
        done.append({"periode": f"{a}→{b}", "sites": len(rows), "lus": S.warm_pairs(S.row_pairs(rows))})
        missing = S.missing_fact_days({d for _, d in S.row_pairs(rows)})
        if missing:   # jours de relevé sans faits Snowflake (hors fenêtre de la resynchro) : synchronisés en tâche de fond
            S.request_fact_days(missing)
            done[-1]["jours_snowflake_a_synchroniser"] = [d.isoformat() for d in missing]
        try:   # totaux + synthèse du mois en cache (et historique des indicateurs de la Vue d'ensemble, 17/12/2026)
            _cached_totals(a, b, {"date_debut": a.isoformat(), "date_fin": b.isoformat()}, rows)
        except Exception:  # noqa: BLE001
            pass
    return done


def _cached_totals(d_from, d_to, p, rows):
    """Totaux de colonnes (ligne du haut du tableau) sur tous les sites du filtre, en cache 10 min : clé = période + filtres +
    version des données + dernier fichier Base GE + dernière relecture GE (tout changement de source change la clé)."""
    import hashlib
    import json
    from datetime import timedelta

    from django.core.cache import cache

    from fuel_tracking.models import FuelImportBatch
    from fuel_tracking.services import ge_info as G
    from fuel_tracking.services import stock_initial_sources as S

    params = {k: v for k, v in (p.dict() if hasattr(p, "dict") else dict(p)).items() if k not in ("page", "page_size", CF.TRI)}
    base = FuelImportBatch.objects.filter(source_type="BASE_GE").order_by("-received_at").values_list("pk", flat=True).first()
    raw = json.dumps([str(d_from), str(d_to), sorted(params.items()), _data_version(), base, (G.cached() or {}).get("lu_le"), _vchaine(d_to)],
                     default=str)
    key = "fuel-conso-totaux-v45:" + hashlib.sha1(raw.encode()).hexdigest()
    try:
        hit = cache.get(key)
    except Exception:  # noqa: BLE001
        hit = None
    if hit is not None:
        return hit
    try:
        from fuel_tracking.services.closing_kpis import table_kpis

        full = S.enriched_copy(rows, **_seuils(p))   # une seule lecture pour la ligne de totaux et la synthèse du mois
        from fuel_tracking.services.closing_kpis import analyse_synthese

        from fuel_tracking.services.base_ge import latest_site_count

        # « Nbre de site » de l'en-tête = toujours le nombre de sites du fichier Base GE en vigueur (08/12/2026) ; le tableau ne change pas
        ref = latest_site_count()
        # un filtre de colonne (« comme Excel ») est un filtre comme les autres : les totaux portent alors sur les seules lignes gardées
        sans_filtre = _sans_filtre(params)
        from fuel_tracking.services.moteur_unique import concerne, kpis_target, lignes_hors_tableau, totaux_lignes

        hors = lignes_hors_tableau(full, d_from, d_to) if sans_filtre else []
        tous = full + hors
        lt = totaux_lignes(full, hors) if concerne(d_to) else None
        kp, an = table_kpis(tous, d_from, d_to, ref), analyse_synthese(tous)
        from fuel_tracking.services.chaine_comptable import aligner_lignes_finance
        from fuel_tracking.services.vue_ensemble import vue_ensemble

        # historique des 6 indicateurs : mémorisé seulement pour un mois entier affiché SANS filtre
        # addendum v1.2.1 § 15.5 : un seul chiffre de stock et de conso, celui de la chaîne comptable (même que l'export Finance)
        kp = aligner_lignes_finance(kp, d_from, d_to, None if sans_filtre else {str(r.get("site_id") or "").upper() for r in full})
        mois_entier = d_from.day == 1 and (d_to + timedelta(days=1)).day == 1 and d_from.month == d_to.month
        out = (lt[0]["totaux"] if lt else S.totals(full, enriched=True), {**kp, "_analyse": an, "_totaux_lignes": lt, "_kpis_target": kpis_target(full) if lt else None,
                                               "_vue": vue_ensemble(tous, kp, an, d_from, d_to, enregistrer=sans_filtre and mois_entier)})
    except Exception:  # noqa: BLE001 — jamais bloquant : le tableau s'affiche sans la ligne de totaux
        import logging

        logging.getLogger(__name__).exception("Totaux du Suivi Conso impossibles")
        return None, None
    try:
        cache.set(key, out, 600)
    except Exception:  # noqa: BLE001
        pass
    return out


def _vchaine(d_to):
    """Version des chaînes de stock : un nouveau calcul du mois périme les totaux et les listes de filtres. Décembre 2026 et après : une
    décision sur un bilan aussi, car elle change les sites du filtre « Statut du bilan »."""
    from fuel_tracking.services import moteur_unique as MU
    from fuel_tracking.services.chaine_comptable import version_ecran

    try:
        return MU._version() if MU.concerne(d_to) else version_ecran()
    except Exception:  # noqa: BLE001
        return None


def _cached_index(d_from, d_to, p, rows):
    """site → {colonne: valeur affichée} pour les filtres de colonnes, en cache 10 min (clé = période + filtres hors filtres de
    colonnes + version des données + dernier Base GE + dernière relecture GE)."""
    import hashlib
    import json

    from django.core.cache import cache

    from fuel_tracking.models import FuelImportBatch
    from fuel_tracking.services import ge_info as G
    from fuel_tracking.services import stock_initial_sources as S

    params = {k: v for k, v in (p.dict() if hasattr(p, "dict") else dict(p)).items() if k not in ("page", "page_size", CF.PARAM, CF.TRI, "colonne")}
    base = FuelImportBatch.objects.filter(source_type="BASE_GE").order_by("-received_at").values_list("pk", flat=True).first()
    raw = json.dumps([str(d_from), str(d_to), sorted(params.items()), _data_version(), base, (G.cached() or {}).get("lu_le"), _vchaine(d_to)], default=str)
    key = "fuel-conso-colonnes-v36:" + hashlib.sha1(raw.encode()).hexdigest()
    try:
        hit = cache.get(key)
    except Exception:  # noqa: BLE001
        hit = None
    if hit is not None:
        return hit
    idx = CF.index(S.enriched_copy(rows, **_seuils(p)))
    try:
        cache.set(key, idx, 600)
    except Exception:  # noqa: BLE001
        pass
    return idx


class ConsommationsValeursView(APIView):
    """GET /api/fuel-tracking/consommations/valeurs/?colonne=bloc.champ&<filtres> — valeurs d'une colonne (bouton ▼ de l'en-tête),
    avec le nombre de sites, parmi les sites retenus par les autres filtres (comme Excel)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        p = request.query_params
        col = p.get("colonne") or ""
        if col not in CF.FILTER_KEYS:
            return Response({"detail": "Colonne non filtrable."}, status=400)
        try:
            d_from, d_to, _dflt = _period(p)
        except ValueError as e:
            return Response({"detail": str(e)}, status=400)
        if d_from is None:
            return Response({"colonne": col, "valeurs": []})
        try:
            rows = _cached_build(d_from, d_to, p)["rows"]
        except CalculEnCours:
            return Response({"colonne": col, "valeurs": [], "calcul_en_cours": True})
        idx = _cached_index(d_from, d_to, p, rows)
        from fuel_tracking.services.moteur_unique import concerne

        if p.get("statut_bilan") and concerne(d_to):
            rows = _garder_statut(rows, p, d_from, d_to)[0]
        return Response({"colonne": col, "valeurs": CF.distinct(idx, CF.parse(p.get(CF.PARAM)), [r["site_id"] for r in rows], col)})


JOURS_CALCUL_DIRECT = 92   # au-delà : calcul en tâche de fond (le serveur web coupe une requête à 180 s)


class CalculEnCours(Exception):
    """Période longue en cours de calcul en tâche de fond : l'écran réessaie quelques secondes plus tard."""

    def __init__(self, d_from, d_to):
        super().__init__("calcul en cours")
        self.d_from, self.d_to = d_from, d_to

    def reponse(self) -> dict:
        jours = (self.d_to - self.d_from).days + 1
        return {"calcul_en_cours": True, "rows": [], "total": 0, "periode": None,
                "detail": (f"Simulation sur {jours} jours ({self.d_from:%d/%m/%Y} → {self.d_to:%d/%m/%Y}) en cours de calcul : "
                           "l'écran se met à jour tout seul dès qu'elle est prête (quelques minutes au plus).")}


def _build_params(p) -> dict:
    return {k: v for k, v in (p.dict() if hasattr(p, "dict") else dict(p)).items() if k not in ("page", "page_size", CF.PARAM, CF.TRI, "colonne", "seuil", "seuil_target", "seuil_mensuel")}


def _build_key(d_from, d_to, params: dict) -> str:
    import hashlib
    import json

    raw = json.dumps([str(d_from), str(d_to), sorted(params.items()), _data_version()], default=str)
    return "fuel-conso-build-v11:" + hashlib.sha1(raw.encode()).hexdigest()


def calculer_et_mettre_en_cache(d_from, d_to, params: dict) -> None:
    """Tâche de fond (fuel_tracking.simulation_conso_periode) : même calcul que l'écran, rangé sous la même clé."""
    from django.core.cache import cache

    key = _build_key(d_from, d_to, params)
    try:
        cache.set(key, C.build(d_from, d_to, params), BUILD_TTL)
    finally:
        cache.delete(key + ":en-cours")


def _cached_build(d_from, d_to, p):
    """Résultat du calcul de l'écran mis en cache (6 h, clé = période + filtres + version des données) : changer de page ou
    revenir sur l'écran ne recalcule plus tout. Jamais servi périmé : tout nouveau calcul ou import change la version.
    Période de plus de JOURS_CALCUL_DIRECT jours absente du cache : calcul lancé en tâche de fond → CalculEnCours."""
    import copy

    from django.core.cache import cache

    from fuel_tracking.services.moteur_unique import concerne

    params = _build_params(p)
    if concerne(d_to):      # statut de la règle unique : filtré après le calcul (`_filtre_statut`), jamais sur l'ancien statut
        params.pop("statut_bilan", None)
    key = _build_key(d_from, d_to, params)
    try:   # 14/12/2026 : Redis indisponible → calcul direct, l'écran ne tombe pas en 500
        data = cache.get(key)
        cache_ok = True
    except Exception:
        data, cache_ok = None, False
    if data is None and cache_ok and (d_to - d_from).days + 1 > JOURS_CALCUL_DIRECT:
        try:
            lance = cache.add(key + ":en-cours", 1, 45 * 60)   # une seule tâche par période et filtres
            if lance:
                from fuel_tracking.tasks import simulation_conso_periode

                simulation_conso_periode.delay(d_from.isoformat(), d_to.isoformat(), params)
        except Exception:
            cache.delete(key + ":en-cours")
            raise
        raise CalculEnCours(d_from, d_to)
    if data is None:
        data = C.build(d_from, d_to, params)
        try:
            cache.set(key, data, BUILD_TTL)
        except Exception:
            pass
    data = copy.deepcopy(data)
    if not (data.get("periode") or {}).get("bilan_disponible", True):
        # période personnalisée (aucun bilan) : relevés à la veille du début et à la date de fin (règles du 27/11/2026)
        from datetime import timedelta

        from fuel_tracking.services import stock_initial_sources as S

        S.mark_custom_period(data.get("rows") or [], d_from, d_to)
        data["periode"]["personnalisee"] = {"releve_initial": (d_from - timedelta(days=1)).isoformat(), "releve_final": d_to.isoformat()}
    return data


class ConsommationsSitesBoostesView(APIView):
    """GET /api/fuel-tracking/consommations/sites-boostes/?date_debut&date_fin — onglet « Sites boostés (GE mobiles) » (addendum v1.1 lot M)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        p = request.query_params
        try:
            d_from, d_to, _dflt = _period(p)
        except ValueError as e:
            return Response({"detail": str(e)}, status=400)
        if d_from is None:
            return Response({"detail": "Aucune période disponible.", "rows": []})
        from fuel_tracking.services import stock_initial_sources as S
        from fuel_tracking.services.sites_boostes import vue

        base = {"date_debut": d_from.isoformat(), "date_fin": d_to.isoformat()}
        try:
            rows = [r for r in _cached_build(d_from, d_to, base)["rows"] if r.get("boost")]
        except CalculEnCours as e:
            return Response(e.reponse(), status=202)
        return Response(vue(S.enriched_copy(rows) if rows else [], d_from, d_to))


class ConsommationsSanteView(APIView):
    """GET /api/fuel-tracking/consommations/sante/ — fraîcheur des sources, couverture des relevés gardiens, sites en retard."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.services.data_health import health

        return Response(health(mois=request.query_params.get("mois") or None))


class ConsommationsEvolutionView(APIView):
    """GET /api/fuel-tracking/consommations/evolution/ — totaux par période (variation de stock, Closing) pour les graphiques."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(C.evolution(12))



class BilanMoisView(APIView):
    """GET /api/fuel-tracking/consommations/bilan-mois/?date_debut=&date_fin= — lot R5 (addendum PO-1 § 5) : bilan du mois sur
    le même périmètre au début et à la fin, ventilé en conso retenue + pertes qualifiées + écart non expliqué, avec CHECK = 0.
    Mêmes lignes que Suivis Consommations (aucun second calcul) ; cache 10 min, clé = période + version des données."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        import hashlib
        import json

        from django.core.cache import cache

        from fuel_tracking.services import bilan_mois as BM
        from fuel_tracking.services import stock_initial_sources as S

        p = request.query_params
        try:
            d_from, d_to, is_default = _period(p)
        except ValueError as e:
            return Response({"detail": str(e)}, status=400)
        if d_from is None:
            return Response({"detail": "Aucun bilan de stock calculé : lancez le calcul des bilans.", "calcule": False}, status=200)
        q = {"date_debut": d_from.isoformat(), "date_fin": d_to.isoformat()}
        key = "fuel-bilan-mois-v4:" + hashlib.sha1(json.dumps([str(d_from), str(d_to), _data_version()]).encode()).hexdigest()
        try:
            hit = cache.get(key)
        except Exception:  # noqa: BLE001
            hit = None
        if hit is None:
            try:
                rows = _cached_build(d_from, d_to, q)["rows"]
            except CalculEnCours as e:
                return Response({**e.reponse(), "calcule": False}, status=202)
            # T20 : mêmes sites que Suivis Consommations, y compris ceux de la chaîne de stock absents du tableau (GE mobiles, sortis du parc)
            from fuel_tracking.services.moteur_unique import lignes_hors_tableau

            full = S.enriched_copy(rows)
            hors = lignes_hors_tableau(full, d_from, d_to)
            repris = {x["site_id"] for x in hors}            # site boosté qui a un stock dans la chaîne : une seule ligne, jamais deux
            hit = BM.bilan([r for r in full if not (r.get("boost") and str(r.get("site_id") or "").upper() in repris)] + hors)
            try:
                cache.set(key, hit, 600)
            except Exception:  # noqa: BLE001
                pass
        out = {k: v for k, v in hit.items() if k != "lignes"}
        if p.get("lignes") in ("1", "true"):
            out["lignes"] = hit["lignes"]
        return Response({"calcule": True, "periode": {"debut": d_from, "fin": d_to, "par_defaut": is_default}, **out})

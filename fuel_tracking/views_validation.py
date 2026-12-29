"""API de la validation mensuelle des consommations (spec Fuel Manager v1.2) — nouvelles routes, aucun contrat existant modifié."""
from datetime import date

from django.db.models import F
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from fuel_tracking.models import FuelValidationAudit, FuelValidationFlag, FuelValidationRun
from fuel_tracking.services import validation_v12 as V
from fuel_tracking.services import validation_v12_run as R

LIST_FIELDS = ("site_id", "zone", "statut", "statut_brut", "methode_reference", "sens_ecart", "confiance", "nb_jours_intervalle",
               "stock_start_l", "stock_end_l", "vs_l", "theo_basse_l", "theo_centrale_l", "theo_haute_l", "tolerance_l",
               "ecart_hors_bande_l", "heures_min", "heures_max", "tau", "cph_central", "cph_methode", "conso_mois_l",
               "stock_debut_mois_l", "stock_fin_mois_l", "ecart_bouclage_l", "finance_statut", "force")


def _validator(request) -> bool:
    return getattr(request.user, "role", None) in R.FORCE_ROLES


def _compteur_unique(mois: date) -> dict | None:
    """T21 : sites certifiés du mois selon la règle unique (bilans terrain), le même nombre que Suivi Conso Fuel."""
    from fuel_tracking.services.certification_terrain import compteur_du_mois
    from fuel_tracking.services.chaines_stock import dernier_jour

    return compteur_du_mois(mois, dernier_jour(mois.year, mois.month))


def _certification_site(mois: date, site_id: str, ancienne):
    """T21 : statut du site selon la règle unique (bilans terrain), le même que Suivi Conso Fuel ; avant décembre 2026, celui du calcul."""
    from fuel_tracking.services import certification_terrain as CT
    from fuel_tracking.services import chaines_stock as cs

    m = CT.mois_regle_unique(cs.dernier_jour(mois.year, mois.month))
    if m is None:
        return ancienne
    x = CT.statuts_par_site(m, [site_id]).get(site_id.upper())
    return {"regle_version": "v1.2.1", "regle": "|écart| ≤ max(50 L ; 5 %), entre deux relevés réels (§ 15.3)", "ecart_l": None, "seuil_l": None,
            "ratio": None, "garde_fou": False, "drapeaux": (ancienne or {}).get("drapeaux") or [], "statut_terrain": x["statut"] if x else None,
            "statut": "CERTIFIE" if x and x["certifie"] else "NON_CALCULABLE" if x is None or x["statut"] in (
                cs.PERIODE_OUVERTE, cs.NON_CALCULABLE, cs.NON_CERTIFIABLE) else "NON_CERTIFIE",
            "libelle": x["libelle"] if x else "Non calculable",
            "motif": None if x and x["certifie"] else "statut du bilan terrain, voir Suivi Conso Fuel" if x else "aucun bilan terrain calculé sur le mois"}


def _run(r: FuelValidationRun, unique: dict | None = None) -> dict:
    return {"certification_unique": unique, "id": r.pk, "mois": r.mois.strftime("%Y-%m"), "pays": r.pays, "lance_par": r.lance_par, "ts": r.ts, "statut": r.statut,
            "verrouille_le": r.verrouille_le, "param_version": r.param_version, "data_snapshot_id": r.data_snapshot_id,
            "duree_s": r.duree_s, "resume": r.resume}


class ValidationRunsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        qs = FuelValidationRun.objects.all()
        if request.query_params.get("mois"):
            try:   # 14/12/2026 : ?mois=2026 ou ?mois=abc → 400 au lieu d'une 500
                y, m = map(int, request.query_params["mois"].split("-"))
                mois = date(y, m, 1)
            except ValueError:
                return Response({"detail": "mois AAAA-MM requis"}, status=status.HTTP_400_BAD_REQUEST)
            qs = qs.filter(mois=mois)
        runs = list(qs[:50])
        uniques = {m: _compteur_unique(m) for m in {r.mois for r in runs}}
        return Response({"runs": [_run(r, uniques[r.mois]) for r in runs], "peut_valider": _validator(request)})

    def post(self, request):
        if not _validator(request):
            return Response({"detail": "Lancement réservé à l'Energy Desk (rôles admin / manager)."}, status=status.HTTP_403_FORBIDDEN)
        mois = str(request.data.get("mois") or "")
        try:
            y, m = map(int, mois.split("-"))
            date(y, m, 1)
        except ValueError:
            return Response({"detail": "mois AAAA-MM requis"}, status=status.HTTP_400_BAD_REQUEST)
        from django.core.cache import cache

        from fuel_tracking.tasks import VALIDATION_V12_LOCK, VALIDATION_V12_LOCK_TTL, validation_conso_v12_run

        mois = f"{y:04d}-{m:02d}"
        key = VALIDATION_V12_LOCK.format(mois=mois)
        try:   # 14/12/2026 : un double clic ne lance plus deux runs complets du même mois en parallèle
            acquired = cache.add(key, request.user.username or "écran", timeout=VALIDATION_V12_LOCK_TTL)
        except Exception:
            acquired = None
        if acquired is False:
            return Response({"detail": f"Un run de validation {mois} est déjà en cours."}, status=status.HTTP_409_CONFLICT)
        try:
            t = validation_conso_v12_run.delay(mois, request.user.username, request.data.get("sites") or None)
        except Exception:
            if acquired:
                cache.delete(key)
            raise
        return Response({"task_id": t.id, "mois": mois}, status=status.HTTP_202_ACCEPTED)


class ValidationRunDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        run = get_object_or_404(FuelValidationRun, pk=pk)
        qs = run.resultats.all()
        p = request.query_params
        if p.get("statut"):
            qs = qs.filter(statut=p["statut"])
        if p.get("confiance"):
            qs = qs.filter(confiance=p["confiance"])
        if p.get("q"):
            qs = qs.filter(site_id__icontains=p["q"])
        if p.get("drapeau"):
            qs = qs.filter(site_id__in=FuelValidationFlag.objects.filter(run=run, code=p["drapeau"]).values("site_id"))
        tri = {"ecart": F("ecart_hors_bande_l").desc(nulls_last=True), "vs": F("vs_l").desc(nulls_last=True)}.get(p.get("tri") or "")
        qs = qs.order_by(tri, "site_id") if tri is not None else qs.order_by("site_id")
        total = qs.count()
        try:
            limit = max(1, min(int(p.get("limit") or 50), 500))
            page = max(1, int(p.get("page") or 1))
        except ValueError:
            limit, page = 50, 1
        rows = list(qs.values(*LIST_FIELDS)[(page - 1) * limit: page * limit])
        counts: dict = {}
        for s, c, g in FuelValidationFlag.objects.filter(run=run, site_id__in=[r["site_id"] for r in rows]).values_list("site_id", "code", "gravite"):
            counts.setdefault(s, {"BLOQUANT": 0, "MAJEUR": 0, "INFO": 0, "codes": []})
            counts[s][g] = counts[s].get(g, 0) + 1
            if c not in counts[s]["codes"]:
                counts[s]["codes"].append(c)
        for r in rows:
            r["drapeaux"] = counts.get(r["site_id"], {"BLOQUANT": 0, "MAJEUR": 0, "INFO": 0, "codes": []})
        return Response({"run": _run(run, _compteur_unique(run.mois)), "sites": rows, "total": total, "page": page, "limit": limit, "peut_valider": _validator(request)})


class ValidationSiteView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk, site_id):
        run = get_object_or_404(FuelValidationRun, pk=pk)
        r = get_object_or_404(run.resultats, site_id=site_id)
        flags = list(FuelValidationFlag.objects.filter(run=run, site_id=site_id).values(
            "code", "gravite", "message", "objet_ref", "action_attendue", "role_cible"))
        hist = list(run.resultats.model.objects.filter(site_id=site_id).exclude(run=run).order_by("-mois", "-run__ts")
                    .values("run_id", "mois", "statut", "vs_l", "conso_mois_l")[:6])
        return Response({"run": _run(run, _compteur_unique(run.mois)), "resultat": {f: getattr(r, f) for f in LIST_FIELDS} | {
            "reading_start_id": r.reading_start_id, "reading_end_id": r.reading_end_id, "ts_start": r.ts_start, "ts_end": r.ts_end,
            "livraisons_l": r.livraisons_l, "ajouts_l": r.ajouts_l, "retraits_l": r.retraits_l, "vols_l": r.vols_l, "pertes_l": r.pertes_l,
            "conso_jour_l": r.conso_jour_l, "conso_mois_prorata_l": r.conso_mois_prorata_l, "heures_sources": r.heures_sources_json,
            "force_par": r.force_par, "force_motif": r.force_motif, "force_piece": r.force_piece,
            "statut_avant_forcage": r.statut_avant_forcage,
            "detail": {**(r.detail or {}), "certification": _certification_site(run.mois, site_id, (r.detail or {}).get("certification"))}},
            "drapeaux": flags, "entrees": r.entrees, "historique": hist, "sens_txt": V.SENS_TXT})


class ValidationForceView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk, site_id):
        run = get_object_or_404(FuelValidationRun, pk=pk)
        try:
            return Response(R.force_site(run, site_id, request.user, request.data.get("motif") or "", request.data.get("piece") or ""))
        except PermissionError as e:
            return Response({"detail": str(e)}, status=status.HTTP_403_FORBIDDEN)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)


class ValidationLockView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        if not _validator(request):
            return Response({"detail": "Verrouillage réservé à l'Energy Desk (rôles admin / manager)."}, status=status.HTTP_403_FORBIDDEN)
        run = get_object_or_404(FuelValidationRun, pk=pk)
        R.lock_run(run, request.user)
        return Response(_run(run, _compteur_unique(run.mois)))


class ValidationReplayView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        return Response(R.replay(get_object_or_404(FuelValidationRun, pk=pk)))


class ValidationExportView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        run = get_object_or_404(FuelValidationRun, pk=pk)
        body, name, ctype = R.export_finance(run, request.query_params.get("fichier") or "csv")
        resp = HttpResponse(body, content_type=ctype)
        resp["Content-Disposition"] = f'attachment; filename="{name}"'
        return resp


class ValidationParamsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        cur = R.current_params()
        return Response({"parametres": [{"code": k, "valeur": v, "defaut": V.DEFAULT_PARAMS[k], "unite": V.PARAM_UNITS.get(k, "")}
                                        for k, v in cur.items()], "version": R.param_version(cur), "peut_modifier": _validator(request)})

    def post(self, request):
        if not _validator(request):
            return Response({"detail": "Modification réservée à l'Energy Desk (rôles admin / manager)."}, status=status.HTTP_403_FORBIDDEN)
        try:
            return Response(R.set_param(request.data.get("code"), request.data.get("valeur"), request.user,
                                        request.data.get("commentaire") or ""))
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)


class ValidationAuditView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.services.controle_quotidien import ACTION_CALCUL, ACTION_CONTROLE

        # les passages automatiques de chaque jour ont leur écran (« État du Fuel ») : ils ne chassent pas les décisions de cette liste
        qs = FuelValidationAudit.objects.exclude(action__in=(ACTION_CALCUL, ACTION_CONTROLE))
        return Response({"audit": list(qs.values("ts", "utilisateur", "action", "objet", "avant", "apres")[:200])})

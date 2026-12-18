"""
Suivis Stock — projection et sites à risque (process du classeur « Projection Stock & Sites a risque v5 »). Ajout seul.

  GET /api/fuel-tracking/stock/projection/                       feuille Dashboard (indicateurs, carte de chaleur, top 15…)
  GET /api/fuel-tracking/stock/projection/detail/?vue=runtime|stock|livraisons&page=&limit=&search=&region=&statut=&priorite=
      tableau de l'onglet correspondant (1. DG RunTime Tracker, 4. Fuel Stock Tracker, 3. Fuel Deliveries Tracker), pagination serveur.
  GET /api/fuel-tracking/stock/projection/zoom/?type=seuil|region|jour&jour=AAAA-MM-JJ&region=&tous=1&page=&limit=
      détail derrière un point des graphes du tableau de bord (clic), pagination serveur, + courbes d'évolution de la portée.
  GET /api/fuel-tracking/stock/projection/site/<site_id>/       fiche d'un site : décision du jour + courbes 41 j passés / 30 j projetés.
  Filtres du tableau de bord (et du détail au clic) : region, perimetre=ge|sans_ge, mesure.
"""
from __future__ import annotations

from django.utils.dateparse import parse_date
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from fuel_tracking.services import stock_projection as P

COLS = {
    "runtime": ("site_id", "site_name", "region", "type_ge", "kva", "target_l_mois", "jours_fms", "rh_moy", "statut_ge", "rh_7j",
                "tendance_7j", "target_rh", "rh", "rh_sources"),
    "stock": ("rang", "site_id", "site_name", "region", "type_ge", "capacite_l", "stock_l", "ancre_date", "ancre_stock_l", "ancre_source",
              "recale_le", "actualisation", "alerte", "seuil_l", "cph_l_h", "cph_source", "rh_7j", "conso_retenue_l_j", "conso_source",
              "statut_conso", "autonomie_j", "jours_avant_seuil", "date_passage_seuil", "date_limite_commande", "marge_j", "date_rupture",
              "quantite_a_commander_l", "priorite", "mesure", "projection"),
    "livraisons": ("site_id", "site_name", "region", "ancre_date", "ancre_stock_l", "ancre_source", "recale_le", "livre_eydon_l",
                   "livre_total_l", "ponctions_l", "jours_avec_livraison", "dernier_passage", "jours_depuis_passage", "ecart_total_l",
                   "nb_ecarts_50", "stock_l", "grille_eydon", "grille_total", "grille_ponction", "conso", "grille_stock", "grille_ecart"),
}


def _page(q, default=50, maximum=200):
    try:
        page = max(1, int(q.get("page", 1)))
    except ValueError:
        page = 1
    try:
        limit = min(maximum, max(1, int(q.get("limit", default))))
    except ValueError:
        limit = default
    return page, limit


def _filtres(q) -> dict:
    """Filtres du tableau de bord : région, périmètre (ge | sans_ge), mesure du stock."""
    return {"region": q.get("region") or None, "perimetre": q.get("perimetre") or None, "mesure": q.get("mesure") or None}


class StockProjectionView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        res = P.calculer_cache()
        f = _filtres(request.query_params)
        tb = P.tableau_de_bord(P.filtrer(res, **f))
        tb["filtres"] = {**f, "regions": sorted({P._reg(l) for l in res["lignes"]}), "perimetres": P.PERIMETRES, "mesures": P.MESURES,
                         "sites_parc": len(res["lignes"])}
        return Response(tb)


class StockProjectionDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        q = request.query_params
        vue = q.get("vue") or "stock"
        if vue not in COLS:
            return Response({"detail": "vue inconnue (runtime, stock ou livraisons)."}, status=400)
        res = P.calculer_cache()
        rows = res["lignes"]
        if vue == "runtime" and q.get("avec_sans_ge") not in ("1", "true"):  # onglet 1 : sites avec GE
            rows = [r for r in rows if not r["sans_ge"]]
        s = (q.get("search") or "").strip().lower()
        if s:
            rows = [r for r in rows if s in r["site_id"].lower() or s in (r["site_name"] or "").lower()]
        if q.get("region"):
            rows = [r for r in rows if (r["region"] or "Sans région") == q["region"]]
        if q.get("statut"):
            champ = "statut_ge" if vue == "runtime" else "alerte" if vue == "stock" else None
            if champ:
                rows = [r for r in rows if r[champ] == q["statut"]]
        if q.get("priorite"):
            rows = [r for r in rows if (r["priorite"] or "").startswith(q["priorite"])]
        if q.get("mesure"):
            rows = [r for r in rows if r["mesure"] == q["mesure"]]
        if vue == "stock":  # ordre de l'onglet 4 : rang de priorité, puis stocks inconnus
            rows = sorted(rows, key=lambda r: (r["rang"] is None, r["rang"] or 0, r["site_id"]))
        elif vue == "livraisons":
            rows = sorted(rows, key=lambda r: (-(r["livre_eydon_l"] + r["livre_total_l"]), r["site_id"]))
        page, limit = _page(q)
        total = len(rows)
        out = [{k: r.get(k) for k in COLS[vue]} for r in rows[(page - 1) * limit: page * limit]]
        regions = sorted({r["region"] or "Sans région" for r in res["lignes"]})
        return Response({"vue": vue, "date_donnees": res["date_donnees"], "jours": res["jours"],
                         "jours_projection": [res["date_donnees"] + P.timedelta(days=k + 1) for k in range(P.HORIZON_J)],
                         "parametres": res["parametres"], "regions": regions, "count": total, "page": page, "limit": limit,
                         "results": out})


class StockProjectionZoomView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        q = request.query_params
        jour = parse_date(q["jour"]) if q.get("jour") else None
        try:
            f = _filtres(q)
            res = P.filtrer(P.calculer_cache(), perimetre=f["perimetre"], mesure=f["mesure"])  # la région est la portée du clic
            z = P.zoom(res, q.get("type") or "", jour, q.get("region") or None, q.get("tous") in ("1", "true"))
        except ValueError as e:
            return Response({"detail": str(e)}, status=400)
        page, limit = _page(q, default=25)
        lignes = z.pop("lignes")
        return Response({**z, "count": len(lignes), "page": page, "limit": limit, "results": lignes[(page - 1) * limit: page * limit]})


class StockProjectionSiteView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, site_id: str):
        f = P.fiche_site(P.calculer_cache(), site_id)
        if f is None:
            return Response({"detail": "site absent de la projection"}, status=404)
        return Response(f)

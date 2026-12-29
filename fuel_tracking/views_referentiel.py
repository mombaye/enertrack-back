"""API du référentiel unique des sites et des GE (addendum PO-1, lot R2) — affiché dans Gestion des sites.

GET  referentiel-ge/                      résumé du dernier calcul + liste « À corriger » (filtre ?code=, ?site=)
POST referentiel-ge/recalculer/           recalcul (admin / manager), body {"mois": "AAAA-MM"} facultatif
GET  referentiel-ge/sites/<site_id>/      statut GE du site, ses GE et ses cuves
POST referentiel-ge/sites/<site_id>/statut/  correction manuelle (admin / manager) : {"statut_ge": "GE_FIXE"|"SANS_GE"|
     "GE_MOBILE"|null, "motif": "..."} ; {"annuler": true} rend la main au calcul automatique."""
from __future__ import annotations

from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from fuel_tracking.services import referentiel_ge as R
from fuel_tracking.views_cph import PeutCorrigerReferentiel, PeutImporter


def _ge(g) -> dict:
    return {"ge_id": g.ge_id, "numero": g.numero, "fabricant": g.fabricant or None, "plaque_lue": g.plaque_lue or None,
            "plaque_source": g.plaque_source or None, "modele_valide": g.modele_valide or None,
            "courbe_cph_id": g.courbe_cph.curve_id if g.courbe_cph else None, "kva": None if g.kva is None else float(g.kva),
            "prp_kw": None if g.prp_kw is None else float(g.prp_kw), "statut_validation": g.statut_validation,
            "statut_motif": g.statut_motif or None, "valide_par": g.valide_par or None, "valide_le": g.valide_le, "actif": g.actif,
            # lot R3 § 4 : puissance saisie (dernier recours du Contrôle CPH)
            "puissance_saisie_kw": None if g.puissance_saisie_kw is None else float(g.puissance_saisie_kw),
            "puissance_saisie_motif": g.puissance_saisie_motif or None, "puissance_saisie_par": g.puissance_saisie_par or None,
            "puissance_saisie_le": g.puissance_saisie_le}


def _site(s) -> dict:
    return {"site_id": s.site_id, "name": s.name, "statut_ge": s.statut_ge, "nb_ge": s.nb_ge, "source": s.statut_ge_source or None,
            "motif": s.statut_ge_motif or None, "manuel": s.statut_ge_manuel, "mois": s.statut_ge_mois or None,
            "maj_le": s.statut_ge_maj_le, "maj_par": s.statut_ge_maj_par or None}


class DroitsFuelView(APIView):
    """GET /api/fuel-tracking/droits/ — rôle Fuel et actions permises à l'utilisateur connecté (lot R7). Le front n'affiche
    que ce que le serveur acceptera ; le contrôle reste fait côté serveur (403)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking import droits_fuel as D

        return Response(D.droits(request.user))


class ReferentielGeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking import droits_fuel as D

        peut = D.peut(request.user, D.CORRIGER_REFERENTIEL)
        peut_puissance = D.peut(request.user, D.VALIDER_CPH)
        d = R.dernier_calcul()
        if d is None:
            return Response({"calcule": False, "detail": "Référentiel jamais calculé : lancez un recalcul.", "issues": [],
                             "controles": R.CONTROLES, "peut_corriger": peut, "peut_saisir_puissance": peut_puissance})
        issues = d.get("issues") or []
        code, site = request.query_params.get("code"), (request.query_params.get("site") or "").strip().upper()
        if code:
            issues = [i for i in issues if i["code"] == code]
        if site:
            issues = [i for i in issues if site in (i.get("site_id") or "")]
        par_code = {}
        for i in d.get("issues") or []:
            par_code[i["code"]] = par_code.get(i["code"], 0) + 1
        return Response({"calcule": True, "peut_corriger": peut, "peut_saisir_puissance": peut_puissance, **{k: v for k, v in d.items() if k != "issues"}, "par_code": par_code,
                         "controles": R.CONTROLES, "issues": issues[:2000], "issues_total": len(issues)})


class ReferentielGeRecalculView(APIView):
    permission_classes = [PeutImporter]

    def post(self, request):
        mois = (request.data.get("mois") or "").strip() or None
        if mois and (len(mois) != 7 or mois[4] != "-"):
            return Response({"detail": "Mois attendu au format AAAA-MM."}, status=400)
        return Response(R.calculer(mois, user=request.user.username))


class ReferentielGeSiteView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, site_id):
        from core.models import Site
        from fuel_tracking.models import FuelGenset, FuelTankMaster

        s = Site.objects.filter(site_id__iexact=site_id).first()
        if s is None:
            return Response({"detail": "Site inconnu de Gestion des sites."}, status=404)
        ges = FuelGenset.objects.filter(site_id__iexact=site_id).select_related("courbe_cph").order_by("-actif", "numero")
        cuves = [{"tank_id": t.tank_id, "capacite_l": None if t.capacity_l is None else float(t.capacity_l),
                  "modele": t.tank_model.tank_model_id if t.tank_model_id else None, "validation": t.validation_status,
                  "fuel_sensor": t.fuel_sensor or None, "fuel_sensor_fiable": t.fuel_sensor_fiable}
                 for t in FuelTankMaster.objects.filter(site_id__iexact=site_id, active=True).select_related("tank_model")]
        issues = [i for i in (R.dernier_calcul() or {}).get("issues") or [] if (i.get("site_id") or "").upper() == s.site_id.upper()]
        return Response({**_site(s), "ge": [_ge(g) for g in ges], "cuves": cuves, "a_corriger": issues})


class ReferentielGeSiteStatutView(APIView):
    permission_classes = [PeutCorrigerReferentiel]

    def post(self, request, site_id):
        from core.models import Site

        s = Site.objects.filter(site_id__iexact=site_id).first()
        if s is None:
            return Response({"detail": "Site inconnu de Gestion des sites."}, status=404)
        if request.data.get("annuler"):
            s.statut_ge_manuel = False
            s.statut_ge_motif = f"correction manuelle annulée par {request.user.username}"
        else:
            st = request.data.get("statut_ge")
            motif = (request.data.get("motif") or "").strip()
            if st not in (R.GE_FIXE, R.SANS_GE, R.GE_MOBILE, None):
                return Response({"detail": "statut_ge attendu : GE_FIXE, SANS_GE, GE_MOBILE ou null."}, status=400)
            if not motif:
                return Response({"detail": "Motif de la correction requis."}, status=400)
            s.statut_ge, s.statut_ge_manuel, s.statut_ge_motif = st, True, motif
            s.statut_ge_source = "Correction manuelle"
        s.statut_ge_maj_le, s.statut_ge_maj_par = timezone.now(), request.user.username
        s.save(update_fields=["statut_ge", "statut_ge_manuel", "statut_ge_motif", "statut_ge_source", "statut_ge_maj_le",
                              "statut_ge_maj_par"])
        return Response(_site(s))


class EtatFuelView(APIView):
    """GET /api/fuel-tracking/etat/ — lot 2 (29/12/2026) : dernier calcul, synchronisations, ce qui bloque l'envoi à la Finance et points
    ouverts du contrôle quotidien. Lecture seule ; nombre de destinataires seulement, jamais leurs adresses."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.services.controle_quotidien import etat

        return Response(etat())


class SourcesFuelView(APIView):
    """GET /api/fuel-tracking/sources/ — lot R6 (addendum PO-1 § 6) : sources et synchronisation du module Fuel, journal des
    imports (lignes rejetées, sites inconnus), mois de closing manquants et couverture ENOC (le closing reste la référence
    tant qu'elle est < 95 %). Lecture seule."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.services.sources_fuel import sources

        return Response(sources())

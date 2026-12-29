"""Clôture carburant (vue Direction de Suivis Consommations) :

  GET  /api/fuel-tracking/cloture/?mois=AAAA-MM              état (gelé ?, envoi, export ERP, droits, destinataires configurés)
  POST /api/fuel-tracking/cloture/envoyer/  {mois, justification}  gel du mois + mail Finance
  POST /api/fuel-tracking/cloture/renvoyer-mail/  {mois}      mail Finance d'un mois déjà gelé, si le premier n'est pas parti
  GET  /api/fuel-tracking/cloture/export-finance/?mois=       Excel envoyé à la Finance (mois gelé)
  GET  /api/fuel-tracking/cloture/export-erp/?mois=           Excel stock valorisé (mois gelé), tracé
"""
from __future__ import annotations

from django.http import HttpResponse
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from fuel_tracking.services import cloture_mois as CL

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _erreur(e: CL.ClotureRefusee):
    return Response({"detail": str(e), **e.extra}, status=e.status)


def _fichier(nom: str, contenu: bytes):
    r = HttpResponse(contenu, content_type=XLSX)
    r["Content-Disposition"] = f'attachment; filename="{nom}"'
    return r


class ClotureEtatView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            return Response(CL.etat(request.query_params.get("mois") or "", request.user))
        except CL.ClotureRefusee as e:
            return _erreur(e)


class ClotureEnvoyerView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def post(self, request):
        try:
            return Response(CL.envoyer(str(request.data.get("mois") or ""), request.user, str(request.data.get("justification") or "")))
        except CL.ClotureRefusee as e:
            return _erreur(e)


class ClotureRenvoyerMailView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def post(self, request):
        try:
            return Response(CL.renvoyer_mail(str(request.data.get("mois") or ""), request.user))
        except CL.ClotureRefusee as e:
            return _erreur(e)


class ClotureExportFinanceView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        """?mois= : export Finance du mois (provisoire tant qu'il n'est pas envoyé). ?debut=&fin= : bilans d'analyse de la période."""
        from datetime import date

        p = request.query_params
        try:
            if p.get("debut") and p.get("fin"):
                d0, d1 = date.fromisoformat(p["debut"][:10]), date.fromisoformat(p["fin"][:10])
                if d1 < d0 or (d1 - d0).days > 400:
                    return Response({"detail": "Période invalide (début ≤ fin, 400 jours au plus)."}, status=400)
                return _fichier(*CL.fichier_periode(d0, d1))
            return _fichier(*CL.fichier_mois(p.get("mois") or ""))
        except ValueError:
            return Response({"detail": "Dates attendues au format AAAA-MM-JJ."}, status=400)
        except CL.ClotureRefusee as e:
            return _erreur(e)


class ClotureExportErpView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            return _fichier(*CL.export_erp(request.query_params.get("mois") or "", request.user))
        except CL.ClotureRefusee as e:
            return _erreur(e)


# ─── Chaîne comptable (addendum v1.2.1) ──────────────────────────────────────────────────────────────────────────────
#   GET  /api/fuel-tracking/chaine-comptable/?mois=AAAA-MM[&lignes=0]   lignes Finance du mois (enregistrées), totaux, contrôles
#   POST /api/fuel-tracking/chaine-comptable/recalculer/  {mois}        calcul provisoire (Fuel Manager, ESCO Carburant, admin)
#   POST /api/fuel-tracking/chaine-comptable/commentaire/ {mois, site_id, texte}   commentaire de régularisation (> 50 L)

class ChaineComptableView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.services import chaine_comptable as CC

        mois = request.query_params.get("mois") or CC.mois_ouvert() or ""
        try:
            CC._am(mois)
            r = CC.resume(mois)
        except CC.ChaineIndisponible as e:
            return Response({"detail": str(e)}, status=400)
        ok, motif = CC.mois_calculable(mois)
        r.update(calculable=ok, motif=motif, gele=CL.mois_gele(mois), premier_mois=CC.premier_mois(),
                 peut_recalculer=CL.peut_envoyer(request.user))
        q = request.query_params.get("lignes")
        if q == "0":
            r.pop("lignes", None)
        elif q == "a_commenter":   # régularisations > 50 L : commentaire obligatoire avant l'envoi
            r["lignes"] = [x for x in r["lignes"] if x.get("commentaire_obligatoire")]
        elif q == "sites":         # détail par site : départ, mouvements avec leur n° ENOC (P1-12, P1-13), page par page
            r.update(self._sites(r["lignes"], request.query_params))
        elif q == "periode_ouverte":   # § 3.4 : sites en période ouverte, avec l'estimation pour information
            r["lignes"] = [x for x in r["lignes"] if (x.get("certification") or {}).get("statut") == "PERIODE_OUVERTE"]
        return Response(r)


    FILTRES = {
        # A8 : au moins un mouvement retenu dans le mois, ou une régularisation du mois précédent
        "mouvements": lambda x: _avec_mouvement(x),
        "hors_ge": lambda x: bool(x.get("hors_ge")),
        "depart": lambda x: abs((x.get("demarrage") or {}).get("ecart_chaines_l") or 0) > 0.5,
        "alertes": lambda x: bool(x.get("alertes")),
        "non_confirmees": lambda x: bool(x.get("livraison_non_confirmee")),
        "non_calculables": lambda x: x.get("conso_declaree_l") is None,
    }

    @classmethod
    def _sites(cls, lignes, p) -> dict:
        txt, f = (p.get("q") or "").strip().lower(), cls.FILTRES.get(p.get("filtre") or "")
        sel = [x for x in lignes if (f is None or f(x)) and (not txt or txt in x["site_id"].lower() or txt in (x.get("site_name") or "").lower())]
        if p.get("filtre") == "depart":
            sel.sort(key=lambda x: -abs(x["demarrage"]["ecart_chaines_l"] or 0))
        page, limite = _page(p, 25)
        return {"lignes": sel[(page - 1) * limite:page * limite], "total": len(sel), "page": page, "limite": limite,
                "filtres": {k: sum(1 for x in lignes if g(x)) for k, g in cls.FILTRES.items()}}


def _avec_mouvement(x: dict) -> bool:
    from fuel_tracking.services.chaine_comptable import mouvements_du_mois

    return bool(mouvements_du_mois(x)) or any(str(m["statut"]).startswith("régularisée") for m in x.get("mouvements") or [])


class ChaineComptableRecalculerView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def post(self, request):
        from fuel_tracking.services import chaine_comptable as CC

        if not CL.peut_envoyer(request.user):
            return Response({"detail": "Réservé au Fuel Manager, au rôle ESCO Carburant et aux administrateurs."}, status=403)
        try:
            with CC.seul_sur_la_chaine():
                r = CC.calculer_mois(str(request.data.get("mois") or ""), persister=True)
        except CC.ChaineIndisponible as e:
            return Response({"detail": str(e)}, status=409)
        r.pop("lignes", None)
        return Response(r)


class ChaineComptableCommentaireView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def post(self, request):
        from fuel_tracking.services import chaine_comptable as CC

        if not CL.peut_envoyer(request.user):
            return Response({"detail": "Réservé au Fuel Manager, au rôle ESCO Carburant et aux administrateurs."}, status=403)
        texte = str(request.data.get("texte") or "").strip()
        if not texte:
            return Response({"detail": "Commentaire vide."}, status=400)
        try:
            CC.commenter(str(request.data.get("mois") or ""), str(request.data.get("site_id") or ""), texte)
        except CC.ChaineIndisponible as e:
            return Response({"detail": str(e)}, status=409)
        return Response({"ok": True})


#   GET  /api/fuel-tracking/bilans-terrain/?mois=AAAA-MM[&site=][&statut=]   bilans terrain qui touchent le mois + compteur unique
#   POST /api/fuel-tracking/bilans-terrain/<id>/decision/ {action, motif}     CERTIFIER_RESERVE | REFUSER | CONTESTER | ANNULER

class BilansTerrainView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.services import certification_terrain as CT
        from fuel_tracking.services import chaine_comptable as CC

        mois = request.query_params.get("mois") or CC.mois_ouvert() or ""
        try:
            qs = CT.bilans_du_mois(mois, request.query_params.get("site") or None)
        except CC.ChaineIndisponible as e:
            return Response({"detail": str(e)}, status=400)
        st = request.query_params.get("statut")
        lignes = [CT.ligne(b, request.user) for b in qs]
        if st:
            lignes = [x for x in lignes if x["statut"] in st.split(",")]
        try:
            limite = max(1, min(int(request.query_params.get("limite") or 200), 1000))
        except ValueError:
            limite = 200
        return Response({"mois": mois, "compteurs": CT.compteurs(mois), "peut_valider": CT.peut_valider(request.user),
                         "libelles": CT.LIBELLES, "total": len(lignes), "bilans": lignes[:limite]})


class BilanTerrainDecisionView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def post(self, request, pk: int):
        from fuel_tracking.services import certification_terrain as CT

        try:
            return Response(CT.decider(pk, str(request.data.get("action") or ""), str(request.data.get("motif") or ""), request.user,
                                       nature=str(request.data.get("nature") or ""), litres=request.data.get("litres")))
        except CT.DecisionRefusee as e:
            return Response({"detail": str(e)}, status=e.status)


#   GET /api/fuel-tracking/chaine-comptable/periode/?debut=&fin=[&site=][&page=][&limite=]   toute période (§ 5, S6)
#   GET /api/fuel-tracking/chaine-comptable/relances/?mois=&etape=j-3|j+5|45j[&fichier=xlsx][&etat=1]  relances (§ 3.4) et leur état d'envoi
#   GET /api/fuel-tracking/chaine-comptable/journal/?mois=                                     journal estimation − relevé (§ 6)

class ChainesPeriodeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from datetime import date

        from fuel_tracking.services import periode_chaines as PC

        p = request.query_params
        try:
            d1, d2 = date.fromisoformat(str(p.get("debut"))[:10]), date.fromisoformat(str(p.get("fin"))[:10])
            page = max(1, int(p.get("page") or 1))
            limite = max(1, min(int(p.get("limite") or 50), 200))
        except (TypeError, ValueError):
            return Response({"detail": "Période obligatoire : debut et fin (AAAA-MM-JJ)."}, status=400)
        if d2 < d1 or (d2 - d1).days > 400:
            return Response({"detail": "Période invalide (début ≤ fin, 400 jours au plus)."}, status=400)
        site = (p.get("site") or "").strip().upper()
        try:
            return Response(PC.periode(d1, d2, {site} if site else None, page, limite))
        except Exception as e:  # noqa: BLE001 — ENOC / Snowflake injoignables : message clair, jamais de chiffre inventé
            import logging

            logging.getLogger(__name__).exception("Chaînes sur la période %s → %s impossibles", d1, d2)
            return Response({"detail": f"Calcul de la période impossible : {e.__class__.__name__}."}, status=503)


class RelancesPeriodesOuvertesView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.services import chaine_comptable as CC
        from fuel_tracking.services import relances_periodes_ouvertes as R

        mois = request.query_params.get("mois") or CC.mois_ouvert() or ""
        etape = (request.query_params.get("etape") or "j-3").lower().replace(" ", "+")
        if etape not in R.COLONNES:
            return Response({"detail": "etape : j-3, j+5 ou 45j."}, status=400)
        if request.query_params.get("etat"):       # parties ou non, sans recalculer les listes
            return Response(R.etat_relances(mois))
        try:
            if etape == "j-3":
                lignes = R.liste_j_moins_3(mois)
            elif etape == "j+5":
                lignes = R.liste_residuelle(mois)
            else:
                lignes = R.lignes_45j(R.periodes_ouvertes_45j(seulement_nouvelles=False))
        except CC.ChaineIndisponible as e:
            return Response({"detail": str(e)}, status=400)
        if "xlsx" in (request.query_params.get("fichier"), request.query_params.get("format")):
            r = HttpResponse(R.excel(etape, mois, lignes), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            r["Content-Disposition"] = f'attachment; filename="enertrack_relance_{etape.replace("+", "plus").replace("-", "moins")}_{mois}.xlsx"'
            return r
        jm3, j, jp5 = R.bornes(mois) if mois else (None, None, None)
        return Response({"mois": mois, "etape": etape, "titre": R.TITRES[etape], "sites": len(lignes), "lignes": lignes,
                         "dates": {"j_moins_3": jm3, "j": j, "j_plus_5": jp5}, "destinataires": len(R.destinataires())})


class JournalEstimationsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.services import chaine_comptable as CC

        return Response(CC.journal_estimations(request.query_params.get("mois") or None))


#   GET /api/fuel-tracking/chaine-comptable/controle-enoc/?mois=[&type=&region=&technicien=&q=&page=&limite=][&fichier=xlsx]  (P1-9)
#   GET /api/fuel-tracking/chaine-comptable/declarations/?mois=       vols, vidanges et écarts de stock de la clôture (P1-8)
#   GET /api/fuel-tracking/chaine-comptable/calcul-test/[?page=&limite=&tri=]   novembre clôturé / « Calcul EnerTrack (test) » (P1-1)

def _page(p, defaut=50, maxi=200) -> tuple[int, int]:
    try:
        return max(1, int(p.get("page") or 1)), max(1, min(int(p.get("limite") or defaut), maxi))
    except (TypeError, ValueError):
        return 1, defaut


class ControleEnocView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.services import chaine_comptable as CC
        from fuel_tracking.services import controle_enoc as K

        p = request.query_params
        mois = p.get("mois") or CC.mois_ouvert() or ""
        typ = p.get("type") or ""
        if typ and typ not in K.TYPES:
            return Response({"detail": "Type d'anomalie inconnu."}, status=400)
        page, limite = _page(p)
        xlsx = p.get("fichier") == "xlsx"
        try:
            r = K.liste(mois, typ, p.get("region") or "", p.get("technicien") or "", p.get("q") or "", 1 if xlsx else page, 0 if xlsx else limite)
        except CC.ChaineIndisponible as e:
            return Response({"detail": str(e)}, status=400)
        return _fichier(f"controle_enoc_{mois}.xlsx", K.excel(r)) if xlsx else Response(r)


class DeclarationsClotureView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.services import chaine_comptable as CC
        from fuel_tracking.services import declarations_cloture as DC

        try:
            return Response(DC.liste(request.query_params.get("mois") or CC.mois_demarrage() or "", request.user))
        except CC.ChaineIndisponible as e:
            return Response({"detail": str(e)}, status=400)


class CalculTestView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from fuel_tracking.services import declarations_cloture as DC

        return Response(DC.calcul_test(*_page(request.query_params), tri=request.query_params.get("tri") or "ecart"))


#   POST /api/fuel-tracking/chaine-comptable/comparaison/  (multipart : mois, fichier[, format=xlsx])  clôture en double (§ 13)

class ComparaisonClotureView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        from fuel_tracking.services import comparaison_cloture as CMP

        if not CL.peut_envoyer(request.user):
            return Response({"detail": "Réservé au Fuel Manager, au rôle ESCO Carburant et aux administrateurs."}, status=403)
        f = request.FILES.get("fichier")
        mois = str(request.data.get("mois") or "")
        if f is None or not mois:
            return Response({"detail": "Fichier de clôture et mois obligatoires."}, status=400)
        if f.size > 60 * 1024 * 1024:
            return Response({"detail": "Fichier trop volumineux (60 Mo au plus)."}, status=400)
        try:
            r = CMP.comparer(mois, f.read(), f.name)
        except CMP.FichierNonReconnu as e:
            return Response({"detail": str(e)}, status=400)
        if str(request.data.get("format") or request.query_params.get("format") or "") == "xlsx":
            resp = HttpResponse(CMP.excel(r), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            resp["Content-Disposition"] = f'attachment; filename="comparaison_cloture_{mois}.xlsx"'
            return resp
        r["lignes"] = [y for y in r["lignes"] if y["resultat"] != CMP.CONCORDANT][:200]
        return Response(r)

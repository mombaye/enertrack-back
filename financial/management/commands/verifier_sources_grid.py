"""Rubrique GRID par rubrique : la mesure affichée vient-elle bien de Snowflake ? LECTURE SEULE.

    python manage.py verifier_sources_grid                       # dernier mois terminé
    python manage.py verifier_sources_grid --mois 2026-11 --factures 300 --sites 40
    python manage.py verifier_sources_grid --sans-snowflake      # base seulement
    python manage.py verifier_sources_grid --liste > sites_sans_mesure.csv    # pour Excel : sites sans mesure Grid (un motif par
                                                                              # site) et sites solaires à 0 kWh malgré un équipement

OK / KO, et INFO pour ce qui est à savoir. Un mois sans aucune donnée est dit tel quel, jamais compté comme juste.
Code de sortie 1 s'il reste un KO.
"""
from __future__ import annotations

import csv
import io
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import F, Max, Q
from django.utils import timezone

TOLERANCE = Decimal("0.005")       # écart relatif admis entre la valeur gardée et la relecture
RETARD_MAX_J = 3
TAILLE_LOT = 500


def _egal(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    a, b = Decimal(str(a)), Decimal(str(b))
    return abs(a - b) <= max(abs(b) * TOLERANCE, Decimal("0.01"))


class Command(BaseCommand):
    help = "Vérifie que chaque rubrique GRID affiche les mesures de Snowflake (lecture seule)."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default=None, help="AAAA-MM ; par défaut le dernier mois terminé")
        parser.add_argument("--sites", type=int, default=40, help="sites relus dans le détail et la fiche 360")
        parser.add_argument("--factures", type=int, default=300, help="factures certifiées relues sur Snowflake")
        parser.add_argument("--sans-snowflake", action="store_true")
        parser.add_argument("--liste", action="store_true", help="n'écrit que la liste des sites à contrôler (Grid et solaire), en CSV")

    def _l(self, etat, texte):
        self.n[etat] += 1
        self.stdout.write((self.style.ERROR if etat == "KO" else str)(f"  {etat:5} {texte}"))

    def handle(self, *args, **o):
        self.n = Counter()
        if o["mois"]:
            try:
                d = date.fromisoformat(f"{o['mois']}-01")
            except ValueError:
                raise CommandError("--mois attend AAAA-MM")
        else:
            d = (timezone.localdate().replace(day=1) - timedelta(days=1)).replace(day=1)
        self.an, self.mois, self.per = d.year, d.month, f"{d:%Y-%m}"
        self.o = o
        if o["liste"]:
            return self._liste()
        for titre, f in (("Connexion", self._connexion), (f"Conso & estimation · {self.per}", self._conso),
                         (f"Sites Aktivco avec redevance Grid sans mesure · {self.per}", self._sans_mesure), (f"Solaire · {self.per}", self._solaire),
                         (f"Évaluation financière, détail d'un site · {self.per}", self._detail),
                         (f"Fiche site 360 · {self.per}", self._fiche), ("Factures & certification", self._certification),
                         ("Estimation", self._estimation), ("Sources & synchronisation", self._sources)):
            self.stdout.write(self.style.MIGRATE_HEADING(f"\n{titre}"))
            try:
                f()
            except Exception as e:      # un bloc en erreur n'arrête pas les autres
                self._l("KO", f"contrôle impossible : {type(e).__name__}")
        self.stdout.write(f"\nBilan : {self.n['OK']} OK · {self.n['KO']} KO · {self.n['INFO']} INFO")
        if self.n["KO"]:
            raise SystemExit(1)

    def _connexion(self):
        restes = [k for k in dir(settings) if k.startswith("EFMS_SQL")]
        self._l("KO" if restes else "OK", f"réglages eFMS encore présents : {', '.join(restes)}" if restes else "aucune connexion eFMS dans l'application")
        if self.o["sans_snowflake"]:
            return self._l("INFO", "Snowflake non lu (--sans-snowflake)")
        from certification.services.snowflake_service import SnowflakeService

        sf = SnowflakeService()
        try:
            conn = sf._connect()
        except Exception as e:
            return self._l("KO", f"Snowflake injoignable ({type(e).__name__})")
        try:
            cur = conn.cursor()
            auj = timezone.localdate()
            for table, quoi in (("GRID_REPORT", "conso Grid et réseau"), ("AC_METER", "compteur AC")):
                cur.execute(f"SELECT MAX(DATE) FROM {sf.database}.{sf.schema}.{table} WHERE DATE <= %s", (auj,))
                v = (cur.fetchone() or [None])[0]
                jour = date.fromisoformat(str(v)[:10]) if v else None
                self._l("OK" if jour and (auj - jour).days <= RETARD_MAX_J else "KO",
                        f"{table} ({quoi}) : dernier jour {jour:%d/%m/%Y}" if jour else f"{table} ({quoi}) : vide")
        finally:
            conn.close()

    def _mesures(self):
        from financial.models import FinancialConsoMonthly as FC
        return FC.objects.filter(year=self.an, month=self.mois)

    def _conso(self):
        from core.models import Site
        from core.sync_freshness import A_JOUR, sync_freshness

        s = next(x for x in sync_freshness()["sources"] if x["cle"] == "financial_conso")
        self._l("OK" if s["etat"] == A_JOUR else "KO", "synchronisation Snowflake " + (
            "jamais réussie" if s["age_minutes"] is None else f"réussie il y a {s['age_minutes']} min"))
        q = self._mesures()
        conso = Q(fms_grid_kwh__isnull=False) | Q(fms_acm_kwh__isnull=False)
        nb = q.filter(conso).count()
        self._l("OK" if nb else "KO", f"{nb} sites mesurés : Grid {q.filter(fms_grid_kwh__isnull=False).count()}, "
                f"ACM {q.filter(fms_acm_kwh__isnull=False).count()}, solaire {q.filter(solar_kwh__isnull=False).count()}, "
                f"réseau {q.filter(grid_dispo_h_jour__isnull=False).count()}")
        attendus = Site.objects.filter(invoice_payment__iexact="Aktivco", grid_fee=True)
        hors = Site.objects.exclude(pk__in=attendus.values("pk")).exclude(pk__in=q.values("site_id")).count()
        self._l("INFO", f"{hors} autres sites (payeur différent ou sans redevance Grid) : non lus par la synchronisation, leur fiche affiche « n.d. »")

    # ── Sites sans mesure : le motif de chacun ───────────────────────────────────────────────────────────────────────────────
    def _jours_snowflake(self, sites):
        """{site: (jours, jours avec énergie lue, jours > 0,1 kWh, jours où la présence du compteur est inconnue)}, ou None si non lu."""
        if self.o["sans_snowflake"] or not sites:
            return None
        from certification.services.snowflake_service import SnowflakeService

        fin = (date(self.an, self.mois, 28) + timedelta(days=4)).replace(day=1)
        lus = {}
        try:
            sf = SnowflakeService()
            conn = sf._connect()
            try:
                cur = conn.cursor()
                for i in range(0, len(sites), TAILLE_LOT):
                    lot = sites[i:i + TAILLE_LOT]
                    cur.execute(f"""SELECT SITE_ID, COUNT(*), COUNT(GRID_ENERGY_CONSO_PER_DAY), COUNT_IF(GRID_ENERGY_CONSO_PER_DAY > 0.1),
                                           COUNT_IF(METERING_AC_UNAVAILABILITY_H IS NULL)
                                    FROM {sf.database}.{sf.schema}.GRID_REPORT
                                    WHERE SITE_ID IN ({",".join(["%s"] * len(lot))}) AND DATE >= %s AND DATE < %s
                                    GROUP BY SITE_ID""", (*lot, date(self.an, self.mois, 1), fin))
                    lus.update({r[0]: tuple(int(x or 0) for x in r[1:5]) for r in cur.fetchall()})
            finally:
                conn.close()
        except Exception as e:      # la liste reste utile sans ce détail
            self.stderr.write(f"Détail des jours non lu sur Snowflake ({type(e).__name__}).")
            return None
        return lus

    @staticmethod
    def _motif(site, m, jours):
        """Motif d'un site sans mesure Grid ni ACM. `jours` : détail Snowflake du site, None s'il n'a pas été lu."""
        from financial.views import etat_reseau

        if etat_reseau(m or {}, site["raccordement_grid"])["grid_etat"] == "HORS_RESEAU":
            return "Déclaré hors réseau : mesure non attendue, redevance Grid à vérifier"
        if m is None or m["grid_jours_mesures"] is None:
            return "Aucun relevé du réseau sur Snowflake : raccordement à la supervision à vérifier"
        if m["grid_jours_mesures"] == 0:
            return "Compteur muet tout le mois : compteur ou communication à contrôler"
        if m["grid_dispo_h_jour"] is None:
            return "Moins de 3 jours relevés dans le mois"
        if jours and jours[2]:
            return "Réseau relevé, moins de 3 jours avec une consommation"
        if m["grid_dispo_h_jour"] < 1:
            if jours is None:
                return "Réseau à moins de 1 h par jour (détail des jours non lu sur Snowflake)"
            if jours[3] >= jours[0]:
                return "Réseau à 0 h, sans preuve que le compteur marchait"
            return "Réseau coupé (moins de 1 h par jour), compteur en marche"
        if jours is None:
            return "Réseau présent, aucune consommation lue : compteur à contrôler"
        if not jours[1]:
            return "Réseau présent, énergie jamais transmise : compteur à contrôler"
        return "Réseau présent, énergie comptée à 0 kWh : compteur à contrôler"

    def _sites_sans_mesure(self):
        from core.models import Site

        conso = Q(fms_grid_kwh__isnull=False) | Q(fms_acm_kwh__isnull=False)
        sites = list(Site.objects.filter(invoice_payment__iexact="Aktivco", grid_fee=True).exclude(
            pk__in=self._mesures().filter(conso).values("site_id")).order_by("site_id").values("pk", "site_id", "name", "zone", "raccordement_grid"))
        pks = [s["pk"] for s in sites]
        par = {m["site_id"]: m for m in self._mesures().filter(site_id__in=pks).values(
            "site_id", "grid_jours_mesures", "grid_dispo_h_jour", "grid_coupures", "acm_reculs")}
        dernier = self._dernier_mois(conso, pks)
        jours = self._jours_snowflake([s["site_id"] for s in sites])
        for s in sites:
            m, j = par.get(s["pk"]), None if jours is None else jours.get(s["site_id"], (0, 0, 0, 0))
            s.update(motif=self._motif(s, m, j), mesure=m or {}, jours=j, dernier=dernier.get(s["pk"]))
        return sites

    @staticmethod
    def _dernier_mois(condition, pks):
        """{site: « AAAA-MM »} du dernier mois qui remplit la condition."""
        from financial.models import FinancialConsoMonthly as FC

        n = FC.objects.filter(condition, site_id__in=pks).annotate(n=F("year") * 12 + F("month") - 1).order_by().values_list("site_id").annotate(Max("n"))
        return {pk: f"{x // 12}-{x % 12 + 1:02d}" for pk, x in n}

    def _solaire_a_zero(self):
        """Sites à 0 kWh, supervision en marche, dont la typologie du mois prévoit un équipement solaire."""
        from financial.models import FinancialEvaluation
        from financial.services.conso_service import solaire_mesure
        from financial.views import _compute_solar_target

        typo = dict(FinancialEvaluation.objects.filter(year=self.an, month=self.mois).values_list("site_id", "typology"))
        sites = [{**x, "typologie": typo.get(x["site_id"])} for x in self._mesures().filter(solar_kwh=0).order_by("site__site_id").values(
                     "site_id", "site__site_id", "site__name", "site__zone", "site__raccordement_grid", "unavail_hours")
                 if solaire_mesure(0, x["unavail_hours"])[0] is not None and _compute_solar_target(typo.get(x["site_id"]), None, 30) is not None]
        dernier = self._dernier_mois(Q(solar_kwh__gt=0), [x["site_id"] for x in sites])
        for x in sites:
            x["dernier"] = dernier.get(x["site_id"])
        return sites

    def _sans_mesure(self):
        sites = self._sites_sans_mesure()
        if not sites:
            return self._l("OK", "tous les sites attendus ont une mesure")
        par = defaultdict(list)
        for s in sites:
            par[s["motif"]].append(s["site_id"])
        self._l("INFO", f"{len(sites)} sites, dont {sum(s['dernier'] is None for s in sites)} jamais mesurés depuis que la synchronisation existe")
        for motif, ids in sorted(par.items(), key=lambda x: (-len(x[1]), x[0])):
            self.stdout.write(f"        {len(ids):4}  {motif} ({', '.join(ids[:5])}{'…' if len(ids) > 5 else ''})")
        self.stdout.write("        Liste complète pour Excel : ajouter --liste > sites_sans_mesure.csv")

    def _liste(self):
        out = io.StringIO()
        w = csv.writer(out, delimiter=";", lineterminator="\n")
        w.writerow(["Site", "Nom", "Zone", "Mois", "Sujet", "Motif", "Raccordement", "Jours relevés", "Réseau (h/jour)", "Coupures",
                    "Jours avec consommation", "Index ACM revenu en arrière", "Typologie", "Supervision solaire absente (h)", "Dernier mois avec une valeur"])
        v = lambda x: "n.d." if x is None else str(x).replace(".", ",")  # noqa: E731
        for s in self._sites_sans_mesure():
            m, j = s["mesure"], s["jours"]
            w.writerow([s["site_id"], s["name"], s["zone"], self.per, "Grid", s["motif"], s["raccordement_grid"] or "n.d.", v(m.get("grid_jours_mesures")),
                        v(m.get("grid_dispo_h_jour")), v(m.get("grid_coupures")), v(None if j is None else j[2]),
                        f"{m['acm_reculs']} fois" if m.get("acm_reculs") else "", "", "", s["dernier"] or "jamais"])
        for x in self._solaire_a_zero():
            absence = x["unavail_hours"]
            w.writerow([x["site__site_id"], x["site__name"], x["site__zone"], self.per, "Solaire",
                        "Production à 0 kWh malgré un équipement solaire dans la typologie : production ou typologie à vérifier",
                        x["site__raccordement_grid"] or "n.d.", "", "", "", "", "", x["typologie"], v(None if absence is None else round(absence)),
                        x["dernier"] or "jamais"])
        self.stdout.write("\ufeff" + out.getvalue(), ending="")

    def _solaire(self):
        from financial.services.conso_service import solaire_mesure

        lignes = list(self._mesures().filter(solar_kwh__isnull=False).values_list("solar_kwh", "unavail_hours"))
        if not lignes:
            return self._l("INFO", "aucune valeur solaire ce mois")
        lus = [solaire_mesure(k, h)[0] for k, h in lignes]
        nd, zero = sum(x is None for x in lus), sum(x == 0 for x in lus if x is not None)
        equipes = [x["site__site_id"] for x in self._solaire_a_zero()]
        self._l("OK", f"{len(lignes) - nd - zero} sites produisent, {nd} affichés « n.d. » (supervision absente 25 jours ou plus), "
                f"{zero} à 0 kWh avec une supervision")
        if equipes:
            self._l("INFO", f"{len(equipes)} de ces sites à 0 kWh ont un équipement solaire dans leur typologie : production à contrôler "
                    f"({', '.join(equipes[:8])}{'…' if len(equipes) > 8 else ''})")

    def _echantillon(self):
        """Sites mesurés répartis sur toute la liste, pas seulement les premiers."""
        ids = list(self._mesures().filter(fms_grid_kwh__isnull=False).order_by("site__site_id").values_list("site__site_id", flat=True))
        return ids[::max(1, len(ids) // max(1, self.o["sites"]))][:self.o["sites"]]

    def _comparer(self, lire):
        ids = self._echantillon()
        if not ids:
            return self._l("INFO", "aucun site mesuré ce mois : rien à comparer")
        base = {x["site__site_id"]: x for x in self._mesures().filter(site__site_id__in=ids).values(
            "site__site_id", "fms_grid_kwh", "grid_dispo_h_jour")}
        faux = []
        for sid in ids:
            grid, dispo = lire(sid)
            if not (_egal(grid, base[sid]["fms_grid_kwh"]) and _egal(dispo, base[sid]["grid_dispo_h_jour"])):
                faux.append(sid)
        self._l("KO" if faux else "OK", f"{len(ids) - len(faux)} sites sur {len(ids)} affichent la mesure et le réseau de Snowflake"
                + (f" ; différents : {', '.join(faux[:8])}" if faux else ""))

    def _detail(self):
        from financial.views import SiteMargeDetailView

        def lire(sid):
            r = SiteMargeDetailView().get(SimpleNamespace(query_params={"year": self.an, "month": self.mois}), sid).data
            x = next((x for x in r["conso_comparison"]["rows"] if x["month"] == self.mois), {})
            return x.get("conso_fms"), x.get("grid_dispo_h_jour")
        self._comparer(lire)

    def _fiche(self):
        from esco.services.ecrans import historique_site

        suivant = (date(self.an, self.mois, 28) + timedelta(days=4)).replace(day=1)

        def lire(sid):
            x = next((x for x in historique_site(sid, aujourd_hui=suivant)["lignes"] if x["periode"] == self.per), {})
            return x.get("efms_kwh"), x.get("grid_dispo_h_jour")
        self._comparer(lire)

    def _certification(self):
        from certification.models import CertificationBatch as B, CertificationResult as R

        b = B.objects.filter(status=B.Status.DONE).order_by("-finished_at").first()
        if b is None:
            return self._l("INFO", "aucune campagne terminée")
        q = R.objects.filter(cert_batch=b)
        total, mesures = q.count(), q.filter(fms_available=True).count()
        self._l("OK" if mesures else "KO", f"campagne {b.echeance_label} : {mesures} factures sur {total} avec une mesure "
                f"(Grid {mesures - q.filter(acm_available=True).count()}, ACM {q.filter(acm_available=True).count()})")
        if self.o["sans_snowflake"]:
            return
        from certification.services.snowflake_efms import SnowflakeEfmsService

        lignes = list(q.filter(fms_available=True, conso_fms_periode__isnull=False, site__isnull=False, invoice__date_debut_periode__isnull=False,
                               invoice__date_fin_periode__isnull=False).order_by("id")
                      .values_list("site__site_id", "invoice__date_debut_periode", "invoice__date_fin_periode", "conso_fms_periode", "acm_available"))
        lignes = lignes[::max(1, len(lignes) // max(1, self.o["factures"]))][:self.o["factures"]]
        if not lignes:
            return self._l("INFO", "aucune mesure de période à relire")
        svc = SnowflakeEfmsService()
        acm, grid = svc.prefetch_pairs([([s], d1, d2) for s, d1, d2, *_ in lignes])
        egales = 0
        for s, d1, d2, garde, par_acm in lignes:
            relu = ((acm if par_acm else grid).get(svc._cache_entry_key(s, d1, d2)) or {}).get("periode")
            egales += relu is not None and _egal(garde, relu)
        self._l("OK" if egales >= len(lignes) * 0.95 else "INFO", f"{egales} mesures sur {len(lignes)} relues sur Snowflake sont identiques"
                + ("" if egales == len(lignes) else " ; les autres ont changé sur Snowflake depuis la campagne"))

    def _estimation(self):
        from estimation.models import EstimationBatch as B

        b = B.objects.filter(status=B.Status.DONE).order_by("-year", "-month", "-finished_at").first()
        if b is None:
            return self._l("INFO", "aucune estimation terminée")
        self._l("KO" if b.fms_erreur else "OK", f"{b.year}-{b.month:02d} : {b.count_grid} sites estimés par le Grid et {b.count_acm} par l'ACM, "
                f"sur {b.total}" + (" ; lecture Snowflake en échec pendant ce lot" if b.fms_erreur else ""))

    def _sources(self):
        from esco.services.fraicheur import sources_import

        l = next(x for x in sources_import() if x["cle"] == "efms")
        self._l("INFO" if l["derniere_date"] is None else "OK", f"{l['libelle']} : " + (
            "aucune campagne terminée avec une mesure" if l["derniere_date"] is None else
            f"{timezone.localtime(l['derniere_date']):%d/%m/%Y}, {'à jour' if l['etat'] == 'A_JOUR' else 'en retard'}"))

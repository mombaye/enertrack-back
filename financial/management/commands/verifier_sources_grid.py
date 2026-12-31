"""Rubrique GRID par rubrique : la mesure affichée vient-elle bien de Snowflake ? LECTURE SEULE.

    python manage.py verifier_sources_grid                       # dernier mois terminé
    python manage.py verifier_sources_grid --mois 2026-11 --factures 300 --sites 40
    python manage.py verifier_sources_grid --sans-snowflake      # base seulement

OK / KO, et INFO pour ce qui est à savoir. Un mois sans aucune donnée est dit tel quel, jamais compté comme juste.
Code de sortie 1 s'il reste un KO.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

TOLERANCE = Decimal("0.005")       # écart relatif admis entre la valeur gardée et la relecture
RETARD_MAX_J = 3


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
        for titre, f in (("Connexion", self._connexion), (f"Conso & estimation · {self.per}", self._conso),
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
        sans = sorted(attendus.exclude(pk__in=q.filter(conso).values("site_id")).values_list("site_id", flat=True))
        self._l("INFO", f"{len(sans)} sites Aktivco avec redevance Grid sans mesure" + (f" ({', '.join(sans[:8])}{'…' if len(sans) > 8 else ''})" if sans else ""))
        hors = Site.objects.exclude(pk__in=attendus.values("pk")).exclude(pk__in=q.values("site_id")).count()
        self._l("INFO", f"{hors} autres sites (payeur différent ou sans redevance Grid) : non lus par la synchronisation, leur fiche affiche « n.d. »")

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

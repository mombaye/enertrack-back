"""python manage.py audit_donnees_grid [--mois 2026-11] [--fichier closing.xlsb] [--snowflake] [--enoc] [--csv /tmp/manques_grid.csv]

Données manquantes de la partie GRID et sources capables de les combler. LECTURE SEULE : rien n'est écrit en base,
Snowflake n'est lu que dans information_schema, ENOC (MongoDB) que par find.

  A. couverture en base, sur les sites attendus (facture à la charge d'Aktivco et redevance grid) ;
  B. dernier fichier de closing (onglet « Akt Inv. Senegal ») : ce qu'il apporterait, champ par champ ;
  C. --snowflake : tables électricité disponibles (coupures, compteurs, solaire, batteries, disponibilité) ;
  D. --enoc : champs du référentiel sites réellement remplis et collections de maintenance.
"""
import csv
import re
from datetime import date
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

AKT = "akt inv. senegal"
# libellé → en-tête de l'onglet (normalisé)
COL_AKT = {
    "typologie": "typologie facturée", "configuration": "configuration", "load": "puissance facturée",
    "pv_kwc": "installed pv power-->", "cible_grid": "reference monthly grid targets",
    "cible_solaire": "reference monthly pv prodution targets", "redevance_grid": "grid", "redevance_om": "o&m",
    "redevance_fuel": "fuel", "redevance_infra": "infra", "services": "services additionnels",
}
MOTIF_SF = re.compile(r"GRID|OUTAGE|COUP|AC_METER|SOLAR|PV_|BATT|AVAILAB|UPTIME|RECTIF|COS|INVOICE|TARGET|METER|SITE_ESCO", re.I)
CHAMPS_ENOC = {   # champ du référentiel ENOC → ce qu'il comblerait
    "typologie_facturee": "typologie facturée", "typologie_reelle": "typologie réelle", "new_load": "load",
    "indoor_outdoor_after_passive": "configuration", "puissance_nominale_solaire_wc": "puissance solaire installée",
    "date_installation_pv": "date de solarisation", "ongrid_offgrid": "raccordement",
    "capacite_totale_batterie_ah": "batteries", "fabricant_batteries": "marque des batteries",
    "date_installation_batterie": "date des batteries", "type_rms": "supervision (RMS)",
}


def _norm(v):
    return " ".join(str(v if v is not None else "").split()).lower()


def _nombre(v):
    if isinstance(v, bool) or v in (None, ""):
        return None
    try:
        return float(str(v).replace(" ", "").replace(",", "."))
    except ValueError:
        return None


def _rempli(v):
    return v is not None and str(v).strip().lower() not in ("", "nan", "none", "n/a", "-", "nd", "n.d.")


def lire_akt(rows) -> dict:
    """Onglet « Akt Inv. Senegal » → {site: {champ: valeur}} ; colonne absente = champ absent (jamais 0)."""
    rows = [list(r or []) for r in rows]
    hi = next((i for i, r in enumerate(rows[:30]) if any(_norm(c) == "site id" for c in r)), None)
    if hi is None:
        return {}
    h = [_norm(c) for c in rows[hi]]
    k = h.index("site id")
    cols = {nom: h.index(t) for nom, t in COL_AKT.items() if t in h}
    out = {}
    for r in rows[hi + 1:]:
        sid = r[k] if k < len(r) else None
        if not isinstance(sid, str) or "_" not in sid:
            continue
        vals = {}
        for nom, j in cols.items():
            v = r[j] if j < len(r) else None
            vals[nom] = (str(v).strip() if _rempli(v) else None) if nom in ("typologie", "configuration") else _nombre(v)
        out[sid.strip().upper()] = vals
    return out


class Command(BaseCommand):
    help = "Audit lecture seule : données manquantes de la partie GRID et sources pour les combler"

    def add_arguments(self, parser):
        parser.add_argument("--mois", default=None, help="AAAA-MM (défaut : mois précédent)")
        parser.add_argument("--fichier", default=None, help="Closing à lire au lieu du dernier archivé")
        parser.add_argument("--snowflake", action="store_true")
        parser.add_argument("--enoc", action="store_true")
        parser.add_argument("--csv", default=None, help="Liste des manques par site")

    def w(self, s=""):
        self.stdout.write(s)

    def handle(self, *a, **o):
        auj = date.today()
        an, mois = (auj.year, auj.month - 1) if auj.month > 1 else (auj.year - 1, 12)
        if o["mois"]:
            m = re.fullmatch(r"(\d{4})-(0[1-9]|1[0-2])", o["mois"])
            if not m:
                raise CommandError("--mois attend AAAA-MM")
            an, mois = int(m[1]), int(m[2])
        manques = self.couverture(an, mois)
        self.closing(o["fichier"], manques)
        if o["snowflake"]:
            self.snowflake()
        if o["enoc"]:
            self.enoc()
        if o["csv"]:
            with open(o["csv"], "w", newline="", encoding="utf-8-sig") as f:
                e = csv.writer(f, delimiter=";")
                e.writerow(["Site", "Donnée manquante"])
                e.writerows((s, lib) for lib, sites in manques.items() for s in sorted(sites))
            self.w(f"\nListe par site : {o['csv']}")

    # ── A ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def couverture(self, an, mois) -> dict:
        from billing.models import MonthlySynthesis
        from bo_analysis.models import BOAnalysis, BOMarginSnapshot
        from core.models import Site
        from estimation.models import EstimationResult
        from financial.models import FinancialConsoMonthly as FC, FinancialEvaluation as FE, SiteMonthlyLoad

        sites = Site.objects.filter(invoice_payment__iexact="Aktivco", grid_fee=True)
        tous = set(sites.values_list("site_id", flat=True))
        self.w(f"== A. Couverture en base · {len(tous)} sites attendus (Aktivco, redevance grid) · mois {an}-{mois:02d}")
        if not tous:
            self.w("  Aucun site attendu : référentiel vide ?")
            return {}
        manques = {}

        def ligne(lib, presents):
            absents = tous - set(presents)
            manques[lib] = absents
            ok = len(tous) - len(absents)
            self.w(f"  {lib:<38} {ok:>5}/{len(tous)}  {100 * ok / len(tous):5.1f} %   manque {len(absents)}")

        def champ(lib, nom, texte=True):
            q = Q(**{f"{nom}__isnull": True}) | (Q(**{nom: ""}) if texte else Q())
            ligne(lib, sites.exclude(q).values_list("site_id", flat=True))

        self.w("  -- référentiel du site")
        for lib, nom, texte in [
            ("Contrat Sénélec", "contract_number", True), ("Numéro de compteur", "meter_number", True),
            ("Statut du compteur", "meter_status", True), ("Tarif Sénélec", "tarif_senelec", True),
            ("Puissance souscrite", "puissance_souscrite_kw", False), ("Porteur de la facture", "porteur_facture", True),
            ("Typologie facturée", "billing_typology", True), ("Configuration", "configuration", True),
            ("Load d'analyse", "analysis_load", False), ("Date de solarisation", "solarization_date", False),
        ]:
            champ(lib, nom, texte)

        self.w("  -- mois analysé")
        per, dans = {"year": an, "month": mois}, {"site__site_id__in": tous}
        ligne("Load du mois", SiteMonthlyLoad.objects.filter(**per, **dans).values_list("site__site_id", flat=True))
        ligne("Facture Sénélec", MonthlySynthesis.objects.filter(**per, source__site__site_id__in=tous)
              .values_list("source__site__site_id", flat=True))
        fc = FC.objects.filter(**per, **dans)
        ligne("Mesure Grid ou ACM (Snowflake)", fc.filter(Q(fms_grid_kwh__isnull=False) | Q(fms_acm_kwh__isnull=False))
              .values_list("site__site_id", flat=True))
        ligne("Production solaire", fc.filter(solar_kwh__isnull=False).values_list("site__site_id", flat=True))
        ligne("Heures d'indisponibilité", fc.filter(unavail_hours__isnull=False).values_list("site__site_id", flat=True))
        ligne("Estimation", EstimationResult.objects.filter(batch__year=an, batch__month=mois, **dans)
              .values_list("site__site_id", flat=True))
        fe = FE.objects.filter(**per, **dans)
        ligne("Redevance grid", fe.filter(redevance__isnull=False).values_list("site__site_id", flat=True))
        ligne("Cible de consommation", fe.filter(Q(fee_rule__cible_kwh__isnull=False) | Q(fee_rule__cible_kwh_j__isnull=False))
              .values_list("site__site_id", flat=True))
        nok = set(fe.filter(marge_statut="NOK").values_list("site__site_id", flat=True))
        causes = set(BOAnalysis.objects.exclude(categorie_bo="").values_list("request__site__site_id", flat=True)) \
            | set(BOMarginSnapshot.objects.exclude(categorie_bo="").values_list("site__site_id", flat=True))
        manques["Cause de la marge négative"] = nok - causes
        self.w(f"  Cause de la marge négative : renseignée pour {len(nok & causes)}/{len(nok)} sites en perte")
        self.w("  -- sans aucun champ en base : redevances O&M, carburant et infrastructure ; coût O&M réel ; "
               "puissance solaire installée (la cible solaire est calculée par la grille typologie × load)")
        return manques

    # ── B ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def _fichiers(self, fichier):
        from fuel_tracking.models import FuelImportBatch as B

        if fichier:
            yield Path(fichier)
            return
        for b in (B.objects.filter(source_type__in=["CLOSING", "TARGET_FUEL"]).exclude(status__in=["REJECTED", "FAILED"])
                  .order_by("-declared_period_end", "-received_at")[:9]):
            p = Path(b.archive_path or b.stored_path or "")
            if p.is_file():
                yield p

    def closing(self, fichier, manques):
        from fuel_tracking.services.stock_import_files import iter_sheets

        self.w("\n== B. Closing, onglet « Akt Inv. Senegal » (facture Aktivco par site)")
        for p in self._fichiers(fichier):
            try:
                akt = next((lire_akt(rows) for n, rows in iter_sheets(p.read_bytes(), p.name, only={"Akt Inv. Senegal"})
                            if _norm(n) == AKT), None)
            except Exception as e:   # fichier illisible : dit, puis le suivant
                self.w(f"  {p.name} : lecture impossible ({str(e)[:120]})")
                continue
            if akt:
                break
        else:
            self.w("  Aucun closing lisible avec cet onglet.")
            return
        self.w(f"  {p.name} · {len(akt)} sites")
        for nom, titre in COL_AKT.items():
            vals = [v[nom] for v in akt.values() if v.get(nom) is not None]
            if not any(nom in v for v in akt.values()):
                self.w(f"  {titre:<42} colonne absente")
            elif nom in ("typologie", "configuration"):
                self.w(f"  {titre:<42} {len(vals):>5} sites")
            else:
                self.w(f"  {titre:<42} {len(vals):>5} sites · {sum(1 for x in vals if x):>5} non nuls · total "
                       f"{sum(vals):,.0f}".replace(",", " "))
        # Sites facturés à Sonatel avec une redevance grid, mais que la base n'attend pas (inconnus, ou payeur / redevance mal renseignés).
        from core.models import Site
        payes = {s for s, v in akt.items() if v.get("redevance_grid")}
        fiches = dict(Site.objects.values_list("site_id", "invoice_payment"))
        attendus = set(Site.objects.filter(invoice_payment__iexact="Aktivco", grid_fee=True).values_list("site_id", flat=True))
        inconnus, hors = payes - set(fiches), (payes & set(fiches)) - attendus
        self.w(f"  {len(payes)} sites avec une redevance grid : {len(payes & attendus)} attendus en base, {len(inconnus)} sans fiche, "
               f"{len(hors)} avec une fiche mais hors des sites attendus")
        manques["Redevance grid au closing, site sans fiche"] = inconnus
        manques["Redevance grid au closing, fiche hors des sites attendus"] = hors
        manques["Site attendu en base, sans redevance grid au closing"] = attendus - payes
        self.w("  -- manques de la partie A que ce fichier comblerait")
        for lib, nom in [("Typologie facturée", "typologie"), ("Configuration", "configuration"), ("Load d'analyse", "load"),
                         ("Load du mois", "load"), ("Redevance grid", "redevance_grid"), ("Cible de consommation", "cible_grid")]:
            abs_ = manques.get(lib) or set()
            self.w(f"  {lib:<38} {sum(1 for s in abs_ if (akt.get(s) or {}).get(nom)):>5} sur {len(abs_)} manquants")

    # ── C ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def snowflake(self):
        from certification.services.snowflake_service import SnowflakeService

        self.w("\n== C. Snowflake : tables électricité (information_schema seulement)")
        try:
            conn = SnowflakeService()._connect()
        except Exception as e:
            self.w(f"  Connexion impossible : {type(e).__name__}")
            return
        try:
            cur = conn.cursor()
            for base in ("DB_GFMS_PROD", "DB_GFMS_ANALYTICS_PROD"):
                try:
                    cur.execute(f"SELECT table_name, row_count, last_altered FROM {base}.information_schema.tables "
                                "WHERE table_schema = 'GOLD' ORDER BY table_name")
                    tables = [t for t in cur.fetchall() if MOTIF_SF.search(t[0])]
                    cur.execute(f"SELECT table_name, column_name FROM {base}.information_schema.columns "
                                "WHERE table_schema = 'GOLD' ORDER BY table_name, ordinal_position")
                    cols = {}
                    for t, c in cur.fetchall():
                        cols.setdefault(t, []).append(c)
                except Exception as e:
                    self.w(f"  {base} : lecture refusée ({type(e).__name__})")
                    continue
                self.w(f"  -- {base}.GOLD : {len(tables)} tables")
                for t, n, d in tables:
                    taille = "vue" if n is None else f"{n} lignes"
                    self.w(f"  {t} · {taille} · modifiée {str(d)[:10]}")
                    self.w(f"      {', '.join(cols.get(t, [])[:28])}")
        finally:
            conn.close()

    # ── D ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def enoc(self):
        from django.conf import settings

        from fuel_tracking.services.enoc_mongo_service import _connect

        self.w("\n== D. ENOC (MongoDB)")
        try:
            client = _connect()
        except Exception as e:
            self.w(f"  Connexion impossible : {type(e).__name__}")
            return
        try:
            db = client[settings.ENOC_MONGO_DB_NAME]
            docs = list(db.sites.find({}, {c: 1 for c in CHAMPS_ENOC}))
            self.w(f"  sites : {len(docs)} fiches")
            for c, usage in CHAMPS_ENOC.items():
                self.w(f"    {usage:<30} {sum(1 for d in docs if _rempli(d.get(c))):>5} remplis   ({c})")
            for nom in ("pm_followups", "pm_suivi_esco", "pm_site_refs", "ticket", "ecart_tickets"):
                ex = next(iter(db[nom].find({}).limit(1)), None)
                nb = sum(1 for _ in db[nom].find({}, {"_id": 1}))
                self.w(f"  {nom} : {nb} documents" + (f" · champs : {', '.join(list(ex)[:30])}" if ex else ""))
        except Exception as e:
            self.w(f"  Lecture impossible : {type(e).__name__}")
        finally:
            client.close()


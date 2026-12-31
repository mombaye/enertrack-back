# financial/management/commands/audit_conso_estimation.py
"""python manage.py audit_conso_estimation [--mois 2026-11 --mois 2026-12] [--exemples 5] [--csv /tmp/audit_conso.csv]

Audit de « Conso & estimation » — LECTURE SEULE (Snowflake : SELECT seulement ; rien n'est écrit en base).

  A. Récupération : Snowflake est relu JOUR PAR JOUR, le mois est recalculé ici en Python, puis comparé à la valeur enregistrée.
     Aucune fonction de la synchro n'est réutilisée : une erreur dans la synchro ne peut donc pas se cacher dans l'audit.
  B. Qualité des relevés : jours en double, index de compteur qui recule, mois incomplets, sites jamais lus.
  C. Calculs : les lignes servies à l'écran sont comparées à un calcul refait depuis les factures, le catalogue et les lots d'estimation.
  D. Totaux à retrouver à l'écran, mois par mois.

OK = vérifié ; KO = écart à corriger ; À VOIR = les données méritent un regard, le calcul suit la règle prévue.
Par défaut : le mois en cours et les deux précédents.
"""
from __future__ import annotations

import calendar
import csv
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Max, Q
from django.utils import timezone

LOT = 400
MIN_JOURS, JOURS_DENSES, MUET_H = 3, 20, 23
ONDULEUR_KW = {"GG_S0": 0.736, "GG_S1": 1.453, "GG_S2": 2.18, "GG_S3": 2.907}
MESURES = {   # champ enregistré → (libellé, tolérance absolue)
    "fms_grid_kwh": ("Conso Grid (kWh)", 0.01), "fms_acm_kwh": ("Conso ACM (kWh)", 0.01), "solar_kwh": ("Solaire (kWh)", 0.01),
    "grid_jours_mesures": ("Réseau : jours mesurés", 0), "grid_dispo_h_jour": ("Réseau : dispo (h/j)", 0.011),
    "grid_coupures": ("Réseau : coupures", 0), "grid_coupures_min": ("Réseau : durée (min)", 1),
}


# ── Calculs refaits ici, sans la synchro ni la vue ────────────────────────────

def f(v):
    return None if v is None else float(v)


def pareil(a, b, tol=0.01) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) <= max(tol, abs(float(b)) * 1e-6)


def jours_du_mois(an: int, mois: int) -> int:
    return calendar.monthrange(an, mois)[1]


def mois_grid(lignes: list[dict], nb_j: int) -> dict:
    """Conso et état du réseau d'un mois à partir des jours lus : [{jour, kwh, dispo, coupures, minutes, muet}]."""
    kwh = [x["kwh"] for x in lignes if x["kwh"] is not None and x["kwh"] > 0.1]
    r = dict.fromkeys(("fms_grid_kwh", "grid_dispo_h_jour", "grid_coupures", "grid_coupures_min"))
    # Mois incomplet : ramené au mois entier. À partir de 20 jours de conso, un jour à 0 kWh compteur en marche est un vrai 0.
    zeros = sum(1 for x in lignes if x["kwh"] is not None and 0 <= x["kwh"] <= 0.1 and (x["muet"] or 0) < MUET_H)
    r["jours_conso"] = min(nb_j, len(kwh) + zeros) if len(kwh) >= JOURS_DENSES else len(kwh)
    r["somme"] = sum(kwh)
    if len(kwh) >= MIN_JOURS:
        r["fms_grid_kwh"] = sum(kwh) / r["jours_conso"] * nb_j
    bons = [x for x in lignes if x["dispo"] is not None and (x["muet"] or 0) < MUET_H and not (x["dispo"] == 0 and (x["kwh"] or 0) > 0.1)]
    r["grid_jours_mesures"] = len(bons)
    if len(bons) >= MIN_JOURS:
        r["grid_dispo_h_jour"] = sum(x["dispo"] for x in bons) / len(bons)
        for champ, cle in (("grid_coupures", "coupures"), ("grid_coupures_min", "minutes")):
            v = [x[cle] for x in bons if x[cle] is not None]
            r[champ] = sum(v) if v else None
    return r


def mois_acm(jours: list[tuple], nb_j: int) -> dict:
    """Conso ACM d'un mois : [(jour, nb relevés, index min, index max)]. `cumul` : somme des hausses, `faux` : max − min."""
    jours = sorted(jours)
    if not jours:
        return {"fms_acm_kwh": None, "cumul": None, "faux": None, "recule": False, "releves": 0}
    delta = max(j[3] for j in jours) - min(j[2] for j in jours)
    releves = sum(j[1] for j in jours)
    cumul, recule, avant = 0.0, False, None
    for _, _, bas, haut in jours:
        if avant is not None and bas < avant - 0.5:
            recule = True
            cumul += haut - bas
        else:
            cumul += haut - (avant if avant is not None else bas)
        avant = haut
    val = None
    if delta > 0 and releves >= MIN_JOURS and not recule:                       # index revenu en arrière : n.d.
        val = delta if releves >= JOURS_DENSES else delta / max(1, (jours[-1][0] - jours[0][0]).days) * nb_j
    return {"fms_acm_kwh": val, "cumul": cumul, "faux": delta, "recule": recule, "releves": releves}


def part_facture(debut: date, fin: date, an: int, mois: int) -> float:
    """Part d'une facture qui tombe dans le mois : jours communs ÷ jours de la facture (bornes comprises)."""
    m1, m2 = date(an, mois, 1), date(an, mois, jours_du_mois(an, mois))
    commun = (min(fin, m2) - max(debut, m1)).days + 1
    return max(0, commun) / ((fin - debut).days + 1)


def cible_solaire(typologie, load_w, nb_j):
    t = (typologie or "").replace(" ", "_").upper()
    kw = next((v for k, v in ONDULEUR_KW.items() if k in t), None)
    if kw is None:
        return None
    return min(kw, load_w / 1000) * 24 * nb_j if load_w else kw * 24 * nb_j


def estimation_attendue(r: dict):
    """(conso attendue, None) selon l'étape enregistrée ; (None, motif) si l'étape ne se recalcule pas."""
    e = r["etape"]
    if e in ("1", "3"):
        if not r["mesure_brute_kwh"] or not r["mesure_jours"] or not r["k_utilise"]:
            return None, "détail absent"
        return float(r["mesure_brute_kwh"]) * r["nb_jours_mois"] / r["mesure_jours"] * float(r["k_utilise"]), None
    if e in ("2a", "2b"):
        return f(r["histo_kwh"]), None
    if e == "4":
        return f(r["theorique_conso_kwh"]), None
    return None, "sans calcul (hors périmètre, non calculable ou ancien lot)"


def ecran_target(r: dict):
    """Statut target tel que l'écran le calcule : référence = facturée, sinon Snowflake (Grid, sinon ACM), sinon estimée."""
    cible = f(r["conso_target"])
    grid = f(r["fms_grid_kwh"])
    ref = next((v for v in (f(r["conso_facturee_kwh"]), grid if grid is not None else f(r["fms_acm_kwh"]), f(r["conso_estimee_kwh"]))
                if v is not None and v > 0), None)
    if cible is None or cible <= 0:
        return "SANS_TARGET", None
    if ref is None:
        return "SANS_DONNEE", None
    return ("OK" if ref <= cible else "NOK"), (ref / cible - 1) * 100


LOAD_PROVISOIRE = {"MESURE": "load mesuré", "DERNIER_CONNU": "dernier load connu", "FACTURE": "puissance facturée"}


class Command(BaseCommand):
    help = "Audit en lecture seule de Conso & estimation : données Snowflake et calculs refaits, comparés à l'écran."

    def add_arguments(self, parser):
        parser.add_argument("--mois", action="append", default=[], help="AAAA-MM, répétable (défaut : mois en cours et 2 précédents)")
        parser.add_argument("--exemples", type=int, default=5, help="Exemples affichés par point")
        parser.add_argument("--csv", help="Écrit tous les écarts dans ce fichier")

    # ── Bilan ────────────────────────────────────────────────────────────────
    def note(self, etat: str, texte: str, cas=()):
        """`cas` : [(site, mois, détail)] ; les premiers sont affichés, tous vont dans le CSV."""
        self.bilan[etat] += 1
        self.stdout.write(f"  {etat:<6} {texte}")
        cas = list(cas)
        for site, mois, detail in cas[: self.n_ex]:
            self.stdout.write(f"           - {site} {mois} : {detail}")
        if len(cas) > self.n_ex > 0:
            self.stdout.write(f"           … et {len(cas) - self.n_ex} autre(s)")
        self.details += [(etat, texte, *c) for c in cas]

    def titre(self, t):
        self.stdout.write(f"\n── {t} " + "─" * max(3, 92 - len(t)))

    def handle(self, *args, **o):
        self.bilan, self.details, self.n_ex = Counter(), [], max(0, o["exemples"])
        auj = timezone.localdate()
        try:
            mois = sorted({(int(m[:4]), int(m[5:7])) for m in o["mois"]})
            [date(a, m, 1) for a, m in mois]
        except ValueError:
            raise CommandError("Mois attendu au format AAAA-MM, par exemple 2026-11.")
        if not mois:
            j = auj.replace(day=1)
            for _ in range(3):
                mois.append((j.year, j.month))
                j = (j - timedelta(days=1)).replace(day=1)
            mois.sort()
        self.en_cours = (auj.year, auj.month)
        self.stdout.write("═" * 96)
        self.stdout.write(f"  AUDIT CONSO & ESTIMATION — {', '.join(f'{a}-{m:02d}' for a, m in mois)} — lecture seule")
        self.stdout.write("═" * 96)
        self.recuperation(mois)
        for a, m in mois:
            self.calculs(a, m)
        self.stdout.write("\n" + "═" * 96)
        b = self.bilan
        self.stdout.write(f"  BILAN : {b['OK']} OK · {b['KO']} KO · {b['À VOIR']} à voir")
        self.stdout.write("═" * 96)
        if o["csv"]:
            with open(o["csv"], "w", newline="", encoding="utf-8-sig") as fh:
                w = csv.writer(fh, delimiter=";")
                w.writerow(["etat", "controle", "site", "mois", "detail"])
                w.writerows(self.details)
            self.stdout.write(f"  Détail complet : {o['csv']} ({len(self.details)} ligne(s))")

    # ── A et B : Snowflake ───────────────────────────────────────────────────
    def recuperation(self, mois):
        from core.models import Site
        from financial.models import FinancialConsoMonthly, FinancialConsoSyncRun

        self.titre("A. Récupération depuis Snowflake")
        run = FinancialConsoSyncRun.objects.exclude(status="RUNNING").order_by("-started_at").first()
        if run is None:
            self.note("KO", "aucune synchro terminée")
        else:
            age = (timezone.now() - (run.finished_at or run.started_at)).total_seconds() / 60
            quand = timezone.localtime(run.finished_at or run.started_at).strftime("%d/%m %H:%M")
            sources = [n for n, v in (("Grid/ACM", run.snowflake_error), ("solaire", run.solar_error), ("synchro", run.error_message)) if v]
            bon = run.status == "SUCCESS" and not sources and age <= 120
            self.note("OK" if bon else "KO", f"dernière synchro : {quand}, il y a {age:.0f} min, {run.get_status_display().lower()}"
                      + (f", en erreur : {', '.join(sources)}" if sources else ""))

        sites = dict(Site.objects.filter(invoice_payment__iexact="Aktivco", grid_fee=True).values_list("site_id", "pk"))
        if not sites:
            raise CommandError("Aucun site dans le périmètre (Aktivco + redevance Grid).")
        self.stdout.write(f"         {len(sites)} sites dans le périmètre")
        self.stdout.write(f"         {'mois':<8} {'mesure':<24}{'Snowflake':>10}{'EnerTrack':>10}{'égales':>9}{'différ.':>9}{'absentes':>9}{'en trop':>9}")

        vus, doubles, recules, creux, plusieurs = set(), [], [], [], []
        manque_kwh = 0.0
        for an, m in mois:
            nb_j, lib = jours_du_mois(an, m), f"{an}-{m:02d}"
            grid, acm, solaire = self.lire(list(sites), date(an, m, 1), date(an, m, nb_j))
            attendu = defaultdict(dict)
            for sid, lignes in grid.items():
                r = attendu[sid] = mois_grid(lignes, nb_j)
                d = [j for j, n in Counter(x["jour"] for x in lignes).items() if n > 1]
                if d:
                    doubles.append((sid, lib, f"Grid : {len(d)} jour(s) en double, dont le {min(d):%d/%m}"))
                if JOURS_DENSES <= r["jours_conso"] < nb_j and (an, m) != self.en_cours:
                    trou = r["fms_grid_kwh"] - r["somme"]
                    manque_kwh += trou
                    creux.append((sid, lib, f"{r['jours_conso']} jours sur {nb_j}, {trou:.0f} kWh ajoutés"))
            for sid, lignes in acm.items():
                r = mois_acm(lignes, nb_j)
                attendu[sid]["fms_acm_kwh"] = r["fms_acm_kwh"]
                if r["releves"] > len(lignes):
                    plusieurs.append((sid, lib, f"{r['releves']} relevés pour {len(lignes)} jours"))
                if r["recule"]:
                    recules.append((sid, lib, f"n.d. ; dernier − premier index aurait donné {r['faux']:.0f} kWh, hausses réelles {r['cumul']:.0f} kWh"))
            for sid, jours in solaire.items():
                v = [k for _, k in jours]
                attendu[sid]["solar_kwh"] = sum(v) if len(v) >= MIN_JOURS else None
                d = [j for j, n in Counter(j for j, _ in jours).items() if n > 1]
                if d:
                    doubles.append((sid, lib, f"solaire : {len(d)} jour(s) en double, dont le {min(d):%d/%m}"))
            vus |= {s for s, r in attendu.items() if any(r.get(c) is not None for c in ("fms_grid_kwh", "fms_acm_kwh", "solar_kwh"))}
            base = {x["site__site_id"]: x for x in FinancialConsoMonthly.objects.filter(year=an, month=m, site_id__in=sites.values())
                    .values("site__site_id", *MESURES)}
            self.comparer(lib, (an, m), attendu, base)

        absents = sorted(set(sites) - vus)
        autres = self.autre_ecriture(absents, date(*mois[0], 1)) if absents else {}
        connus = set(Site.objects.filter(site_id__in=autres.values()).values_list("site_id", flat=True))
        doublons = {s: autres.pop(s) for s in list(autres) if autres[s] in connus}
        if doublons:
            self.note("À VOIR", f"{len(doublons)} site(s) en double dans Gestion des sites", [(s, "", f"même site que {x}") for s, x in sorted(doublons.items())])
        if autres:
            self.note("KO", f"{len(autres)} site(s) non lus car écrits autrement sur Snowflake",
                      [(s, "", f"« {x} » sur Snowflake") for s, x in sorted(autres.items())])
        vides = [s for s in absents if s not in autres and s not in doublons]
        if vides:
            self.note("À VOIR", f"{len(vides)} site(s) sans aucun relevé sur Snowflake", [(s, "", "aucun relevé Grid, ACM ou solaire") for s in vides])

        self.titre("B. Qualité des relevés Snowflake")
        self.note("KO" if doubles else "OK", f"{len(doubles)} site-mois avec un jour compté deux fois" if doubles else "aucun jour compté deux fois", doubles)
        if plusieurs:
            self.note("À VOIR", f"ACM : {len(plusieurs)} site-mois ont plusieurs relevés par jour ; la règle des 20 jours compte donc des relevés", plusieurs)
        else:
            self.note("OK", "ACM : un relevé par jour au plus")
        self.note("À VOIR" if recules else "OK", f"ACM : index qui recule sur {len(recules)} site-mois (compteur remis à zéro, remplacé, ou relevé aberrant), affichés n.d." if recules
                  else "ACM : aucun index qui recule", sorted(recules))
        if creux:
            self.note("OK", f"Grid : {len(creux)} site-mois clos de 20 jours ou plus, mais incomplets, ramenés au mois entier ({_k(manque_kwh)} kWh ajoutés)", creux)

    def comparer(self, lib, cle, attendu, base):
        ecarts, total = [], 0
        for champ, (nom, tol) in MESURES.items():
            c = Counter()
            for sid in set(attendu) | set(base):
                a, b = f(attendu.get(sid, {}).get(champ)), f(base.get(sid, {}).get(champ))
                c["sf"] += a is not None
                c["et"] += b is not None
                if a is None and b is None:
                    continue
                if pareil(b, a, tol):
                    c["ok"] += 1
                    continue
                genre = "abs" if b is None else "trop" if a is None else "dif"
                c[genre] += 1
                ecarts.append((sid, lib, f"{nom} : Snowflake {'n.d.' if a is None else f'{a:.2f}'}, EnerTrack {'n.d.' if b is None else f'{b:.2f}'}"))
            total += c["ok"]
            self.stdout.write(f"         {lib:<8} {nom:<24}{c['sf']:>10}{c['et']:>10}{c['ok']:>9}{c['dif']:>9}{c['abs']:>9}{c['trop']:>9}")
        if not ecarts and not total:
            self.note("KO", f"{lib} : aucune donnée, ni sur Snowflake ni dans EnerTrack")
        elif not ecarts:
            self.note("OK", f"{lib} : les {total} valeurs enregistrées sont celles de Snowflake")
        elif cle == self.en_cours:
            self.note("À VOIR", f"{lib} : {len(ecarts)} écart(s) sur {total + len(ecarts)} valeurs ; mois en cours, les relevés changent entre deux synchros", ecarts)
        else:
            self.note("KO", f"{lib} : {len(ecarts)} écart(s) sur {total + len(ecarts)} valeurs", ecarts)

    def lire(self, ids, debut, fin):
        """Jours bruts de Snowflake, par site (code du référentiel, ou le même en majuscules sans espaces). SELECT seulement."""
        from core.models import Site

        variantes = {s.strip().upper(): s for s in ids if s != s.strip().upper()}
        pris = set(Site.objects.filter(site_id__in=variantes).values_list("site_id", flat=True))                 # déjà un autre site
        variantes = {c: s for c, s in variantes.items() if c not in pris}
        lus = self.lire_codes([*ids, *variantes], debut, fin)
        for table in lus:
            for code, s in variantes.items():
                if code in table:
                    jours = table.pop(code)
                    table[s] = table[s] or jours
        return lus

    def lire_codes(self, ids, debut, fin):
        from certification.services.snowflake_service import SnowflakeService

        sf = SnowflakeService()
        base = f"{sf.database}.{sf.schema}"
        grid, acm, solaire = defaultdict(list), defaultdict(list), defaultdict(list)
        cn = sf._connect()
        try:
            cur = cn.cursor()
            for i in range(0, len(ids), LOT):
                lot = ids[i: i + LOT]
                ph, p = ",".join(["%s"] * len(lot)), (*lot, debut, fin)
                cur.execute(f"""SELECT SITE_ID, DATE, GRID_ENERGY_CONSO_PER_DAY, GRID_AVAILABILITY_H_DAY, NUMBER_OF_GRID_OUTAGE_PER_DAY,
                                       TOTAL_GRID_OUTAGE_DURATION_PER_DAY, METERING_AC_UNAVAILABILITY_H
                                FROM {base}.GRID_REPORT WHERE SITE_ID IN ({ph}) AND DATE >= %s AND DATE <= %s""", p)
                for sid, jour, kwh, dispo, coupures, minutes, muet in cur.fetchall():
                    grid[sid].append({"jour": _jour(jour), "kwh": f(kwh), "dispo": f(dispo), "coupures": f(coupures), "minutes": f(minutes), "muet": f(muet)})
                # index par jour : premier et dernier relevé (une remise à zéro se voit d'un jour à l'autre)
                cur.execute(f"""SELECT SITE_ID, CAST(DATE AS DATE), COUNT(*), MIN(COALESCE(ACT_ENERGY_P, ACM_ENERGY_P)), MAX(COALESCE(ACT_ENERGY_P, ACM_ENERGY_P))
                                FROM {base}.AC_METER WHERE SITE_ID IN ({ph}) AND DATE >= %s AND DATE <= %s AND COALESCE(ACT_ENERGY_P, ACM_ENERGY_P) > 0
                                GROUP BY 1, 2""", p)
                for sid, jour, n, bas, haut in cur.fetchall():
                    acm[sid].append((_jour(jour), int(n), float(bas), float(haut)))
                cur.execute(f"""SELECT s.SITE_ID, p.DATE, p.SOLAR_PRODUCTION_KWH_DAY
                                FROM DB_GFMS_PROD.GOLD.JOIN_SOLAR_PRODUCTION_AND_MONITORING_AVAILABILITY p
                                JOIN DB_GFMS_PROD.GOLD.SITES_FILTERED_FIXED s ON s.DATA_ID = p.ID
                                WHERE s.SITE_ID IN ({ph}) AND p.DATE >= %s AND p.DATE <= %s AND p.SOLAR_PRODUCTION_KWH_DAY IS NOT NULL""", p)
                for sid, jour, kwh in cur.fetchall():
                    solaire[sid].append((_jour(jour), float(kwh)))
        finally:
            cn.close()
        return grid, acm, solaire

    def autre_ecriture(self, ids, debut) -> dict:
        """Sites sans relevé dont le code existe sur Snowflake avec une autre casse ou des espaces."""
        from certification.services.snowflake_service import SnowflakeService

        sf = SnowflakeService()
        cn, trouves = sf._connect(), {}
        try:
            cur = cn.cursor()
            par_code = {s.strip().upper(): s for s in ids}
            for table in ("GRID_REPORT", "AC_METER"):
                codes = list(par_code)
                for i in range(0, len(codes), LOT):
                    lot = codes[i: i + LOT]
                    cur.execute(f"""SELECT DISTINCT SITE_ID FROM {sf.database}.{sf.schema}.{table}
                                    WHERE UPPER(TRIM(SITE_ID)) IN ({','.join(['%s'] * len(lot))}) AND DATE >= %s""", (*lot, debut))
                    for (x,) in cur.fetchall():
                        s = par_code.get(x.strip().upper())
                        if s and s != x:
                            trouves[s] = x
        finally:
            cn.close()
        return trouves

    # ── C et D : calculs servis à l'écran ────────────────────────────────────
    def ecran(self, an, m) -> list[dict]:
        """Lignes exactement telles que l'écran les reçoit (même vue), pour un mois."""
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIRequestFactory, force_authenticate

        from financial.views import SuiviConsoView

        req = APIRequestFactory().get("/", {"year_start": an, "year_end": an, "month_start": m, "month_end": m, "page_size": 20000,
                                            "avec_sites_sans_donnees": 0})
        force_authenticate(req, user=get_user_model()(is_active=True))          # utilisateur en mémoire, jamais enregistré
        return SuiviConsoView.as_view()(req).data["results"]

    def calculs(self, an, m):
        from billing.models import SonatelInvoice
        from estimation.models import EstimationResult
        from financial.models import FinancialConsoMonthly, FinancialEvaluation, FinancialFeeRule, SiteMonthlyLoad
        from financial.services.loads import CONFIRMES

        lib, nb_j = f"{an}-{m:02d}", jours_du_mois(an, m)
        self.titre(f"C. Calculs affichés, {lib}")
        lignes = {r["site_id"]: r for r in self.ecran(an, m)}
        akt = Q(site__invoice_payment__iexact="Aktivco", site__grid_fee=True)

        # Facturée : refaite depuis les factures elles-mêmes, pas depuis la répartition enregistrée
        facture, periodes = defaultdict(float), defaultdict(list)
        for x in (SonatelInvoice.objects.filter(akt, payment_status__in=["PAID", "UNPAID"], date_debut_periode__lte=date(an, m, nb_j),
                                                date_fin_periode__gte=date(an, m, 1))
                  .values("site__site_id", "numero_compte_contrat", "numero_facture", "date_debut_periode", "date_fin_periode", "conso_facturee")):
            d1, d2 = x["date_debut_periode"], x["date_fin_periode"]
            if d2 < d1 or x["conso_facturee"] is None:
                continue
            facture[x["site__site_id"]] += float(x["conso_facturee"]) * part_facture(d1, d2, an, m)
            periodes[(x["site__site_id"], x["numero_compte_contrat"])].append((max(d1, date(an, m, 1)), min(d2, date(an, m, nb_j)), x["numero_facture"]))
        faux = [(s, lib, f"écran {_n(lignes.get(s, {}).get('conso_facturee_kwh'))}, factures {_n(facture.get(s))} kWh")
                for s in sorted(set(facture) | {s for s, r in lignes.items() if r["conso_facturee_kwh"] is not None})
                if not pareil(f(lignes.get(s, {}).get("conso_facturee_kwh")), facture.get(s), 0.05)]
        if faux or facture:
            self.verdict(faux, len(facture), "conso facturée = somme des factures au prorata des jours")
        else:
            du_mois = Counter(SonatelInvoice.objects.filter(akt, date_debut_periode__lte=date(an, m, nb_j), date_fin_periode__gte=date(an, m, 1))
                              .values_list("payment_status", flat=True))
            fin = SonatelInvoice.objects.filter(akt, payment_status__in=["PAID", "UNPAID"]).aggregate(x=Max("date_fin_periode"))["x"]
            statuts = ", ".join(f"{n} {k or 'sans statut de paiement'}" for k, n in du_mois.most_common())
            self.note("À VOIR", "conso facturée : aucune facture payée ou impayée pour ce mois ; "
                      + (f"factures écartées : {statuts}" if statuts else "aucune facture importée")
                      + f" ; dernière période facturée : {f'{fin:%d/%m/%Y}' if fin else 'n.d.'}")
        chevauche = []
        for (s, contrat), p in periodes.items():
            p.sort()
            jours = sum((min(a[1], b[1]) - max(a[0], b[0])).days + 1 for a, b in zip(p, p[1:]) if b[0] <= a[1])
            if jours > 1:                                                       # 1 jour commun = date de relève partagée, courant chez Senelec
                chevauche.append((s, lib, f"contrat {contrat} : {jours} jours facturés deux fois ({', '.join(str(q[2]) for q in p)})"))
        if chevauche:
            self.note("À VOIR", f"{len(chevauche)} contrat(s) avec des factures qui se chevauchent : la conso facturée peut être comptée deux fois", chevauche)

        # Mesures : ce que l'écran montre est la valeur enregistrée, sinon celle du lot d'estimation
        from financial.services.conso_service import solaire_mesure

        base = {x["site__site_id"]: x for x in FinancialConsoMonthly.objects.filter(year=an, month=m).values(
            "site__site_id", "fms_grid_kwh", "fms_acm_kwh", "solar_kwh", "unavail_hours")}
        for x in base.values():
            x["solar_kwh"] = solaire_mesure(x["solar_kwh"], x["unavail_hours"])[0]          # 0 sans supervision : n.d. à l'écran
        faux = [(s, lib, f"{c} : écran {_n(r[c])}, enregistré {_n(base[s][c])}") for s, r in lignes.items() if s in base
                for c in ("fms_grid_kwh", "fms_acm_kwh", "solar_kwh") if base[s][c] is not None and not pareil(f(r[c]), base[s][c], 0.002)]
        self.verdict(faux, sum(1 for s in lignes if s in base), "mesures affichées = mesures enregistrées")

        # Cibles : catalogue relu à partir de la typologie, de la configuration et du load
        regles = defaultdict(list)
        for r in FinancialFeeRule.objects.values("typology", "configuration", "load_w", "cible_kwh_j", "cible_kwh"):
            regles[(r["typology"], r["configuration"])].append(r)
        def cible(typologie, configuration, load):
            """Cible du mois : load exact du catalogue, sinon le supérieur le plus proche."""
            choix = sorted((r for r in regles[(typologie, configuration)] if load is not None and r["load_w"] >= load), key=lambda r: r["load_w"])
            r = choix[0] if choix else None
            return None if r is None else float(r["cible_kwh_j"]) * nb_j if r["cible_kwh_j"] is not None else f(r["cible_kwh"])

        faux, soleil, sans_regle, nb, sans_load, evalues = [], [], [], 0, {}, set()
        for e in FinancialEvaluation.objects.filter(year=an, month=m).values("site__site_id", "typology", "configuration", "load_w", "fee_rule_id"):
            s = e["site__site_id"]
            if s not in lignes:
                continue
            evalues.add(s)
            if not e["load_w"]:
                sans_load[s] = e["typology"]
                continue
            att = cible_solaire(e["typology"], e["load_w"], nb_j)
            if not pareil(f(lignes[s]["solar_target"]), att, 0.01):
                soleil.append((s, lib, f"écran {_n(lignes[s]['solar_target'])}, recalculé {_n(att)} kWh"))
            if e["fee_rule_id"] is None:
                manque = [n for n, c in (("load", "load_w"), ("typologie", "typology"), ("configuration", "configuration")) if not e[c]]
                sans_regle.append((s, lib, "manque : " + ", ".join(manque) if manque
                                   else f"absent du catalogue ({e['typology']}, {e['configuration']}, {e['load_w']} W)"))
                continue
            nb += 1
            att = cible(e["typology"], e["configuration"], e["load_w"])
            if not pareil(f(lignes[s]["conso_target"]), att, 0.05):
                faux.append((s, lib, f"écran {_n(lignes[s]['conso_target'])}, catalogue actuel {_n(att)} kWh ({e['typology']}, {e['load_w']} W)"))
        if faux or nb:
            self.verdict(faux, nb, "target = cible du catalogue × jours du mois")
        nb_repris = self.loads_repris(an, m, lignes, {**{s: None for s in lignes if s not in evalues}, **sans_load}, cible, soleil, sans_regle)
        if sans_regle:
            causes = Counter(d.split(" (")[0] for *_, d in sans_regle).most_common()
            self.note("À VOIR" if nb or nb_repris else "KO", f"{len(sans_regle)} site(s) sans target : " + " ; ".join(f"{n} {d}" for d, n in causes), sans_regle)
        if not evalues:
            self.note("KO", "évaluation financière du mois non calculée : pas de redevance ni de marge pour ce mois")
        nb_load = SiteMonthlyLoad.objects.filter(akt, year=an, month=m).count()
        if not nb_load:
            d = SiteMonthlyLoad.objects.filter(akt).order_by("-year", "-month").first()
            self.note("KO", "loads du mois non importés ; " + (f"dernier mois disponible : {d.year}-{d.month:02d}" if d else "aucun load en base"))
        provisoires = Counter(FinancialEvaluation.objects.filter(year=an, month=m).exclude(load_origine=None)
                              .exclude(load_origine__in=CONFIRMES).values_list("load_origine", flat=True))
        if provisoires:
            self.note("À VOIR", f"{sum(provisoires.values())} site(s) évalués avec un load provisoire, signalé à l'écran : "
                      + ", ".join(f"{LOAD_PROVISOIRE[k]} {n}" for k, n in sorted(provisoires.items())))
        self.verdict(soleil, sum(r["solar_target"] is not None for r in lignes.values()), "target solaire = min(load ; onduleur) × 24 h × jours")

        # Estimée : refaite selon l'étape de chaque site, puis comparée à l'écran
        champs = ("etape", "mesure_brute_kwh", "mesure_jours", "k_utilise", "nb_jours_mois", "histo_kwh", "theorique_conso_kwh", "conso_estimee_kwh")
        faux, par_site, nb, sans = [], defaultdict(list), 0, 0
        for r in EstimationResult.objects.filter(akt, batch__status="DONE", batch__year=an, batch__month=m).values("site__site_id", *champs):
            s = r["site__site_id"]
            par_site[s].append(f(r["conso_estimee_kwh"]))
            att, motif = estimation_attendue(r)
            if motif:
                sans += 1
                continue
            nb += 1
            if att is None or not pareil(f(r["conso_estimee_kwh"]), att, max(0.05, abs(att) * 1e-4)):
                faux.append((s, lib, f"étape {r['etape']} : enregistré {_n(r['conso_estimee_kwh'])}, recalculé {_n(att)} kWh"))
        if not par_site:
            self.note("À VOIR", "aucune estimation terminée pour ce mois")
        else:
            self.verdict(faux, nb, "conso estimée = formule de son étape", f" ; {sans} site(s) sans calcul à refaire" if sans else "")
            faux = []
            for s, v in par_site.items():
                v2 = [x for x in v if x is not None]
                if not pareil(f(lignes.get(s, {}).get("conso_estimee_kwh")), sum(v2) if v2 else None, 0.01):
                    faux.append((s, lib, f"écran {_n(lignes.get(s, {}).get('conso_estimee_kwh'))}, lots {_n(sum(v2) if v2 else None)} kWh ({len(v)} résultat(s))"))
            self.verdict(faux, len(par_site), "conso estimée affichée = lots d'estimation")

        # D. Totaux du haut de l'écran
        stat, ecarts = Counter(), []
        for r in lignes.values():
            st, e = ecran_target(r)
            stat[st] += 1
            if e is not None:
                ecarts.append(e)
        t = {c: [f(r[c]) for r in lignes.values() if r[c] is not None] for c in ("conso_facturee_kwh", "solar_kwh", "solar_target", "conso_estimee_kwh")}
        mes = [f(r["fms_grid_kwh"] if r["fms_grid_kwh"] is not None else r["fms_acm_kwh"]) for r in lignes.values()
               if r["fms_grid_kwh"] is not None or r["fms_acm_kwh"] is not None]
        kwh = lambda v: f"{_k(sum(v))} kWh" if v else "—"                                              # noqa: E731
        self.stdout.write(f"  À retrouver à l'écran en choisissant {lib} : facturée {kwh(t['conso_facturee_kwh'])} · Snowflake {kwh(mes)} · "
                          f"solaire {kwh(t['solar_kwh'])} (cible {kwh(t['solar_target'])}) · estimée {kwh(t['conso_estimee_kwh'])}")
        self.stdout.write(f"  Target : {stat['NOK']} NOK · {stat['OK']} OK · {stat['SANS_TARGET']} sans target · {stat['SANS_DONNEE']} sans donnée · "
                          f"écart moyen {f'{sum(ecarts) / len(ecarts):+.1f} %' if ecarts else 'n.d.'}")

    def loads_repris(self, an, m, lignes, codes, cible, soleil, sans_regle) -> int:
        """`codes` : {site: typologie de l'évaluation} des sites sans load dans l'évaluation : load du mois, sinon référentiel, sinon dernier load
        connu (12 mois), sinon load mesuré (Fuel), sinon puissance facturée ; un load d'un autre mois est signalé à l'écran."""
        from core.models import Site
        from financial.models import SiteMonthlyLoad
        from financial.services.facture_aktivco import factures_du_mois
        from financial.services.loads import loads_mesures, mesure_retenue
        from financial.views import _norm_config

        lib, nb_j, rang = f"{an}-{m:02d}", jours_du_mois(an, m), an * 12 + m
        loads = defaultdict(dict)
        for s, a, mo, w in SiteMonthlyLoad.objects.filter(site__site_id__in=codes, load_w__gt=0).values_list("site__site_id", "year", "month", "load_w"):
            if rang - 12 <= a * 12 + mo <= rang:
                loads[s][a * 12 + mo] = w
        faux, nb, repris = [], 0, []
        mesures, factures = loads_mesures(codes, an, m), factures_du_mois(an, m, codes)
        for x in Site.objects.filter(site_id__in=codes, invoice_payment__iexact="Aktivco", grid_fee=True).values(
                "site_id", "analysis_load", "billing_typology", "installed_typology", "ordered_typology", "site_type"):
            s, r = x["site_id"], lignes[x["site_id"]]
            typo, conf = x["billing_typology"] or x["installed_typology"] or x["ordered_typology"], _norm_config(x["site_type"])
            dernier = max(loads[s], default=None)
            load, ancien = loads[s].get(rang) or x["analysis_load"], None
            if not load and dernier:
                load, ancien = loads[s][dernier], f"{(dernier - 1) // 12}-{(dernier - 1) % 12 + 1:02d}"
            load = load or mesure_retenue(mesures.get(s.strip().upper()))
            if not load and (factures["sites"].get(s.strip().upper()) or {}).get("load_w"):
                load, ancien = factures["sites"][s.strip().upper()]["load_w"], factures["date_facture"].strftime("%Y-%m")
            manque = [n for n, v in (("load", load), ("typologie", typo), ("configuration", conf)) if not v]
            att = None if manque else cible(typo, conf, load)
            if att is None:
                sans_regle.append((s, lib, "manque : " + ", ".join(manque) if manque else f"absent du catalogue ({typo}, {conf}, {load} W)"))
            nb += att is not None
            if ancien and att is not None:
                repris.append((s, lib, f"{load} W, load de {ancien}"))
            if not pareil(f(r["conso_target"]), att, 0.05) or r["load_repris_de"] != ancien:
                faux.append((s, lib, f"écran {_n(r['conso_target'])} (load de {r['load_repris_de']}), attendu {_n(att)} kWh (load de {ancien})"))
            soleil_att = cible_solaire(typo or codes[s] if load else codes[s], load, nb_j)
            if not pareil(f(r["solar_target"]), soleil_att, 0.01):
                soleil.append((s, lib, f"écran {_n(r['solar_target'])}, recalculé {_n(soleil_att)} kWh"))
        if faux or nb:
            self.verdict(faux, nb, "target sans load dans l'évaluation = catalogue avec le dernier load connu, sinon le load mesuré")
        if repris:
            self.note("À VOIR", f"{len(repris)} site(s) avec le load d'un mois précédent, signalé à l'écran : importer les loads du mois", repris)
        return nb

    def verdict(self, faux, nb, regle, suite=""):
        if faux:
            self.note("KO", f"{regle} : {len(faux)} écart(s) sur {nb}{suite}", faux)
        elif nb:
            self.note("OK", f"{regle} : {nb} vérifiée(s){suite}")
        else:
            self.note("À VOIR", f"{regle} : rien à vérifier ce mois{suite}")


def _k(v) -> str:
    return f"{v:,.0f}".replace(",", " ")


def _jour(v) -> date:
    return v.date() if hasattr(v, "date") else v


def _n(v) -> str:
    return "n.d." if v is None else f"{float(Decimal(str(v))):.2f}"

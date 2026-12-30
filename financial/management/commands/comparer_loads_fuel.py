"""
Le load pris dans la partie Fuel quand le fichier du mois manque est-il juste ? Lecture seule : rien n'est écrit.

    python manage.py comparer_loads_fuel [--mois 2026-09,2026-10,2026-11,2026-12] [--exemples 10]

Pour chaque mois, quatre valeurs sont comparées au load importé (load exact, redevance et cible du catalogue) :
  1. load DC mesuré, moyenne du mois lue chaque jour par le Fuel (FuelSiteDailyFacts), arrondi au palier de 500 W au-dessus ;
  2. dernier load importé, dans les 12 mois d'avant ;
  3. « Puissance facturée » de la facture Aktivco (sync_redevances_facturees) ;
  4. règle appliquée par EnerTrack : 2, sinon 1, sinon 3 (financial/services/loads.py).
Puis d'autres lectures du load mesuré, pour voir si l'une serait plus juste que le dernier load importé : médiane des jours, 9e décile,
mois mesurés 20 jours et plus, mesure gardée seulement si elle reste proche du dernier load importé (règle essayée le 30/12/2026).
Constat en production du 30/12/2026 : en octobre, la valeur 1 donne 14,1 % d'écart de redevance par site, la valeur 2 4,5 %.
Un mois sans load importé montre combien de sites chaque valeur couvrirait.
"""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from datetime import date
from statistics import median, quantiles

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from financial.services.facture_aktivco import factures_du_mois
from financial.services.loads import PALIER_W, loads_importes, loads_mesures, mesure_retenue, palier

PROCHE = (0.7, 1.5)


def _nb(x) -> str:
    return f"{x:,.0f}".replace(",", " ")


class Command(BaseCommand):
    help = "Compare le load du Grid aux loads disponibles côté Fuel (lecture seule)."

    def add_arguments(self, p):
        p.add_argument("--mois", default="", help="Mois AAAA-MM séparés par des virgules (défaut : les 4 derniers, mois en cours compris).")
        p.add_argument("--exemples", type=int, default=10)

    def handle(self, *a, **o):
        from core.models import Site
        from financial.models import FinancialFeeRule

        self.n = max(0, o["exemples"])
        auj = timezone.localdate()
        try:
            mois = [tuple(int(v) for v in x.strip().split("-")) for x in o["mois"].split(",") if x.strip()]
            mois = [(y, m) for y, m in mois if date(y, m, 1)]
        except (TypeError, ValueError):
            raise CommandError("--mois attend AAAA-MM, par exemple 2026-10,2026-11.")
        if not mois:
            r = auj.year * 12 + auj.month - 1
            mois = [((r - k) // 12, (r - k) % 12 + 1) for k in (3, 2, 1, 0)]
        self.sites = list(Site.objects.filter(invoice_payment__iexact="Aktivco", grid_fee=True).order_by("site_id"))
        self.catalogue = defaultdict(list)
        for t, c, w, red, cib in FinancialFeeRule.objects.order_by("load_w").values_list("typology", "configuration", "load_w", "redevance",
                                                                                          "cible_kwh"):
            self.catalogue[(t, c)].append((w, red, cib))
        self.stdout.write(f"LOADS GRID ET LOADS FUEL — {len(self.sites)} sites Aktivco avec redevance Grid (lecture seule)")
        for y, m in mois:
            self._mois(y, m)

    def _regle(self, site, w):
        """(redevance, cible kWh/mois) du catalogue pour ce load : palier exact, sinon le supérieur (comme l'Évaluation financière)."""
        from financial.views import _norm_config

        typo = site.billing_typology or site.installed_typology or site.ordered_typology
        regles = self.catalogue.get((typo, _norm_config(site.site_type)), [])
        n = bisect_left(regles, w, key=lambda r: r[0])
        return regles[n][1:] if n < len(regles) else None

    def _sources(self, y, m):
        importes, avant = loads_importes([s.pk for s in self.sites], y, m)
        lus, facture = loads_mesures([s.site_id for s in self.sites], y, m), factures_du_mois(y, m)
        code = lambda s: s.site_id.strip().upper()  # noqa: E731
        mesure = {s.pk: palier(lus[code(s)][0]) for s in self.sites if code(s) in lus}
        dernier = {pk: w for pk, (w, _) in avant.items()}
        fact = {s.pk: facture["sites"][code(s)]["load_w"] for s in self.sites if (facture["sites"].get(code(s)) or {}).get("load_w")}
        regle = {s.pk: dernier.get(s.pk) or mesure_retenue(lus.get(code(s))) or fact.get(s.pk) for s in self.sites}
        sources = (("load mesuré (palier 500 W)", mesure), ("dernier load importé", dernier), ("puissance facturée (Fuel)", fact),
                   ("règle appliquée", {pk: w for pk, w in regle.items() if w}))
        return importes, sources, facture

    def _variantes(self, y, m, mesure, dernier):
        """Autres lectures du load mesuré, à partir des valeurs de chaque jour des sites déjà retenus dans `mesure`."""
        from fuel_tracking.models import FuelSiteDailyFacts

        par_code, jours = {s.site_id.strip().upper(): s.pk for s in self.sites if s.pk in mesure}, defaultdict(list)
        for c, w in FuelSiteDailyFacts.objects.filter(date__year=y, date__month=m, load_dc_w__gt=0, site_id__in=par_code).values_list("site_id", "load_dc_w"):
            jours[par_code[c.strip().upper()]].append(float(w))
        self.jours = [len(v) for v in jours.values()]
        proche = {pk: w for pk, w in mesure.items() if not dernier.get(pk) or PROCHE[0] <= w / dernier[pk] <= PROCHE[1]}
        return (("mesuré : médiane des jours", {pk: palier(median(v)) for pk, v in jours.items()}),
                ("mesuré : 9e décile", {pk: palier(quantiles(v, n=10)[-1]) for pk, v in jours.items() if len(v) >= 10}),
                ("mesuré 20 jours et plus", {pk: mesure[pk] for pk, v in jours.items() if len(v) >= 20}),
                ("mesuré si proche du dernier", {**dernier, **proche}))

    def _mois(self, y, m):
        w = self.stdout.write
        importes, sources, facture = self._sources(y, m)
        w(f"\n== {y}-{m:02d} : load importé pour {len(importes)} sites sur {len(self.sites)}")
        w("   disponibles : " + ", ".join(f"{lib} {len(v)}" for lib, v in sources)
          + (f" [facture du {facture['date_facture']:%d/%m/%Y}]" if facture["date_facture"] else " [aucune facture Aktivco lue]"))
        for lib, v in sources:
            self._comparer(lib, [(s, importes[s.pk], v[s.pk]) for s in self.sites if s.pk in importes and s.pk in v])
        if importes and sources[0][1]:
            variantes = self._variantes(y, m, sources[0][1], sources[1][1])
            n10, n20 = sum(j < 10 for j in self.jours), sum(j >= 20 for j in self.jours)
            w(f"   autres lectures du load mesuré ({n10} sites mesurés moins de 10 jours, {len(self.jours) - n10 - n20} de 10 à 19, {n20} 20 et plus) :")
            for lib, v in variantes:
                self._comparer(lib, [(s, importes[s.pk], v[s.pk]) for s in self.sites if s.pk in importes and v.get(s.pk)], detail=False)
        sans = [s for s in self.sites if s.pk not in importes]
        if not sans:
            return
        w(f"   {len(sans)} sites sans load importé ce mois-ci :")
        for lib, v in sources:
            ok = [s for s in sans if s.pk in v]
            regles = [r for r in (self._regle(s, v[s.pk]) for s in ok) if r]
            w(f"      {lib:<27} {len(ok)} sites, dont {len(regles)} au catalogue : redevance {_nb(sum(r[0] for r in regles))} F, "
              f"cible {_nb(sum(r[1] for r in regles))} kWh")
        jamais = [s for s in sans if s.pk not in sources[1][1]]
        if jamais and self.n:
            w(f"      sans aucun load sur 12 mois : {len(jamais)} — " + ", ".join(
                f"{s.site_id} (mesuré {sources[0][1].get(s.pk) or 'n.d.'}, facturé {sources[2][1].get(s.pk) or 'n.d.'})"
                for s in jamais[:self.n]))

    def _comparer(self, lib, xs, detail=True):
        """xs = [(site, load importé, load proposé)] : égalité, puis écarts de redevance et de cible au catalogue."""
        if not xs:
            return
        regles = [(a, b) for a, b in ((self._regle(s, i), self._regle(s, x)) for s, i, x in xs) if a and b]
        red, cib = sum(a[0] for a, _ in regles), sum(a[1] for a, _ in regles)
        pct = lambda v, t: 100 * float(v) / float(t)  # noqa: E731
        ligne = (f"   {lib:<27} n={len(xs):<5} égal {pct(sum(i == x for _, i, x in xs), len(xs)):5.1f} %  "
                 f"à 500 W près {pct(sum(abs(i - x) <= PALIER_W for _, i, x in xs), len(xs)):5.1f} %")
        if red:
            ligne += (f"  redevance : écart par site {pct(sum(abs(a[0] - b[0]) for a, b in regles), red):.1f} %, "
                      f"total {pct(sum(b[0] for _, b in regles) - red, red):+.1f} %")
        if cib:
            ligne += f"  cible : écart par site {pct(sum(abs(a[1] - b[1]) for a, b in regles), cib):.1f} %"
        self.stdout.write(ligne)
        loin = sorted((x for x in xs if abs(x[1] - x[2]) > PALIER_W), key=lambda x: -abs(x[1] - x[2]))
        if loin and self.n and detail:
            self.stdout.write(f"      plus de 500 W d'écart : {len(loin)} — " + ", ".join(f"{s.site_id} {i}→{x}" for s, i, x in loin[:self.n]))

"""Nouveau calcul de l'estimation grid (v1.2) face au calcul en vigueur, sur des mois déjà estimés, sans les relancer.

    python manage.py comparer_nouveau_calcul --de 2026-07 --a 2026-11
    python manage.py comparer_nouveau_calcul --de 2026-07 --a 2026-11 --enregistrer --sortie /tmp/nouveau_calcul.csv

Pour chaque mois : relit les compteurs sur Snowflake (SELECT seulement), refait le nouveau calcul de chaque site du lot, puis mesure
les deux calculs sur les mêmes sites face à leurs factures. Rien n'est écrit par défaut.
``--enregistrer`` range le nouveau calcul à côté de l'estimation (onglet « Nouveau calcul ») : la consommation retenue, le montant, le
score et la validation du lot ne changent pas. Compter quelques minutes par mois ; en tâche de fond :
    docker compose exec -d web sh -c "python manage.py comparer_nouveau_calcul --de 2026-07 --a 2026-11 --enregistrer > /tmp/nouveau.log 2>&1"
"""
import csv

from django.core.management.base import BaseCommand, CommandError


def _pct(x, signe=False):
    return "n.d." if x is None else f"{x * 100:+.1f} %" if signe else f"{x * 100:.0f} %"


class Command(BaseCommand):
    help = "Compare le nouveau calcul de l'estimation grid au calcul en vigueur, face aux factures (lecture seule par défaut)."

    def add_arguments(self, parser):
        parser.add_argument("--de", required=True, help="premier mois AAAA-MM")
        parser.add_argument("--a", required=True, help="dernier mois AAAA-MM")
        parser.add_argument("--enregistrer", action="store_true", help="range le nouveau calcul à côté de l'estimation, pour l'écran")
        parser.add_argument("--sortie", default=None, help="CSV du détail par site")

    def dire(self, t=""):
        self.stdout.write(t)
        self.stdout.flush()

    def handle(self, *args, **o):
        from estimation.services.rejeu import mois_entre

        try:
            mois = mois_entre(o["de"], o["a"])
        except ValueError:
            raise CommandError("Mois attendus au format AAAA-MM.")
        if not mois:
            raise CommandError("Le dernier mois est avant le premier.")
        lignes, ko = [], []
        for y, m in mois:
            try:
                lignes += self.un_mois(y, m, o["enregistrer"])
            except Exception as e:                               # un mois en panne n'empêche pas les autres
                ko.append(f"{y}-{m:02d}")
                self.dire(f"  ÉCHEC : {type(e).__name__}")
        if o["sortie"] and lignes:
            with open(o["sortie"], "w", newline="", encoding="utf-8-sig") as fh:
                w = csv.DictWriter(fh, fieldnames=list(lignes[0]), delimiter=";")
                w.writeheader()
                w.writerows(lignes)
            self.dire(f"\nDétail par site : {o['sortie']} ({len(lignes)} lignes)")
        self.dire("\n" + ("Nouveau calcul enregistré à côté de l'estimation : visible dans l'onglet « Nouveau calcul »."
                          if o["enregistrer"] else "Rien n'a été enregistré (ajouter --enregistrer pour le voir à l'écran).")
                  + " Estimations et provisions inchangées." + (f" Mois en échec : {', '.join(ko)}." if ko else ""))

    def un_mois(self, y, m, enregistrer) -> list[dict]:
        from estimation import tasks as T
        from estimation.models import EstimationBatch, EstimationResult
        from estimation.services.controle import _factures_du_mois
        from estimation.services import nouveau_calcul as N
        from estimation.services.cibles import cibles, en_json as cible_en_json, sources_lot

        self.dire(f"\n=== {y}-{m:02d} ===")
        batch = EstimationBatch.objects.filter(year=y, month=m, status=EstimationBatch.Status.DONE).first()
        if batch is None:
            self.dire("  aucun lot terminé pour ce mois : passé.")
            return []
        debut, fin = T._periode_mois(y, m)
        nb_j, params = T._nb_jours_mois(y, m), T._params(debut)
        res = [r for r in batch.results.exclude(etape="0").select_related("site") if r.site_id]
        sites = [r.site for r in res]
        lu = T.lire_entrees(sites, y, m, params)
        if lu["erreur"]:
            self.dire("  Snowflake n'a pas répondu : mois passé, rien n'est calculé.")
            return []
        f1 = N.factures_m1([s.pk for s in sites], y, m)
        self.dire(f"  {len(res)} sites · facture de {f1['mois']} présente pour {f1['avec']}, absente pour {f1['sans']}")
        lues = cibles(sites, y, m)
        for r in res:
            s, sid = r.site, r.site.site_id
            periodes = lu["periodes"].get(sid, [])
            v = N.calculer_site(s, lu["mesures"].get((sid, debut, fin)) or {}, T._k_paires_dates(periodes, sid, lu["mesures"], params),
                                N.paires_acm(periodes, sid, lu["mesures"], params), T._factures_site(s, debut), nb_j, debut, params)
            r.diagnostic = {**(r.diagnostic or {}), "v12": v, "cible": cible_en_json(lues[s.pk])}
        d = sources_lot(batch)
        c = d["cible"]
        self.dire(f"  Données reçues : ACM {d['acm']['donnees']} · Grid {d['grid']['donnees']} · historique {d['historique']['donnees']} · "
                  f"cible {c['donnees']} (dont {c['origines'].get('DERNIER_CONNU', 0)} avec le dernier load connu)"
                  + (" · sans cible : " + ", ".join(f"{k} {n}" for k, n in c["motifs"].items()) if c["motifs"] else ""))
        if enregistrer:
            for i in range(0, len(res), 500):
                EstimationResult.objects.bulk_update(res[i:i + 500], ["diagnostic"])
            batch.rapport = {**(EstimationBatch.objects.values_list("rapport", flat=True).get(pk=batch.pk) or {}), "factures_m1": f1}
            batch.save(update_fields=["rapport"])

        for libelle, seulement in (("factures certifiées", True), ("toutes les factures du mois", False)):
            c = N.comparer_lot(res, _factures_du_mois(sites, y, m, certifiees_seulement=seulement))
            a, b = c["factures"]["actuel"], c["factures"]["nouveau"]
            if not a["nb_sites"]:
                self.dire(f"  Face aux {libelle} : aucune pour ce mois.")
                continue
            self.dire(f"  Face aux {libelle} ({a['nb_sites']} sites) — sites justes à ±10 % : actuel {_pct(a['part_10pct'])} → "
                      f"nouveau {_pct(b['part_10pct'])} · écart total : {_pct(a['biais'], True)} → {_pct(b['biais'], True)} · "
                      f"écart médian : {_pct(a['ecart_median'])} → {_pct(b['ecart_median'])}")
            for e in c["par_etape"]:
                if e["nouveau"]["nb_sites"]:
                    self.dire(f"      {e['etape']:3} {e['sites']:5} sites · actuel {_pct(e['actuel']['part_10pct']):>6} · nouveau "
                              f"{_pct(e['nouveau']['part_10pct']):>6} · score annoncé {e['score_moyen']}")
        t = c["totaux"]
        esp = lambda x: "n.d." if x is None else f"{x:,.0f}".replace(",", " ")  # noqa: E731
        self.dire(f"  Total : {esp(t['actuel_kwh'])} → {esp(t['nouveau_kwh'])} kWh ({t['sites_kwh']} sites) · "
                  f"{esp(t['actuel_montant'])} → {esp(t['nouveau_montant'])} F ({t['sites_montant']} sites) · "
                  f"justesse attendue du nouveau calcul : {c['score_attendu'] if c['score_attendu'] is not None else 'n.d.'}")
        self.dire("  À revoir : " + (", ".join(f"{k} {n}" for k, n in c["a_revoir"].items()) or "rien"))
        return [{"mois": f"{y}-{m:02d}", **{k: x for k, x in s.items() if k != "detail"}} for s in c["sites"]]

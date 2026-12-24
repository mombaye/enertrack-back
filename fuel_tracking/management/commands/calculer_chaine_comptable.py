"""Chaîne comptable (addendum v1.2.1) : calcul du mois, en base ou à blanc, et rapport.

    python manage.py calculer_chaine_comptable                      # premier mois non envoyé à la Finance, enregistré
    python manage.py calculer_chaine_comptable --mois 2026-12 --dry-run --detail 20

Lecture seule sur les sources (ENOC, Mongo, Snowflake). --dry-run n'écrit rien en base."""
from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from fuel_tracking.services import chaine_comptable as CC


def _l(v) -> str:
    return "n.d." if v is None else f"{v:,.1f} L".replace(",", " ").replace(".", ",")


class Command(BaseCommand):
    help = "Calcule les bilans terrain et les lignes Finance d'un mois (addendum v1.2.1)."

    def add_arguments(self, p):
        p.add_argument("--mois", help="AAAA-MM (défaut : premier mois non envoyé)")
        p.add_argument("--dry-run", action="store_true", help="calculer sans rien enregistrer")
        p.add_argument("--site", action="append", help="limiter à un ou plusieurs sites")
        p.add_argument("--detail", type=int, default=0, help="afficher N lignes de sites (les plus grosses régularisations)")

    def handle(self, *a, **o):
        mois = o["mois"] or CC.mois_ouvert()
        if not mois:
            raise CommandError("Import de démarrage (importer_cloture_s5) non fait.")
        try:
            r = CC.calculer_mois(mois, site_ids=o["site"], persister=not o["dry_run"])
        except CC.ChaineIndisponible as e:
            raise CommandError(str(e))
        t, k = r["totaux"], r["controles"]
        w = self.stdout.write
        w(f"Chaîne comptable {mois}{' (à blanc)' if o['dry_run'] else ''} : {r['sites']} sites")
        for cle, lib in (("stock_debut_l", "Stock au 1er (SF_c N−1)"), ("livraisons_l", "Livraisons"), ("rajouts_retraits_l", "Rajouts / retraits"),
                         ("pertes_l", "Pertes qualifiées"), ("pertes_regularisees_l", "Pertes régularisées"),
                         ("conso_courante_l", "Conso courante"), ("regularisation_cloture_l", "Régularisation N−1"),
                         ("conso_declaree_l", "Conso déclarée"), ("stock_fin_l", "Stock au dernier jour (SF_c N)"),
                         ("pertes_sites_solaires_l", "Pertes sites pur solaire")):
            w(f"  {lib:<32} {_l(t.get(cle))}")
        w(f"Statuts du stock au dernier jour : {r['statuts_stock']}")
        w(f"Confiance : {r['confiance']}")
        w(f"Certification (compteur unique) : {r['certification']}")
        po = r["periodes_ouvertes"]
        w(f"Périodes ouvertes : {po['sites']} sites, {_l(po['conso_estimee_non_certifiee_l'])} estimés non certifiés, "
          f"{po['alertes_45j']} au-delà de 45 j")
        w(f"Contrôles : bouclage {'OK' if k['bouclage_ligne']['ok'] else 'KO ' + str(k['bouclage_ligne']['sites'][:10])} ; "
          f"continuité {'OK' if k['continuite']['ok'] else 'KO ' + str(k['continuite']['sites'][:10])} ; "
          f"cumul {'OK' if k['cumul']['ok'] else 'KO'} (déclaré {_l(k['cumul'].get('declare_l'))}, attendu {_l(k['cumul'].get('attendu_l'))}, "
          f"mesuré {_l(k['cumul'].get('mesure_l'))}, estimé {_l(k['cumul'].get('estime_l'))}) ; "
          f"commentaires manquants {k['commentaires_manquants']['nb']} ; non calculables {k['non_calculables']['nb']}")
        w("Envoi Finance : " + ("BLOQUÉ" if r["bloquant"] else "possible (contrôles OK)"))
        if o["detail"]:
            for x in sorted(r["lignes"], key=lambda x: -abs(x.get("regularisation_cloture_l") or 0))[:o["detail"]]:
                w(f"  {x['site_id']:<12} début {_l(x.get('stock_debut_l'))} liv {_l(x.get('livraisons_l'))} "
                  f"régul {_l(x.get('regularisation_cloture_l'))} déclarée {_l(x.get('conso_declaree_l'))} "
                  f"fin {_l(x.get('stock_fin_l'))} [{x.get('libelle_statut')}, {x.get('confiance') or '-'}]")

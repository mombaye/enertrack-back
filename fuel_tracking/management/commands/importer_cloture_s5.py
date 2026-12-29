"""Import de démarrage des deux chaînes de stock (addendum v1.2.1 § 4.7, lot S5).

    python manage.py importer_cloture_s5 /chemin/Import_S5_cloture_novembre_2026.xlsx --dry-run
    python manage.py importer_cloture_s5 /chemin/Import_S5_cloture_novembre_2026.xlsx
    python manage.py importer_cloture_s5 --annuler            # tant que décembre n'est pas envoyé à la Finance
"""
from django.core.management.base import BaseCommand, CommandError

from fuel_tracking.services import import_cloture_s5 as s5


def _l(v) -> str:
    return f"{v:,.1f} L".replace(",", " ").replace(".", ",")


class Command(BaseCommand):
    help = "Importe la clôture Excel de démarrage : stock figé au dernier jour (CM) et borne terrain (CE, CK)."

    def add_arguments(self, parser):
        parser.add_argument("fichier", nargs="?")
        parser.add_argument("--mois", default="2026-11", help="Mois de la clôture importée (AAAA-MM).")
        parser.add_argument("--dry-run", action="store_true", help="Contrôle seulement, rien n'est enregistré.")
        parser.add_argument("--annuler", action="store_true", help="Retire l'import du mois.")
        parser.add_argument("--sans-controle-enoc", action="store_true")
        parser.add_argument("--detail", type=int, default=15, help="Nombre de lignes de détail affichées par liste.")

    def handle(self, *args, **o):
        w = self.stdout.write
        try:
            if o["annuler"]:
                r = s5.annuler(o["mois"])
                w(self.style.WARNING(f"Import {o['mois']} retiré : {r['figes_supprimes']} stocks figés, "
                                     f"{r['demarrages_supprimes']} départs supprimés."))
                return
            if not o["fichier"]:
                raise CommandError("Indiquer le fichier à importer.")
            r = s5.importer(o["fichier"], o["mois"], dry_run=o["dry_run"], controle_enoc=not o["sans_controle_enoc"])
        except s5.ImportS5Erreur as e:
            raise CommandError(str(e))
        n = o["detail"]
        w(self.style.MIGRATE_HEADING(f"Import S5 — clôture {r['mois']}" + ("  [DRY-RUN : rien n'est enregistré]" if r["dry_run"] else "")))
        w(f"  Lignes lues ............. {r['lignes']}  (créées {r['crees']}, mises à jour {r['mis_a_jour']}, "
          f"inchangées {r['inchanges']} ; stocks figés créés {r['figes_crees']})")
        w(f"  Stock figé au dernier jour (CM) ... {_l(r['total_cm_l'])}   ← doit valoir le total envoyé à la Finance")
        w(f"  Stock relevé (CK) ............. {_l(r['total_ck_l'])}")
        w(f"  Total livré du mois (BG) ...... {_l(r['total_bg_l'])}")
        if r.get("total_fb_l") is not None:
            w(f"  Conso du mois reçue par la Finance (FB) {_l(r['total_fb_l'])}")
        lf = r.get("lignes_finance") or {}
        if lf:
            w(f"  Lignes Finance verrouillées ... {lf.get('creees', 0)} créée(s), {lf.get('deja_verrouillees', 0)} déjà verrouillée(s)")
            for x in lf.get("ecarts") or []:
                w(self.style.WARNING(f"    - écart : {x}"))
        if r.get("sites_ck_a_fiabiliser") is not None:
            w(f"  Stocks relevés « à fiabiliser » : {r['sites_ck_a_fiabiliser']} site(s), borne de départ estimée, bilan non certifiable")
        w(f"  Livraisons déjà déclarées ..... {_l(r['total_declarees_l'])} (à ne pas recompter le mois suivant)")
        w(f"  Relevés avant / au / après le dernier jour : {r['releves_avant_j']} / {r['releves_au_j']} / {r['releves_apres_j']}")
        w(f"  Sites avec stock ou livraisons : {r['sites_avec_stock_ou_flux']} ; sites sans GE ni cuve : {r['sites_sans_cuve']}")
        inc = r["sites_inconnus_referentiel"]
        w(f"  Sites inconnus du référentiel : {len(inc)}" + (f" ({', '.join(inc[:n])}{' …' if len(inc) > n else ''})" if inc else ""))
        if r["doublons_ignores"]:
            w(f"  Doublons identiques ignorés : {len(r['doublons_ignores'])} ({', '.join(r['doublons_ignores'][:n])})")
        dr = r.get("depart_remplace") or {}
        if dr:
            w(f"  Calcul provisoire du mois retiré : {dr.get('bilans_retires', 0)} bilan(s), {dr.get('lignes_retirees', 0)} ligne(s) Finance")
            for cle, lib in (("decisions_retirees", "décision(s) du validateur à reprendre"), ("commentaires_retires", "commentaire(s) retiré(s)")):
                xs = dr.get(cle) or []
                if xs:
                    w(self.style.WARNING(f"  {len(xs)} {lib} (gardées au journal) :"))
                    for x in xs[:n]:
                        w(f"    - {x}")
        w(f"  Alertes (valeurs importées telles quelles) : {len(r['alertes'])}")
        for a in r["alertes"][:n]:
            w(f"    - {a}")
        c = r.get("controle_enoc")
        if c is not None:
            if not c.get("disponible"):
                w(self.style.WARNING(f"  Contrôle ENOC indisponible {c.get('motif', '')}"))
            else:
                w(f"  Contrôle ENOC, relevé après le dernier jour : {len(c['apres_j'])} site(s) où les livraisons ENOC "
                  "du 1er au relevé diffèrent de la colonne « déjà déclarées »")
                for x in c["apres_j"][:n]:
                    w(f"    - {x['site_id']} (relevé {x['ce']}) : fichier {_l(x['fichier_l'])}, ENOC {_l(x['enoc_l'])}")
                tot = sum(x["livraisons_ce_j_l"] for x in c["avant_j"])
                w(f"  Contrôle ENOC, relevé avant le dernier jour : {len(c['avant_j'])} site(s) livrés entre le relevé et "
                  f"le dernier jour ({_l(tot)}) — non déclarés : ressortiront en régularisation, à voir avec le Fuel Manager")
                for x in c["avant_j"][:n]:
                    w(f"    - {x['site_id']} (relevé {x['ce']}) : {_l(x['livraisons_ce_j_l'])}")
        w(self.style.SUCCESS("Contrôle terminé (rien d'enregistré)." if r["dry_run"] else "Import enregistré."))

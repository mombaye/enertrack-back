"""Données manquantes d'un mois, thème par thème, avec les sites et ce qu'il faut demander. LECTURE SEULE : rien n'est écrit en base.

    python manage.py audit_donnees_fuel [--mois 2026-12] [--exemples 10] [--xlsx data_imports/audit_donnees_fuel_2026-12.xlsx] [--csv liste.csv]

--mois     : AAAA-MM (défaut : premier mois pas encore envoyé à la Finance).
--exemples : nombre de sites cités par ligne à l'écran (la liste complète est dans le classeur).
--xlsx     : classeur : « Résumé », « À collecter » (priorités 1 à 3), puis une feuille par thème.
--csv      : toutes les lignes, une par site et par donnée manquante."""
import csv
import re
from datetime import date
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from fuel_tracking.services import donnees_manquantes as DM

MOIS = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre")


def _n(v) -> str:
    return "n.d." if v is None else f"{v:,.0f}".replace(",", " ")


class Command(BaseCommand):
    help = "Audit lecture seule : données manquantes du mois côté Fuel, et à qui les demander."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default=None, help="AAAA-MM (défaut : premier mois pas encore envoyé à la Finance)")
        parser.add_argument("--exemples", type=int, default=10, help="Sites cités par ligne à l'écran")
        parser.add_argument("--xlsx", default=None, help="Chemin du classeur Excel à écrire")
        parser.add_argument("--csv", default=None, help="Chemin du fichier CSV à écrire")

    def handle(self, *args, **o):
        from fuel_tracking.services import chaine_comptable as CC

        mois = o["mois"] or CC.mois_ouvert() or f"{timezone.localdate():%Y-%m}"
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", mois):
            raise CommandError("--mois attend AAAA-MM")
        for k in ("xlsx", "csv"):      # dit avant le calcul, pas après
            if o[k] and not Path(o[k]).resolve().parent.is_dir():
                raise CommandError(f"--{k} : dossier introuvable ({Path(o[k]).parent})")
        r = DM.collecter(mois)
        self.ecran(r, max(o["exemples"], 0))
        if o["xlsx"]:
            Path(o["xlsx"]).write_bytes(DM.excel(r))
            self.stdout.write(f"\nClasseur : {o['xlsx']} ({len(r['lignes'])} lignes)")
        if o["csv"]:
            with open(o["csv"], "w", newline="", encoding="utf-8-sig") as f:
                e = csv.writer(f, delimiter=";")
                e.writerow([lib for _, lib in DM.COLONNES])
                e.writerows([DM._sur(x.get(k)) for k, _ in DM.COLONNES] for x in r["lignes"])
            self.stdout.write(f"\nListe CSV : {o['csv']} ({len(r['lignes'])} lignes)")

    def ecran(self, r: dict, n: int):
        w, s = self.stdout.write, r["synthese"]
        a, m = map(int, s["mois"].split("-"))
        jour = lambda x: f"{date.fromisoformat(x):%d/%m/%Y}" if x else "n.d."  # noqa: E731
        w(f"== DONNÉES MANQUANTES, {MOIS[m - 1]} {a} (au {jour(s['au'])}) ==")
        w(f"Mois en cours : jour {s['jour']} sur {s['jours_mois']}." if s["en_cours"] else "Mois terminé." if s["termine"] else "Mois pas encore commencé.")
        if s["calculable"]:
            w(f"Calcul : {s['origine']}.")
            w(f"Heures de marche en base jusqu'au {jour(s['heures_au'])}. Relevé de fin de mois attendu entre le {jour(s['releves_du'])} et le {jour(s['releves_au'])}.")
            w(f"Sites suivis : {_n(s['sites_suivis'])} ; avec une conso : {_n(s['sites_calcules'])} ; non calculables : {_n(s['sites_non_calculables'])}"
              + (f" (dont {s['sites_non_calculables_sans_ge']} sans GE ni cuve)" if s["sites_non_calculables_sans_ge"] else "") + f" ; sans aucun manque : {_n(s['sites_complets'])}")
            w(DM.certification(s))
        else:
            w(f"MOIS NON CALCULABLE : {s['motif']}")
        w("\nEnvoi à la Finance : " + ("mois déjà envoyé" if s["envoye"] else "possible" if not s["blocages_envoi"] else "pas possible aujourd'hui"))
        for b in s["blocages_envoi"]:
            w(f"  - {b}")
        w("\nPar priorité :")
        for p, x in s["par_priorite"].items():
            w(f"  P{p} {x['libelle']} : {_n(x['lignes'])} ligne(s), {_n(x['sites'])} site(s)")
        for i, x in enumerate(r["sections"]):
            w(f"\n{i}. {x['titre'].upper()} : " + (f"n.d., {x['nd']}" if x["nd"] else f"{_n(x['sites'])} site(s)" if x["sites"] else
                                                 f"{x['lignes']} point(s)" if x["lignes"] else "rien ne manque"))
            for t in x["resume"]:
                w(f"   {t}")
            detail = x["cle"] in (DM.BLOCAGES, DM.FICHIERS)
            for g in [] if detail else x["genres"]:
                w(f"   P{g['priorite']} {g['genre']} : {_n(g['sites'])} site(s)" + (f", {g['lignes']} lignes" if g["lignes"] > g["sites"] else "")
                  + (f", {_n(g['litres'])} L" if g["litres"] else ""))
                if n and g["exemples"] and g["priorite"] <= 3:      # informations : sites dans le classeur seulement
                    w("      " + ", ".join(g["exemples"][:n]) + (f" … et {len(g['exemples']) - n} autre(s)" if len(g["exemples"]) > n else ""))
            if detail:        # peu de lignes : chacune est donnée avec sa raison
                ls = [y for y in r["lignes"] if y["theme"] == x["cle"]]
                for y in ls[:max(n, 1)]:
                    w(f"   P{y['priorite']} " + (f"{y['site_id']} : " if y["site_id"] else "") + y["donnee"]
                      + "".join(f" ; {z}" for z in (y["derniere_valeur"], jour(y["derniere_date"]) if y["derniere_date"] else None, y["detail"]) if z)
                      + f" → {y['consequence']} ({y['qui']})")
                if len(ls) > max(n, 1):
                    w(f"   … et {len(ls) - max(n, 1)} autre(s) dans le classeur")
        w("\nDernière donnée reçue par source :")
        for x in r["sources"]:
            if x["derniere_date"] is None and x["type"] != "direct" or x["type"] == "synchronisation":
                continue
            w(f"  {x['source']} : {jour(x['derniere_date'])}" + (f" ; {_n(x['sites_mois'])} site(s) dans le mois" if x["sites_mois"] is not None else "")
              + (f" ; couvre {x['couvre']}" if x["couvre"] else "") + (f" ; {x['detail']}" if x["detail"] else ""))
        for lib, typ in (("Aucun fichier reçu", "fichier"), ("Aucune donnée en base", "base")):
            noms = [x["source"] for x in r["sources"] if x["type"] == typ and x["derniere_date"] is None]
            if noms:
                w(f"  {lib} : {', '.join(noms)}")
        sync = [f"{x['source']} ({x['detail'].split(' · ')[-1]}{', ' + jour(x['derniere_date']) if x['derniere_date'] else ''})"
                for x in r["sources"] if x["type"] == "synchronisation"]
        if sync:
            w("  Synchronisations : " + " ; ".join(sync))
        if r["avertissements"]:
            w("\nÀ savoir :")
            for x in r["avertissements"]:
                w(f"  ! {x}")
        w("\nLecture seule : rien n'a été enregistré en base.")

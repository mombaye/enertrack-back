"""Simulation LECTURE SEULE de la « Variation de stock » du Suivi Carburant > Consommations, étape par étape.

Refait le calcul de l'écran pour un mois avec les règles actuelles (E0), puis avec des variantes qui changent UNE règle
(Fuel Sensor selon la fiabilité calculée au lieu du fichier « Fiabilité capteurs », intervalle R-10) ; affiche aussi pourquoi
le Fuel Sensor est écarté, pour voir combien de sites deviennent calculables et si la variation de stock
reste cohérente avec la conso théorique. Rien n'est écrit (ni base, ni Snowflake, ni ENOC) ; les réglages ne sont changés que
le temps du calcul (override_settings) : l'application n'est pas modifiée. Sert à préparer la décision du Fuel Manager.

    python manage.py simuler_variation_stock --mois 2026-11
"""
import calendar
import copy
import statistics
from collections import Counter
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.test import override_settings

from fuel_tracking.services import stock_initial_sources as S
from fuel_tracking.services.closing_kpis import analyse_synthese

# Variantes, chacune comparée aux règles actuelles (E0) ; une seule règle change par variante
ETAPES = [
    ("E0  Règles actuelles (réglages du serveur)", {}),
    ("E1  Fuel Sensor selon la fiabilité CALCULÉE ≥ 90 % (règle du 10/12) au lieu du fichier « Fiabilité capteurs »",
     {"FUEL_FMS_FINAL_REGLE": "CALCUL", "FUEL_FMS_SEUIL_AUTO_PCT": 90}),
    ("E2  Fuel Sensor selon la fiabilité calculée ≥ 80 %", {"FUEL_FMS_FINAL_REGLE": "CALCUL", "FUEL_FMS_SEUIL_AUTO_PCT": 80}),
    ("E3  Fuel Sensor selon la fiabilité calculée ≥ 70 %", {"FUEL_FMS_FINAL_REGLE": "CALCUL", "FUEL_FMS_SEUIL_AUTO_PCT": 70}),
    ("E4  Règles actuelles + intervalle accepté de 7 à 60 j", {"FUEL_PARAM_INTERVAL_MIN_D": 7, "FUEL_PARAM_INTERVAL_MAX_D": 60}),
    ("E5  A : ponction comptée seulement une fois faite (statut « done »)", {"FUEL_PONCTION_FAITES_SEULEMENT": True}),
    ("E6  Sans B : relevé estimé (cm converti) gardé même s'il rend la variation négative (ancienne règle)",
     {"FUEL_ESTIME_INCOHERENT_ECARTE": False}),
    ("E7  A + sans B", {"FUEL_PONCTION_FAITES_SEULEMENT": True, "FUEL_ESTIME_INCOHERENT_ECARTE": False}),
    ("E8  C : cm des tickets ENOC convertis avec la cuve (litres inutilisables ou = quantité livrée)", {"FUEL_ENOC_CM_CONVERTI": True}),
    ("E9  D : relevé ENOC le plus récent UTILISABLE (gardiennage / refueling)", {"FUEL_ENOC_PLUS_RECENT_VALABLE": True}),
    ("E10 C + D", {"FUEL_ENOC_CM_CONVERTI": True, "FUEL_ENOC_PLUS_RECENT_VALABLE": True}),
    ("E11 P1 : ticket clôturé, niveau avant + quantité livrée (estimé avec réserve)", {"FUEL_ENOC_AVANT_PLUS_LIVRE": True}),
    ("E12 P3 : cm des tickets convertis, volume géométrique si plaque inconnue ou écart ≤ 15 %", {"FUEL_ENOC_CM_GEOMETRIQUE": True}),
    ("E13 P1 + P3 (validées par le Fuel Manager le 15/12/2026)", {"FUEL_ENOC_AVANT_PLUS_LIVRE": True, "FUEL_ENOC_CM_GEOMETRIQUE": True}),
    ("E14 F : stock du Fuel Sensor écarté s'il rend la variation négative (stock qui monte sans livraison)",
     {"FUEL_FMS_INCOHERENT_ECARTE": True}),
    ("E15 Sans les tickets validés non clôturés (ancienne règle : seuls les tickets clôturés sont des livraisons)",
     {"FUEL_ENOC_VALIDEES_COMPTEES": False}),
    ("E16 Tickets validés non clôturés comptés + F", {"FUEL_ENOC_VALIDEES_COMPTEES": True, "FUEL_FMS_INCOHERENT_ECARTE": True}),
    ("E17 Relevé de fin cherché du J−30 au J+10 autour de la fin du mois (au lieu de J−15 / J+5)", {"FUEL_PARAM_END_WINDOW": (-30, 10)}),
    ("E18 E17 + Fuel Sensor à 70 % de fiabilité", {"FUEL_PARAM_END_WINDOW": (-30, 10), "FUEL_FMS_FINAL_REGLE": "CALCUL",
                                                   "FUEL_FMS_SEUIL_AUTO_PCT": 70}),
    ("E19 Tickets validés non clôturés écartés si une livraison clôturée existe à ±5 j (doublons)", {"FUEL_ENOC_VALIDEES_DOUBLON_JOURS": 5}),
    ("E20 E19 + relevé de fin du J−30 au J+10", {"FUEL_ENOC_VALIDEES_DOUBLON_JOURS": 5, "FUEL_PARAM_END_WINDOW": (-30, 10)}),
    ("E21 Sans la méthode du Fuel Manager (ancienne règle du stock de fin ENOC)", {"FUEL_ENOC_METHODE_FM": False}),
]


def court(m):
    m = (m or "").split(" du ")[0].split(" (")[0]
    return m[:80]


def resume(titre, rows):
    av = [r.get("analyse_variation") or {} for r in rows]
    calc = [a for a in av if a.get("variation_l") is not None]
    both = [a for a in calc if a.get("conso_theorique_retenue_l") is not None]
    neg = [a for a in both if a["variation_l"] < 0]
    pos = [a for a in both if a["variation_l"] >= 0]
    st = sum(a["conso_theorique_retenue_l"] for a in both)
    sv = sum(a["variation_l"] for a in both)
    st_p = sum(a["conso_theorique_retenue_l"] for a in pos)
    sv_p = sum(a["variation_l"] for a in pos)
    fin = [(r.get("stock_final_sources") or {}) for r in rows]
    g = {x["cle"]: x["sites"] for x in analyse_synthese(rows)["groupes"]}
    rat = [a["variation_l"] / a["conso_theorique_retenue_l"] for a in pos if a["conso_theorique_retenue_l"] > 0]
    print(f"\n{titre}")
    print(f"  Stock de fin trouvé : {sum(1 for x in fin if x.get('retenue_l') is not None)} sites "
          f"(source : {dict(Counter(x.get('source') for x in fin if x.get('retenue_l') is not None))})")
    print(f"  Variation calculable : {len(calc)} / {len(rows)} sites — conformes {g.get('certifies')}, en alerte {g.get('alerte')}, "
          f"non calculables {g.get('non_calculables')}, sans théorique {g.get('sans_theorique')}")
    if both:
        print(f"  Même périmètre ({len(both)} sites) : Σ théorique {st:,.0f} L | Σ variation {sv:,.0f} L | variation = "
              f"{100 * sv / st:.0f} % de la théorie".replace(",", " ") if st else "")
        print(f"  Sans les {len(neg)} variations négatives ({sum(a['variation_l'] for a in neg):,.0f} L) : Σ théorique {st_p:,.0f} L | "
              f"Σ variation {sv_p:,.0f} L | {100 * sv_p / st_p:.0f} %".replace(",", " ") if st_p else "")
        if rat:
            print(f"  Ratio variation / théorique par site (hors négatives) : médiane {statistics.median(rat):.2f}")
    ecartes = sum(1 for r in rows for k in ("stock_initial_sources", "stock_final_sources") if (r.get(k) or {}).get("estime_ecarte_l") is not None)
    if ecartes:
        print(f"  Relevés estimés écartés (option B) : {ecartes}")
    fms_ko = [(r, b) for r in rows for k in ("stock_initial_sources", "stock_final_sources")
              for b in [(r.get(k) or {})] if b.get("fms_incoherent_ecarte_l") is not None]
    if fms_ko:
        print(f"  Stocks Fuel Sensor écartés (option F) : {len(fms_ko)} — site : stock initial / entrées ENOC / Fuel Sensor écarté")
        for r, b in sorted(fms_ko, key=lambda x: x[0]["site_id"]):
            rv = r.get("ravitaillement") or {}
            ent = sum(float(rv.get(k) or 0) for k in ("eydon_l", "carte_total_l", "ajout_l"))
            ini = (r.get("stock_initial_sources") or {}).get("retenue_l")
            print(f"    {r['site_id']:10} : {('n.d.' if ini is None else f'{float(ini):.0f}'):>6} / {ent:6.0f} / "
                  f"{float(b['fms_incoherent_ecarte_l']):6.0f} L")
    g = [r["ravitaillement"] for r in rows if (r.get("ravitaillement") or {}).get("nb_validees_non_cloturees")]
    if g:
        print(f"  Entrées venant de tickets validés non clôturés (quantité approuvée) : {sum(x['nb_validees_non_cloturees'] for x in g)} "
              f"tickets, {sum(x['dont_validees_non_cloturees_l'] for x in g):,.0f} L sur {len(g)} sites".replace(",", " "))
    avec_fs = [x for x in fin if x.get("fms_l") is not None]
    print(f"  Fuel Sensor : niveau lu à la date de fin pour {len(avec_fs)} sites, retenu pour "
          f"{sum(1 for x in fin if x.get('source') == S.SRC_FMS)} ; raisons d'écart :")
    for m, n in Counter((x.get("fms_ecarte_motif")
                         or ("écarté par l'option F (stock qui monte sans livraison)" if x.get("fms_incoherent_ecarte_l") is not None
                             else "—")).replace("Fuel Sensor écarté : ", "").split(" (règle")[0][:90]
                        for x in avec_fs if x.get("source") != S.SRC_FMS).most_common(4):
        print(f"    {n:5d}  {m}")
    # 16/12/2026 : pourquoi le programme n'a pas trouvé de stock de fin (mois sans fichier de clôture : mesure à la date de fin)
    nd = [b for b in fin if b.get("retenue_l") is None]
    if nd:
        def pourquoi(b):
            if not b.get("date"):
                return "date de fin absente (aucun relevé initial ni bilan)"
            if b.get("fms_incoherent_ecarte_l") is not None or b.get("estime_ecarte_l") is not None:
                return "mesure écartée car elle rend la variation négative (options B / F)"
            if b.get("hors_capacite_motifs"):
                return "mesure hors capacité de la cuve"
            fs, enoc = b.get("fms_l") is not None, (b.get("releve_enoc") or {}).get("releve") is not None or b.get("gardiennage_l") is not None
            if fs and enoc:
                return "Fuel Sensor écarté (fiabilité) et relevé ENOC inutilisable"
            if fs:
                return "Fuel Sensor lu mais écarté (fiabilité < seuil), aucun relevé ENOC"
            if enoc:
                return f"relevé ENOC inutilisable ({court(b.get('enoc_ecarte_motif')) or 'motif n.d.'})"
            return "aucune mesure à la date de fin (ni Fuel Sensor, ni relevé ENOC)"
        print(f"  Stock de fin n.d. : {len(nd)} sites — pourquoi :")
        for m, n in Counter(pourquoi(b) for b in nd).most_common(8):
            print(f"    {n:5d}  {m}")
    fm = [r for r in rows if (r.get("stock") or {}).get("date_final_fm")]
    if fm:
        calc = Counter(((r.get("stock_final_sources") or {}).get("releve_enoc") or {}).get("releve", {}).get("calcul")
                       for r in fm if (r.get("stock_final_sources") or {}).get("source") == S.SRC_REFUEL)
        print(f"  Méthode du Fuel Manager : stock de fin pris au dernier ticket ENOC pour {len(fm)} sites ({dict(calc)})")
    dbl = [r.get("ravitaillement") or {} for r in rows]
    dbl = [x for x in dbl if x.get("validees_doublons_refs")]
    if dbl:
        print(f"  Tickets validés écartés comme doublons : {sum(len(x['validees_doublons_refs']) for x in dbl)} tickets  "
              f"{sum(x['validees_doublons_ecartees_l'] for x in dbl):,.0f} L sur {len(dbl)} sites".replace(",", " "))
    print("  Principales raisons restantes du « non calculable » :")
    for m, n in Counter(court(a.get("variation_motif")) for a in av if a.get("variation_l") is None).most_common(5):
        print(f"    {n:5d}  {m}")



class Command(BaseCommand):
    help = "Simulation lecture seule de la variation de stock d'un mois, règle par règle (aucune écriture)."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-11", help="Mois AAAA-MM (défaut 2026-11)")
        parser.add_argument("--etapes", default=None,
                            help="Étapes à lancer, ex. E0,E5 (défaut : toutes). Une étape à la fois limite la mémoire utilisée.")

    def handle(self, *args, **o):
        from fuel_tracking.views_comparison import _cached_build

        try:
            y, m = (int(x) for x in o["mois"].split("-"))
            a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        except ValueError as exc:
            raise CommandError("--mois attendu au format AAAA-MM") from exc
        base = _cached_build(a, b, {"date_debut": a.isoformat(), "date_fin": b.isoformat()})["rows"]
        print(f"Mois {a:%m/%Y} — sites du tableau : {len(base)}")
        from django.conf import settings

        from fuel_tracking.services import fiabilite_capteurs as FC

        st = FC.statuts()
        fichier = next(iter(st.values()), {}).get("fichier") if st else None
        c = Counter({True: "Oui", False: "Non"}.get(v.get("fuel_sensor"), "vide") for v in st.values())
        print(f"Fichier « Fiabilité capteurs » retenu : {fichier or 'aucun'} — {len(st)} sites (Oui {c['Oui']}, Non {c['Non']}, "
              f"vide {c['vide']}) ; règle FUEL_FMS_FINAL_REGLE={S.fms_final_regle()}, "
              f"FUEL_FMS_EXIGER_TAUX={bool(getattr(settings, 'FUEL_FMS_EXIGER_TAUX', False))}")
        import gc
        import sys

        voulues = {x.strip().upper() for x in o["etapes"].split(",")} if o.get("etapes") else None
        etapes = [(t, c) for t, c in ETAPES if voulues is None or t.split()[0].upper() in voulues]
        if not etapes:
            raise CommandError(f"Aucune étape parmi {', '.join(t.split()[0] for t, _ in ETAPES)}")
        for titre, cfg in etapes:
            rows = copy.deepcopy(base)
            with override_settings(**cfg):
                S.enrich(rows, fetch=True)   # lectures seules (ENOC / Snowflake), mêmes fonctions que l'écran
            resume(titre, rows)
            sys.stdout.flush()
            del rows   # une étape à la fois en mémoire (15/12/2026 : processus tué, exit 137, sur le serveur)
            gc.collect()
        print("\nRien n'a été modifié. Envoyer cette sortie pour choisir, avec le Fuel Manager, les assouplissements à appliquer.")

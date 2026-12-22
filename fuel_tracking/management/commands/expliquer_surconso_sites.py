# fuel_tracking/management/commands/expliquer_surconso_sites.py
"""
EXPLICATION SIMPLE DE LA CONSOMMATION D'UNE LISTE DE SITES — LECTURE SEULE (rien n'est écrit, aucune synchro déclenchée).

Pour chaque site, relit la ligne du Suivi Conso Fuel du mois (même calcul que l'écran) et l'explique en clair :
groupe électrogène, temps de marche, charge, CPH, consommation théorique, variation de stock, capteur de cuve, livraisons,
puis une ou plusieurs PISTES qui expliquent l'écart. Aucun montant en argent. Une donnée absente est écrite « n.d. », jamais 0.

Les pistes sont une aide à la lecture (affichage seulement) : elles ne changent aucun statut ni aucun calcul.
Pas de données d'alarmes moteur ni de sessions contrôleur dans EnerTrack : elles ne sont pas utilisées.

  python manage.py expliquer_surconso_sites [SITE ...] [--mois 2026-11] [--csv /tmp/explications.csv]
  (sans SITE : TMB_0266 THS_0849 THS_1605 DKR_2651 DBL_2437 KLK_1584)
"""
from __future__ import annotations

from datetime import date, timedelta
from unittest import mock

from django.core.management.base import BaseCommand

SITES_DEFAUT = ["TMB_0266", "THS_0849", "THS_1605", "DKR_2651", "DBL_2437", "KLK_1584"]
CHARGE_FAIBLE = 0.30          # repère de lecture seulement (pas une règle de calcul)
ECART_CAPTEUR_PROCHE = 0.15   # capteur « proche » de la théorique : ± 15 %


def _n(v, unite="", dec=0):
    if v is None:
        return "n.d."
    try:
        return f"{float(v):,.{dec}f}".replace(",", " ") + (f" {unite}" if unite else "")
    except (TypeError, ValueError):
        return str(v)


def _f(v):
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def pistes(r: dict) -> list[str]:
    """Pistes d'explication, de la plus probable à la moins probable, à partir des seules valeurs de la ligne."""
    e = r.get("estimation_theorique") or {}
    av = r.get("analyse_variation") or {}
    rv = r.get("ravitaillement") or {}
    theo, var = _f(av.get("conso_theorique_retenue_l")), _f(av.get("variation_l"))
    capteur = _f(e.get("conso_fuel_sensor_l"))
    charge = _f(e.get("taux_charge"))
    out: list[str] = []

    if theo is None or var is None:
        out.append("Comparaison impossible : " + (av.get("alerte_motif") or av.get("motif") or "théorique ou variation absente") + ".")
        return out
    if var < 0:
        out.append("Variation négative : le stock final est plus haut que ce qui est entré — relevé de stock ou livraison manquante à vérifier.")
        return out
    sur = var - theo
    if sur <= (_f(av.get("tolerance_l")) or 0):
        out.append(f"Pas de surconsommation sur ce mois : variation {_n(var, 'L')} pour une théorique de {_n(theo, 'L')} (dans la tolérance).")
        return out

    if e.get("tm_compteur_a_verifier") or e.get("tm_terrain_controle") == "En écart" or e.get("tm_sources_ecartees"):
        detail = e.get("tm_compteur_motif") or e.get("tm_terrain_controle_motif") or ", ".join(e.get("tm_sources_ecartees") or [])
        out.append(f"Temps de marche douteux ({detail}) : si le GE a tourné plus que le temps retenu, la théorique est trop basse.")
    if e.get("prp_motif") or e.get("cph_extrapolation"):
        out.append("Modèle de GE ou courbe CPH incertains (" + (e.get("prp_motif") or "CPH hors de la courbe du modèle, extrapolé") + ") : la théorique est moins fiable.")
    if charge is not None and charge < CHARGE_FAIBLE:
        out.append(f"Charge très faible ({charge * 100:.0f} % de la puissance du groupe) : un GE peu chargé consomme plus par heure "
                   "que ce que prévoit la courbe ; ce n'est pas un défaut moteur. Piste : dimensionnement ou bascule batterie/réseau.")
    if capteur is not None and theo > 0:
        if abs(capteur - theo) / theo <= ECART_CAPTEUR_PROCHE and var > capteur * (1 + ECART_CAPTEUR_PROCHE):
            out.append(f"Le capteur de cuve mesure {_n(capteur, 'L')}, proche de la théorique, mais la variation calculée sur les relevés "
                       f"et livraisons donne {_n(var, 'L')} : stock ou livraison à vérifier (relevé erroné, livraison partielle, sortie non déclarée).")
        elif capteur > theo * (1 + ECART_CAPTEUR_PROCHE):
            out.append(f"Le capteur de cuve confirme une consommation au-dessus de la théorique ({_n(capteur, 'L')} contre {_n(theo, 'L')}) : "
                       "surconsommation réelle probable — contrôle moteur (injecteurs, filtres air/gasoil, refroidissement) et fuites.")
    if _f(rv.get("vole_retenu_l") or rv.get("vole_l")):
        out.append(f"Vol déclaré sur la période : {_n(rv.get('vole_retenu_l') or rv.get('vole_l'), 'L')}.")
    if not out:
        out.append("Aucune cause visible dans les données : capteur de cuve absent ou non fiable. Contrôle terrain nécessaire "
                   "(relevé de cuve, compteur horaire, état du moteur).")
    return out


def explication(r: dict) -> list[str]:
    e = r.get("estimation_theorique") or {}
    av = r.get("analyse_variation") or {}
    rv = r.get("ravitaillement") or {}
    si, sf = r.get("stock_initial_sources") or {}, r.get("stock_final_sources") or {}
    per = r.get("periode") or {}
    theo, var = _f(av.get("conso_theorique_retenue_l")), _f(av.get("variation_l"))
    charge = _f(e.get("taux_charge"))
    ratio = f" (×{var / theo:.2f})" if theo and var is not None and theo > 0 else ""
    kva = e.get("prp_kva") or ([r.get("puissance_nominale_kva")] if r.get("puissance_nominale_kva") else None)
    lignes = [
        f"Période        : {per.get('debut', 'n.d.')} → {per.get('fin', 'n.d.')} ({per.get('jours', 'n.d.')} jours)",
        f"Groupe         : {e.get('fabricant_ge') or 'n.d.'} {e.get('type_ge') or r.get('modele_ge') or ''} · "
        f"{', '.join(_n(k, 'kVA') for k in kva) if kva else 'puissance n.d.'}",
        f"Temps de marche: {_n(e.get('tm_retenu_h'), 'h', 1)} (source {e.get('tm_source') or 'n.d.'})",
        f"Charge du GE   : {_n(e.get('p_retenue_kw'), 'kW', 1)} = {('%.0f %%' % (charge * 100)) if charge is not None else 'n.d.'} "
        f"de la puissance du groupe",
        f"CPH            : {_n(e.get('cph_l_h'), 'L/h', 2)}{' (extrapolé)' if e.get('cph_extrapolation') else ''}",
        f"Conso théorique: {_n(theo, 'L')}   (CPH × temps de marche)",
        f"Variation stock: {_n(var, 'L')}{ratio}   (stock initial {_n(si.get('retenue_l'), 'L')} + entrées − stock final {_n(sf.get('retenue_l'), 'L')})",
        f"Capteur de cuve: {_n(e.get('conso_fuel_sensor_l'), 'L')}"
        + (f" ({e.get('conso_fuel_sensor_motif')})" if e.get("conso_fuel_sensor_motif") else ""),
        f"Entrées        : EYDON {_n(rv.get('eydon_l'), 'L')} · Carte Total {_n(rv.get('carte_total_l'), 'L')} · ajout {_n(rv.get('ajout_l'), 'L')}"
        f" · retrait {_n(rv.get('retrait_l'), 'L')} · volé {_n(rv.get('vole_retenu_l') or rv.get('vole_l'), 'L')}",
        f"Contrôle       : {av.get('alerte') or 'n.d.'} — écart {_n(av.get('delta_l'), 'L')}, tolérance {_n(av.get('tolerance_l'), 'L')}",
        "Pistes         :",
    ]
    lignes += [f"  {i}. {p}" for i, p in enumerate(pistes(r), 1)]
    return lignes


class Command(BaseCommand):
    help = "Explique en clair la consommation de quelques sites (Suivi Conso du mois), lecture seule, sans montant."

    def add_arguments(self, parser):
        parser.add_argument("sites", nargs="*", help="Site_ID (défaut : les 6 sites du tableau de surconsommation).")
        parser.add_argument("--mois", default=None, help="AAAA-MM (défaut : mois précédent).")
        parser.add_argument("--csv", default=None, help="Écrit aussi un CSV (une ligne par site).")

    def handle(self, *args, sites, mois, csv: str | None = None, **opts):
        from fuel_tracking.management.commands.diagnose_conso_theorique import screen_rows
        from fuel_tracking.services import stock_initial_sources as S

        w = self.stdout.write
        voulus = [s.strip().upper() for s in (sites or SITES_DEFAUT)]
        if mois:
            y, mo = map(int, mois.split("-"))
        else:
            t = date.today().replace(day=1) - timedelta(days=1)
            y, mo = t.year, t.month
        d_from, d_to = date(y, mo, 1), date(y + (mo == 12), mo % 12 + 1, 1) - timedelta(days=1)
        # Lecture seule stricte : aucune synchro Snowflake ni rafraîchissement ENOC déclenché par la lecture.
        with mock.patch.object(S, "request_fact_days", lambda days: None), \
                mock.patch("fuel_tracking.tasks.refresh_ge_info.delay", lambda *a, **k: None, create=True):
            rows = screen_rows(d_from, d_to)
            S.enrich(rows, fetch=False)
        par_site = {str(r.get("site_id") or "").upper(): r for r in rows}
        w(f"Suivi Conso Fuel — {y:04d}-{mo:02d} — {len(voulus)} site(s) — lecture seule, sans montant\n")
        sortie = []
        for s in voulus:
            r = par_site.get(s)
            w("=" * 100)
            if r is None:
                w(f"{s} : absent du Suivi Conso de ce mois (pas de ligne de clôture, site sans GE ou Site_ID différent).")
                sortie.append({"site": s, "pistes": "absent du Suivi Conso"})
                continue
            w(f"{s} · {r.get('site_name') or ''} · {r.get('zone') or ''}")
            for l in explication(r):
                w("  " + l)
            e, av = r.get("estimation_theorique") or {}, r.get("analyse_variation") or {}
            sortie.append({"site": s, "conso_theorique_l": av.get("conso_theorique_retenue_l"), "variation_l": av.get("variation_l"),
                           "capteur_l": e.get("conso_fuel_sensor_l"), "taux_charge": e.get("taux_charge"), "cph_l_h": e.get("cph_l_h"),
                           "temps_marche_h": e.get("tm_retenu_h"), "alerte": av.get("alerte"), "pistes": " | ".join(pistes(r))})
        if csv:
            with open(csv, "w", newline="", encoding="utf-8") as fh:
                wr = __import__("csv").DictWriter(fh, fieldnames=sorted({k for d in sortie for k in d}), delimiter=";")
                wr.writeheader()
                wr.writerows(sortie)
            w(f"\nCSV écrit : {csv}")

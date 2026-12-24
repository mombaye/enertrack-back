"""Clôture en double de décembre 2026 (addendum v1.2.1 § 13) : export Finance d'EnerTrack comparé, site par site, au fichier
de clôture Excel (onglet « Synthese conso fuel »). On n'envoie la Finance à partir d'EnerTrack seul qu'après une clôture où
les deux versions concordent.

Colonnes du fichier lues par leur en-tête (jamais par leur lettre ; mois quelconque dans l'intitulé) :
* stock au 1er           « Estimation Qté laissée au premier jour … »
* livraisons du mois     « Total livraison » (BG) — à défaut « Qtité totale livrée »
* pertes                 « Qté volée » + « Qté vidangée … »
* conso déclarée         « Estimation Consommation Mois … » (FB, corrigée en décembre : stock 1er + livraisons − pertes − stock fin)
* stock au dernier jour  « Estimation Qté laissée au dernier jour … » (CM, ramené au dernier jour dans les deux sens)
* relevé                 « Date de relevé finale » (CE) et le stock à cette date (CK), pour expliquer un écart.

Écart significatif : |écart| > max(50 L ; 5 %), le seuil de la certification. Lecture seule : rien n'est écrit en base."""
from __future__ import annotations

import io
import unicodedata

from fuel_tracking.services import chaines_stock as cs

FEUILLE = "Synthese conso fuel"
GRANDEURS = (("stock_debut_l", "Stock au 1er"), ("livraisons_l", "Livraisons"), ("pertes_l", "Pertes"),
             ("conso_l", "Conso déclarée"), ("stock_fin_l", "Stock au dernier jour"))
CONCORDANT, ECART, ABSENT_ENERTRACK, ABSENT_EXCEL, ND_ENERTRACK, ND_EXCEL = (
    "CONCORDANT", "ECART", "ABSENT_ENERTRACK", "ABSENT_EXCEL", "ND_ENERTRACK", "ND_EXCEL")
LIBELLES = {CONCORDANT: "Concordant", ECART: "Écart significatif", ABSENT_ENERTRACK: "Absent d'EnerTrack",
            ABSENT_EXCEL: "Absent du fichier Excel", ND_ENERTRACK: "Non calculé dans EnerTrack", ND_EXCEL: "Valeur absente du fichier Excel"}


class FichierNonReconnu(ValueError):
    pass


def _n(v) -> str:
    s = unicodedata.normalize("NFKD", str(v or "")).encode("ascii", "ignore").decode()
    return " ".join(s.lower().replace("\n", " ").split())


def _num(v) -> float | None:
    from fuel_tracking.services.stock_import_files import parse_number

    if isinstance(v, str) and v.strip() in ("", "-", "#N/A", "#VALUE!", "#DIV/0!", "#REF!"):
        return None
    return parse_number(v)


def _trouve(entete: list[str], *frags: str, apres: int = -1, sauf: tuple[str, ...] = ()) -> int | None:
    return next((i for i, h in enumerate(entete) if i > apres and all(f in h for f in frags) and not any(x in h for x in sauf)), None)


MOIS_FR = ("janvier", "fevrier", "mars", "avril", "mai", "juin", "juillet", "aout", "septembre", "octobre", "novembre", "decembre")


def _du_mois(entete: list[str], mois: str | None, *frags: str, sauf: tuple[str, ...] = ()) -> int | None:
    """Colonne dont l'intitulé contient les fragments ; s'il y en a plusieurs, celle qui nomme le mois (« … de DECEMBRE 2026 »)."""
    cands = [i for i, h in enumerate(entete) if all(f in h for f in frags) and not any(x in h for x in sauf)]
    if mois and len(cands) > 1:
        a, m = mois.split("-")
        nom = MOIS_FR[int(m) - 1]
        pref = [i for i in cands if nom in entete[i] and (a in entete[i] or a[2:] in entete[i])] or [i for i in cands if nom in entete[i]]
        if pref:
            return pref[0]
    return cands[0] if cands else None


def _colonnes(entete: list[str], mois: str | None = None) -> dict[str, int | None]:
    i_fin = _trouve(entete, "date de releve finale")
    return {
        "site": _trouve(entete, "id du site") if _trouve(entete, "id du site") is not None else _trouve(entete, "site id"),
        "stock_debut": _du_mois(entete, mois, "estimation", "laissee", "premier jour"),
        "livraisons": _trouve(entete, "total livraison") if _trouve(entete, "total livraison") is not None
        else _trouve(entete, "qtite totale livree"),
        "vole": _trouve(entete, "qte volee"),
        "vidange": _trouve(entete, "qte vidangee"),
        "conso": _du_mois(entete, mois, "estimation consommation mois", sauf=("precedent", "n-1")),
        "stock_fin": _du_mois(entete, mois, "estimation", "laissee", "dernier jour"),
        "date_releve": i_fin,
        "stock_releve": None if i_fin is None else _trouve(entete, "laissee a la date du releve", apres=i_fin),
    }


def _lire_feuille(nom, rows, mois, parse_date) -> dict | None:
    rows = iter(rows)
    entete, idx, n = None, None, 0
    for n, r in enumerate(rows, start=1):
        if n > 60:
            break
        e = [_n(c) for c in (r or [])]
        c = _colonnes(e, mois)
        if c["site"] is not None and c["stock_fin"] is not None:
            entete, idx = e, c
            break
    if idx is None:
        return None
    lignes, doublons = {}, []
    for n2, r in enumerate(rows, start=n + 1):
        if not r:
            continue
        g = lambda k: (r[idx[k]] if idx.get(k) is not None and idx[k] < len(r) else None)  # noqa: E731
        sid = str(g("site") or "").strip().upper()
        if "_" not in sid:
            continue
        vole, vid = _num(g("vole")), _num(g("vidange"))
        x = {"site_id": sid, "ligne": n2, "stock_debut_l": _num(g("stock_debut")), "livraisons_l": _num(g("livraisons")),
             "pertes_l": None if vole is None and vid is None else (vole or 0) + (vid or 0),
             "conso_l": _num(g("conso")), "stock_fin_l": _num(g("stock_fin")),
             "date_releve": parse_date(g("date_releve")), "stock_releve_l": _num(g("stock_releve"))}
        if sid in lignes:
            doublons.append(sid)
            continue
        lignes[sid] = x
    return {"feuille": nom, "lignes": lignes, "doublons": doublons,
            "colonnes": {k: (entete[v] if v is not None else None) for k, v in idx.items()}}


def lire(file_bytes: bytes, file_name: str, mois: str | None = None) -> dict:
    """Lignes par site du fichier de clôture + colonnes repérées (diagnostic). Erreur claire si le fichier n'est pas reconnu."""
    from fuel_tracking.services.stock_import_files import iter_sheets, parse_date

    for only in ({FEUILLE}, None):   # l'onglet « Synthese conso fuel », sinon toute feuille qui a les bons en-têtes
        for nom, rows in iter_sheets(file_bytes, file_name, only=only):
            r = _lire_feuille(nom, rows, mois, parse_date)   # lu pendant que le classeur est ouvert
            if r is not None:
                return r
    raise FichierNonReconnu("Fichier de clôture non reconnu : aucune feuille avec « ID du site » et « Estimation Qté laissée au dernier "
                            "jour … » dans les 60 premières lignes (onglet attendu : « Synthese conso fuel »).")


def _seuil(ref: float | None) -> float:
    return max(cs.SEUIL_FIXE_L, cs.SEUIL_PCT / 100 * abs(ref or 0))


def _cause(e: dict, x: dict, ecarts: dict) -> str:
    """Piste d'explication, à vérifier (jamais une correction automatique)."""
    pistes = []
    if "stock_debut_l" in ecarts:
        pistes.append("stock au 1er différent : le stock figé du mois précédent n'est pas celui du fichier")
    if "livraisons_l" in ecarts:
        d = ecarts["livraisons_l"]
        pistes.append("livraisons absentes d'EnerTrack (EYDON, cartes TOTAL hors ENOC ?)" if d < 0 else
                      "livraisons ENOC absentes du fichier, ou datées dans un autre mois")
    if "pertes_l" in ecarts:
        pistes.append("pertes qualifiées différentes (vol / vidange validés à des dates différentes)")
    if "stock_fin_l" in ecarts:
        st = e.get("statut_stock") or ""
        if st == cs.ESTIME_PROJETE:
            pistes.append(f"stock au dernier jour projeté dans EnerTrack ({e.get('libelle_statut')}, confiance {str(e.get('confiance') or 'n.d.').lower()})")
        elif st in (cs.RELEVE, cs.RELEVE_REPORTE):
            pistes.append(f"relevé différent : EnerTrack {e.get('libelle_statut')}"
                          + (f", fichier relevé du {x['date_releve']:%d/%m} ({cs._fmt(x['stock_releve_l'])})" if x.get("date_releve") and x.get("stock_releve_l") is not None else ""))
    if "conso_l" in ecarts and len(ecarts) == 1:
        pistes.append("conso du fichier non bouclée : vérifier la formule FB (stock 1er + livraisons − pertes − stock fin)")
    return " ; ".join(pistes)


def comparer(mois: str, file_bytes: bytes, file_name: str) -> dict:
    from fuel_tracking.models import LigneFinanceSite as L
    from fuel_tracking.services import chaine_comptable as CC

    fic = lire(file_bytes, file_name, mois)
    et = {o.site_id: CC._ligne_db(o) for o in L.objects.filter(mois=mois)}
    if not et:
        raise FichierNonReconnu(f"Aucune ligne Finance EnerTrack pour {mois} : lancer le calcul de la chaîne comptable du mois.")
    sites = sorted(set(et) | set(fic["lignes"]))
    lignes, compte = [], {k: 0 for k in LIBELLES}
    tot = {f"{c}_{s}": 0.0 for c, _ in GRANDEURS for s in ("enertrack", "excel")}
    for sid in sites:
        e, x = et.get(sid), fic["lignes"].get(sid)
        if e is not None and e.get("statut_stock") == cs.PAS_DE_BILAN and (x is None or not any(
                (x.get(k) or 0) for k, _ in GRANDEURS)):
            continue   # site sans cuve des deux côtés : rien à comparer
        ligne = {"site_id": sid, "site_name": (e or {}).get("site_name", ""), "region": (e or {}).get("region", ""),
                 "statut_enertrack": (e or {}).get("libelle_statut"), "confiance": (e or {}).get("confiance"), "ecarts": {}}
        if e is None:
            ligne["resultat"] = ABSENT_ENERTRACK
        elif x is None:
            ligne["resultat"] = ABSENT_EXCEL
        for cle, _lib in GRANDEURS:
            ve = None if e is None else (e.get("conso_declaree_l") if cle == "conso_l" else (
                (e.get("pertes_l") or 0) + (e.get("pertes_regularisees_l") or 0) if cle == "pertes_l" else e.get(cle)))
            vx = None if x is None else x.get(cle)
            ligne[f"{cle}_enertrack"], ligne[f"{cle}_excel"] = ve, vx
            if ve is not None:
                tot[f"{cle}_enertrack"] += ve
            if vx is not None:
                tot[f"{cle}_excel"] += vx
            if ve is not None and vx is not None:
                d = round(ve - vx, 1)
                ligne[f"{cle}_ecart"] = d
                if abs(d) > _seuil(vx):
                    ligne["ecarts"][cle] = d
        if "resultat" not in ligne:
            if e.get("conso_declaree_l") is None or e.get("stock_fin_l") is None:
                ligne["resultat"] = ND_ENERTRACK
            elif x.get("conso_l") is None or x.get("stock_fin_l") is None:
                ligne["resultat"] = ND_EXCEL
            else:
                ligne["resultat"] = ECART if ligne["ecarts"] else CONCORDANT
        ligne["libelle"] = LIBELLES[ligne["resultat"]]
        ligne["piste"] = _cause(e, x, ligne["ecarts"]) if e is not None and x is not None and ligne["ecarts"] else ""
        compte[ligne["resultat"]] += 1
        lignes.append(ligne)
    n = len(lignes)
    return {
        "mois": mois, "fichier": file_name, "feuille": fic["feuille"], "colonnes": fic["colonnes"], "doublons_fichier": fic["doublons"],
        "sites": n, "resultats": compte, "pct_concordants": round(100 * compte[CONCORDANT] / n) if n else None,
        "totaux": {k: round(v, 1) for k, v in tot.items()},
        "concordance_totale": compte[CONCORDANT] == n and n > 0,
        "seuil": "écart significatif si |écart| > max(50 L ; 5 %)",
        "lignes": sorted(lignes, key=lambda y: (y["resultat"] == CONCORDANT, -max([abs(v) for v in y["ecarts"].values()] or [0]), y["site_id"])),
    }


def excel(r: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "Synthèse"
    ws.append([f"Clôture en double {r['mois']} : export Finance EnerTrack vs fichier Excel « {r['fichier']} »"])
    ws["A1"].font = Font(bold=True, size=12)
    ws.append([r["seuil"]])
    ws.append([])
    ws.append(["Résultat", "Sites"])
    for k, lib in LIBELLES.items():
        ws.append([lib, r["resultats"].get(k, 0)])
    ws.append(["Total", r["sites"]])
    ws.append([])
    ws.append(["Grandeur", "EnerTrack (L)", "Excel (L)", "Écart (L)"])
    for c, lib in GRANDEURS:
        a, b = r["totaux"][f"{c}_enertrack"], r["totaux"][f"{c}_excel"]
        ws.append([lib, a, b, round(a - b, 1)])
    ws.append([])
    ws.append(["Colonnes lues dans le fichier"])
    for k, v in r["colonnes"].items():
        ws.append([k, v or "absente"])
    entetes = ["Site", "Nom", "Région", "Résultat", "Statut EnerTrack", "Confiance"]
    for _c, lib in GRANDEURS:
        entetes += [f"{lib} EnerTrack", f"{lib} Excel", f"{lib} écart"]
    entetes.append("Piste d'explication (à vérifier)")
    rouge = PatternFill("solid", fgColor="F8D7DA")
    for titre, filtre in (("Écarts", lambda y: y["resultat"] != CONCORDANT), ("Tous les sites", lambda y: True)):
        w = wb.create_sheet(titre)
        w.append(entetes)
        for c in w[1]:
            c.font = Font(bold=True)
        for y in r["lignes"]:
            if not filtre(y):
                continue
            row = [y["site_id"], y["site_name"], y["region"], y["libelle"], y["statut_enertrack"], y["confiance"]]
            for c, _lib in GRANDEURS:
                row += [y.get(f"{c}_enertrack"), y.get(f"{c}_excel"), y.get(f"{c}_ecart")]
            row.append(y["piste"])
            w.append(["n.d." if v is None else v for v in row])
            for j, (c, _lib) in enumerate(GRANDEURS):
                if c in y["ecarts"]:
                    w.cell(w.max_row, 7 + 3 * j + 2).fill = rouge
        w.freeze_panes = "B2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

"""Diagnostic LECTURE SEULE : les rubriques Pilotage GRID (jeux de données figés) concordent-elles avec les factures EnerTrack ?

Pilotage GRID affiche des jeux de données importés (fichier HTML d'origine ou import manuel), pas les tables de facturation.
Avant de les brancher sur la base, cette commande compare, sans rien écrire :
  1. Paiements : par mois comptable et par statut, nombre de factures et TTC (jeu « paiements ») vs factures Sonatel en base ;
  2. Factures détaillées : par n° de facture (TTC, statut) ;
  3. Sites et séries mensuelles : par site × mois (HT, TTC, K1, K2), en testant le mois comptable et le mois de période ;
  4. cos φ : par site × début de période ;
  5. Couverture : sites, contrats et mois présents d'un seul côté.
Un écart ne dit pas qui a raison : il dit où regarder avant de basculer.

    python manage.py pilotage_comparer_base [--mois-depuis 2025-01] [--exemples 5]
"""
from collections import Counter, defaultdict
from decimal import Decimal

from django.core.management.base import BaseCommand

from billing.models import ContractSiteLink, SonatelInvoice as INV
from core.models import Site
from pilotage_grid.services import store as S

ST_BASE = {"PAID": 0, "CANCELLED": 1, "UNPAID": 2, "OUT_OF_SCOPE": 3, None: 4}
ST_LBL = ["Payée", "Annulée", "Impayée", "Hors scope / remplacée", "Sans statut"]
TOL = 1.0   # F CFA


def _f(x):
    return None if x is None else float(x)


def _ym(d):
    return d.strftime("%Y-%m") if d else None


def _pct(a, b):
    return "—" if not b else f"{100 * a / b:.1f} %"


def _n(x):
    return f"{x:,.0f}".replace(",", " ")


class Command(BaseCommand):
    help = "Lecture seule : compare les jeux Pilotage GRID aux factures Sonatel de la base."

    def add_arguments(self, parser):
        parser.add_argument("--mois-depuis", default=None, help="Ne comparer qu'à partir de ce mois (AAAA-MM)")
        parser.add_argument("--exemples", type=int, default=5)

    def handle(self, *args, **o):
        self.depuis, self.nex = o["mois_depuis"], o["exemples"]
        inv = list(INV.objects.values("numero_facture", "numero_compte_contrat", "date_comptable_facture", "date_debut_periode",
                                      "date_fin_periode", "montant_ttc", "montant_hors_tva", "nouvel_index_k1", "ancien_index_k1",
                                      "nouvel_index_k2", "ancien_index_k2", "valeur_cosinus_phi", "montant_cosinus_phi",
                                      "payment_status", "echeance"))
        site_of = {str(c).strip(): s for s, c in Site.objects.exclude(contract_number__isnull=True).values_list("site_id", "contract_number")}
        n_ref = len(site_of)
        site_of.update({str(c).strip(): s for c, s in ContractSiteLink.objects.values_list("numero_compte_contrat", "site__site_id")})
        print(f"Base EnerTrack : {len(inv)} lignes de factures Sonatel ; contrats reliés à un site : {len(site_of)} "
              f"(référentiel sites {n_ref} + liens contrat → site)")
        if inv:
            cpts = sorted(m for m in {_ym(r["date_comptable_facture"]) for r in inv} if m)
            print(f"   mois comptables en base : {cpts[0]} → {cpts[-1]} ({len(cpts)} mois)" if cpts else "   aucune date comptable")
        self._paiements(inv)
        self._factures(inv)
        self._sites(inv, site_of)
        self._cosphi(inv, site_of)
        print("\nRien n'a été modifié.")

    def _ok(self, m):
        return m and (not self.depuis or m >= self.depuis)

    # 1. Paiements (cube)
    def _paiements(self, inv):
        ds = S.active("paiements")
        print("\n1. PAIEMENTS — par mois comptable (nombre de factures | TTC)")
        if ds is None:
            print("   jeu « paiements » absent")
            return
        L, cube = ds.data["lists"], ds.data["cube"]
        print(f"   jeu actif : version {ds.version} ({ds.source}, {ds.created_at:%d/%m/%Y})")
        a_m, a_s = defaultdict(lambda: [0, 0.0]), defaultdict(lambda: [0, 0.0])
        for r in cube:
            m = L["cpt"][r[3]]
            if self._ok(m):
                a_m[m][0] += r[6]; a_m[m][1] += r[7]
                a_s[r[0]][0] += r[6]; a_s[r[0]][1] += r[7]
        b_m, b_s = defaultdict(lambda: [0, 0.0]), defaultdict(lambda: [0, 0.0])
        for r in inv:
            m = _ym(r["date_comptable_facture"])
            if self._ok(m):
                b_m[m][0] += 1; b_m[m][1] += _f(r["montant_ttc"]) or 0
                st = ST_BASE.get(r["payment_status"], 4)
                b_s[st][0] += 1; b_s[st][1] += _f(r["montant_ttc"]) or 0
        print(f"   {'mois':8} {'Pilotage':>9} {'Base':>7}   {'TTC Pilotage':>16} {'TTC Base':>16}  écart TTC")
        egal = 0
        for m in sorted(set(a_m) | set(b_m)):
            a, b = a_m.get(m, [0, 0.0]), b_m.get(m, [0, 0.0])
            same = a[0] == b[0] and abs(a[1] - b[1]) <= TOL * max(a[0], 1)
            egal += same
            print(f"   {m:8} {a[0]:9d} {b[0]:7d}   {_n(a[1]):>16} {_n(b[1]):>16}  {'=' if same else _pct(b[1] - a[1], a[1])}")
        print(f"   → mois identiques : {egal} / {len(set(a_m) | set(b_m))}")
        print("   par statut de paiement (tous mois retenus) :")
        for st in range(5):
            a, b = a_s.get(st, [0, 0.0]), b_s.get(st, [0, 0.0])
            print(f"      {ST_LBL[st]:24} Pilotage {a[0]:6d} | {_n(a[1]):>16}    Base {b[0]:6d} | {_n(b[1]):>16}")

    # 2. Factures détaillées
    def _factures(self, inv):
        ds = S.active("paiements")
        if ds is None:
            return
        det = ds.data["det"]
        print(f"\n2. FACTURES DÉTAILLÉES du jeu « paiements » ({len(det)} factures listées) — rapprochées par n° de facture")
        base = defaultdict(list)
        for r in inv:
            base[str(r["numero_facture"]).strip()].append(r)
        trouv, ttc_ko, st_ko, abs_, ex = 0, 0, 0, [], defaultdict(list)
        for d in det:
            rs = base.get(str(d[0]).strip())
            if not rs:
                abs_.append(str(d[0]))
                continue
            trouv += 1
            ttc = sum(_f(r["montant_ttc"]) or 0 for r in rs)
            if abs(ttc - float(d[5] or 0)) > TOL:
                ttc_ko += 1; ex["ttc"].append(f"{d[0]} ({d[2]}) Pilotage {_n(d[5] or 0)} / Base {_n(ttc)}")
            st = ST_BASE.get(rs[0]["payment_status"], 4)
            if st != d[6]:
                st_ko += 1; ex["st"].append(f"{d[0]} ({d[2]}) Pilotage « {ST_LBL[d[6]] if isinstance(d[6], int) and d[6] < 5 else d[6]} » / Base « {ST_LBL[st]} »")
        print(f"   trouvées en base : {trouv} ({_pct(trouv, len(det))}) ; absentes de la base : {len(abs_)}")
        print(f"   TTC différent : {ttc_ko} ; statut de paiement différent : {st_ko}")
        for k, lbl in (("ttc", "TTC"), ("st", "statut")):
            for e in ex[k][: self.nex]:
                print(f"      ex. {lbl} : {e}")
        if abs_:
            print(f"      ex. absentes : {', '.join(abs_[: self.nex])}")

    # 3. Sites × mois
    def _sites(self, inv, site_of):
        ds = S.active("sites")
        print("\n3. SITES ET SÉRIES MENSUELLES — par site × mois (HT, TTC, K1, K2)")
        if ds is None:
            print("   jeu « sites » absent")
            return
        Q = ds.data
        months = Q["months"]
        pil = {}
        for i, s in enumerate(Q["sites"]):
            x = Q["ser"][i] if i < len(Q["ser"]) else None
            if not x:
                continue
            start, ht, ttc, k1, k2 = x[0], x[1], x[2], x[3], x[4]
            for j in range(len(ht)):
                m = start + j
                if 0 <= m < len(months) and self._ok(months[m]) and (ht[j] or ttc[j]):
                    pil[(str(s[0]), months[m])] = (ht[j] or 0, ttc[j] or 0, k1[j] or 0, k2[j] or 0)
        print(f"   jeu actif : version {ds.version} ; {len(Q['sites'])} sites ; {len(pil)} couples site × mois non nuls")
        sans_site = Counter()
        best = None
        for cle, lbl in (("date_comptable_facture", "mois comptable"), ("date_fin_periode", "mois de fin de période"),
                         ("date_debut_periode", "mois de début de période")):
            agg = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
            for r in inv:
                sid = site_of.get(str(r["numero_compte_contrat"]).strip())
                m = _ym(r[cle])
                if not sid:
                    sans_site[r["numero_compte_contrat"]] += 1
                    continue
                if not self._ok(m):
                    continue
                a = agg[(sid, m)]
                a[0] += _f(r["montant_hors_tva"]) or 0; a[1] += _f(r["montant_ttc"]) or 0
                if r["nouvel_index_k1"] is not None and r["ancien_index_k1"] is not None:
                    a[2] += float(r["nouvel_index_k1"] - r["ancien_index_k1"])
                if r["nouvel_index_k2"] is not None and r["ancien_index_k2"] is not None:
                    a[3] += float(r["nouvel_index_k2"] - r["ancien_index_k2"])
            commun = set(pil) & set(agg)
            ttc_eq = sum(1 for k in commun if abs(pil[k][1] - agg[k][1]) <= TOL)
            if best is None or ttc_eq > best[1]:
                best = (lbl, ttc_eq, commun, agg)
            print(f"   rattachement par {lbl:26} : communs {len(commun):6d} ; TTC identique {ttc_eq:6d} ({_pct(ttc_eq, len(commun))})")
        lbl, _, commun, agg = best
        print(f"   → meilleur rattachement : {lbl}")
        ht_eq = sum(1 for k in commun if abs(pil[k][0] - agg[k][0]) <= TOL)
        k1_eq = sum(1 for k in commun if abs(pil[k][2] - agg[k][2]) <= 1)
        k2_eq = sum(1 for k in commun if abs(pil[k][3] - agg[k][3]) <= 1)
        print(f"      HT identique {ht_eq} ({_pct(ht_eq, len(commun))}) ; K1 identique {k1_eq} ({_pct(k1_eq, len(commun))}) ; K2 identique {k2_eq} ({_pct(k2_eq, len(commun))})")
        seul_p, seul_b = set(pil) - set(agg), set(agg) - set(pil)
        print(f"      seulement dans Pilotage : {len(seul_p)} couples ; seulement en base : {len(seul_b)} couples")
        mp, mb = Counter(m for _, m in seul_p), Counter(m for _, m in seul_b)
        print(f"         mois les plus touchés (Pilotage seul) : {', '.join(f'{m} : {n}' for m, n in sorted(mp.most_common(6)))}")
        print(f"         mois les plus touchés (base seule)    : {', '.join(f'{m} : {n}' for m, n in sorted(mb.most_common(6)))}")
        diff = sorted((k for k in commun if abs(pil[k][1] - agg[k][1]) > TOL), key=lambda k: -abs(pil[k][1] - agg[k][1]))
        for k in diff[: self.nex]:
            print(f"         ex. {k[0]} {k[1]} : TTC Pilotage {_n(pil[k][1])} / Base {_n(agg[k][1])}")
        ps, bs = {s for s, _ in pil}, {s for s, _ in agg}
        print(f"   sites : Pilotage {len(ps)}, base {len(bs)}, communs {len(ps & bs)}")
        print(f"   contrats de factures sans site relié en base : {len(sans_site)} (factures non rattachables à un site)")

    # 4. cos φ
    def _cosphi(self, inv, site_of):
        ds = S.active("cosphi")
        print("\n4. COS φ — par site × début de période")
        if ds is None:
            print("   jeu « cosphi » absent")
            return
        pil = {}
        for sid, rows in ds.data["inv"].items():
            for r in rows:
                if self._ok((r[0] or "")[:7]):
                    pil[(sid, r[0])] = (r[2], r[3])
        base = {}
        for r in inv:
            sid = site_of.get(str(r["numero_compte_contrat"]).strip())
            if sid and r["date_debut_periode"] and self._ok(_ym(r["date_debut_periode"])):
                base[(sid, r["date_debut_periode"].isoformat())] = (_f(r["valeur_cosinus_phi"]), _f(r["montant_cosinus_phi"]))
        commun = set(pil) & set(base)
        cos_eq = sum(1 for k in commun if pil[k][0] is not None and base[k][0] is not None and abs(pil[k][0] - base[k][0]) < 0.005)
        pen_eq = sum(1 for k in commun if abs((pil[k][1] or 0) - (base[k][1] or 0)) <= TOL)
        print(f"   Pilotage {len(pil)} périodes, base {len(base)}, communes {len(commun)}")
        print(f"   cos φ identique {cos_eq} ({_pct(cos_eq, len(commun))}) ; pénalité identique {pen_eq} ({_pct(pen_eq, len(commun))})")

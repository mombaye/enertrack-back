"""Rejoue sur la base réelle les tests de la version 6 de l'Energy Desk (30/12/2026, points D1 à D11), et les réponses du Fuel Manager
du 31/12/2026 (FM1 : GE mobiles, FM2 : seuil daté). Lecture seule : lit les réponses de l'écran.

    python manage.py verifier_version6 [--mois 2026-12]

Chaque ligne : OK / KO / INFO. INFO : le cas n'existe plus dans les données (relevé ou ticket arrivé depuis), rien à conclure."""
from __future__ import annotations

from collections import Counter
from datetime import date

from django.core.management.base import BaseCommand
from django.utils import timezone

from fuel_tracking.services import chaines_stock as cs
from fuel_tracking.services import stock_initial_sources as S

D1_SITES = {"TMB_0578": "Non", "STL_0982": "Oui", "TMB_0115": "Oui", "ZIG_0215": "Oui", "NDM_1778": "Oui", "DBL_2123": "Oui"}
D2_SITES = ("DBL_1530", "KDG_1008", "KLK_2446")
D6_SITES = ("KLD_2742", "NDM_1069", "TMB_1771", "STL_1484", "KLK_2847", "NDM_0922", "STL_2761")
D8_SITES = ("DBL_0069", "KDG_0624", "KLD_0317", "KLD_0771", "KLD_2035", "KLD_2195", "KLK_2732", "STL_2745", "STL_2746", "ZIG_1292")
D9_TICKETS = {"FUEL-261229-SG": "BKL_1173", "FUEL-261229-CV": "THS_1575", "FUEL-261229-QM": "DBL_1755", "FUEL-261229-DG": "KDG_0347",
              "FUEL-261229-UH": "KLK_1752", "FUEL-261229-UD": "MBR_0050", "FUEL-261229-CG": "MBR_0052"}


def _l(v) -> str:
    return "n.d." if v is None else f"{v:,.1f} L".replace(",", " ")


class Command(BaseCommand):
    help = "Vérifie D1 à D11 (version 6 du 30/12/2026) sur la base réelle (lecture seule)."

    def add_arguments(self, parser):
        parser.add_argument("--mois", default="2026-12")

    def dire(self, ok, ref, lib, det=""):
        st = "INFO" if ok is None else "OK" if ok else "KO"
        self.n[st] += 1
        style = {"OK": self.style.SUCCESS, "KO": self.style.ERROR}.get(st, lambda x: x)
        self.stdout.write(style(f"[{st:4}] {ref:4} {lib}") + (f"\n         {det}" if det else ""))

    def ecran(self, mois: str, **p) -> dict:
        """La réponse de Suivi Conso Fuel, telle que l'écran la reçoit."""
        from rest_framework.test import APIRequestFactory, force_authenticate

        from django.contrib.auth import get_user_model
        from fuel_tracking.views_comparison import ConsommationsView

        a, m = map(int, mois.split("-"))
        req = APIRequestFactory().get("/", {"date_debut": f"{mois}-01", "date_fin": cs.dernier_jour(a, m).isoformat(), "page": 1, "page_size": 1000, **p})
        force_authenticate(req, user=get_user_model()(username="verification", role="admin"))
        r = ConsommationsView.as_view()(req)
        if r.status_code != 200:
            raise RuntimeError(f"Suivi Conso Fuel répond {r.status_code} : {r.data}")
        return r.data

    def handle(self, *args, **o):
        from fuel_tracking.services import chaine_comptable as CC

        self.n = {"OK": 0, "KO": 0, "INFO": 0}
        self.d = self.ecran(o["mois"])
        self.r = {x["site_id"]: x for x in self.d["rows"]}
        self.ch = CC.resume(o["mois"])
        self.stdout.write(f"{len(self.r)} sites dans le tableau ; conso déclarée {_l(self.ch['totaux']['conso_declaree_l'])} ; calcul du {CC.date_du_calcul(self.ch['lignes']) or 'n.d.'}\n")
        for f in (self.verdict, self.seuil, self.compteurs, self.rajouts, self.redresseur, self.ge_mobiles, self.attention, self.tickets, self.simulation,
                  self.regle_du_mois):
            try:
                f(o["mois"])
            except Exception as e:  # noqa: BLE001 — un contrôle en erreur n'arrête pas les autres
                self.dire(False, "—", f"Contrôle interrompu ({f.__name__})", f"{e.__class__.__name__}: {e}")
        self.stdout.write(f"\nRésultat : {self.n['OK']} OK, {self.n['KO']} KO, {self.n['INFO']} INFO")
        if self.n["KO"]:
            raise SystemExit(1)

    def av(self, s: str) -> dict:
        return (self.r.get(s) or {}).get("analyse_variation") or {}

    def pourquoi(self, s: str) -> str:
        """Statut du site et raison de l'absence de verdict, tels que l'écran les donne."""
        mu, a = (self.r.get(s) or {}).get("moteur") or {}, self.av(s)
        return "hors du tableau" if s not in self.r else f"{mu.get('certification_libelle') or 'sans statut'}, {a.get('alerte_motif') or a.get('motif') or mu.get('motif') or 'sans motif'}"

    def verdict(self, mois):
        lus = {s: a for s in self.r if (a := self.av(s)).get("grande_difference") and a.get("alerte") != "Variation négative"}
        faux = [s for s, a in lus.items() if (a["grande_difference"] == "Oui") != (a["alerte"] == "En écart")
                or (a["grande_difference"] == "Oui" and str((self.r[s]["moteur"] or {}).get("certification")) == cs.CERTIFIE)]
        self.dire(not faux, "D1", f"Analyse n° 3, alerte et certification d'accord sur les {len(lus)} sites qui ont un verdict", " ; ".join(faux[:10]))
        sans = [s for s, x in self.r.items() if (x.get("moteur") or {}).get("certification") in (cs.CERTIFIE, cs.A_QUALIFIER) and not self.av(s).get("grande_difference")]
        self.dire(not sans, "D1", "Tout site certifié ou à qualifier a son verdict", " ; ".join(f"{s} : {self.pourquoi(s)}" for s in sans[:10]))
        cites = [f"{s} : écart {_l(self.av(s).get('delta_mesure_l'))}, seuil {_l(self.av(s).get('tolerance_l'))} → {self.av(s).get('grande_difference') or 'n.d.'} / {self.av(s).get('alerte') or 'n.d.'}"
                 + ("" if self.av(s).get("grande_difference") == att else f" (attendu {att} le 30/12 ; {self.pourquoi(s)})") for s, att in D1_SITES.items()]
        self.dire(None, "D1", "Sites cités", "\n         ".join(cites))

    def seuil(self, mois):
        faux = [s for s in self.r if (a := self.av(s)).get("tolerance_base_l") is not None and a.get("tolerance_l") is not None and not a.get("seuil_simule")
                and a.get("theorique_mesuree_l") is not None and abs(a["tolerance_base_l"] - a["theorique_mesuree_l"]) > 0.1]
        self.dire(not faux, "D2", "Le seuil est calculé sur la théorique de l'écart affiché", " ; ".join(faux[:10]))
        self.dire(None, "D2", "Sites cités", " | ".join(f"{s} : {self.av(s).get('tolerance_formule') or 'n.d.'}" for s in D2_SITES))

    def compteurs(self, mois):
        from fuel_tracking.services import certification_terrain as CT
        from fuel_tracking.services import cloture_mois as CL
        from fuel_tracking.services import moteur_unique as MU

        f, cer = self.d["facettes"], self.ch["certification"]
        sites = sum(1 for x in self.ch["lignes"] if x.get("statut_stock") != cs.PAS_DE_BILAN)
        export = {li[0].removeprefix("Certification : "): int(li[2].split()[0]) for li in CL._lignes_certification(cer, sites)[1:]}
        libs, propres = f["statuts_libelles"], {MU.CONSO_ND, MU.HORS_SUIVI, MU.BOOSTE, MU.SANS_OBJET, MU.SANS_BILAN}
        filtre = {libs[c]: n for c, n in f["statuts_compte"].items() if n and c not in propres}
        bilans = {k: n for k, n in export.items() if k != libs[MU.SANS_BILAN]}
        ecarts = {k: (filtre.get(k, 0), bilans.get(k, 0)) for k in {*filtre, *bilans} if filtre.get(k, 0) != bilans.get(k, 0)}
        self.dire(not ecarts, "D4", "Filtre « Statut du bilan » = vue Direction = onglet Contrôles de l'export",
                  f"différences (filtre, export) : {ecarts}" if ecarts else " · ".join(f"{k} : {n}" for k, n in bilans.items()))
        c = self.d["vue_ensemble"]["certification"]
        neg = (f["statuts_compte"].get(CT.VARIATION_NEGATIVE, 0), cer["statuts"].get(CT.VARIATION_NEGATIVE, 0), c["non_certifies"]["variation_negative"])
        stl = ((self.r.get("STL_1682") or {}).get("moteur") or {}).get("certification")
        self.dire(len(set(neg)) == 1, "D3", "Variation négative : un seul compteur (filtre, export, vue Direction)", f"{neg} ; STL_1682 : {libs.get(stl, stl or 'n.d.')}")
        self.dire(cer["sites_certifies"] == c["certifies"], "D4", "Sites certifiés : même nombre à l'écran et dans l'export", f"{c['certifies']} / {cer['sites_certifies']} sur {sites}")

    def rajouts(self, mois):
        tout, calc, part = (self.ch[k]["rajouts_retraits_l"] or 0 for k in ("totaux_parc", "totaux", "non_calculables"))
        self.dire(abs(tout - calc - part) <= 0.5, "D5", "Rajouts − retraits : tout le parc = sites calculés + sites non calculables", f"{_l(tout)} = {_l(calc)} + {_l(part)}")

    def ge_mobiles(self, mois):
        """Réponse du Fuel Manager du 31/12/2026 : la conso des Pure Solar boostés est sur la ligne GE mobiles, jamais dans la conso ESCO.
        Tout le carburant reçu dans le mois doit y être ; un ticket non compté est cité avec son motif."""
        from fuel_tracking.models import DemarrageChaineStock as Dem
        from fuel_tracking.services import chaine_comptable as CC, moteur_unique as MU
        from fuel_tracking.services.sites_boostes import pure_solar_sans_ge

        li = {x["site_id"]: x for x in self.ch["lignes"]}
        esco = lambda s: (li.get(s) or {}).get("conso_declaree_l") or 0  # noqa: E731
        boost = lambda s: (((self.r.get(s) or {}).get("boost") or {}).get("conso") or {}).get("conso_boost_l")  # noqa: E731
        kp = ((self.d.get("kpis_closing") or {}).get("kpis") or {}).get("ge_mobiles_l") or {}
        a, m = map(int, mois.split("-"))
        d1, fin = date(a, m, 1), cs.dernier_jour(a, m)
        boostes = {s: x["boost"] for s, x in self.r.items() if x.get("boost")}
        lus, manque, motifs = MU.carburant_boost(set(boostes), d1, fin), {}, {}
        for s, b in boostes.items():
            nc = b.get("tickets_non_comptes") or []
            motifs.update({s: nc} if nc else {})
            connus = {mo.ref for mo in lus[s]["mouvements"]} | {t["ref"] for t in nc}
            ecart = (boost(s) or 0) - sum(mo.signe for mo in lus[s]["mouvements"])
            pb = [f"{r} ni compté ni expliqué" for r in b.get("tickets") or [] if r and r not in connus] + ([f"{_l(ecart)} d'écart avec ses tickets"] if abs(ecart) > 0.5 else [])
            manque.update({s: ", ".join(pb)} if pb else {})
        cite = lambda s: "".join(f"\n             non compté : {t['ref'] or 'sans numéro'}, {_l(t['litres'])}, {t['motif']}" for t in motifs.get(s, ()))  # noqa: E731
        self.dire(not any(esco(s) or s in manque for s in D6_SITES), "FM1", "Les 7 sites cités : 0 L dans la conso ESCO, leur conso est sur la ligne GE mobiles",
                  "\n         ".join(f"{s} : conso ESCO {_l(esco(s))}, GE mobiles {_l(boost(s))}{cite(s)}" for s in D6_SITES) + f"\n         ligne « GE mobiles » de tout le parc : {_l(kp.get('valeur'))}")
        sol, ge = pure_solar_sans_ge(), CC.sites_base_ge()
        dems = {x.site_id: x for x in Dem.objects.filter(sans_cuve=True) if CC.hors_ge(x, ge)}
        dedans = [s for s in sorted(dems) if s in sol and esco(s)]
        self.dire(not dedans, "FM1", "Aucun Pure Solar sans GE ni cuve dans la conso ESCO", " ; ".join(f"{s} : {_l(esco(s))}" for s in dedans[:20]))
        autres = [s for s in sorted(dems) if s not in sol and esco(s)]
        self.dire(None if autres else True, "FM1", "Autres sites sans GE ni cuve encore dans la conso ESCO (pas Pure Solar : à trancher)" if autres else
                  "Aucun autre site sans GE ni cuve dans la conso ESCO", " ; ".join(f"{s} : {_l(esco(s))}, stock de clôture {_l(float(dems[s].stock_fige_l or 0))}" for s in autres[:20]))

        fiche = "".join(f"\n             {s}, {t.ref} : statut {q['raw_status']}, {q['type_family']}, validé le {t.valide_le or 'n.d.'}, réalisé le {t.realise_le or 'n.d.'}, "
                        f"approuvé {t.approuve_l} L, réalisé {t.realise_l} L" for s, q, t in CC.tickets_enoc(set(manque)) if t.ref and f"{t.ref} ni" in manque[s]) if manque else ""
        self.dire(not manque, "FM1", "Chaque ticket reçu dans le mois par un site boosté est compté sur la ligne GE mobiles, ou écarté avec un motif",
                  " ; ".join(f"{s} : {v}" for s, v in sorted(manque.items())[:15]) + fiche if manque else f"{len(boostes)} sites, {_l(sum(boost(s) or 0 for s in boostes))}")
        if motifs:
            tous = [f"{s} : {t['ref'] or 'sans numéro'}, {_l(t['litres'])}, {t['motif']}" for s, v in sorted(motifs.items()) for t in v]
            self.dire(None, "FM1", f"Tickets de sites boostés non comptés, avec leur motif : {_l(sum(t['litres'] for v in motifs.values() for t in v))} sur {len(motifs)} site(s)",
                      "\n         ".join(tous[:25] + ([f"et {len(tous) - 25} autre(s)"] if len(tous) > 25 else [])))
        negatifs = {s: boost(s) for s in boostes if (boost(s) or 0) < -0.5}
        if negatifs:
            self.dire(None, "FM1", "Conso boost négative : plus de carburant retiré que reçu dans le mois", " ; ".join(f"{s} : {_l(v)}" for s, v in sorted(negatifs.items())))

        # Mesure seule, à trancher par le Fuel Manager : tickets du 1er à la date du relevé de clôture, déjà dans la clôture de novembre
        ce = {x.site_id: x.date_releve for x in Dem.objects.filter(releve_posterieur=True, date_releve__range=(d1, fin), site_id__in=list(boostes))}
        deux = {s: sum(mo.signe for mo in lus[s]["mouvements"] if mo.jour <= j) for s, j in ce.items()}
        deux = {s: v for s, v in deux.items() if abs(v) > 0.5}
        self.dire(None, "FM1", f"Ligne GE mobiles, litres déjà comptés dans la clôture précédente : {_l(sum(deux.values()))} sur {len(deux)} site(s)",
                  " ; ".join(f"{s} : {_l(v)}" for s, v in sorted(deux.items(), key=lambda y: -y[1])[:15]))

    def regle_du_mois(self, mois):
        from fuel_tracking.services import regle_certification as RC

        a, m = map(int, mois.split("-"))
        r, s = RC.regle_du_mois(a, m), RC.suivante(cs.dernier_jour(a, m))
        appliquees = {RC.formule_seuil(x["regle"]) for x in self.ch["lignes"] if x.get("regle")}
        self.dire(appliquees <= {RC.formule_seuil(r)}, "FM2", f"Seuil de certification du mois : {RC.formule_seuil(r)}, le même pour toutes les lignes",
                  f"règle {r['version']} du {r['en_vigueur_du']}, décidée par {r['auteur']}")
        self.dire(None, "FM2", "Règle suivante", f"{s['formule']} à partir du {s['du']}, décidée par {s['auteur']}" if s else "aucune enregistrée : le seuil ne change pas")

    def redresseur(self, mois):
        e = {s: x.get("estimation_theorique") or {} for s, x in self.r.items()}
        repli = {s for s, x in e.items() if S.cle_source(x.get("tm_source")) == "tm_rectifier"}
        faux = [s for s in sorted(repli) if e[s].get("tm_secteur")]
        self.dire(not faux, "D6", "Aucun site avec secteur ne garde les heures du redresseur", " ; ".join(faux[:10]))
        muets = [s for s in sorted(repli) if e[s]["tm_source"] != S.SRC_REPLI_REDRESSEUR]
        self.dire(not muets, "D6", f"Repli sur le redresseur : la source affichée est « {S.SRC_REPLI_REDRESSEUR} »", f"{len(repli)} site(s) en repli" + (f" ; sans la mention : {', '.join(muets[:10])}" if muets else ""))
        self.dire(None, "D6", "Sites cités", "\n         ".join(
            f"{s} : {(self.r.get(s) or {}).get('inventaire', {}).get('on_grid') or 'réseau n.d.'}, retenu {'n.d.' if e.get(s, {}).get('tm_retenu_h') is None else str(e[s]['tm_retenu_h']) + ' h'}"
            f" ({e.get(s, {}).get('tm_source') or 'aucune source'})" for s in D6_SITES))

    def attention(self, mois):
        nf = [s for s, x in self.r.items() if (x.get("estimation_theorique") or {}).get("tm_non_fiable")]
        manque = [s for s in D8_SITES if s not in nf]
        self.dire(None if manque else True, "D8", f"« Temps de marche non fiable » : {len(nf)} site(s)", " ; ".join(nf) + (f" | cités et plus concernés : {', '.join(manque)}" if manque else ""))

    def tickets(self, mois):
        from fuel_tracking.services import demandes_enoc as DE

        li = {x["ref"]: x for x in DE.liste(mois, au=timezone.localdate())}
        ouverts = {x["site_id"] for x in self.ch["lignes"] if (x.get("certification") or {}).get("statut") == cs.PERIODE_OUVERTE}
        vus = {t: li[t] for t in D9_TICKETS if t in li}
        attente = [f"{t} ({D9_TICKETS[t]}) : {x['motif']}" for t, x in vus.items() if x["decision"] != "Retenue"]
        self.dire(bool(vus) and not attente, "D9", f"Tickets du 30/12 repris : {len(vus) - len(attente)} sur {len(D9_TICKETS)}", " ; ".join(attente))
        reste = [(t, s, str((vus.get(t) or {}).get("borne") or "aucun niveau")) for t, s in D9_TICKETS.items() if s in ouverts]
        anormal = [x for x in reste if x[2].startswith("oui")]      # niveau valable, période ouverte : le défaut de D9 ; niveau refusé : la règle
        self.dire(not anormal, "D9", "Aucune période ouverte sur un ticket du 30/12 au niveau valable", " ; ".join(f"{s} ({t}, niveau {b})" for t, s, b in anormal))
        refus = {x["site_id"]: ((x.get("terrain") or {}).get("tickets_refuses") or {}).get("motifs") for x in self.ch["lignes"]}
        autres = [x for x in reste if x not in anormal]
        if autres:
            self.dire(None, "D9", "Encore en période ouverte, niveau du ticket refusé par la règle", " ; ".join(f"{s} ({t}) : {b}" + (f" [{refus[s]}]" if refus.get(s) else "") for t, s, b in autres))
        motifs = Counter(x["motif"] for x in li.values() if x["decision"] != "Retenue" and x.get("motif"))
        self.dire(None, "D9", "Motifs des tickets non retenus", " | ".join(f"{m} : {n}" for m, n in motifs.most_common(8)))
        z = li.get("FUEL-261228-IP")
        self.dire(None if z is None else "non confirmée" not in str(z.get("motif") or ""), "D10", "ZIG_1292, FUEL-261228-IP : clôturé, plus « non confirmé »", "" if z is None else f"{z.get('jour')} : {z.get('decision')}, {z.get('motif') or 'sans remarque'}")

    def simulation(self, mois):
        s = self.ecran(mois, seuil="100_0")
        x = {r["site_id"]: r for r in s["rows"]}
        bouge = [k for k, r in x.items() if (r.get("moteur") or {}).get("certification") != (self.r[k].get("moteur") or {}).get("certification")]
        certifies = lambda rows: sum(bool((r.get("moteur") or {}).get("certifie")) for r in rows.values())  # noqa: E731
        oui = [k for k, r in x.items() if (r.get("analyse_variation") or {}).get("certifiable_avec_seuil") == "Oui"]
        self.dire(bool(s["seuil_alerte"].get("simulation")) and not bouge, "D11", "« 100 L fixe » : mention affichée, aucune certification changée",
                  f"certifiés : {certifies(self.r)} puis {certifies(x)} ; certifiables avec ce seuil : {len(oui)} ({', '.join(oui[:12])}{'…' if len(oui) > 12 else ''})")

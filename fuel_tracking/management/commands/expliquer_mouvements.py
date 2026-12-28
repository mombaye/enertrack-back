"""Explique, pour quelques sites, chaque entrée et chaque sortie du bilan avec sa demande ENOC (P1-13, P1-5.5). Lecture seule.

    python manage.py expliquer_mouvements                       # sites cités dans la demande du 28/12/2026
    python manage.py expliquer_mouvements KDG_0116 --mois 2026-12

Pour chaque site : ce que le calcul compte aujourd'hui, ce qu'il écarte et pourquoi, et ce que l'ANCIEN calcul comptait en plus
(sortie écrite sur le « site source » d'une ponction demandée pour un autre site)."""
from __future__ import annotations

from datetime import date

from django.core.management.base import BaseCommand

CITES = ("BOUNKILING", "SARE_YOBA", "DIAKHAO", "KANDIA", "GAINTH_PEULH", "LINGUERE01", "DAHRA01")


class Command(BaseCommand):
    help = "Origine de chaque entrée et sortie du bilan, avec le numéro de demande ENOC (lecture seule)."

    def add_arguments(self, parser):
        parser.add_argument("sites", nargs="*", help="Identifiants ou noms de sites (défaut : sites cités le 28/12/2026)")
        parser.add_argument("--mois", default="2026-12")

    def handle(self, *args, **o):
        from django.utils import timezone

        from fuel_tracking.models import DemarrageChaineStock as Dem
        from fuel_tracking.services import chaine_comptable as CC
        from fuel_tracking.services import chaines_stock as cs

        w = self.stdout.write
        a, m = CC._am(o["mois"])
        d0, j = date(a, m, 1), cs.dernier_jour(a, m)
        au = timezone.localdate()
        gel = max(au, CC.gel_de(o["mois"]))
        dems = list(Dem.objects.all())
        demandes = list(CC.tickets_enoc())
        for nom in o["sites"] or CITES:
            cle = nom.upper()
            d = next((x for x in dems if x.site_id == cle), None) or next((x for x in dems if x.site_name.upper().replace(" ", "_") == cle), None)
            if d is None:
                w(self.style.WARNING(f"\n{nom} : site absent de la clôture de novembre (import S5)"))
                continue
            w(self.style.MIGRATE_HEADING(f"\n{d.site_id} {d.site_name} · {o['mois']}"))
            net = 0.0
            for s, brut, t in demandes:
                if s != d.site_id:
                    continue
                mv, _do, motif = cs.lire_ticket(t, gel, CC.age_max_ticket())
                jour = mv.jour if mv else (t.realise_le or t.valide_le or t.demande_le)
                if jour is None or not d0 <= jour <= j:
                    continue
                txt = (f"  {t.ref or 'sans numéro':20} {jour:%d/%m/%Y}  {str(brut['raw_movement_type'] or t.type)[:22]:22} "
                       f"approuvé {t.approuve_l if t.approuve_l is not None else 'n.d.'} L, réalisé {t.realise_l if t.realise_l is not None else 'n.d.'} L, "
                       f"statut {brut['raw_status']}")
                if mv is None or not t.ref:
                    w(txt + f"  → non compté : {motif or 'aucun numéro ENOC'}")
                    continue
                mv = CC.marquer_declarees(mv, d, cs.dernier_jour(*CC._am(CC.mois_demarrage())))
                if mv.declaree_mois_precedent:
                    w(txt + "  → déclarée en novembre, non recomptée")
                    continue
                net += mv.signe
                w(txt + f"  → {mv.signe:+.0f} L" + ("" if mv.confirmee else ", livraison non confirmée"))
            w(f"  Entrées nettes comptées : {net:+.0f} L")
            anciens = [(s, brut, t) for s, brut, t in demandes if s != d.site_id and brut["type_family"] == "PONCTION"
                       and (brut["ponction_source_site_resolved"] or "").upper() == d.site_id]
            for s, _brut, t in anciens:
                jour = t.realise_le or t.valide_le or t.demande_le
                if jour and d0 <= jour <= j:
                    q = t.realise_l if t.realise_l is not None else t.approuve_l
                    w(f"  Ancien calcul : sortie de {abs(q or 0):.0f} L écrite ici pour la demande {t.ref} du site {s} ({jour:%d/%m/%Y}). "
                      "Plus comptée : aucun retrait n'a été demandé sur ce site.")

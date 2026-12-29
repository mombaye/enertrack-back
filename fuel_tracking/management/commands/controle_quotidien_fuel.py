"""Contrôle quotidien du Fuel, lancé à la main (il tourne seul chaque matin à 7 h 43).

    python manage.py controle_quotidien_fuel              # essai à blanc : ni mail, ni trace, ni relance du calcul
    python manage.py controle_quotidien_fuel --envoyer    # vrai passage : alertes par mail et trace pour « État du Fuel »"""
from django.core.management.base import BaseCommand

STATUTS = {"ENVOYE": "mail envoyé", "RIEN": "rien de nouveau, pas de mail", "SANS_DESTINATAIRE": "mail non parti", "NON_PRET": "mail non parti", "ECHEC": "mail non parti",
           "DESACTIVE": "mail non parti", "SIMULE": "mail prêt, non envoyé (essai à blanc)"}


class Command(BaseCommand):
    help = "Contrôle quotidien du Fuel : problèmes ouverts, responsable, mails (essai à blanc sans --envoyer)."

    def add_arguments(self, parser):
        parser.add_argument("--envoyer", action="store_true", help="Envoyer les alertes et enregistrer le passage")

    def handle(self, *args, **o):
        from fuel_tracking import tasks
        from fuel_tracking.services import controle_quotidien as CQ

        w = self.stdout.write
        if o["envoyer"]:
            x = tasks.controle_quotidien()
            if x is None:
                w("Un contrôle est déjà en cours : réessayer dans quelques minutes.")
                return
            if x["statut"] != "ok":
                w(f"Contrôle non terminé ({x['motif']}) : voir le journal du serveur.")
                raise SystemExit(1)
            r = CQ.dernier()[1]
        else:
            r = CQ.executer(enregistrer=False)
        w(f"== CONTRÔLE DU FUEL, {CQ.libelle_mois(r['mois'])} ==" + ("" if o["envoyer"] else " (essai à blanc : rien n'est envoyé ni enregistré)"))
        w(f"Durée : {r['duree_s']} s ; {len(r['problemes'])} point(s) ouvert(s), {len(r['regles'])} réglé(s)"
          + (f" ; calcul du mois {r['relance_calcul']}" if r["relance_calcul"] else ""))
        for g, lib in CQ.GROUPES.items():
            m, ls = r["mails"][g], [x for x in r["problemes"] if x["groupe"] == g]
            w(f"\n{lib.upper()} : {len(ls)} point(s) ; {STATUTS[m['statut']]}" + (f" : {m['motif']}" if m["motif"] else "") + f" ; {m['destinataires']} destinataire(s)")
            for x in ls:
                w("  " + "\n  ".join(CQ._ligne(x)) + ("\n    (non revérifié aujourd'hui)" if x["non_verifie"] else ""))
        if r["regles"]:
            w("\nRÉGLÉ : " + " ; ".join(x["titre"] for x in r["regles"]))
        for x in r["avertissements"]:
            w(f"  ! {x}")

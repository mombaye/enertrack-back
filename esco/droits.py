"""Matrice des droits ESCO — maquette « Utilisateurs & rôles », reprise telle quelle (décision du 23/12/2026).

| Rôle             | Pilotage | Facturation | Financier | Énergie    | Carburant  | Admin   |
|------------------|----------|-------------|-----------|------------|------------|---------|
| Direction        | Lecture  | Lecture     | Lecture   | Lecture    | Lecture    | —       |
| Certification    | Lecture  | Validation  | —         | Lecture    | —          | —       |
| NRJ Desk         | Lecture  | Édition     | —         | Édition    | Lecture    | —       |
| Grid Manager     | Lecture  | Lecture     | Lecture   | Validation | —          | —       |
| O&M              | Lecture  | —           | —         | Lecture    | Édition    | —       |
| Carburant        | Lecture  | —           | —         | —          | Validation | —       |
| Admin plateforme | Lecture  | Lecture     | Lecture   | Lecture    | Lecture    | Édition |

Validation = bon à payer, commande, clôture de ticket. Usages : attribution des tickets et des alertes mail par rôle ;
validation des tickets (valide_ticket) ; écrans (interface, src/auth/droitsEsco.ts) : un compte AVEC rôle ESCO ne voit que
les modules où il a au moins « Lecture ». Transition : un compte SANS rôle ESCO garde exactement ses accès actuels, et le
rôle ESCO ne retire jamais rien à un admin plateforme. Les droits du rôle plateforme et du rôle Fuel s'appliquent en plus.
"""
from __future__ import annotations

MODULES = ("PILOTAGE", "FACTURATION", "FINANCIER", "ENERGIE", "CARBURANT", "ADMIN")
MODULES_LIBELLES = {"PILOTAGE": "Pilotage", "FACTURATION": "Facturation", "FINANCIER": "Financier", "ENERGIE": "Énergie",
                    "CARBURANT": "Carburant", "ADMIN": "Admin"}
L, E, V = "LECTURE", "EDITION", "VALIDATION"
NIVEAUX = (L, E, V)

MATRICE: dict[str, dict[str, str | None]] = {
    "DIRECTION":     dict(zip(MODULES, (L, L, L, L, L, None))),
    "CERTIFICATION": dict(zip(MODULES, (L, V, None, L, None, None))),
    "NRJ_DESK":      dict(zip(MODULES, (L, E, None, E, L, None))),
    "GRID_MANAGER":  dict(zip(MODULES, (L, L, L, V, None, None))),
    "OM":            dict(zip(MODULES, (L, None, None, L, E, None))),
    "CARBURANT":     dict(zip(MODULES, (L, None, None, None, V, None))),
    "ADMIN":         dict(zip(MODULES, (L, L, L, L, L, E))),
}


def niveau(role_esco: str | None, module: str) -> str | None:
    return (MATRICE.get(role_esco or "") or {}).get(module)


def peut(role_esco: str | None, module: str, niveau_requis: str) -> bool:
    n = niveau(role_esco, module)
    return n is not None and NIVEAUX.index(n) >= NIVEAUX.index(niveau_requis)


def matrice_publique() -> dict:
    from django.contrib.auth import get_user_model

    U = get_user_model()
    libelles = dict(U.ESCO_ROLE_CHOICES)
    actifs = U.objects.filter(is_active=True)
    return {
        "modules": [{"cle": m, "libelle": MODULES_LIBELLES[m]} for m in MODULES],
        "roles": [{"cle": r, "libelle": libelles[r], "droits": MATRICE[r], "nb_utilisateurs": actifs.filter(role_esco=r).count()}
                  for r in MATRICE],
        "nb_actifs": actifs.count(),
        "nb_sans_role": actifs.filter(role_esco="").count(),
        "applique_aux_ecrans": True,
        "note": ("Sert à attribuer les tickets et les alertes mail, à valider les tickets, et limite les écrans : un compte "
                 "avec rôle ESCO ne voit que ses modules. Un compte sans rôle ESCO garde ses accès actuels."),
    }


# Module de la matrice dont relève chaque source de ticket (validation = clôture avec gain, voir esco/views.py).
MODULE_SOURCE = {
    "MARGE_NOK": "FINANCIER", "CERTIFICATION": "FACTURATION", "NON_PARVENUE": "FACTURATION",
    "PENALITE_COSPHI": "ENERGIE", "PENALITE_PUISSANCE": "ENERGIE", "TARIF_OPTIMISABLE": "ENERGIE",
    "FUEL_RUPTURE": "CARBURANT", "FUEL_NON_CERTIFIE": "CARBURANT",
}


def valide_ticket(user, source: str) -> bool:
    """Règle actuelle (rôles plateforme admin / manager) OU rôle ESCO qui a « Validation » sur le module de la source.
    N'enlève aucun droit existant : le rôle ESCO ne fait qu'ajouter la validation prévue par la matrice."""
    if getattr(user, "role", None) in ("admin", "manager"):
        return True
    return peut(getattr(user, "role_esco", ""), MODULE_SOURCE.get(source, ""), V)

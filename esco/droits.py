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

Validation = bon à payer, commande, clôture de ticket. Usage actuel : attribution des tickets et des alertes mail par rôle.
Le blocage des écrans n'est PAS encore appliqué (il viendra page par page, pour ne couper l'accès à personne d'un coup) ;
les droits actuels (rôle plateforme, rôle Fuel) restent inchangés.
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
        "applique_aux_ecrans": False,
        "note": "Sert à attribuer les tickets et les alertes mail. Les accès aux écrans restent ceux d'aujourd'hui.",
    }

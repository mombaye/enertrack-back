"""Matrice des droits du module Fuel (addendum PO-1, lot R7, 17/12/2026). Contrôlée côté serveur : refus = 403.

| Rôle Fuel                    | Lecture | Écriture / validation                                                              |
|------------------------------|---------|------------------------------------------------------------------------------------|
| Fuel Manager                 | oui     | demandes de qualification, validation Ops des commandes, pertes non saisies par lui |
| Energy Desk Manager local    | oui     | puissance GE, modèles par plaque, certification manuelle, validations de quantités, |
|                              |         | référentiel GE, rapprochement des commandes, gel J+5                                |
| Support régional Energy Desk | oui     | aucune écriture sur les quantités ni sur les validations                            |
| O&M                          | oui     | justification des écarts de commande                                                |
| Direction                    | oui     | aucune                                                                              |
| Admin plateforme             | oui     | TOUT (décision du 17/12/2026, l'emporte sur la spec R7 « un admin ne valide pas »)  |

TRANSITION (pour ne bloquer personne au déploiement) : tant qu'AUCUN compte actif n'a le rôle « Energy Desk Manager
local » (seul valideur), l'ancienne règle s'applique (rôles plateforme admin / manager valident tout). Dès qu'un compte
actif reçoit ce rôle, la matrice ci-dessus s'applique strictement à tous les autres comptes.

ADMIN : le rôle plateforme « admin » voit et fait tout dans le module Fuel, dans les deux modes (décision du user du
17/12/2026 : « le compte admin doit avoir la vue sur toutes ces parties », précisé « tout voir et tout faire »)."""
from __future__ import annotations

from django.core.cache import cache
from rest_framework.permissions import BasePermission

FUEL_MANAGER = "FUEL_MANAGER"
ENERGY_DESK_LOCAL = "ENERGY_DESK_LOCAL"
SUPPORT_REGIONAL = "SUPPORT_REGIONAL"
OM = "OM"
DIRECTION = "DIRECTION"
ROLES = (FUEL_MANAGER, ENERGY_DESK_LOCAL, SUPPORT_REGIONAL, OM, DIRECTION)

# Actions protégées → rôles Fuel autorisés (matrice stricte)
VALIDER_QUANTITE = "valider_quantite"     # cuves, relevés, mouvements, bilans, classification ENOC
VALIDER_CPH = "valider_cph"               # modèles par plaque, puissance GE, paramètres CPH
CORRIGER_REFERENTIEL = "corriger_referentiel"
ENVOYER_DEMANDE = "envoyer_demande"       # demandes de qualification / relances terrain
IMPORTER = "importer"                     # fichiers de Configuration (clôture, Base GE, capteurs…), recalculs
CERTIFIER = "certifier"                   # certification manuelle d'un bilan
MATRICE = {
    IMPORTER: {FUEL_MANAGER, ENERGY_DESK_LOCAL},
    CERTIFIER: {ENERGY_DESK_LOCAL},
    VALIDER_QUANTITE: {ENERGY_DESK_LOCAL, FUEL_MANAGER},
    VALIDER_CPH: {ENERGY_DESK_LOCAL},
    CORRIGER_REFERENTIEL: {ENERGY_DESK_LOCAL},
    ENVOYER_DEMANDE: {FUEL_MANAGER, ENERGY_DESK_LOCAL},
}
ADMIN = "admin"
LEGACY_ROLES = {"admin", "manager"}       # ancienne règle (rôle plateforme), active pendant la transition
_CACHE_KEY = "fuel-droits-strict-v1"


def mode_strict() -> bool:
    """Vrai dès qu'un compte actif a le rôle Energy Desk Manager local (mis en cache 60 s ; vidé à chaque modification)."""
    v = cache.get(_CACHE_KEY)
    if v is None:
        from django.contrib.auth import get_user_model

        v = get_user_model().objects.filter(is_active=True, role_fuel=ENERGY_DESK_LOCAL).exists()
        cache.set(_CACHE_KEY, v, 60)
    return bool(v)


def vider_cache() -> None:
    cache.delete(_CACHE_KEY)


def peut(user, action: str) -> bool:
    if not (user and getattr(user, "is_authenticated", False) and getattr(user, "is_active", True)):
        return False
    if getattr(user, "role", None) == ADMIN:   # l'admin plateforme a tous les droits Fuel (décision du 17/12/2026)
        return True
    if not mode_strict():
        # A3 (28/12/2026) : le Fuel Manager valide les vols et vidanges, même avant l'arrivée d'un Energy Desk Manager local
        return getattr(user, "role", None) in LEGACY_ROLES or (action == VALIDER_QUANTITE and getattr(user, "role_fuel", "") == FUEL_MANAGER)
    return getattr(user, "role_fuel", "") in MATRICE.get(action, set())


def droits(user) -> dict:
    """Droits Fuel de l'utilisateur (renvoyés au front, qui n'affiche que ce que le serveur accepte)."""
    return {"role_fuel": getattr(user, "role_fuel", "") or None, "mode": "strict" if mode_strict() else "transition",
            "actions": {a: peut(user, a) for a in MATRICE}}


def permission(action: str):
    """Classe de permission DRF pour une action de la matrice."""

    class _P(BasePermission):
        message = f"Action réservée aux rôles Fuel : {', '.join(sorted(MATRICE[action]))} et à l'admin (lot R7)."

        def has_permission(self, request, view):
            return peut(request.user, action)

    _P.__name__ = f"PeutFuel_{action}"
    return _P


def _connect() -> None:
    """Cache du mode vidé à chaque création / modification / suppression d'un compte."""
    from django.contrib.auth import get_user_model
    from django.db.models.signals import post_delete, post_save

    model = get_user_model()
    post_save.connect(lambda **k: vider_cache(), sender=model, weak=False, dispatch_uid="fuel-droits-save")
    post_delete.connect(lambda **k: vider_cache(), sender=model, weak=False, dispatch_uid="fuel-droits-delete")

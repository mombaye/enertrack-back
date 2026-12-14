# certification/services/efms.py
"""Base commune de la lecture des mesures FMS (Grid, ACM) pour la certification.

Depuis le 14/12/2026, eFMS (SQL Server via VPN) est abandonné : les mesures sont lues dans
Snowflake par SnowflakeEfmsService (snowflake_efms.py), qui hérite de cette classe. Il ne reste
ici que ce qui est indépendant de la source : conversions index / somme → kWh, clés et lecture
du cache Redis d'une campagne, et les exceptions levées par les services de mesure.
"""
import logging
from datetime import date
from decimal import Decimal
from typing import Optional

from django.core.cache import cache

logger = logging.getLogger(__name__)


class EfmsConnectionError(Exception):
    pass

class EfmsQueryError(Exception):
    pass


class EfmsService:

    MIN_DAYS_DENSE      = 20
    MIN_POINTS_EXTRAPOL = 3

    # TTL cache Redis (2h — largement suffisant pour un batch)
    CACHE_TTL = 7200

    # ─────────────────────────────────────────────────────────────────────────
    # Clés de cache Redis
    # ─────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _cache_key_acm(cert_batch_id: int) -> str:
        return f"efms:acm:batch:{cert_batch_id}"

    @staticmethod
    def _cache_key_grid(cert_batch_id: int) -> str:
        return f"efms:grid:batch:{cert_batch_id}"

    @staticmethod
    def _cache_entry_key(site_id: str, date_debut: date, date_fin: date) -> str:
        """
        Clé composite site+période dans le cache d'un batch. Un même site peut
        avoir plusieurs factures (donc plusieurs périodes) dans un même batch
        de certification — indexer uniquement par site_id ferait que la
        dernière période traitée écrase silencieusement le cache des autres
        factures de ce site.
        """
        return f"{site_id}|{date_debut.isoformat()}|{date_fin.isoformat()}"

    # ─────────────────────────────────────────────────────────────────────────
    # Helpers conversion → conso kWh
    # ─────────────────────────────────────────────────────────────────────────

    def _delta_to_conso(
        self,
        idx_max,
        idx_min,
        nb_pts: int,
        span_days: int,
        nb_jours_cible: int,
        fenetre_delta=None,
        fenetre_nb: int = 0,
        fenetre_span: int = 1,
    ) -> Optional[Decimal]:
        """
        Convertit MAX-MIN d'un index cumulatif ACM en conso kWh.
        Logique adaptive : exact si dense, extrapolation sinon, ±90j en dernier recours.
        """
        if idx_max is not None and idx_min is not None and nb_pts >= self.MIN_POINTS_EXTRAPOL:
            delta = Decimal(str(idx_max)) - Decimal(str(idx_min))
            if delta > Decimal("0"):
                if nb_pts >= self.MIN_DAYS_DENSE:
                    return delta
                span = max(1, span_days)
                moy  = delta / Decimal(str(span))
                return moy * Decimal(str(nb_jours_cible))

        # Fenêtre ±90j
        if fenetre_delta is not None and fenetre_nb >= self.MIN_POINTS_EXTRAPOL:
            d = Decimal(str(fenetre_delta))
            if d > Decimal("0"):
                moy = d / Decimal(str(max(1, fenetre_span)))
                return moy * Decimal(str(nb_jours_cible))

        return None

    def _sum_to_conso(
        self,
        total,
        nb_pts: int,
        nb_jours_cible: int,
        fenetre_moy=None,
        fenetre_nb: int = 0,
    ) -> Optional[Decimal]:
        """Convertit un SUM Grid en conso kWh, avec extrapolation si épars."""
        if total is not None and nb_pts >= self.MIN_POINTS_EXTRAPOL:
            t = Decimal(str(total))
            if nb_pts >= self.MIN_DAYS_DENSE:
                return t
            moy = t / Decimal(str(nb_pts))
            return moy * Decimal(str(nb_jours_cible))

        if fenetre_moy is not None and fenetre_nb >= self.MIN_POINTS_EXTRAPOL:
            return Decimal(str(fenetre_moy)) * Decimal(str(nb_jours_cible))

        return None

    # ─────────────────────────────────────────────────────────────────────────
    # Lecture depuis le cache (utilisé par certify_single_invoice)
    # ─────────────────────────────────────────────────────────────────────────

    def get_prefetched_entries(
        self, cert_batch_id: int, site_id: str, date_debut: date, date_fin: date
    ) -> tuple[Optional[dict], Optional[dict]]:
        """
        (entrée Grid, entrée ACM) préchargées pour cette facture, ou None si absente du cache.
        Une entrée présente dont les valeurs sont None signifie « aucune donnée trouvée » :
        réinterroger la source pour la même fenêtre redonnerait le même résultat.
        """
        k = self._cache_entry_key(site_id, date_debut, date_fin)
        grid = (cache.get(self._cache_key_grid(cert_batch_id)) or {}).get(k)
        acm = (cache.get(self._cache_key_acm(cert_batch_id)) or {}).get(k)
        return grid, acm

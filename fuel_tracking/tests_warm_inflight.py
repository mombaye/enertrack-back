"""Suivi Conso : une lecture FMS / ENOC en tâche de fond n'est jamais relancée en double pendant qu'elle tourne (02/12/2026)."""
from datetime import date
from unittest import mock

from django.core.cache import cache
from django.test import TestCase

from fuel_tracking.services import stock_initial_sources as S

A, B, C = ("DKR_0001", date(2026, 11, 1)), ("DKR_0002", date(2026, 11, 1)), ("DKR_0003", date(2026, 11, 1))


class WarmInflightTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_paires_en_cours_non_relancees(self):
        self.assertEqual(S.claim_pairs({A, B}), [A, B])
        self.assertEqual(S.claim_pairs({A, B}), [])            # rafraîchissement de la page : pas de 2e lecture
        self.assertEqual(S.claim_pairs({A, B, C}), [C])        # seule la nouvelle paire est lue

    def test_liberees_en_fin_de_tache_meme_en_erreur(self):
        from fuel_tracking.tasks import warm_stock_initial_sources

        S.claim_pairs({A})
        with mock.patch.object(S, "warm_pairs", side_effect=RuntimeError("Snowflake")):
            with self.assertRaises(RuntimeError):
                warm_stock_initial_sources.apply(args=[[[A[0], A[1].isoformat()]]]).get()
        self.assertEqual(S.claim_pairs({A}), [A])

    def test_expiration_apres_la_duree_maximale_de_la_tache(self):
        import time

        S.claim_pairs({A})
        with mock.patch.object(time, "time", return_value=time.time() + S.INFLIGHT_TTL + 1):
            self.assertEqual(S.claim_pairs({A}), [A])

# core/tests_mail.py
"""Le serveur mail est-il réglé ? (core/mail.py) : un écran ne dit « Mail envoyé » que si un message peut vraiment partir."""
from django.test import SimpleTestCase, override_settings

from core.mail import NON_REGLE, motif_mail_non_pret

SMTP = "django.core.mail.backends.smtp.EmailBackend"


class ServeurMailTests(SimpleTestCase):
    def test_sans_reglage_aucun_mail_ne_part(self):
        for b in ("console", "dummy", "filebased"):
            with override_settings(EMAIL_BACKEND=f"django.core.mail.backends.{b}.EmailBackend", EMAIL_HOST="smtp.exemple.test"):
                self.assertEqual(motif_mail_non_pret(), NON_REGLE, b)
        with override_settings(EMAIL_BACKEND=""):
            self.assertEqual(motif_mail_non_pret(), NON_REGLE)

    def test_smtp_sans_hote_n_est_pas_pret(self):
        for hote in ("", "localhost"):
            with override_settings(EMAIL_BACKEND=SMTP, EMAIL_HOST=hote):
                self.assertEqual(motif_mail_non_pret(), NON_REGLE)

    def test_smtp_regle(self):
        with override_settings(EMAIL_BACKEND=SMTP, EMAIL_HOST="smtp.exemple.test"):
            self.assertIsNone(motif_mail_non_pret())

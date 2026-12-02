"""audit_correctifs_conso : un classeur --comparer absent est signalé AVANT les lectures Snowflake / ENOC (02/12/2026)."""
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase


class AuditComparerTests(SimpleTestCase):
    def test_classeur_absent_refuse_avant_toute_lecture(self):
        with mock.patch("fuel_tracking.management.commands.audit_correctifs_conso.screen_rows") as rows, \
                self.assertRaisesMessage(CommandError, "data_imports/"):
            call_command("audit_correctifs_conso", mois="2026-10", comparer="/tmp/absent_audit_avant.xlsx")
        rows.assert_not_called()

    def test_dossier_de_sortie_absent_refuse(self):
        with mock.patch("fuel_tracking.management.commands.audit_correctifs_conso.screen_rows") as rows, \
                self.assertRaisesMessage(CommandError, "Dossier de sortie introuvable"):
            call_command("audit_correctifs_conso", mois="2026-10", xlsx="/dossier/inexistant/a.xlsx")
        rows.assert_not_called()

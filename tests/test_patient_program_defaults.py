"""Visibility review and program defaults for the format-five target."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from carlos_ctl import o19etl, o19roles


class TestPatientProgramDefaults(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        source = Path(temp.name) / "source.properties"
        deploy = Path(temp.name) / "carlos.properties"
        source.write_text("program=on\n")
        deploy.write_text("program=off\nFILTER_ON_FACILITY=false\n")
        self.ctx = {"properties": str(source), "deploy_properties": str(deploy)}

    def test_stock_source_needs_no_acknowledgement(self):
        mandatory, changes = o19etl.clinical_default_findings(
            self.ctx, MagicMock(), "fixture", {"program": {}})
        self.assertEqual((mandatory, changes), ([], []))

    def test_effective_restrictions_are_reported_and_target_settings_still_checked(self):
        Path(self.ctx["properties"]).write_text("program=on\nFILTER_ON_FACILITY=true\n")
        Path(self.ctx["deploy_properties"]).write_text("FILTER_ON_FACILITY=true\n")
        mandatory, changes = o19etl.clinical_default_findings(
            self.ctx, lambda _sql: [("2",)], "fixture", {"program_access": {}})
        self.assertEqual(len(mandatory), 1)
        self.assertIn("FILTER_ON_FACILITY", mandatory[0])
        self.assertEqual(len(changes), 2)
        self.assertIn("program_access", changes[1])

    def test_reports_missing_facility_mapping_only_when_there_is_a_choice(self):
        for count in (0, 1, 2):
            with self.subTest(enabled_facilities=count):
                read = MagicMock(return_value=[(str(count),)])
                mandatory, changes = o19etl.clinical_default_findings(
                    self.ctx, read, "fixture", {"Facility": {}, "provider": {}, "security": {}})
                self.assertEqual(bool(mandatory), count > 1)
                if count > 1:
                    self.assertIn("no provider_facility table", mandatory[0])
                self.assertEqual(changes, [])
                read.assert_called_once_with("SELECT COUNT(*) FROM `fixture`.`Facility` WHERE disabled = 0")

    def test_new_target_preserves_memberships_without_writing_any(self):
        run = MagicMock()
        with patch.object(o19roles.o19map_schema, "clinical_defaults_supported", return_value=True):
            o19roles.roles_program_memberships(run)
        run.query.assert_not_called()
        run.record_appended.assert_not_called()
        run.report.assert_called_once()

    def test_day_schedule_report_describes_retained_appointment_tags(self):
        run = MagicMock()
        run.ledger = {}
        run.plan.return_value = 2
        with patch.object(o19roles.o19map_schema, "clinical_defaults_supported", return_value=True):
            o19roles.roles_report_appointment_programs(run)
        self.assertIn("does not hide an appointment", run.report.call_args.args[0])

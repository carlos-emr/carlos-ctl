"""Visibility review and program defaults for the format-five target."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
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

    def test_source_login_can_reuse_the_destination_seed_number(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE Facility (id INT, disabled INT);
                INSERT INTO Facility VALUES (2, 0), (7, 0);
                CREATE TABLE provider (provider_no TEXT, status TEXT);
                INSERT INTO provider VALUES ('999998', '1');
                CREATE TABLE security (provider_no TEXT);
                INSERT INTO security VALUES ('999998');
                CREATE TABLE provider_facility (provider_no TEXT, facility_id INT);
                CREATE TABLE program_provider (provider_no TEXT);
                INSERT INTO program_provider VALUES ('999998');
            """)
            tables = {"Facility", "provider", "security", "provider_facility", "program_provider"}
            mandatory, changes = o19etl.clinical_default_findings(
                self.ctx, lambda sql: db.execute(sql).fetchall(), "main", tables)
            self.assertIn("1 unassigned logins", mandatory[0])
            self.assertIn("program_provider contains 1", changes[0])

    def test_dev_target_checks_the_source_and_only_explicit_deployment_files(self):
        ctx = {"dev_target": True, "properties": self.ctx["properties"]}
        mandatory, changes = o19etl.clinical_default_findings(
            ctx, lambda sql: [("2",)], "fixture", {"Facility", "program_provider"})
        self.assertEqual(len(mandatory), 1)
        self.assertIn("no provider_facility table", mandatory[0])
        self.assertIn("program_provider", changes[0])
        ctx["deploy_properties"] = self.ctx["deploy_properties"]
        Path(ctx["deploy_properties"]).write_text("program=on\n")
        mandatory, _ = o19etl.clinical_default_findings(ctx, MagicMock(), "fixture", {})
        self.assertIn("set program to off", mandatory[0])

    def test_day_schedule_report_describes_retained_appointment_tags(self):
        run = MagicMock()
        run.ledger = {}
        run.plan.return_value = 2
        with patch.object(o19roles.o19map_schema, "clinical_defaults_supported", return_value=True):
            o19roles.roles_report_appointment_programs(run)
        self.assertIn("does not hide an appointment", run.report.call_args.args[0])

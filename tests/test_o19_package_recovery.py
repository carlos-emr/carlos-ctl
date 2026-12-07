# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Only an untouched import may adopt a lossless schema widening."""

from contextlib import redirect_stderr
import copy
import hashlib
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from carlos_ctl import o19etl, o19import, schema_contract


def metadata(kind="varchar(30)"):
    """Build a minimal physical contract with a variable capacity under test."""
    result = {name: [] for name in schema_contract.FIELDS}
    result["columns"] = [["favorites", "BN", kind, "YES", "NULL", "",
                          "utf8mb4", "utf8mb4_general_ci", "", 2]]
    return result


class TestWideningTransition(unittest.TestCase):
    def test_packaged_transition_binds_ledger_physical_source_and_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "contracts").mkdir()
            path = root / "contracts" / "o19-pre-copy-transitions.json"
            for province in ("on", "bc"):
                with self.subTest(province=province):
                    old = {"format": schema_contract.FORMAT, "province": province,
                           "migration_sha256": "b" * 64, "schema": metadata()}
                    new = copy.deepcopy(old)
                    new["migration_sha256"] = "c" * 64
                    new["schema"]["indexes"] = [["favorites", "example", "1", "1", "BN", "A", None, "BTREE", "NO"]]
                    old_sha = schema_contract.contract_sha256(old)
                    entry = {"province": province, "from_contract_sha256": old_sha,
                             "from_migrations_sha256": old["migration_sha256"],
                             "to_contract_sha256": schema_contract.contract_sha256(new)}
                    path.write_text(json.dumps([entry]))
                    self.assertEqual(schema_contract.pre_copy_transition(root, old_sha, new, old["schema"]), old)
                    for stored, ledger, candidate, physical in [
                            (entry, "different ledger", new, old["schema"]),
                            (entry, old_sha, new, metadata("text")),
                            (entry, old_sha, dict(new, migration_sha256="d" * 64), old["schema"]),
                            (dict(entry, province="other"), old_sha, new, old["schema"]),
                            (dict(entry, from_migrations_sha256="e" * 64), old_sha, new, old["schema"])]:
                        path.write_text(json.dumps([stored]))
                        self.assertIsNone(schema_contract.pre_copy_transition(root, ledger, candidate, physical))
            path.unlink()
            self.assertIsNone(schema_contract.pre_copy_transition(root, old_sha, new, old["schema"]))

    def test_character_to_byte_capacity_uses_the_existing_character_set(self):
        """Admit only transitions large enough for that charset's worst case."""
        for charset, accepted in (("ascii", True), ("latin1", True),
                                  ("cp1251", True), ("ucs2", True),
                                  ("utf8mb3", True), ("utf8mb4", False),
                                  ("unknown_charset", False)):
            with self.subTest(charset=charset):
                before, after = metadata("varchar(20000)"), metadata("text")
                for data in (before, after):
                    data["columns"][0][6:8] = [charset, charset + "_bin"]
                self.assertEqual(schema_contract.widening_columns(after, before),
                                 ["favorites.BN"] if accepted else [])

    def test_accepts_only_capacity_growth_with_other_attributes_identical(self):
        self.assertEqual(schema_contract.widening_columns(
            metadata("varchar(255)"), metadata()), ["favorites.BN"])
        self.assertEqual(schema_contract.widening_columns(
            metadata("mediumtext"), metadata("text")), ["favorites.BN"])
        self.assertEqual(schema_contract.widening_columns(
            metadata("mediumtext"), metadata("varchar(65535)")), ["favorites.BN"])

    def test_rejects_shrinking_and_unrelated_schema_drift(self):
        """Only growth with identical surrounding metadata is eligible for recovery."""
        for wanted in ("varchar(20)", "int", "varbinary(255)"):
            self.assertEqual(schema_contract.widening_columns(
                metadata(wanted), metadata()), [])
        self.assertEqual(schema_contract.widening_columns(
            metadata("char(255)"), metadata()), [])
        for index, changed in ((3, "NO"), (7, "utf8mb4_bin"), (9, 3)):
            actual = metadata()
            actual["columns"][0][index] = changed
            self.assertEqual(schema_contract.widening_columns(
                metadata("varchar(255)"), actual), [])

    def test_text_to_varchar_is_not_a_generic_safe_upgrade(self):
        self.assertEqual(schema_contract.widening_columns(
            metadata("varchar(65535)"), metadata("text")), [])

    def test_beta10_fixed_billing_fields_can_recover_only_the_exact_transition(self):
        for table, col, old_type in (("billing_on_cheader1", "hin", "char(10)"),
                                     ("billing_on_header", "specialty", "char(2)")):
            before, after = metadata(old_type), metadata("varchar(255)")
            for schema in (before, after):
                schema["columns"][0][:2] = [table, col]
            self.assertEqual(schema_contract.widening_columns(after, before), [table + "." + col])
            after["columns"][0][7] = "utf8mb4_bin"
            self.assertEqual(schema_contract.widening_columns(after, before), [])


class TestPreCopyRecovery(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.ctx = {"state_dir": self.directory.name, "resume": True,
                    "state": {"inputs": {"schema_map_version": "old",
                                          "target_contract_sha256": "old"}},
                    "schema_contract": {"schema": metadata("varchar(255)")},
                    "target_contract_sha256": "new", "contract_refresh": True,
                    "target_db": "carlos",
                    "query": lambda sql: [[o19import.o19map_schema.SEED_USER_NAME]]}

    def test_additive_billing_transition_uses_exact_old_ledger_and_pristine_checks(self):
        legacy = {"schema": metadata()}
        self.ctx["schema_contract"]["schema"]["tables"] = [["billing_filename_import", "InnoDB", "Dynamic", "utf8mb4_general_ci"]]
        self.ctx["previous_contract_sha256"] = hashlib.sha256(
            json.dumps(legacy, sort_keys=True).encode()).hexdigest()
        with mock.patch.object(o19import.HOST, "pre_copy_schema_contract", return_value=None), \
                mock.patch.object(o19import.HOST, "pre_billing_schema_contract", return_value=legacy), \
                mock.patch.object(o19import, "gather_copy_counts", return_value={}), \
                mock.patch.object(o19import, "startup_row_counts", return_value={}), \
                mock.patch.object(o19import.HOST, "backup_configured", return_value=True), \
                mock.patch.object(o19import.HOST, "pre_import_backup", return_value=(True, "")), \
                mock.patch.object(o19import.HOST, "import_schema_upgrade", return_value=0) as migrate:
            o19import.prepare_pre_copy_upgrade(self.ctx, metadata())
        migrate.assert_called_once_with()
        self.assertEqual(self.ctx["state"]["inputs"]["target_contract_sha256"], "old")

    def test_known_consent_transition_requires_exact_recorded_and_physical_contract(self):
        legacy = {"schema": metadata()}
        self.ctx["schema_contract"]["schema"]["indexes"] = [["new Consent constraint"]]
        self.ctx["previous_contract_sha256"] = hashlib.sha256(
            json.dumps(legacy, sort_keys=True).encode()).hexdigest()
        with mock.patch.object(o19import.HOST, "pre_copy_schema_contract", return_value=legacy), \
                mock.patch.object(o19import, "gather_copy_counts", return_value={}), \
                mock.patch.object(o19import, "startup_row_counts", return_value={}), \
                mock.patch.object(o19import, "pristine_violations", return_value=[]), \
                mock.patch.object(o19import.HOST, "backup_configured", return_value=True), \
                mock.patch.object(o19import.HOST, "pre_import_backup", return_value=(True, "")), \
                mock.patch.object(o19import.HOST, "import_schema_upgrade", return_value=0) as migrate:
            o19import.prepare_pre_copy_upgrade(self.ctx, metadata())
            migrate.assert_called_once()
            migrate.reset_mock()
            self.ctx["previous_contract_sha256"] = "different package"
            o19import.prepare_pre_copy_upgrade(self.ctx, metadata())
            migrate.assert_not_called()

    def test_failed_backup_never_runs_migrations_or_changes_binding(self):
        with mock.patch.object(o19import, "gather_copy_counts", return_value={}), \
                mock.patch.object(o19import, "startup_row_counts", return_value={}), \
                mock.patch.object(o19import, "pristine_violations", return_value=[]), \
                mock.patch.object(o19import.HOST, "backup_configured", return_value=True), \
                mock.patch.object(o19import.HOST, "pre_import_backup", return_value=(False, "test failure")), \
                mock.patch.object(o19import.HOST, "import_schema_upgrade") as migrate, \
                self.assertRaises(SystemExit):
            o19import.prepare_pre_copy_upgrade(self.ctx, metadata())
        migrate.assert_not_called()
        self.assertEqual(self.ctx["state"]["inputs"]["target_contract_sha256"], "old")
        self.assertNotIn("package-recovery", self.ctx["state"].get("phases", {}))

    def test_source_set_is_updated_and_invalid_source_set_cannot_rebind(self):
        path = Path(self.directory.name) / "source-set.json"
        path.write_text('{"target_contract_sha256":"old","sources":["retained"]}')
        o19import.commit_pre_copy_contract(self.ctx)
        self.assertEqual(json.loads(path.read_text()),
                         {"target_contract_sha256": "new", "sources": ["retained"]})
        self.ctx["state"]["inputs"]["target_contract_sha256"] = "old"
        path.write_text("broken JSON")
        with self.assertRaises(SystemExit):
            o19import.commit_pre_copy_contract(self.ctx)
        self.assertEqual(self.ctx["state"]["inputs"]["target_contract_sha256"], "old")

    def test_backup_and_migrate_only_after_pristine_checks(self):
        """Establish pristine data before backup and schema writes."""
        calls = []
        with mock.patch.object(o19import, "gather_copy_counts", return_value={}), \
                mock.patch.object(o19import, "startup_row_counts", return_value={}), \
                mock.patch.object(o19import, "pristine_violations", return_value=[]), \
                mock.patch.object(o19import.HOST, "backup_configured", return_value=True), \
                mock.patch.object(o19import.HOST, "pre_import_backup",
                                  side_effect=lambda: (calls.append("backup") or True, "")), \
                mock.patch.object(o19import.HOST, "import_schema_upgrade",
                                  side_effect=lambda: calls.append("migrate") or 0):
            o19import.prepare_pre_copy_upgrade(self.ctx, metadata())
        self.assertEqual(calls, ["backup", "migrate"])
        # The old binding stands until P0 verifies the upgraded schema.
        self.assertEqual(self.ctx["state"]["inputs"]["target_contract_sha256"], "old")
        o19import.commit_pre_copy_contract(self.ctx)
        self.assertEqual(self.ctx["state"]["inputs"]["target_contract_sha256"], "new")
        self.assertEqual(len(self.ctx["state"]["package_recoveries"]), 1)

    def test_backup_can_be_reused_only_if_the_migration_was_never_dispatched(self):
        with mock.patch.object(o19import, "gather_copy_counts", return_value={}), \
                mock.patch.object(o19import, "startup_row_counts", return_value={}), \
                mock.patch.object(o19import, "pristine_violations", return_value=[]), \
                mock.patch.object(o19import.HOST, "backup_configured", return_value=True), \
                mock.patch.object(o19import.HOST, "pre_import_backup", return_value=(True, "")) as backup, \
                mock.patch.object(o19import.HOST, "import_schema_upgrade", return_value=0) as migrate:
            with mock.patch.object(o19import, "report_append", side_effect=KeyboardInterrupt), \
                    self.assertRaises(KeyboardInterrupt):
                o19import.prepare_pre_copy_upgrade(self.ctx, metadata())
            self.ctx["state"] = o19import.load_state(self.directory.name)
            self.assertIs(self.ctx["state"]["phases"]["package-recovery"]["migration_dispatched"], False)
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                o19import.prepare_pre_copy_upgrade(self.ctx, metadata("varchar(31)"))
            migrate.assert_not_called()
            o19import.prepare_pre_copy_upgrade(self.ctx, metadata())
            self.assertIs(self.ctx["state"]["phases"]["package-recovery"]["migration_dispatched"], True)
            backup.assert_called_once_with()
            migrate.assert_called_once_with()

    def test_contract_six_cannot_resume_copied_consent_or_a_completed_etl_phase(self):
        from types import SimpleNamespace
        args = SimpleNamespace(dry_run=False, resume=True)
        with mock.patch.object(o19import, "_dev_mode", return_value=False), \
                mock.patch.object(o19import, "_province", return_value="on"), \
                mock.patch.object(o19import.o19map_schema, "bind"), \
                mock.patch.object(o19import.o19manifest, "load"), \
                mock.patch.object(o19import.o19_preflight, "load_manifest"), \
                mock.patch.object(o19import, "_target_db", return_value="carlos"), \
                mock.patch.object(o19import, "take_workspace_lock"):
            for tables, phases in [({"Consent": {"done": True}}, {}), ({}, {"etl": {"status": "done"}})]:
                o19etl.save_progress(self.directory.name, {"etl_contract": 6, "tables": tables})
                o19import.save_state(self.directory.name, {"inputs": {"etl_contract": 6}, "phases": phases})
                errors = StringIO()
                with redirect_stderr(errors), self.assertRaises(SystemExit):
                    o19import._make_ctx(args, True, state_dir=self.directory.name)
                self.assertIn("restore the pre-import snapshot", errors.getvalue())
                self.assertEqual(o19import.load_state(self.directory.name)["inputs"]["etl_contract"], 6)

    def test_interrupted_upgrade_requires_both_history_and_physical_schema_to_pass_on_resume(self):
        self.ctx.update(province="on", dev_target=False)
        expected = self.ctx["schema_contract"]["schema"]
        with mock.patch.object(o19import, "run_p0_capacity"), \
                mock.patch.object(schema_contract, "capture", return_value=metadata()) as capture, \
                mock.patch.object(o19import, "gather_copy_counts", return_value={}), \
                mock.patch.object(o19import, "startup_row_counts", return_value={}), \
                mock.patch.object(o19import, "pristine_violations", return_value=[]), \
                mock.patch.object(o19import.HOST, "backup_configured", return_value=True), \
                mock.patch.object(o19import.HOST, "pre_import_backup", return_value=(True, "")) as backup, \
                mock.patch.object(o19import.HOST, "import_schema_upgrade", side_effect=KeyboardInterrupt) as migrate, \
                mock.patch.object(o19import.HOST, "flyway_validate", side_effect=[1, 0, 0]):
            with self.assertRaises(KeyboardInterrupt):
                o19import.run_p0(self.ctx)

            self.ctx["state"] = o19import.load_state(self.directory.name)
            recovery = self.ctx["state"]["phases"]["package-recovery"]
            self.assertEqual(recovery["status"], "in-progress")

            for actual, refusal in ((expected, "Flyway validation failed"),
                                    (metadata(), "The recovery schema differs")):
                capture.return_value = actual
                errors = StringIO()
                with redirect_stderr(errors), self.assertRaises(SystemExit):
                    o19import.run_p0(self.ctx)
                self.assertIn(refusal, errors.getvalue())
                self.assertIn("journalctl -u carlos-emr-backup.service", errors.getvalue())
                self.assertIn(recovery["backup_requested_at"], errors.getvalue())
                self.assertIn("repair the Flyway migration or restore the database and import workspace",
                              errors.getvalue())
                self.assertEqual(o19import.load_state(self.directory.name)["inputs"]["target_contract_sha256"], "old")

            capture.return_value = expected
            o19import.run_p0(self.ctx)

        backup.assert_called_once_with()
        migrate.assert_called_once_with()
        state = o19import.load_state(self.directory.name)
        self.assertTrue(o19import.phase_done(state, "package-recovery"))
        self.assertEqual(state["inputs"]["target_contract_sha256"], "new")

    def test_older_recovery_without_a_marker_still_explains_a_flyway_refusal(self):
        self.ctx.update(province="on", dev_target=False)
        errors = StringIO()
        with mock.patch.object(o19import, "run_p0_capacity"), \
                mock.patch.object(schema_contract, "capture", return_value=self.ctx["schema_contract"]["schema"]), \
                mock.patch.object(o19import.HOST, "pre_copy_schema_contract", return_value=None), \
                mock.patch.object(o19import.HOST, "pre_billing_schema_contract", return_value=None), \
                mock.patch.object(o19import.HOST, "flyway_validate", return_value=1), \
                mock.patch.object(o19import.HOST, "import_schema_upgrade") as migrate, \
                redirect_stderr(errors), self.assertRaises(SystemExit):
            o19import.run_p0(self.ctx)
        migrate.assert_not_called()
        self.assertIn("Flyway validation failed", errors.getvalue())
        self.assertIn("use report.txt and `journalctl -u carlos-emr-backup.service`", errors.getvalue())
        self.assertEqual(self.ctx["state"]["inputs"]["target_contract_sha256"], "old")

    def test_partial_copy_never_runs_schema_upgrade(self):
        o19etl.save_progress(self.directory.name,
                             {"tables": {"favorites": {"started": True}}})
        with mock.patch.object(o19import.HOST, "import_schema_upgrade") as migrate:
            o19import.prepare_pre_copy_upgrade(self.ctx, metadata())
        migrate.assert_not_called()

    def test_target_with_clinic_rows_refuses_before_backup_or_migration(self):
        with mock.patch.object(o19import, "gather_copy_counts", return_value={}), \
                mock.patch.object(o19import, "startup_row_counts", return_value={}), \
                mock.patch.object(o19import, "pristine_violations", return_value=["clinic rows"]), \
                mock.patch.object(o19import.HOST, "pre_import_backup") as backup, \
                mock.patch.object(o19import.HOST, "import_schema_upgrade") as migrate, \
                self.assertRaises(SystemExit):
            o19import.prepare_pre_copy_upgrade(self.ctx, metadata())
        backup.assert_not_called()
        migrate.assert_not_called()

    def test_rename_only_ledger_may_rebind_but_a_copy_ledger_may_not(self):
        progress = {"tables": {}, "schema_map_version": "old",
                    "renamed_tables": ["consent -> Consent"]}
        o19etl.save_progress(self.directory.name, progress)
        current = o19etl.load_progress(self.directory.name, schema_map_version="new")
        self.assertEqual(current["schema_map_version"], "new")
        self.assertEqual(current["renamed_tables"], progress["renamed_tables"])
        copied = copy.deepcopy(progress)
        copied["tables"]["Consent"] = {"started": True}
        o19etl.save_progress(self.directory.name, copied)
        with self.assertRaises(SystemExit):
            o19etl.load_progress(self.directory.name, schema_map_version="new")

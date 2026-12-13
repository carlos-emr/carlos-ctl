# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""The phone conversion marker and the Java launch (contract: the carlos
repository's PhoneNumberConversionCli). The Java class is faked here; these
tests pin the command line, the environment and what is never echoed."""

import argparse
import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from carlos_ctl import dbops, o19host, phones, provision, util


class _Cp:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


class PhonesLaunchTest(unittest.TestCase):

    def _run_conversion(self, mode, route, stdout="{}", returncode=0, **kw):
        calls = []
        self.output = io.StringIO()
        settings = argparse.Namespace(db_name="carlos", db_host="127.0.0.1", db_port="3306",
                                      flyway_locations="classpath:db/migration/common")
        webapp = tempfile.mkdtemp(prefix="phones-webapp-")
        self.addCleanup(shutil.rmtree, webapp, True)
        os.makedirs(os.path.join(webapp, "WEB-INF", "lib"))
        properties = os.path.join(webapp, "carlos.properties")
        with open(properties, "w", encoding="latin-1") as fh:
            fh.write("db_username = carlos\ndb_password = s3cret\n")

        def fake_run(argv, **k):
            self.pass_fds = k["pass_fds"]
            calls.append((argv, k.get("env")))
            return _Cp(returncode, stdout)

        with mock.patch.object(dbops.config, "load", lambda: settings), \
                mock.patch.object(dbops, "WEBAPP", webapp), \
                mock.patch.object(dbops, "PROPERTIES", properties), \
                mock.patch.object(dbops, "_find_java", lambda: "/usr/bin/java"), \
                mock.patch.object(phones, "run", fake_run), \
                contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output):
            try:
                self.report = phones.run_conversion(mode, route, **kw)
            finally:
                self.webapp = webapp
        return calls

    def captured_output(self):
        return self.output.getvalue()

    def test_feature_is_none_without_the_manifest_key(self):
        with mock.patch.object(phones.o19manifest, "load", return_value={"TABLES": {}}):
            self.assertIsNone(phones.feature())

    def test_feature_is_none_and_silent_when_the_manifest_directory_is_missing(self):
        err = io.StringIO()
        with mock.patch.object(phones.o19manifest, "load",
                               side_effect=phones.o19manifest.ManifestError("not found")), \
                mock.patch.object(phones.o19manifest, "manifest_dir",
                                  return_value="/nonexistent/o19-manifest"), \
                contextlib.redirect_stderr(err):
            self.assertIsNone(phones.feature())
        self.assertEqual(err.getvalue(), "")

    def test_feature_warns_when_the_manifest_is_unusable(self):
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(phones.o19manifest, "manifest_dir", return_value=d), \
                mock.patch.object(phones.o19manifest, "load", side_effect=
                                  phones.o19manifest.ManifestError("bad: SECRET-CONTENT")), \
                contextlib.redirect_stderr(err):
            self.assertIsNone(phones.feature())
        self.assertIn("WARNING", err.getvalue())
        self.assertNotIn("SECRET-CONTENT", err.getvalue())

    def test_feature_returns_the_section_for_version_1(self):
        section = {"version": 1, "archive_table": "phone_number_original"}
        with mock.patch.object(phones.o19manifest, "load",
                               return_value={"PHONE_CONVERSION": section}):
            self.assertEqual(phones.feature(), section)

    def test_area_code_shape(self):
        for good in ("604", "250", "905"):
            self.assertTrue(phones.valid_area_code(good))
        for bad in ("60", "6045", "104", "911", "211", "60a", "", " 604"):
            self.assertFalse(phones.valid_area_code(bad))

    def test_launch_passes_credentials_by_environment_only(self):
        report = {"mode": "check", "route": "operator-command", "notStored": 0, "byField": []}
        calls = self._run_conversion("check", "operator-command", stdout=json.dumps(report))
        argv, env = calls[0]
        self.assertEqual(argv[1], "-cp")
        self.assertNotIn("carlos-flyway-runner.jar", argv[2])
        self.assertEqual(argv[2], f"{self.webapp}/WEB-INF/classes:{self.webapp}/WEB-INF/lib/*")
        self.assertEqual(argv[3:], ["io.github.carlos_emr.carlos.phone.conversion.PhoneNumberConversionCli",
                                    "check", "--route", "operator-command"])
        self.assertEqual(env["FLYWAY_USER"], "carlos")
        self.assertEqual(env["FLYWAY_PASSWORD"], "s3cret")
        self.assertNotIn("s3cret", " ".join(argv))

    def test_import_preview_connects_to_staging_with_its_own_reader(self):
        login = ("preview-user", "preview-password")
        calls = self._run_conversion("dry-run", "import", schema="o19_import", staging_login=login)
        argv, env = calls[0]
        self.assertIn("/o19_import?", env["FLYWAY_URL"])
        self.assertEqual((env["FLYWAY_USER"], env["FLYWAY_PASSWORD"]), login)
        for value in login:
            self.assertNotIn(value, " ".join(argv))
        with self.assertRaises(SystemExit):
            self._run_conversion("convert", "import", schema="o19_import", staging_login=login)

    def test_import_sessions_bound_statements_and_retain_import_locks(self):
        for mode in ("convert", "dry-run"):
            for seconds in (0, 12):
                with self.subTest(mode=mode, seconds=seconds):
                    calls = self._run_conversion(mode, "import", statement_timeout=seconds, lock_fds=(7, 8))
                    self.assertEqual(self.pass_fds, (7, 8))
                    self.assertIn(f"&sessionVariables=max_statement_time%3D{seconds}", calls[0][1]["FLYWAY_URL"])
        calls = self._run_conversion("check", "operator-command")
        self.assertNotIn("sessionVariables", calls[0][1]["FLYWAY_URL"])

    def test_launch_adds_each_option_once(self):
        calls = self._run_conversion("convert", "import", area_code="604",
                                     schema="o19_import", stale_tables=("demographic", "provider"),
                                     stdout="{}")
        self.assertEqual(calls[0][0][7:], ["--local-area-code", "604",
                                           "--schema", "o19_import",
                                           "--stale-archive-tables", "demographic,provider"])

    def test_launch_dies_on_a_failed_run_without_echoing_stdout(self):
        with self.assertRaises(SystemExit):
            self._run_conversion("convert", "import", stdout="604-555-1234", returncode=1)
        self.assertNotIn("604-555-1234", self.captured_output())

    def test_launch_dies_when_stdout_is_not_one_json_object(self):
        with self.assertRaises(SystemExit):
            self._run_conversion("check", "import", stdout="604-555-1234")
        self.assertNotIn("604-555-1234", self.captured_output())

    def test_launch_returns_the_parsed_report(self):
        report = {"mode": "check", "notStored": 3}
        self._run_conversion("check", "import", stdout=json.dumps(report))
        self.assertEqual(self.report, report)

    def test_deployed_prefix_reads_the_property_and_defaults(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "carlos.properties")
            with open(path, "w", encoding="latin-1") as fh:
                fh.write("phoneprefix = 604-\n")
            with mock.patch.object(dbops, "PROPERTIES", path):
                self.assertEqual(phones.deployed_prefix(), "604-")
            with mock.patch.object(dbops, "PROPERTIES", os.path.join(d, "missing")):
                self.assertEqual(phones.deployed_prefix(), "905-")

    def test_warning_gives_counts_and_no_value(self):
        report = {"notStored": 1204, "byField": [
            {"table": "demographic", "field": "phone", "kind": "not-stored", "count": 1200},
            {"table": "pharmacyInfo", "field": "fax", "kind": "not-stored", "count": 4}]}
        text = "\n".join(phones.not_stored_lines(report))
        self.assertIn("1,204 phone and fax values in this database are not in the stored form.", text)
        self.assertIn("`carlos-ctl phone-convert --dry-run`", text)
        self.assertIn("demographic.phone: 1,200", text)

    def test_host_delegates_to_the_launcher(self):
        from carlos_ctl.o19host import Host
        with mock.patch.object(phones, "run_conversion", return_value={"ok": 1}) as rc:
            self.assertEqual(Host().phone_conversion("check", "import", schema="x"), {"ok": 1})
        rc.assert_called_once_with("check", "import", schema="x")

    def test_launch_dies_without_the_webapp_lib_directory(self):
        webapp = tempfile.mkdtemp(prefix="phones-nolib-")
        self.addCleanup(shutil.rmtree, webapp, True)
        out = io.StringIO()
        with mock.patch.object(dbops, "WEBAPP", webapp), \
                mock.patch.object(phones, "run") as launched, \
                contextlib.redirect_stderr(out), self.assertRaises(SystemExit):
            phones.run_conversion("check", "operator-command")
        launched.assert_not_called()
        self.assertIn("is not an exploded CARLOS webapp", out.getvalue())

    def test_deployed_prefix_defaults_when_the_value_is_blank(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "carlos.properties")
            with open(path, "w", encoding="latin-1") as fh:
                fh.write("phoneprefix =   \n")
            with mock.patch.object(dbops, "PROPERTIES", path):
                self.assertEqual(phones.deployed_prefix(), "905-")

    def test_feature_is_none_for_another_version(self):
        with mock.patch.object(phones.o19manifest, "load",
                               return_value={"PHONE_CONVERSION": {"version": 2}}):
            self.assertIsNone(phones.feature())

    def test_feature_is_none_when_the_section_is_not_a_dict(self):
        with mock.patch.object(phones.o19manifest, "load",
                               return_value={"PHONE_CONVERSION": [1]}):
            self.assertIsNone(phones.feature())

    def test_feature_is_silent_when_the_manifest_directory_is_missing(self):
        err = io.StringIO()
        with mock.patch.object(phones.o19manifest, "manifest_dir", return_value="/nonexistent/o19-manifest"), \
                mock.patch.object(phones.o19manifest, "load", side_effect=FileNotFoundError()), \
                contextlib.redirect_stderr(err):
            self.assertIsNone(phones.feature())
            self.assertIsNone(phones.feature(for_write=True))
        self.assertEqual(err.getvalue(), "")

    def test_feature_warns_on_any_other_os_error(self):
        err = io.StringIO()
        with mock.patch.object(phones.o19manifest, "load",
                               side_effect=PermissionError("/secret/path")), \
                contextlib.redirect_stderr(err):
            self.assertIsNone(phones.feature())
        self.assertIn("WARNING", err.getvalue())
        self.assertNotIn("/secret/path", err.getvalue())

    def test_warning_dies_on_a_malformed_by_field_entry(self):
        for entry in ({"table": "demographic", "field": "phone"}, {"field": "x", "count": 1},
                      {"table": "t", "count": 1}):
            with self.subTest(entry=entry), contextlib.redirect_stderr(io.StringIO()) as err, \
                    self.assertRaises(SystemExit):
                phones.not_stored_lines({"notStored": 1, "byField": [entry]})
            self.assertIn("malformed", err.getvalue())

    def test_warning_dies_when_not_stored_is_missing(self):
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            phones.not_stored_lines({"byField": []})
        self.assertIn("malformed", err.getvalue())


class _DatabaseCommandTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(util, "DB_OWNERSHIP_LOCK", os.path.join(root, "lock")))
        self.enterContext(mock.patch.object(provision, "O19_GUARD", os.path.join(root, "guard")))
        self.enterContext(mock.patch.object(o19host, "STATE_DIR", os.path.join(root, "import")))
        self.service = self.enterContext(mock.patch.object(phones.Host, "app_running_refusal", return_value=None))


class PhoneConvertVerbTest(_DatabaseCommandTest):

    REPORT = {"changed": 1204, "sevenDigit": 31,
              "byKind": {"converted": 1100, "cleared": 40}, "byFix": {"A": 4, "B": 3}}

    def _invoke(self, argv, feature=True, refusal=None, validate=0, prefix="604-"):
        self.out, self.err = io.StringIO(), io.StringIO()
        self.warnings = []
        host = mock.Mock()
        host.app_running_refusal.return_value = refusal
        self.host = host
        with mock.patch.object(phones, "need_root"), \
                mock.patch.object(phones, "feature", return_value={"version": 1} if feature else None), \
                mock.patch.object(phones, "Host", return_value=host), \
                mock.patch.object(phones.dbops, "run_flyway", return_value=validate) as fw, \
                mock.patch.object(phones, "deployed_prefix", return_value=prefix), \
                mock.patch.object(phones, "warn", side_effect=self.warnings.append), \
                mock.patch.object(phones, "run_conversion", return_value=dict(self.REPORT)) as rc, \
                contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            self.flyway = fw
            self.rc = rc
            try:
                self.code = phones.cmd_phone_convert(argv)
            except SystemExit as e:
                self.code = e.code

    def _refused(self, text):
        self.assertNotEqual(self.code, 0)
        self.assertIn(text, self.err.getvalue())
        self.rc.assert_not_called()

    def test_refuses_without_the_marker(self):
        self._invoke([], feature=False)
        self._refused("the installed CARLOS has no phone conversion")

    def test_refuses_while_the_service_runs(self):
        self._invoke([], refusal="carlos-emr is active")
        self._refused("carlos-emr is active")

    def test_conversion_takes_the_ownership_lock_before_validation(self):
        with mock.patch.object(util, "hold_db_ownership_lock", side_effect=SystemExit(1)) as take:
            self._invoke([])
        take.assert_called_once_with("phone-convert")
        self.assertEqual(self.code, 1)
        self.flyway.assert_not_called()
        self.rc.assert_not_called()

    def test_refuses_with_a_migration_pending(self):
        self._invoke([], validate=1)
        self._refused("run `carlos-ctl db-migrate` first")

    def test_refuses_a_bad_area_code(self):
        self._invoke(["--local-area-code", "911"])
        self._refused("not an area code")

    def test_refuses_an_unknown_option(self):
        self._invoke(["--force"])
        self._refused("unknown option: --force")

    def test_dry_run_changes_nothing(self):
        with mock.patch.object(util, "hold_db_ownership_lock") as take:
            self._invoke(["--dry-run"], refusal="carlos-emr is active", prefix="905-")
        take.assert_not_called()
        self.assertEqual(self.code, 0)
        self.rc.assert_called_once()
        self.assertEqual(self.rc.call_args.args, ("dry-run", "operator-command"))
        self.host.app_running_refusal.assert_not_called()
        self.flyway.assert_called_once_with("validate")
        self.assertEqual(self.warnings, [])
        text = self.out.getvalue()
        for needle in ("converted: 1100", "A: 4", "seven-digit phone numbers: 31",
                       "phoneprefix: 905-"):
            self.assertIn(needle, text)

    def test_dry_run_still_checks_the_marker_the_area_code_and_migrations(self):
        self._invoke(["--dry-run"], feature=False)
        self._refused("no phone conversion")
        self._invoke(["--dry-run", "--local-area-code", "211"])
        self._refused("not an area code")
        self._invoke(["--dry-run"], validate=1)
        self._refused("db-migrate")

    def test_convert_passes_the_area_code_only(self):
        self._invoke(["--local-area-code", "604"])
        self.assertEqual(self.code, 0)
        self.rc.assert_called_once_with("convert", "operator-command",
                                        area_code="604")

    def test_convert_warns_to_back_up_first(self):
        order = []
        with mock.patch.object(phones, "warn",
                               side_effect=lambda w: order.append(("warn", w))):
            self._invoke_with_order(order)
        kinds = [k for k, _ in order]
        self.assertLess(kinds.index("warn"), kinds.index("convert"))
        self.assertTrue(any("backup" in w for k, w in order if k == "warn"))

    def _invoke_with_order(self, order):
        host = mock.Mock()
        host.app_running_refusal.return_value = None

        def fake_run_conversion(mode, route, **kw):
            order.append(("convert", mode))
            return dict(self.REPORT)

        with mock.patch.object(phones, "need_root"), \
                mock.patch.object(phones, "feature", return_value={"version": 1}), \
                mock.patch.object(phones, "Host", return_value=host), \
                mock.patch.object(phones.dbops, "run_flyway", return_value=0), \
                mock.patch.object(phones, "deployed_prefix", return_value="905-"), \
                mock.patch.object(phones, "run_conversion", side_effect=fake_run_conversion), \
                contextlib.redirect_stdout(io.StringIO()):
            phones.cmd_phone_convert([])

    def test_usage_says_dry_run_does_not_need_carlos_stopped(self):
        from carlos_ctl import cli
        text = " ".join(cli._verb_usage("phone-convert").split())
        self.assertIn("--dry-run", text)
        self.assertIn("does not need CARLOS stopped", text)

    def test_convert_warns_with_the_not_stored_lines_when_values_remain(self):
        report = dict(self.REPORT, notStored=3, byField=[
            {"table": "demographic", "field": "phone", "kind": "not-stored", "count": 3}])
        self.out, self.err = io.StringIO(), io.StringIO()
        self.warnings = []
        host = mock.Mock()
        host.app_running_refusal.return_value = None
        with mock.patch.object(phones, "need_root"), \
                mock.patch.object(phones, "feature", return_value={"version": 1}), \
                mock.patch.object(phones, "Host", return_value=host), \
                mock.patch.object(phones.dbops, "run_flyway", return_value=0), \
                mock.patch.object(phones, "deployed_prefix", return_value="905-"), \
                mock.patch.object(phones, "warn", side_effect=self.warnings.append), \
                mock.patch.object(phones, "run_conversion", return_value=report), \
                contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            phones.cmd_phone_convert([])
        self.assertIn("\n".join(phones.not_stored_lines(report)), self.warnings)

    def test_summary_prints_skipped_emptied_added_rows_and_zeros_without_values(self):
        report = dict(self.REPORT, zerosOrX=3, emptied={"text-moved": 9},
                      addedRows={"demographicExt.phone_preference": 12},
                      skipped=[{"table": "site", "field": "fax", "reason": "column missing"}])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            phones.print_summary(report, dry_run=True)
        text = out.getvalue()
        for needle in ("site.fax: column missing", "emptied text-moved: 9",
                       "added demographicExt.phone_preference: 12", "zeros or X: 3"):
            self.assertIn(needle, text)

    def test_summary_dies_on_a_malformed_skipped_entry(self):
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            phones.print_summary(dict(self.REPORT, skipped=[{"table": "site"}]), dry_run=True)
        self.assertIn("malformed", err.getvalue())

    def test_summary_does_not_warn_on_a_dry_run(self):
        warnings = []
        with mock.patch.object(phones, "warn", side_effect=warnings.append), \
                contextlib.redirect_stdout(io.StringIO()):
            phones.print_summary(dict(self.REPORT, notStored=5, byField=[]), dry_run=True)
        self.assertEqual(warnings, [])

    def test_help_prints_usage_and_runs_nothing(self):
        self._invoke(["--help"])
        self.assertEqual(self.code, 0)
        self.assertIn("phone-convert", self.out.getvalue())
        self.rc.assert_not_called()


class DbMigrateTest(_DatabaseCommandTest):

    def _invoke(self, argv, feature=True, flyway=0, check=None):
        self.out, self.err = io.StringIO(), io.StringIO()
        self.warnings = []
        check = check if check is not None else {"notStored": 0, "byField": []}
        with mock.patch.object(dbops, "need_root"), \
                mock.patch.object(dbops, "warn"), \
                mock.patch.object(phones, "feature",
                                  return_value={"version": 1} if feature else None), \
                mock.patch.object(phones, "deployed_prefix", return_value="905-"), \
                mock.patch.object(phones, "warn", side_effect=self.warnings.append), \
                mock.patch.object(dbops, "run_flyway", return_value=flyway) as fw, \
                mock.patch.object(phones, "run_conversion", return_value=check) as rc, \
                contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            self.flyway, self.rc = fw, rc
            try:
                self.code = dbops.cmd_db_migrate(argv)
            except SystemExit as e:
                self.code = e.code

    def test_db_migrate_without_the_marker_is_unchanged(self):
        self._invoke([], feature=False)
        self.assertEqual(self.code, 0)
        self.flyway.assert_called_once_with("migrate")
        self.rc.assert_not_called()
        self.assertEqual(self.warnings, [])
        self.assertNotIn("phone", self.out.getvalue() + self.err.getvalue())
        self.service.assert_not_called()

    def test_db_migrate_checks_the_service_before_a_phone_migration(self):
        self.service.return_value = "carlos-emr is active"
        self._invoke([])
        self.assertNotEqual(self.code, 0)
        self.assertIn("carlos-emr is active", self.err.getvalue())
        self.flyway.assert_not_called()

    def test_db_migrate_refuses_an_unusable_installed_manifest(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(phones.o19manifest, "manifest_dir", return_value=folder), \
                mock.patch.object(dbops, "need_root"), mock.patch.object(dbops, "run_flyway") as flyway, \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            dbops.cmd_db_migrate([])
        flyway.assert_not_called()

    def test_db_migrate_refuses_a_missing_guard_with_an_import_workspace(self):
        os.mkdir(o19host.STATE_DIR)
        with open(os.path.join(o19host.STATE_DIR, "state.json"), "w") as fh:
            json.dump({"phases": {"etl": {"status": "done"}}}, fh)
        self._invoke([])
        self.assertNotEqual(self.code, 0)
        self.assertIn("missing or not executable", self.err.getvalue())
        self.flyway.assert_not_called()

    def test_invalid_phone_check_count_warns_after_success(self):
        for check in ({}, {"notStored": -1}, {"notStored": False}, {"notStored": "0"}):
            with self.subTest(check=check):
                self._invoke([], check=check)
                self.assertEqual(self.code, 0)
                self.assertIn("invalid count", self.warnings[0])

    def test_db_migrate_refuses_an_active_or_interrupted_import(self):
        with mock.patch.object(util, "hold_db_ownership_lock", side_effect=SystemExit(1)) as take:
            self._invoke([])
        take.assert_called_once_with("db-migrate")
        self.flyway.assert_not_called()
        with open(provision.O19_GUARD, "w"):
            pass
        with mock.patch.object(provision, "_o19_import_running", return_value="import in progress"):
            self._invoke([])
        self.assertIn("import in progress", self.err.getvalue())
        self.flyway.assert_not_called()
        self.rc.assert_not_called()

    def test_migration_reuses_the_installers_lock_and_leaves_it_open(self):
        held = util.hold_db_ownership_lock("installer")
        self.addCleanup(os.close, held)
        self._invoke([])
        self.assertEqual(self.code, 0)
        self.assertTrue(os.path.samefile(held, util.DB_OWNERSHIP_LOCK))

    def test_db_migrate_area_code_without_the_marker_refuses(self):
        self._invoke(["--local-area-code", "604"], feature=False)
        self.assertNotEqual(self.code, 0)
        self.assertIn("the installed CARLOS has no phone conversion", self.err.getvalue())
        self.flyway.assert_not_called()

    def test_db_migrate_sets_the_area_code_only_when_given(self):
        self._invoke([])
        self.flyway.assert_called_once_with(
            "migrate", extra_env={})
        self._invoke(["--local-area-code", "604"])
        self.flyway.assert_called_once_with(
            "migrate", extra_env={"CARLOS_PHONE_LOCAL_AREA_CODE": "604"})
        self._invoke(["--local-area-code=604"])
        self.assertEqual(self.flyway.call_args.kwargs["extra_env"]["CARLOS_PHONE_LOCAL_AREA_CODE"], "604")

    def test_db_migrate_refuses_a_bad_area_code(self):
        self._invoke(["--local-area-code", "911"])
        self.assertNotEqual(self.code, 0)
        self.assertIn("not an area code", self.err.getvalue())
        self.flyway.assert_not_called()

    def test_db_migrate_checks_after_a_good_migration(self):
        self._invoke([])
        self.assertEqual(self.code, 0)
        self.rc.assert_called_once_with("check", "operator-command")
        self.assertEqual(self.warnings, [])

    def test_db_migrate_warns_and_still_succeeds_when_values_remain(self):
        report = {"notStored": 3, "byField": [
            {"table": "demographic", "field": "phone", "kind": "not-stored", "count": 3}]}
        self._invoke([], check=report)
        self.assertEqual(self.code, 0)
        self.assertEqual(self.warnings, ["\n".join(phones.not_stored_lines(report))])

    def test_db_migrate_does_not_check_after_a_failed_migration(self):
        self._invoke([], flyway=1)
        self.assertEqual(self.code, 1)
        self.rc.assert_not_called()

    def test_db_migrate_keeps_its_result_when_the_check_itself_fails(self):
        for error in (SystemExit(1), OSError("Java failed to start")):
            with self.subTest(error=error), mock.patch.object(phones, "run_conversion", side_effect=error):
                self._invoke_check_failure()
                self.assertEqual(self.code, 0)
                self.assertTrue(any("could not run" in w for w in self.warnings))

    def _invoke_check_failure(self):
        self.out, self.err = io.StringIO(), io.StringIO()
        self.warnings = []
        with mock.patch.object(dbops, "need_root"), mock.patch.object(dbops, "warn"), \
                mock.patch.object(phones, "feature", return_value={"version": 1}), \
                mock.patch.object(phones, "deployed_prefix", return_value="905-"), \
                mock.patch.object(phones, "warn", side_effect=self.warnings.append), \
                mock.patch.object(dbops, "run_flyway", return_value=0), \
                contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            self.code = dbops.cmd_db_migrate([])

    def test_db_migrate_refuses_an_unknown_option(self):
        self._invoke(["--frobnicate"])
        self.assertNotEqual(self.code, 0)
        self.assertIn("unknown option", self.err.getvalue())
        self.flyway.assert_not_called()

    def test_db_migrate_help_runs_nothing(self):
        self._invoke(["--help"])
        self.assertEqual(self.code, 0)
        self.flyway.assert_not_called()
        self.assertIn("db-migrate", self.out.getvalue())


class DemoDataPhonesTest(_DatabaseCommandTest):

    def _invoke(self, loaded=False, feature=True, conversion_fails=False, converted=True, pending=False):
        self.events = []
        events = self.events
        state = tempfile.mkdtemp(prefix="demo-state-")
        self.addCleanup(shutil.rmtree, state, True)

        def fake_count(s, sql, what):
            if "information_schema.tables" in sql:
                return int(loaded)
            if "information_schema.columns" in sql or "phone_conversion_after IS NOT NULL" in sql:
                return int(pending or (feature and not loaded))
            if "a.id > m.phone_conversion_after" in sql:
                return int(converted)
            return 0

        def fake_db_root(args, **kw):
            if "SET phone_conversion_after=NULL" in args[-1]:
                events.append("completed")
            if len(args) > 2 and "CREATE TABLE" in args[2]:
                self.assertEqual("phone_conversion_after" in args[2], feature)
                events.append("marker")
            return mock.Mock(returncode=0, stderr="")

        def fake_conversion(mode, route, **kw):
            events.append(("convert", mode, route, kw))
            if conversion_fails:
                raise SystemExit(1)
            return {}

        settings = argparse.Namespace(db_name="carlos", schema_province="on")
        self.warnings = []
        with mock.patch.object(dbops, "need_root"), \
                mock.patch.object(dbops, "require_db_root"), \
                mock.patch.object(dbops.config, "load", return_value=settings), \
                mock.patch.object(dbops, "STATE", state), \
                mock.patch("os.path.isfile", return_value=True), \
                mock.patch.object(dbops, "_demo_count", side_effect=fake_count), \
                mock.patch.object(dbops, "run_flyway", return_value=0), \
                mock.patch.object(dbops, "_demo_assemble_stream"), \
                mock.patch.object(dbops, "db_root", side_effect=fake_db_root), \
                mock.patch.object(dbops, "_demo_seed_document_files",
                                  side_effect=lambda: events.append("seed")), \
                mock.patch.object(dbops, "log", side_effect=lambda m: events.append("log")), \
                mock.patch.object(dbops, "warn", side_effect=self.warnings.append), \
                mock.patch.object(phones, "feature",
                                  return_value={"version": 1} if feature else None), \
                mock.patch.object(phones, "deployed_prefix", return_value="604-"), \
                mock.patch.object(phones, "run_conversion", side_effect=fake_conversion), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                self.code = dbops.cmd_demo_data([])
            except SystemExit as e:
                self.code = e.code
            self.error = err.getvalue()

    def test_demo_data_runs_the_conversion_after_its_load(self):
        self._invoke()
        self.assertEqual(self.code, 0)
        converts = [e for e in self.events if isinstance(e, tuple)]
        self.assertEqual(len(converts), 1)
        self.assertEqual(converts[0][1:3], ("convert", "demo-data"))
        self.assertEqual(converts[0][3], {})
        at = self.events.index(converts[0])
        self.assertLess(self.events.index("marker"), self.events.index("seed"))
        self.assertLess(self.events.index("seed"), at)
        self.assertLess(at, self.events.index("completed"))
        self.assertEqual(self.events[at + 1:].count("log"), 2)

    def test_demo_data_already_loaded_runs_nothing(self):
        self._invoke(loaded=True)
        self.assertEqual(self.code, 0)
        self.assertEqual(self.warnings, [])
        self.service.assert_not_called()
        self.assertFalse([e for e in self.events if isinstance(e, tuple)])

    def test_demo_data_recovers_a_committed_conversion_without_rewriting(self):
        self._invoke(loaded=True, pending=True)
        self.assertEqual(self.code, 0)
        self.assertIn("completed", self.events)
        self.assertFalse([e for e in self.events if isinstance(e, tuple)])

    def test_demo_data_keeps_an_interrupted_conversion_incomplete(self):
        self._invoke(loaded=True, pending=True, converted=False)
        self.assertNotEqual(self.code, 0)
        self.assertIn("carlos-ctl phone-convert", self.error)
        self.assertNotIn("completed", self.events)
        self.assertFalse([e for e in self.events if isinstance(e, tuple)])

    def test_demo_data_checks_the_lock_and_service_before_the_load(self):
        with mock.patch.object(util, "hold_db_ownership_lock", side_effect=SystemExit(1)) as take:
            self._invoke()
        take.assert_called_once_with("demo-data")
        self.assertEqual(self.events, [])
        self.service.return_value = "carlos-emr is active"
        self._invoke()
        self.assertNotEqual(self.code, 0)
        self.assertEqual(self.events, [])

    def test_demo_data_without_the_marker_is_unchanged(self):
        self._invoke(feature=False)
        self.assertEqual(self.code, 0)
        self.assertFalse([e for e in self.events if isinstance(e, tuple)])

    def test_demo_data_names_the_way_forward_when_the_conversion_fails(self):
        self._invoke(conversion_fails=True)
        self.assertEqual(self.code, 1)
        self.assertTrue(any("carlos-ctl phone-convert" in w for w in self.warnings))
        self.assertIn("seed", self.events)
        self.assertNotIn("log", self.events[self.events.index("seed"):])


if __name__ == "__main__":
    unittest.main()

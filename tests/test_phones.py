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

from carlos_ctl import dbops, phones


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

    def test_feature_is_none_when_the_manifest_cannot_be_loaded(self):
        with mock.patch.object(phones.o19manifest, "load",
                               side_effect=phones.o19manifest.ManifestError("gone")):
            self.assertIsNone(phones.feature())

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

    def test_launch_adds_each_option_once(self):
        calls = self._run_conversion("convert", "import", area_code="604", clinic_prefix="905-",
                                     schema="o19_import", stale_tables=("demographic", "provider"),
                                     stdout="{}")
        self.assertEqual(calls[0][0][7:], ["--local-area-code", "604", "--clinic-prefix", "905-",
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


if __name__ == "__main__":
    unittest.main()

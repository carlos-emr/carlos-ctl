# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""A backup is only complete with the form releases that its records need."""

import contextlib
import io
import os
import subprocess
import unittest
from unittest import mock

from carlos_ctl import cli, forms, formsdb, util
from tests.forms_support import FormsTestCase


class BackupTest(FormsTestCase):

    def setUp(self):
        super().setUp()
        self.commands, self.listing_status = [], 0
        for target, name, value in ((cli, "need_root", lambda verb: None), (util, "run", self.run_command),
                                    (cli.socket, "gethostname", lambda: "clinic.example.org")):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def run_command(self, command, **options):
        self.commands.append(command)
        if command[0] == "systemctl":
            return subprocess.CompletedProcess(command, self.drill_status)
        listing = "".join(os.path.join(parent, name) + "\n" for parent, _, names in os.walk(self.path) for name in names)
        return subprocess.CompletedProcess(command, self.listing_status, listing, "")

    def drill(self, status=0):
        self.drill_status = status
        output = io.StringIO()
        with contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
            result = cli._cmd_backup(["verify"])
        return result, output.getvalue()

    def test_the_releases_of_the_records_are_in_the_backup(self):
        first, second = self.package(), self.package(release="1.1.0")
        self.install(first)
        self.saved(first)
        self.install(second)
        self.saved(second, release="1.1.0")
        status, output = self.drill()
        self.assertEqual(status, 0, output)
        self.assertIn("the backup has every form release that its records need", output)
        self.assertEqual(self.commands[-1], [
            "runuser", "-u", "carlos-backup", "--", "/usr/lib/carlos-emr/carlos-emr-backup", "restic", "ls", "latest",
            "--tag", "files", "--host", "clinic-carlos"])

    def test_a_backup_without_the_forms(self):
        """An older carlos-emr does not back them up."""
        digest = self.saved(self.package(), records=3)
        status, output = self.drill()
        self.assertEqual(status, 1)
        self.assertIn(f"the backup lacks a form release: fake-visit 1.0.0 (sha256 {digest}), needed by 3 records", output)
        self.assertNotIn("restore drill passed", output)

    def test_the_same_release_of_another_form_does_not_count(self):
        directory = self.package("fake-other")
        self.install(directory)
        self.saved(directory, form="fake-visit")
        self.assertEqual(self.drill()[0], 1)

    def test_nothing_is_said_without_saved_forms(self):
        status, output = self.drill()
        self.assertEqual((status, len(self.commands)), (0, 1), output)

    def test_what_cannot_be_checked_is_not_passed(self):
        self.saved(self.package())
        self.listing_status = 1
        status, output = self.drill()
        self.assertEqual(status, 1)
        self.assertIn("its files could not be listed", output)
        with mock.patch.object(formsdb, "references", side_effect=formsdb.Unreachable("no answer")):
            self.assertEqual(self.drill()[0], 1)

    def test_a_failed_drill_stays_failed(self):
        self.assertEqual(self.drill(4)[0], 4)
        self.assertEqual(len(self.commands), 1)


class DeploymentCheckTest(FormsTestCase):

    def test_after_a_restore_a_missing_release_is_reported(self):
        first, second = self.package(), self.package(release="1.1.0")
        self.install(first)
        self.assertEqual(forms.check_lines(), [("ok", "1 active form(s), every release of a saved record is installed")])
        self.saved(second, records=2, release="1.1.0")
        self.assertEqual(forms.check_lines(), [
            ("bad", "fake-visit 1.1.0 is not installed, but 2 saved records and 0 drafts need it")])
        self.references = None
        self.assertEqual([verdict for verdict, _ in forms.check_lines()], ["note"])

    def test_a_carlos_without_the_engine(self):
        with mock.patch.object(forms.Schemas, "available", lambda schemas: False):
            self.assertEqual(forms.check_lines()[0][0], "note")


if __name__ == "__main__":
    unittest.main()

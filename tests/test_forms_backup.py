# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""A backup is only complete with the form releases that its records need."""

import contextlib
import io
import os
import subprocess
import unittest
from unittest import mock

from carlos_ctl import cli, forms, formsdb, formsroot, util
from tests.forms_support import FormsTestCase, digest_of


class BackupTest(FormsTestCase):

    configured_root = staticmethod(formsroot.configured_root)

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

    def earlier(self, digest, form="fake-before"):
        self.references[digest] = formsdb.Reference(digest, form, records=2, earlier=("formFakeHistory",))

    def before(self, place, form="fake-before", text="FAKE"):
        """A release of the forms before this engine, with the setting that names their directory."""
        root = os.path.join(self.temporary, "before")
        directory = os.path.join(root + place, form)
        os.makedirs(directory)
        with open(os.path.join(directory, "manifest.json"), "w", encoding="utf-8") as fh:
            fh.write(text)
        self.set("PROPERTIES", formsroot.EARLIER_PROPERTY, root)
        return digest_of(directory)

    def set(self, name, key, value, separator="="):
        """One more line in a settings file: util.PROPERTIES or util.ENV_FILE."""
        path = os.path.join(self.temporary, name)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{key}{separator}{value}\n")
        patch = mock.patch.object(util, name, path)
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_forms_before_this_engine_have_their_own_directories(self):
        used, archived = self.before(""), "b" * 64
        self.before(f".archive/{archived}")
        self.earlier(used)
        self.earlier(archived)
        # The snapshot has the directory with the generations only.
        status, output = self.drill()
        self.assertEqual(status, 1)
        for digest in (used, archived):
            self.assertIn(f"the backup lacks a form release: fake-before {digest[:12]} (sha256 {digest})", output)
        self.path = self.temporary
        status, output = self.drill()
        self.assertEqual(status, 0, output)
        self.assertIn("the backup has every form release that its records need", output)

    def test_a_java_option_names_that_directory_too(self):
        used = self.before("")
        self.set("ENV_FILE", "CARLOS_JAVA_OPTS", "-Xmx2g -Dcarlos.forms.root=/fake/first "
                 f"-Dcarlos.forms.root={self.temporary}/before/")
        self.set("PROPERTIES", formsroot.EARLIER_PROPERTY, "/fake/elsewhere")
        self.assertEqual(formsroot.earlier_manifests(used), [f"{self.temporary}/before/fake-before/manifest.json"])
        self.assertEqual(self.configured_root(), f"{self.temporary}/before")
        self.set("ENV_FILE", "CARLOS_JAVA_OPTS", "")
        for number, separator in enumerate(("=", " = ", ":", " : ", " ")):  # as java.util.Properties reads them
            self.set("PROPERTIES", formsroot.PROPERTY, f"/fake/forms{number}", separator)
            self.assertEqual(self.configured_root(), f"/fake/forms{number}")
        self.set("PROPERTIES", formsroot.PROPERTY, "")
        self.assertEqual(self.configured_root(), formsroot.DEFAULT_ROOT)

    def test_a_backup_is_not_blamed_for_what_the_host_does_not_have(self):
        self.earlier("c" * 64)
        status, output = self.drill()
        self.assertEqual(status, 0, output)
        self.assertIn("note: this host has no files of a form release that CARLOS used before: fake-before", output)
        self.assertNotIn("the backup lacks", output)

    def test_v1_java_option_does_not_shadow_structured_forms_root(self):
        used = self.before("")
        self.install(self.package())
        self.set("ENV_FILE", "CARLOS_JAVA_OPTS", f"-Dcarlos.forms.root={self.path}")
        self.assertEqual(formsroot.earlier_manifests(used), [f"{self.temporary}/before/fake-before/manifest.json"])

    def test_decoy_path_outside_configured_root_does_not_satisfy_backup(self):
        package = self.package()
        digest = self.saved(package, records=2)
        decoy = f"/etc/carlos-emr/generations/20261225000000-aaaaaaaaaaaa/packages/fake-visit/1.0.0-{digest[:12]}/manifest.json\n"
        missing, gone = forms.missing_from_backup(self.references, decoy)
        self.assertEqual(len(missing), 1)
        self.assertEqual(gone, [])

    def test_oscar19_pin_installed_in_v1_root_must_be_in_backup(self):
        package = self.package()
        self.install(package)
        digest = digest_of(package)
        self.references[digest] = formsdb.Reference(
            digest, "fake-visit", records=1, earlier=("formFakeHistory",), origins=("OSCAR19",))
        # Empty backup listing: the package IS installed on this host, so it must be reported missing, not gone.
        missing, gone = forms.missing_from_backup(self.references, "")
        self.assertEqual(len(missing), 1)
        self.assertEqual(gone, [])
        # Full listing including the installed v1 generation satisfies the check.
        status, output = self.drill()
        self.assertEqual(status, 0, output)

    def test_unregistered_mounted_ledger_row_fails_backup_check(self):
        digest = "d" * 64
        self.references[digest] = formsdb.Reference(
            digest, "fake-visit", records=1, earlier=("formFakeHistory",), origins=("MOUNTED",))
        missing, gone = forms.missing_from_backup(self.references, "")
        self.assertEqual(len(missing), 1)
        self.assertEqual(gone, [])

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

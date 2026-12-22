# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""The commands with the real check of the application and its own sample packages.

Set CARLOS_SRC to a CARLOS checkout, CARLOS_TEST_WEBAPP to an exploded WAR of it
and CARLOS_TEST_JAVA to a java program of the version that it needs.
"""

import glob
import os
import shutil
import unittest
from unittest import mock

from carlos_ctl import dbops, formsverifier, util
from tests.carlos_src import CARLOS_SRC, carlos_path
from tests.forms_mariadb import Schema, needs_mariadb
from tests.forms_support import FormsTestCase

WEBAPP, JAVA = os.environ.get("CARLOS_TEST_WEBAPP", ""), os.environ.get("CARLOS_TEST_JAVA", "")
SAMPLES = carlos_path("src", "test", "resources", "native-forms", "samples") if CARLOS_SRC else ""


@needs_mariadb
@unittest.skipUnless(os.path.isdir(SAMPLES) and os.path.isdir(WEBAPP) and shutil.which(JAVA),
                     "set CARLOS_SRC, CARLOS_TEST_WEBAPP and CARLOS_TEST_JAVA")
class ApplicationTest(FormsTestCase):

    def setUp(self):
        self.verify = formsverifier.verify
        available = formsverifier.available
        super().setUp()
        for target, name, value in (
                (formsverifier, "verify", self.verify), (formsverifier, "available", available),
                (util, "WEBAPP", WEBAPP), (dbops, "_find_java", lambda: shutil.which(JAVA)),
                (os, "geteuid", lambda: 1000)):  # this test does not change to the service user
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def database_patches(self):
        schema = Schema(self)
        with open(os.path.join(SAMPLES, "tables.sql"), encoding="utf-8") as fh:
            schema.sql(fh.read())
        schema.migrate()
        return schema.patches()

    def samples(self):
        return sorted(os.path.dirname(path) for path in glob.glob(os.path.join(SAMPLES, "packed", "*", "manifest.json")))

    def test_the_samples_can_be_installed(self):
        inventory = os.path.join(SAMPLES, "inventory.json")
        self.assertIn("asks for the source fakeShapes, which this site does not know",
                      self.ok("verify", *self.samples()))
        self.refused("install", *self.samples(), "--grant-source", "fakeShapes", "--yes", says="fakeShapes")
        self.ok("inventory", "apply", inventory, "--yes")
        self.ok("install", *self.samples(), "--grant-source", "fakeShapes", "--yes")
        self.assertEqual(len(self.active()), len(self.samples()))
        verdict = self.verify(os.path.join(self.path, "generations", self.root.current()))
        self.assertEqual({state for state, _ in verdict.packages.values()}, {formsverifier.GOOD}, verdict)
        self.assertEqual(verdict.problems, [])
        self.ok("status")

    def test_a_package_that_carlos_refuses(self):
        broken = self.package("fake-broken")
        output = self.refused("verify", broken, says="fake-broken")
        self.assertIn("INVALID", output)
        self.refused("install", broken, "--yes", says="fake-broken")
        self.assertIsNone(self.root.current())


if __name__ == "__main__":
    unittest.main()

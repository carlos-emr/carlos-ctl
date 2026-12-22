# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""The commands with the real check of the application and its own sample packages.

Set CARLOS_SRC to a CARLOS checkout, CARLOS_TEST_WEBAPP to an exploded WAR of it
and CARLOS_TEST_JAVA to a java program of the version that it needs.
"""

import glob
import json
import os
import shlex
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
        self.refused("install", *self.samples(), "--yes", says="fakeShapes")
        grants = self.named_options()
        self.refused("install", *self.samples(), *grants, "--yes", says="this site does not have")
        self.ok("inventory", "apply", inventory, "--yes")
        # A sample can also read a table of CARLOS that this schema does not have.
        with open(inventory, encoding="utf-8") as fh:
            sources = {source["key"] for source in json.load(fh)["sources"]}
        fitting = {os.path.basename(path) for path in self.samples()
                   if sources.issuperset(json.loads(self.registration(path)).get("history", {}).get("sources", []))}
        self.assertGreaterEqual(len(fitting), 2)
        self.refused("install", *self.samples(), "--fitting", "--yes", says="fakeShapes")
        self.ok("install", *self.samples(), *self.named_options(), "--fitting", "--yes")
        self.assertEqual(set(self.active()), fitting)
        verdict = self.verify(os.path.join(self.path, "generations", self.root.current()))
        self.assertEqual({state for state, _ in verdict.packages.values()}, {formsverifier.GOOD}, verdict)
        self.assertEqual(verdict.problems, [])
        self.ok("status")

    def test_carlos_itself_refuses_an_address_without_a_grant(self):
        self.ok("inventory", "apply", os.path.join(SAMPLES, "inventory.json"), "--yes")
        sample = next(path for path in self.samples() if "\"aliases\"" in self.registration(path))
        self.refused("install", sample, "--yes", says="--grant-address")
        self.ok("install", sample, *self.named_options(), "--yes")
        generation = os.path.join(self.path, "generations", self.root.current())
        policy = os.path.join(generation, "policy.json")
        with open(policy, encoding="utf-8") as fh:
            document = json.load(fh)
        address = document["packages"][0].pop("addresses")[0]
        with open(policy, "w", encoding="utf-8") as fh:
            json.dump(document, fh)
        verdict = self.verify(generation)
        (state, detail), = verdict.packages.values()
        self.assertEqual(state, "NOT_APPROVED")
        self.assertIn(address, detail)

    def named_options(self):
        """The command ends its refusal with every option that it needs."""
        return shlex.split(self.output.splitlines()[-1])

    @staticmethod
    def registration(sample):
        with open(os.path.join(sample, "assets", "registration.json"), encoding="utf-8") as fh:
            return fh.read()

    def test_a_package_that_carlos_refuses(self):
        broken = self.package("fake-broken")
        output = self.refused("verify", broken, says="fake-broken")
        self.assertIn("INVALID", output)
        self.refused("install", broken, "--yes", says="fake-broken")
        self.assertIsNone(self.root.current())


if __name__ == "__main__":
    unittest.main()

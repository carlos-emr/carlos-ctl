# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""A disposable MariaDB schema with the tables of the native form engine."""

import glob
import os
import shutil
import subprocess
import unittest
import uuid
from unittest import mock

from carlos_ctl import config, dbops, formsdb
from tests.carlos_src import CARLOS_SRC, carlos_path
from tests.forms_support import FIXTURES

needs_mariadb = unittest.skipUnless(os.environ.get("CARLOS_TEST_MARIADB_SOCKET") and shutil.which("mariadb"),
                                    "set CARLOS_TEST_MARIADB_SOCKET for the native form database tests")
_CHART = """
    CREATE TABLE demographic (demographic_no INT PRIMARY KEY);
    CREATE TABLE encounterForm (form_name VARCHAR(255) NOT NULL, form_value VARCHAR(255) NOT NULL PRIMARY KEY,
                                form_table VARCHAR(50) NOT NULL, hidden INT);
"""


def migrations():
    """The migrations of the form engine, from the checkout if there is one."""
    found = sorted(glob.glob(os.path.join(FIXTURES, "V*.sql")))
    if CARLOS_SRC:
        theirs = [carlos_path("database", "mysql", "migration", "common", os.path.basename(path)) for path in found]
        found = [path for path in theirs if os.path.isfile(path)] or found
    return found


class Schema:
    """One schema of its own, dropped at the end of the test."""

    def __init__(self, case):
        self.name = "nf_ctl_" + uuid.uuid4().hex
        self.client = ["mariadb", "--no-defaults", "--user=root", "--protocol=socket",
                       "--socket=" + os.environ["CARLOS_TEST_MARIADB_SOCKET"]]
        self.sql(f"CREATE DATABASE `{self.name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci", None)
        case.addCleanup(self.sql, f"DROP DATABASE IF EXISTS `{self.name}`", None)
        self.sql(_CHART)

    def migrate(self):
        for path in migrations():
            with open(path, encoding="utf-8") as fh:
                self.sql(fh.read())

    def patches(self):
        """Lets the commands use this schema."""
        settings = mock.Mock(schema_province="on", db_name=self.name)
        return [(dbops, "db_root_ok", lambda: True), (dbops, "db_root", self.run),
                (config, "load", lambda: settings), (dbops, "database_write", mock.MagicMock())]

    def database(self):
        return formsdb.Database(self.name, client=self.run)

    def run(self, arguments, **options):
        """Stands in for dbops.db_root."""
        return subprocess.run(self.client + arguments, text=True, timeout=120, **options)

    def sql(self, text, schema=""):
        arguments = ["-N", "-B", "--default-character-set=utf8mb4"] + ([self.name] if schema is not None else [])
        done = self.run(arguments, input=text, capture_output=True)
        if done.returncode:
            raise AssertionError(done.stderr[-2000:])
        return [line.split("\t") for line in done.stdout.splitlines()]

    def save(self, manifest, record, *, form="fake-visit", table="fakeHistory", demographic=1, earlier=False):
        """A ledger row, as the application writes one with every saved record. The forms
        that CARLOS had before this engine did not register the release beside it."""
        if not earlier:
            self.sql(f"INSERT IGNORE INTO native_form_release (form_key, edition, form_release, specification, "
                     f"language_tag, label, access_policy, manifest_sha256, lastUpdateUser) VALUES "
                     f"('{form}', '2026', '1.0.0', '1.0.0', 'en', 'FAKE', '{{}}', UNHEX('{manifest}'), 'FAKE')")
        self.sql(f"INSERT INTO native_form_ledger (native_table, demographic_no, record_id, form_key, edition, "
                 f"manifest_sha256, origin, security_no, provider_no, lastUpdateUser) VALUES "
                 f"('{table}', {demographic}, {record}, '{form}', '2026', UNHEX('{manifest}'), 'CARLOS', 1, 'FAKE', 'FAKE')")

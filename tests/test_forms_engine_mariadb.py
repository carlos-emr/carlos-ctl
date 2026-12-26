# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""MyISAM to Aria on a real MariaDB: exact, repeatable, and safe to interrupt."""

import os
import shutil
import tempfile
import unittest
from unittest import mock

from carlos_ctl import config, dbops, forms, formsdb, formsengine, phones
from tests.forms_mariadb import Schema, needs_mariadb
from tests.forms_support import CommandTestCase

STOPPED = 77
_WIDE = ", ".join(f"w{number} CHAR(3) DEFAULT 'x'" for number in range(1, 1150))
_TABLE = """
    SET sql_mode='NO_AUTO_VALUE_ON_ZERO,ALLOW_INVALID_DATES';
    CREATE TABLE formFakeWide (
        ID INT NOT NULL AUTO_INCREMENT, demographic_no INT NOT NULL, provider_no VARCHAR(10) COLLATE utf8mb4_bin,
        formCreated DATE, formEdited TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        note TEXT COMMENT 'FAKE comment', old CHAR(5) CHARACTER SET latin1, height FLOAT, weight DOUBLE,
        price DECIMAL(9,3), flag TINYINT(1), kind ENUM('a','b'), bits BIT(3), raw BLOB,
        hiddenOne INT INVISIBLE DEFAULT 7, 24hValue VARCHAR(5) DEFAULT 'FAKE', WIDE,
        PRIMARY KEY (ID), KEY chart (demographic_no, formEdited), KEY note (note(10)))
        ENGINE=MyISAM AUTO_INCREMENT=50 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='FAKE wide';
    INSERT INTO formFakeWide (ID, demographic_no, provider_no, formCreated, formEdited, note, old, height, weight,
                              price, flag, kind, bits, raw, hiddenOne) VALUES
        (0, 1, 'FAKE  ', '0000-00-00', '2001-02-03 04:05:06', 'tab\\t line\\n back\\\\slash \\'quote\\' é 漢 😀', 'é', 0.1,
         1e-300, 1.250, -1, 'a', b'101', x'00FF0A0D', 8),
        (7, 1, NULL, NULL, '2001-02-03 04:05:07', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
        (8, 2, '', '2020-02-31', '2001-02-03 04:05:08', '', '', 16777217, 0.1, 0, 0, '', b'0', '', 0),
        (31, 3, 'N', '2020-01-01', '2001-02-03 04:05:09', '1:N', 'N', 3.3333333, 3, -0.001, 9, 'b', b'1', 'N', 9);
"""


@needs_mariadb
class ConvertEngineTest(CommandTestCase):

    def setUp(self):
        self.schema = Schema(self)
        self.schema.migrate()
        self.schema.sql(_TABLE.replace("WIDE", _WIDE))
        self.schema.sql("INSERT INTO native_form_source (source_key, label, form_names, origin, relations, access_policy, "
                        "counts, listed, write_mode, lastUpdateUser) VALUES ('fakeWide','FAKE','[]','carlos',"
                        "'{\"record\":{\"table\":\"formFakeWide\",\"id\":\"ID\",\"patient\":\"demographic_no\"}}','{}',"
                        "'revisions','listed','none','FAKE')")
        self.workspace = tempfile.mkdtemp(prefix="forms-engine-")
        self.addCleanup(shutil.rmtree, self.workspace, True)
        self.stopped = mock.Mock()
        settings = mock.Mock(db_name=self.schema.name)
        for target, name, value in ((config, "load", lambda: settings), (dbops, "db_root", self.schema.run),
                                    (dbops, "database_write", mock.MagicMock()), (forms, "need_root", lambda verb: None),
                                    (dbops, "require_db_root", lambda: None), (phones, "require_stopped", self.stopped),
                                    (formsengine, "WORKSPACE", os.path.join(self.workspace, "conversion"))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def convert(self, *options):
        return ["convert-engine", "formFakeWide", "--to", "Aria", *options]

    def confirmed(self, *options):
        return self.convert("--confirm", "formFakeWide", *options)

    def engines(self):
        return {name: engine for name, engine in self.schema.database().tables().items()
                if name == "formFakeWide" or name.startswith("nf")
                and name.startswith(("nfnew_", "nfold_"))}

    def content(self):
        return formsengine.Conversion(self.schema.database(), "formFakeWide").content("formFakeWide")

    def text(self):
        """Every value as the server prints it, independent of the code under test."""
        return self.schema.sql("SELECT ID, demographic_no, HEX(provider_no), formCreated, formEdited, HEX(note), HEX(old), "
                               "height+0e0, weight, price, flag, HEX(kind), kind+0, bits+0, HEX(raw), hiddenOne, w1, w1149 "
                               "FROM formFakeWide ORDER BY ID")

    def test_a_complete_conversion(self):
        before, text = self.content(), self.text()
        output = self.ok(*self.confirmed())
        self.stopped.assert_called_once_with()
        self.assertIn(f"formFakeWide: 4 rows, sha256 {before.digest}", output)
        self.assertEqual(sorted(self.engines().values()), ["Aria", "MyISAM"])
        self.assertEqual(self.engines()["formFakeWide"], "Aria")
        self.assertEqual(self.content(), before)
        self.assertEqual(self.text(), text)
        kept = self.schema.sql("SELECT ROW_FORMAT, CREATE_OPTIONS LIKE '%transactional=1%', AUTO_INCREMENT, TABLE_COMMENT "
                               "FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='formFakeWide'")
        self.assertEqual(kept, [["Page", "1", "50", "FAKE wide"]])
        # Again: nothing changes, and the original is still there.
        self.assertIn("was converted before", self.ok(*self.confirmed()))
        self.schema.sql("INSERT INTO formFakeWide (demographic_no) VALUES (4)")
        self.assertEqual(self.schema.sql("SELECT MAX(ID) FROM formFakeWide"), [["50"]])
        self.assertIn("nothing was changed", self.ok(*self.confirmed()))
        self.refused(*self.confirmed("--revert"), says="has changed since the conversion")
        self.assertIn("the original was deleted", self.ok(*self.confirmed("--finish")))
        self.assertEqual(self.engines(), {"formFakeWide": "Aria"})
        self.assertIn("already uses Aria", self.ok(*self.confirmed()))
        self.assertIn("nothing was changed", self.ok(*self.confirmed("--finish")))
        for parent, _, files in os.walk(self.workspace):
            for name in files:
                self.assertEqual(os.stat(os.path.join(parent, name)).st_mode & 0o777, 0o600)

    def test_the_way_back(self):
        before = self.content()
        self.ok(*self.confirmed())
        self.ok(*self.confirmed("--revert"))
        self.assertEqual(self.engines(), {"formFakeWide": "MyISAM"})
        self.assertEqual(self.content(), before)
        self.refused(*self.confirmed("--revert"), says="there is no original")

    def test_only_on_an_exact_confirmation(self):
        for options in ((), ("--confirm", "formfakewide")):
            self.assertEqual(self.forms(*self.convert(*options)), formsengine.NOT_CONFIRMED)
        self.assertIn("can be converted", self.ok(*self.convert("--dry-run")))
        self.stopped.side_effect = SystemExit(1)
        self.assertEqual(self.forms(*self.confirmed()), 1)
        self.assertEqual(self.engines(), {"formFakeWide": "MyISAM"})
        self.assertFalse(os.path.exists(os.path.join(self.workspace, "conversion")))

    def test_what_is_refused(self):
        self.schema.sql("CREATE TABLE formOther (ID INT PRIMARY KEY) ENGINE=MyISAM")
        self.refused("convert-engine", "formOther", "--to", "Aria", "--confirm", "formOther",
                     says="is not a table of a historical source")
        self.refused("convert-engine", "x`; DROP", "--to", "Aria", "--dry-run", says="this database has no table")
        self.schema.sql("CREATE TRIGGER fake BEFORE INSERT ON formFakeWide FOR EACH ROW SET NEW.flag = 1")
        self.refused(*self.confirmed(), says="it has triggers")
        self.schema.sql("DROP TRIGGER fake; ALTER TABLE formFakeWide DROP COLUMN hiddenOne, MODIFY ID INT NOT NULL, DROP PRIMARY KEY")
        self.refused(*self.confirmed(), says="it has no primary key")
        self.schema.sql("DROP TABLE formFakeWide; CREATE TABLE formFakeWide (ID INT PRIMARY KEY) ENGINE=InnoDB")
        self.refused(*self.confirmed(), says="uses InnoDB; this command only converts MyISAM to Aria")

    def test_a_full_disk_is_noticed_first(self):
        usage = shutil.disk_usage("/")._replace(free=1 << 20)
        with mock.patch.object(formsengine.shutil, "disk_usage", lambda path: usage):
            self.refused(*self.confirmed(), says="1 MiB free")

    def test_a_difference_keeps_the_original(self):
        """Damage the copy after each way in: during the copy, and during the exchange."""
        before = self.content()
        for step, damaged in (("check", "nfnew_"), ("exchange", "formFakeWide")):
            real = getattr(formsengine.Conversion, step)

            def sabotage(conversion, *arguments, real=real, damaged=damaged):
                table = conversion.shadow if damaged == "nfnew_" else None
                if table and arguments == (table,):
                    self.schema.sql(f"UPDATE `{table}` SET note = CONCAT(note, ' ') WHERE ID = 0")
                elif table is None:
                    # A late write to the original, after it was copied.
                    self.schema.sql("UPDATE formFakeWide SET flag = 5 WHERE ID = 7")
                return real(conversion, *arguments)

            with self.subTest(step), mock.patch.object(formsengine.Conversion, step, sabotage):
                self.refused(*self.confirmed(), says="content of the rows")
                self.assertEqual(self.engines()["formFakeWide"], "MyISAM")
        self.schema.sql("UPDATE formFakeWide SET flag = NULL, formEdited = formEdited WHERE ID = 7")
        self.schema.sql("UPDATE formFakeWide SET formEdited = '2001-02-03 04:05:07' WHERE ID = 7")
        self.assertEqual(self.content(), before)
        self.ok(*self.confirmed())
        self.assertEqual(self.content(), before)

    def test_a_backup_that_differs_stops_everything(self):
        def incomplete(conversion, out):
            out.write("CREATE TABLE formFakeWide (ID INT PRIMARY KEY, demographic_no INT) ENGINE=MyISAM;\n")

        with mock.patch.object(formsengine.Conversion, "_export", incomplete):
            self.refused(*self.confirmed(), says="the backup differs from formFakeWide in")
        self.assertEqual(self.engines(), {"formFakeWide": "MyISAM"})
        self.assertEqual(self.schema.sql("SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME LIKE "
                                         f"'{self.schema.name[:40]}\\_nfcheck\\_%'"), [["0"]])

    def test_an_interruption_at_every_step(self):
        self.schema.sql("DROP TABLE formFakeWide;" + _TABLE.replace("WIDE", "w1 CHAR(3)"))  # the same, but fast
        before, seen = self.content(), set()
        for last in range(1, 200):
            status = self.stop_at(last)
            self.assertIn(status, (0, STOPPED))
            engines = self.engines()
            seen.add(engines.get("formFakeWide"))
            self.assertEqual(self.content(), before)
            self.ok(*self.confirmed())
            self.assertEqual(self.engines()["formFakeWide"], "Aria")
            self.assertEqual(self.content(), before)
            self.ok(*self.confirmed("--revert"))
            self.assertEqual(self.engines(), {"formFakeWide": "MyISAM"})
            if status == 0:
                self.assertGreater(last, 10)
                self.assertEqual(seen, {"MyISAM", "Aria"})
                return
        self.fail("the conversion never finished")

    def test_an_interruption_between_the_two_names(self):
        """RENAME TABLE of two tables can end between them if the server stops."""
        before = self.content()
        conversion = formsengine.Conversion(self.schema.database(), "formFakeWide")
        self.schema.sql(f"RENAME TABLE formFakeWide TO {conversion.original}")
        self.assertIn("is the original again", self.ok(*self.confirmed()))
        self.assertEqual(self.content(), before)

    def stop_at(self, last):
        """Convert in a child process that ends at stopping point number `last`.

        A stopping point is a statement that changes something, and the first
        statement after one. Between two reads nothing can be left half done.
        """
        child = os.fork()
        if child:
            return os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
        status = 99
        try:
            points, real, changed = 0, formsdb.Database.execute, True

            def execute(database, sql):
                nonlocal points, changed
                reads = sql.startswith(("SELECT ", "SHOW ", "CHECK"))
                points += changed or not reads
                if points == last:
                    os._exit(STOPPED)
                changed = not reads
                return real(database, sql)

            with mock.patch.object(formsdb.Database, "execute", execute):
                status = self.forms(*self.confirmed())
        finally:
            os._exit(status)


if __name__ == "__main__":
    unittest.main()

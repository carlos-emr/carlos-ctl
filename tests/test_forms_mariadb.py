# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Site inventory, references of saved records and status against a real MariaDB."""

import contextlib
import io
import json
import os
import shutil
import unittest
from unittest import mock

from carlos_ctl import dbadopt, dbops, forms, formsdb, util
from tests.carlos_src import carlos_path, requires_carlos_src
from tests.forms_mariadb import Schema, needs_mariadb
from tests.forms_support import FIXTURES, FormsTestCase, digest_of, source

_HISTORY = """
    CREATE TABLE formFakeHistory (ID INT NOT NULL AUTO_INCREMENT PRIMARY KEY, demographic_no INT NOT NULL,
        provider_no VARCHAR(10), formCreated DATE, formEdited TIMESTAMP, form_class VARCHAR(20), note TEXT)
        ENGINE=InnoDB;
    INSERT INTO formFakeHistory (demographic_no, form_class) VALUES (1,'A'),(1,'A'),(2,'B');
    INSERT INTO encounterForm VALUES ('FAKE history','../form/fake.jsp?demographic_no=','formFakeHistory',0);
"""


@needs_mariadb
class FormsMariadbTest(FormsTestCase):

    def database_patches(self):
        self.schema = Schema(self)
        self.schema.sql(_HISTORY)
        self.schema.migrate()
        return self.schema.patches()

    def inventory(self, *sources):
        path = os.path.join(self.temporary, "inventory.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"format": 1, "sources": list(sources)}, fh)
        return path

    def apply(self, *sources):
        return self.ok("inventory", "apply", self.inventory(*sources), "--yes")

    def stored(self, key):
        return formsdb.sources(self.schema.database())[key]

    # --- inventory ---------------------------------------------------------------

    def test_the_migration_registers_history_that_the_inventory_refines(self):
        seeded = self.stored("formFakeHistory")
        self.assertEqual((seeded.write, seeded.names), ("none", ["FAKE history"]))
        output = self.apply(source("formFakeHistory", write="append", names=["FAKE \"other\" name\\"],
                                   access={"require": ["_fake"]}))
        self.assertIn("changes label, write, access, names", output)
        stored = self.stored("formFakeHistory")
        self.assertEqual(stored.relations["record"]["created"], "formCreated")  # what the file leaves out stays
        self.assertEqual((stored.write, stored.access), ("append", {"require": ["_fake"]}))
        self.assertEqual(stored.names, ["FAKE \"other\" name\\", "FAKE history"])
        name = self.root.current()
        self.assertEqual(self.root.inventory(name)["sources"][0]["key"], "formFakeHistory")
        self.assertIn("nothing to change", self.apply(source("formFakeHistory", write="append", names=[])))
        self.assertEqual(self.root.current(), name)

    def test_a_frozen_source_gets_its_identifiers_once(self):
        self.schema.sql("DELETE FROM formFakeHistory WHERE ID = 3")
        output = self.apply(source("formFakeHistory", write="frozen"))
        self.assertIn("becomes frozen for good", output)
        stored = self.stored("formFakeHistory")
        self.assertEqual((stored.high_water, stored.next_id), (3, 4))  # 3 was used once, although its row is gone
        self.refused("inventory", "apply", self.inventory(source("formFakeHistory", write="append")), "--yes",
                     says="is frozen")
        # An import adds rows before anything was continued: the mark follows.
        self.schema.sql("INSERT INTO formFakeHistory (ID, demographic_no) VALUES (9, 1)")
        self.assertIn("changes identifiers", self.apply(source("formFakeHistory", write="frozen")))
        self.assertEqual(self.stored("formFakeHistory").next_id, 10)
        # After the first continued record it never moves again.
        self.schema.sql("UPDATE native_form_source SET next_id = 11 WHERE source_key = 'formFakeHistory'; "
                        "INSERT INTO formFakeHistory (ID, demographic_no) VALUES (20, 1)")
        self.apply(source("formFakeHistory", write="frozen", label="FAKE new label"))
        stored = self.stored("formFakeHistory")
        self.assertEqual((stored.high_water, stored.next_id, stored.label), (9, 11, "FAKE new label"))
        self.assertEqual(self.forms("status", "--json"), 1)
        self.assertIn("1 rows were added to formFakeHistory after it was frozen", self.output)

    def test_a_form_that_keeps_its_records_in_a_source_stops_when_it_becomes_frozen(self):
        """The release that continues the source needs it frozen, so the form before it has to stop first."""
        key = "formFakeHistory"
        self.apply(source(key, write="append"))
        self.ok("install", self.package(storage={"backend": "mapped", "source": key}), "--grant-source", key, "--yes")
        without = source(key)
        del without["write"]
        self.assertIn("nothing to change", self.apply(without))
        self.refused("inventory", "apply", self.inventory(source(key)), "--yes", says="fake-visit 1.0.0: STORAGE_MISMATCH")
        output = self.apply(source(key, write="frozen"))
        self.assertIn("fake-visit keeps its records there and stops working until a release that continues", output)
        self.assertIn("CARLOS cannot use fake-visit 1.0.0: STORAGE_MISMATCH", output)
        self.assertEqual(self.forms("status"), forms.PROBLEM)
        self.apply(source(key, write="frozen", label="FAKE new label"))  # another change is still possible
        continued = self.package(release="2.0.0", storage={"backend": "continued", "source": key})
        self.ok("install", continued, "--yes")
        self.ok("status")

    def test_an_entry_may_leave_its_write_mode_out(self):
        """CARLOS keeps the stored mode, but checks a generation without the database."""
        key = "formFakeHistory"
        self.apply(source(key, write="append"))
        shutil.rmtree(self.path)
        entry = source(key, label="FAKE new label")
        del entry["write"]
        self.apply(entry)
        self.assertEqual(self.root.inventory(self.root.current())["sources"][0]["write"], "append")
        self.ok("install", self.package(storage={"backend": "mapped", "source": key}), "--grant-source", key, "--yes")

    def test_what_does_not_match_the_database_is_refused(self):
        self.schema.sql("CREATE TABLE formFakeOld (ID INT PRIMARY KEY, demographic_no INT, who VARCHAR(9)) ENGINE=MyISAM;"
                        "CREATE VIEW formFakeView AS SELECT * FROM formFakeOld")
        relations = {"record": {"table": "formFakeHistory", "id": "ID", "patient": "demographic_no", "author": "who"}}
        for item, text in (
                (source("a", "formNowhere"), "the table formNowhere (record) does not exist"),
                (source("a", "formfakehistory"), "the table formfakehistory (record) does not exist"),
                (source("a", "formFakeView"), "the table formFakeView (record) does not exist"),
                (source("a", relations=relations), "formFakeHistory has no column who"),
                (source("a", relations={"record": {"table": "formFakeOld", "id": "ID", "patient": "who"}}),
                 "formFakeOld.who is not an integer column"),
                (source("a", relations={"record": {"table": "formFakeOld"}}), "does not name its id column"),
                (source("a", "formFakeOld", write="append"), "uses the engine MyISAM, which cannot undo"),
                (source("a", "formFakeHistory"), "a: the records in the table formFakeHistory are registered as "
                                                 "formFakeHistory; use the key formFakeHistory"),
                (source("a", relations={"record": {**source()["relations"]["record"], "match": {"form_class": "A"}}}),
                 "use the key formFakeHistory"),
                (source("formFakeHistory", "formFakeOld"), "never moves to another table")):
            with self.subTest(text):
                self.refused("inventory", "apply", self.inventory(item), "--yes", says=text)
        self.assertIsNone(self.root.current())
        self.assertNotIn("a", formsdb.sources(self.schema.database()))

    def test_hostile_names_never_reach_sql(self):
        for relation in ({"table": "x`; DROP TABLE demographic; --", "id": "ID", "patient": "p"},
                         {"table": "formFakeHistory", "id": "ID", "patient": "demographic_no",
                          "match": {"note` OR 1=1 OR `note": "x"}}):
            self.refused("inventory", "apply", self.inventory(source("a", relations={"record": relation})), "--yes",
                         says="does not match")
        self.apply(source("formFakeHistory", label="FAKE '; DROP TABLE demographic; -- \\", names=["O'FAKE\\"]))
        self.assertEqual(self.stored("formFakeHistory").label, "FAKE '; DROP TABLE demographic; -- \\")
        self.assertEqual(self.schema.sql("SELECT COUNT(*) FROM demographic"), [["0"]])

    def test_one_table_can_hold_two_sources(self):
        def part(key, value):
            return source(key, relations={"record": {"table": "formFakeHistory", "match": {"form_class": value}}})

        # The key of the table stays with one part. No row can belong to both.
        output = self.apply(part("formFakeHistory", "A"), part("fakeB", "B"))
        self.assertIn("formFakeHistory", output)
        self.assertIn("table formFakeHistory, 1 rows", output)
        self.assertEqual(self.stored("fakeB").relations["record"],
                         {"table": "formFakeHistory", "id": "ID", "patient": "demographic_no", "match": {"form_class": "B"}})
        self.refused("inventory", "apply", self.inventory(part("fakeC", "B")), "--yes",
                     says="fakeC: the records in the table formFakeHistory are registered as fakeB; use the key fakeB")

    # --- the preflight of an installation ------------------------------------------

    def claim(self, key, table="formFakeHistory", **members):
        """Put an entry into the installed inventory that no command checked."""
        path = os.path.join(self.root.generation(self.root.current()), "inventory.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"format": 1, "sources": [source(key, table, **members)]}, fh)

    def test_an_installation_compares_every_source_with_the_database(self):
        self.install(self.package())
        current, second = self.root.current(), self.package("fake-second")
        relations = {"record": {"table": "formFakeHistory", "id": "ID", "patient": "patient_no"}}
        for key, table, members, text in (
                ("fakeHistory", "formFakeHistory", {},
                 "fakeHistory: the records in the table formFakeHistory are registered as formFakeHistory; "
                 "use the key formFakeHistory"),
                ("formNowhere", "formNowhere", {}, "formNowhere: the table formNowhere (record) does not exist"),
                ("formFakeHistory", "", {"relations": relations},
                 "formFakeHistory: formFakeHistory has no column patient_no")):
            with self.subTest(text):
                self.claim(key, table, **members)
                self.refused("install", second, "--dry-run", says=text)
                self.refused("install", second, "--yes", says=text)
                self.assertEqual(self.root.current(), current)
                self.assertEqual(self.forms("status"), forms.PROBLEM)
                self.assertIn(text, self.output)
        self.claim("formFakeHistory")
        self.assertIn("passed every check", self.ok("install", second, "--dry-run"))
        with mock.patch.object(dbops, "db_root_ok", lambda: False):
            self.assertEqual(self.forms("install", second, "--dry-run"), forms.INCOMPLETE)
        self.assertIn("not checked: whether the historical sources match", self.output)
        self.install(second)

    def test_a_wrong_key_is_corrected_by_an_inventory_with_the_right_one(self):
        self.install(self.package())
        self.claim("fakeHistory")
        output = self.apply(source("formFakeHistory", write="append"))
        self.assertIn("drop       fakeHistory", output)
        self.assertEqual([item["key"] for item in self.root.inventory(self.root.current())["sources"]],
                         ["formFakeHistory"])
        self.install(self.package("fake-second"))

    def test_a_wrong_key_in_the_database_can_be_corrected_while_nothing_uses_it(self):
        """A table without a row in encounterForm is not registered by the migration, so the first inventory names it."""
        self.schema.sql("CREATE TABLE formFakeLate LIKE formFakeHistory; CREATE TABLE formFakeMore LIKE formFakeHistory; "
                        "INSERT INTO formFakeLate (demographic_no) VALUES (1)")
        right = source("formFakeLate", "formFakeLate", write="frozen", names=["FAKE late"])
        self.apply(source("lateFake", "formFakeLate", write="frozen", names=["FAKE earlier"]))
        self.assertEqual(self.stored("lateFake").next_id, 2)
        for statement in ("INSERT INTO native_form_ledger (native_table, demographic_no, record_id, form_key, edition, "
                          "manifest_sha256, origin, security_no, provider_no, lastUpdateUser) VALUES "
                          f"('lateFake', 1, 2, 'fake', '2026', UNHEX('{'d' * 64}'), 'CARLOS', 1, 'FAKE', 'FAKE')",
                          "INSERT INTO native_form_instance (demographic_no, form_key, provider_no, security_no, created_at, "
                          "source_key, lastUpdateUser) VALUES (1, 'fake', 'FAKE', 1, NOW(6), 'lateFake', 'FAKE')"):
            self.schema.sql(statement)
            self.refused("inventory", "apply", self.inventory(right), "--yes", says="use the key lateFake")
            self.schema.sql("DELETE FROM " + statement.split()[2])
        output = self.apply(right)
        self.assertIn("correct    formFakeLate", output)
        self.assertIn("was registered as lateFake, and nothing uses that key", output)
        stored = self.stored("formFakeLate")
        self.assertEqual((stored.high_water, stored.next_id, stored.names), (1, 2, ["FAKE earlier", "FAKE late"]))
        self.assertNotIn("lateFake", formsdb.sources(self.schema.database()))
        self.assertEqual([item["key"] for item in self.root.inventory(self.root.current())["sources"]], ["formFakeLate"])
        self.assertIn("nothing to change", self.apply(right))
        # A key that an installed package names stays, and so does one that is the name of the table.
        self.apply(source("moreFake", "formFakeMore", write="frozen"))
        self.install(self.package(storage={"backend": "continued", "source": "moreFake"}), "--grant-source", "moreFake")
        self.refused("inventory", "apply", self.inventory(source("formFakeMore", "formFakeMore", write="frozen")), "--yes",
                     says="use the key moreFake")
        self.refused("inventory", "apply", self.inventory(source("lateFake", "formFakeLate", write="frozen")), "--yes",
                     says="use the key formFakeLate")

    def test_a_form_table_without_an_index_on_the_patient_is_named(self):
        self.assertNotIn("ALTER TABLE", self.ok("status"))  # the migration has added it
        self.schema.sql("ALTER TABLE formFakeHistory DROP INDEX idx_native_form_patient, "
                        "ADD INDEX fake (demographic_no, provider_no)")
        self.assertNotIn("ALTER TABLE", self.ok("status"))
        # Another order of the columns does not find the forms of a patient.
        self.schema.sql("ALTER TABLE formFakeHistory DROP INDEX fake, ADD INDEX fake (provider_no, Demographic_No), "
                        "MODIFY formCreated DATETIME; SET sql_mode=''; "
                        "ALTER TABLE formFakeHistory MODIFY formEdited TIMESTAMP NOT NULL DEFAULT '0000-00-00 00:00:00'; "
                        "UPDATE formFakeHistory SET formCreated = '0000-00-00' WHERE ID = 1")
        output = self.ok("status")
        self.assertIn("note: the form table formFakeHistory has no index on demographic_no", output)
        self.assertIn("the native forms are in order", output)
        self.assertEqual([kind for kind, _ in forms.check_lines()], ["ok", "note"])
        self.assertIn("formFakeHistory has no index", self.ok("install", self.package(), "--dry-run"))
        self.assertIn("formFakeHistory has no index", self.install(self.package()))
        statement = output[output.index("SET STATEMENT"):].splitlines()[0]
        self.schema.sql("SET sql_mode='STRICT_ALL_TABLES,NO_ZERO_DATE,NO_ZERO_IN_DATE'; " + statement)
        self.assertNotIn("ALTER TABLE", self.ok("status"))

    def test_a_form_table_that_a_crash_can_damage_is_named(self):
        self.schema.sql("ALTER TABLE formFakeHistory ENGINE=MyISAM")
        note = "the form table formFakeHistory uses the engine MyISAM"
        self.assertIn(note, self.apply(source("formFakeHistory", write="frozen")))
        output = self.ok("status")
        self.assertIn(f"note: {note}", output)
        self.assertIn("'carlos-ctl forms convert-engine formFakeHistory --to Aria --dry-run'", output)
        self.assertIn("the native forms are in order", output)
        self.schema.sql("ALTER TABLE formFakeHistory ENGINE=Aria")
        self.assertNotIn("note:", self.ok("status"))

    def test_a_form_that_was_removed_before_its_table_came(self):
        """The migration keeps such forms out of the chart, also when an import brings them later."""
        waiting = [source for source in formsdb.sources(self.schema.database()).values() if source.listed == "suppressed"]
        self.assertNotEqual(waiting, [])
        self.ok("status")
        self.assertEqual(formsdb.import_problems(self.schema.sql, self.schema.name), [])

    def test_a_source_of_another_province_is_left_out(self):
        self.assertIn("not for ON", self.apply(source("elsewhere", "formNowhere", provinces=["BC"])))
        self.assertNotIn("elsewhere", formsdb.sources(self.schema.database()))
        self.assertEqual(self.root.inventory(self.root.current())["sources"][0]["provinces"], ["BC"])

    def test_dry_run_and_a_refusal_by_carlos_write_nothing(self):
        path = self.inventory(source("formFakeHistory", write="append"))
        self.ok("inventory", "apply", path, "--dry-run")
        self.assertEqual(self.stored("formFakeHistory").write, "none")
        self.application.problems = ["inventory.json: refused"]
        self.refused("inventory", "apply", path, "--yes", says="inventory.json: refused")
        self.assertEqual(self.stored("formFakeHistory").write, "none")
        self.assertEqual(self.root.names(), [])

    def test_a_failed_statement_changes_nothing(self):
        plan = formsdb.InventoryPlan(new=[
            formsdb.Source("good", "FAKE", source()["relations"], "none", "listed", "revisions", "carlos"),
            formsdb.Source("bad", "FAKE", source()["relations"], "sideways", "listed", "revisions", "carlos")])
        with self.assertRaises(formsdb.Unreachable):
            formsdb.apply_inventory(self.schema.database(), plan)
        self.assertNotIn("good", formsdb.sources(self.schema.database()))

    # --- records -------------------------------------------------------------------

    def test_saved_records_keep_their_release(self):
        first = self.package()
        self.install(first)
        self.schema.save(digest_of(first), 1)
        self.schema.save(digest_of(first), 2)
        self.install(self.package(release="1.1.0"))
        self.settle()
        self.assertIn("2 earlier releases stay", self.install(self.package(release="1.2.0")))
        output = self.install(self.package(release="1.3.0"))
        self.assertIn("drop       fake-visit 1.1.0", output)
        self.assertIn(("fake-visit", "1.0.0"), self.states())
        self.assertEqual(self.forms("status", "--json"), 0, self.output)
        result = json.loads(self.output)
        self.assertEqual(result["records"], {"fake-visit": 2})
        self.assertEqual([(entry["key"], entry["rows"], entry["forms"]) for entry in result["sources"]],
                         [("formFakeHistory", 3, [])])
        self.assertIn('formFakeHistory  "FAKE history"  3 rows', self.ok("status"))

    def test_a_draft_and_a_release_row_are_references_too(self):
        self.schema.sql("""
            INSERT INTO native_form_release (form_key, edition, form_release, specification, language_tag, label,
                access_policy, manifest_sha256, lastUpdateUser)
                VALUES ('fake-visit','2026','1.0.0','1.0.0','en','FAKE','{}',REPEAT(UNHEX('AA'),32),'FAKE');
            INSERT INTO native_form_draft (security_no, demographic_no, form_key, provider_no, manifest_sha256,
                opening_day, kept_at, patch, lastUpdateUser)
                VALUES (1,1,'fake-visit','FAKE',REPEAT(UNHEX('BB'),32),'2026-01-01',NOW(6),'{}','FAKE')""")
        found = formsdb.references(self.schema.database())
        self.assertEqual({digest: (entry.release, entry.records, entry.drafts) for digest, entry in found.items()},
                         {"aa" * 32: ("1.0.0", 0, 0), "bb" * 32: ("", 0, 1)})

    def test_records_of_the_forms_before_this_engine(self):
        """They are in the same ledger, but no package of theirs is in a generation."""
        self.schema.save("cc" * 32, 1, form="fake-before", table="formFakeHistory", earlier=True)
        self.schema.save("cc" * 32, 2, form="fake-before", table="formFakeHistory", earlier=True)
        found = formsdb.references(self.schema.database())
        self.assertEqual({digest: (entry.records, entry.earlier) for digest, entry in found.items()},
                         {"cc" * 32: (2, ("formFakeHistory",))})
        output = self.ok("status")
        self.assertIn("generation  none, no form is installed", output)
        note = f"note: an earlier test version of the forms wrote 2 records in formFakeHistory (release {'cc' * 32})."
        self.assertIn(note + " A form for that table can open them", output)
        note += " They can be opened with fake-visit"
        self.assertIn("the native forms are in order", output)
        # A package that takes over the table reads them through its columns, whether or not it was reviewed for that release.
        self.apply(source("formFakeHistory", write="append"))
        package = self.package(storage={"backend": "mapped", "source": "formFakeHistory"})
        output = self.ok("install", package, "--grant-source", "formFakeHistory", "--yes")
        self.assertIn(note, output)
        self.assertNotIn("WARNING", output)
        self.assertIn(note, self.ok("status"))
        self.assertNotIn(note, self.ok("install", package, "--opens", "cc" * 32, "--yes"))
        self.assertNotIn(note, self.ok("status"))
        # An update that does not repeat it loses nothing.
        update = self.package(storage={"backend": "mapped", "source": "formFakeHistory"}, release="1.1.0")
        self.assertIn(note, self.ok("install", update, "--yes"))
        self.assertIn(note, self.ok("status"))

    def test_the_drill_of_a_site_that_never_installed_a_package(self):
        """The restored database has records of the forms before this engine, and nothing else."""
        self.schema.save("cc" * 32, 1, form="fake-before", earlier=True)
        with mock.patch.object(util, "env_get", lambda path, key: self.schema.name if key == "CARLOS_BACKUP_VERIFY_DB"
                               else None), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertTrue(forms.check_drill(lambda: "/etc/carlos-emr/carlos.properties\n"))
            self.assertIn("this host has no files of a form release that CARLOS used before: fake-before", output.getvalue())
            self.schema.save("dd" * 32, 2)
            self.assertFalse(forms.check_drill(lambda: "/etc/carlos-emr/carlos.properties\n"))

    def test_status_shows_no_clinical_data(self):
        self.schema.sql("UPDATE formFakeHistory SET note = 'FAKE-SECRET', provider_no = 'FAKE-WHO'")
        self.schema.save("cc" * 32, 987654)
        self.assertEqual(self.forms("status", "--json"), forms.PROBLEM)
        for text in ("FAKE-SECRET", "FAKE-WHO", "987654"):
            self.assertNotIn(text, self.output)

    def test_a_schema_without_the_engine_has_no_references(self):
        self.schema.sql("DROP TABLE native_form_answer, native_form_revision, native_form_instance, "
                        "native_form_release, native_form_draft, native_form_source, native_form_ledger")
        self.assertEqual(formsdb.references(self.schema.database()), {})
        self.refused("inventory", "apply", self.inventory(source()), "--yes", says="carlos-ctl db-migrate")

    @requires_carlos_src
    def test_the_fixture_is_the_migration_of_carlos(self):
        for name in os.listdir(FIXTURES):
            theirs = carlos_path("database", "mysql", "migration", "common", name)
            if name.endswith(".sql") and os.path.isfile(theirs):
                with open(os.path.join(FIXTURES, name), "rb") as mine, open(theirs, "rb") as other:
                    self.assertEqual(mine.read(), other.read(), name)


@needs_mariadb
class AnotherClinicsRecordsTest(unittest.TestCase):
    """An import or an adoption must not meet forms saved for the patients of another database."""

    def setUp(self):
        self.schema = Schema(self)
        self.schema.sql(_HISTORY)

    def query(self, sql):
        return self.schema.sql(sql)

    def adopt(self):
        def client(dbops, db_name, arguments, **options):
            return self.schema.run([db_name, *arguments], **options)

        errors = io.StringIO()
        with mock.patch.object(dbadopt, "_client", client), contextlib.redirect_stderr(errors):
            try:
                dbadopt.refuse_saved_forms(dbops, self.schema.name, dbadopt.live_schema(dbops, self.schema.name))
            except SystemExit:
                return errors.getvalue()
        return ""

    def test_a_database_without_the_engine(self):
        self.assertEqual(formsdb.engine_records(self.query, self.schema.name), [])
        self.assertEqual(formsdb.import_problems(self.query, self.schema.name), [])
        self.assertEqual(self.adopt(), "")

    def test_a_new_installation(self):
        self.schema.migrate()
        self.assertNotEqual(self.schema.sql("SELECT source_key FROM native_form_source"), [])
        self.assertEqual(formsdb.engine_records(self.query, self.schema.name), [])
        self.assertEqual(formsdb.import_problems(self.query, self.schema.name), [])
        self.assertEqual(self.adopt(), "")

    def test_saved_forms_are_refused(self):
        self.schema.migrate()
        self.schema.save("ab" * 32, 1)
        self.schema.save("ab" * 32, 2)
        expected = [f"{table}: {rows} row(s), expected 0 (saved CARLOS forms)"
                    for table, rows in (("native_form_ledger", 2), ("native_form_release", 1))]
        self.assertEqual(formsdb.engine_records(self.query, self.schema.name), expected)
        self.assertEqual(formsdb.import_problems(self.query, self.schema.name), expected)
        message = self.adopt()
        self.assertIn("native_form_ledger: 2 row(s)", message)
        self.assertIn("Load the OSCAR 19 dump into an empty database", message)

    def test_every_table_with_records_is_known(self):
        """A migration that adds a table must say here whether it holds records."""
        self.schema.migrate()
        tables = {name for name, in self.query("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = "
                                               "DATABASE() AND TABLE_NAME LIKE 'native\\_form\\_%'")}
        self.assertEqual(tables, {*formsdb.RECORD_TABLES, formsdb.SOURCE_TABLE})

    def test_history_without_its_table(self):
        self.schema.migrate()
        self.schema.sql("DROP TABLE formFakeHistory")
        self.assertEqual(formsdb.import_problems(self.query, self.schema.name),
                         ["historical form source formFakeHistory names missing tables: formFakeHistory"])


if __name__ == "__main__":
    unittest.main()

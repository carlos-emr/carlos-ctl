# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Live ETL copy regressions, using only uniquely named disposable schemas.

Set CARLOS_TEST_MARIADB_SOCKET to enable. Temporary ledger files follow TMPDIR.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace

from carlos_ctl import o19debug, o19etl, o19import, o19roles


@unittest.skipUnless(os.environ.get("CARLOS_TEST_MARIADB_SOCKET")
                     and shutil.which("mariadb"),
                     "set CARLOS_TEST_MARIADB_SOCKET to run live SQL regressions")
class TestCopyMariaDB(unittest.TestCase):
    def setUp(self):
        self.base = ["mariadb", "--no-defaults", "--protocol=socket", "--user=root",
                     "--socket=" + os.environ["CARLOS_TEST_MARIADB_SOCKET"]]
        prefix = "carlos_copy_test_" + uuid.uuid4().hex
        self.src, self.dst = prefix + "_src", prefix + "_dst"
        for schema in (self.src, self.dst):
            self.plain("CREATE DATABASE `{0}`".format(schema))
            self.addCleanup(self.plain, "DROP DATABASE `{0}`".format(schema))
            self.plain("CREATE TABLE `{0}`.sample (id INT PRIMARY KEY, "
                       "name VARCHAR(40), UNIQUE KEY uq_name (name)) "
                       "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 "
                       "COLLATE=utf8mb4_general_ci".format(schema))
        # The dump need not carry the target's newer unique index.
        self.plain("ALTER TABLE `{0}`.sample DROP INDEX uq_name".format(self.src))
        self.ledger = tempfile.TemporaryDirectory(prefix="etl-copy-test-")
        self.addCleanup(self.ledger.cleanup)
        self.state = {}
        self.run = SimpleNamespace(
            query=o19import.make_etl_query(self.base, statement_timeout=10),
            plain=self.plain, src=self.src, dst=self.dst, arch=self.dst,
            state_dir=self.ledger.name, progress={"tables": {"sample": self.state}},
            counts={"copy": 0}, seed_group=set(), admin_user="unused", admin_pn=None)
        self.entry = {"class": "copy", "cols": ["id", "name"]}
        self.columns = o19etl.introspect_columns(self.plain, self.dst)["sample"]

    def test_rehearsed_consent_can_be_reviewed_and_audited_on_resume(self):
        from carlos_ctl import o19etl
        self.plain(f"CREATE TABLE `{self.src}`.Consent (id INT PRIMARY KEY, demographic_no INT, consent_type_id INT)")
        self.plain(f"INSERT INTO `{self.src}`.Consent VALUES (7,101,2),(8,101,2)")
        self.plain(f"CREATE TABLE `{self.dst}`.Consent (id INT PRIMARY KEY, demographic_no INT, consent_type_id INT, deleted INT)")
        self.plain(f"INSERT INTO `{self.dst}`.Consent VALUES (7,101,77,0),(8,101,77,1)")
        self.plain(f"CREATE TABLE `{self.dst}`.Consent__live (id INT PRIMARY KEY, prior_explicit INT, "
                   "prior_optout INT, prior_deleted INT, deleted INT, reason VARCHAR(32))")
        self.plain(f"INSERT INTO `{self.dst}`.Consent__live VALUES (7,1,0,0,0,NULL),(8,NULL,1,0,1,'duplicate_retired')")
        self.plain(f"CREATE TABLE `{self.dst}`.Consent_migration_audit (consent_id INT, migration VARCHAR(64), "
                   "reason VARCHAR(32), prior_explicit INT, prior_optout INT, prior_deleted INT, "
                   "UNIQUE(consent_id,migration,reason))")
        self.run.src_info = o19etl.introspect_columns(self.plain, self.src)
        self.run.review_consent_now = True  # An initial flag cannot approve a new review.
        with self.assertRaises(SystemExit):
            o19etl.etl_consent_check(self.run)
        with open(os.path.join(self.run.state_dir, o19etl.CONSENT_REVIEW), encoding="utf-8") as review:
            self.assertIn("8\t101\t2\tNULL\t1\t0\t1\tduplicate_retired", review.read())
        self.assertEqual(self.plain(f"SELECT COUNT(*) FROM `{self.dst}`.Consent_migration_audit"), [["0"]])
        self.run.review_consent_now = False
        with self.assertRaises(SystemExit):
            o19etl.etl_consent_check(self.run)
        self.run.review_consent_now = True
        o19etl.etl_consent_check(self.run)
        self.run.review_consent_now = False
        for _ in range(2):
            o19etl.etl_consent_check(self.run)
        self.assertEqual(self.plain(f"SELECT consent_id,prior_explicit,prior_optout,prior_deleted,reason "
                                    f"FROM `{self.dst}`.Consent_migration_audit"),
                         [["8", "NULL", "1", "0", "duplicate_retired"]])

        # A changed or missing presentation invalidates even a prior approval.
        self.plain(f"ALTER TABLE `{self.src}`.Consent DROP COLUMN demographic_no, DROP COLUMN consent_type_id")
        self.run.src_info = o19etl.introspect_columns(self.plain, self.src)
        self.run.review_consent_now = True
        with self.assertRaises(SystemExit):
            o19etl.review_consent_changes(self.run)
        path = os.path.join(self.run.state_dir, o19etl.CONSENT_REVIEW)
        with open(path, encoding="utf-8") as review:
            self.assertIn("8\tNULL\tNULL\tNULL\t1\t0\t1\tduplicate_retired", review.read())
        os.unlink(path)
        with self.assertRaises(SystemExit):
            o19etl.review_consent_changes(self.run)
        o19etl.review_consent_changes(self.run)

    def test_role_granted_admin_after_planning_stays_held_with_its_assignment(self):
        ds = f"`{self.dst}`."
        self.plain(f"CREATE TABLE {ds}provider (provider_no VARCHAR(6), status VARCHAR(1))")
        self.plain(f"CREATE TABLE {ds}security (provider_no VARCHAR(6))")
        self.plain(f"CREATE TABLE {ds}secObjPrivilege (roleUserGroup VARCHAR(60), objectName VARCHAR(60), privilege VARCHAR(8))")
        self.plain(f"CREATE TABLE {ds}secUserRole (id INT PRIMARY KEY, provider_no VARCHAR(6), role_name VARCHAR(60), activeyn INT)")
        self.plain(f"INSERT INTO {ds}provider VALUES ('1','1')")
        self.plain(f"INSERT INTO {ds}security VALUES ('1')")
        self.plain(f"INSERT INTO {ds}secUserRole VALUES (1,'1','admin',NULL),(2,'1','clinic',NULL),(3,'1','nurse',NULL)")
        candidates = self.plain(o19roles.activeyn_candidates_sql(self.dst))
        self.assertEqual(candidates, [["1", "clinic", "2"], ["1", "nurse", "3"]])
        self.plain(f"INSERT INTO {ds}secObjPrivilege VALUES ('clinic','_admin.users','|r|')")
        self.plain(o19roles.activeyn_update_statement(self.dst, [int(row[2]) for row in candidates]))
        self.assertEqual(self.plain(o19roles.activeyn_admin_left_sql(self.dst)), [["1", "admin"], ["1", "clinic"]])
        self.assertEqual(self.plain(f"SELECT role_name FROM {ds}secUserRole WHERE activeyn = 1"), [["nurse"]])

    def test_preserve_clinic_prevention_codes_and_originals_on_retry(self):
        from carlos_ctl import o19roles
        self.plain(f"CREATE TABLE `{self.dst}`.preventions (id INT PRIMARY KEY, prevention_type VARCHAR(64))")
        self.plain(f"INSERT INTO `{self.dst}`.preventions VALUES (1,'Flu'),(2,'Pneumococcus'),(3,'DTaP')")
        state = SimpleNamespace(query=self.plain, plain=self.plain, dst=self.dst, arch=self.src,
                                report=lambda text: None, ledger={}, n=lambda sql: int(self.plain(sql)[0][0]),
                                mark=lambda *args: None, plan=lambda key, build: build())
        for _ in range(2):
            o19roles.roles_prevention_types(state)
        self.assertEqual(self.plain(f"SELECT prevention_type FROM `{self.dst}`.preventions ORDER BY id"),
                         [["Inf"], ["Pneumococcus"], ["DTaP"]])
        self.assertEqual(self.plain(f"SELECT * FROM `{self.src}`.prevention_type_original"),
                         [["1", "Flu", "Inf"]])

    def plain(self, sql):
        cp = subprocess.run(self.base + ["--batch", "--skip-column-names"],
                            input=sql, text=True, capture_output=True, check=True,
                            timeout=20)
        return o19import.batch_rows(cp.stdout)

    def seed(self, values):
        self.plain("INSERT INTO `{0}`.sample VALUES {1}".format(self.src, values))

    def copy(self):
        o19etl.etl_copy_table(self.run, "sample", self.entry, self.state,
                             self.columns, set())

    def target_count(self):
        return int(self.plain("SELECT COUNT(*) FROM `{0}`.sample".format(self.dst))[0][0])

    def assert_collision_refused(self):
        with self.assertRaises(o19etl.QueryError) as raised:
            self.copy()
        self.assertIn("1062", str(raised.exception))
        self.assertEqual(self.target_count(), 0)
        persisted = o19etl.load_progress(self.ledger.name)["tables"]["sample"]
        self.assertTrue(persisted["started"])
        self.assertFalse(persisted.get("done", False))
        self.assertNotIn("done_through", persisted)
        self.assertEqual(self.run.counts["copy"], 0)

    def test_should_refuse_duplicate_unique_values_before_recording_completion(self):
        self.seed("(1,'private name'),(2,'private name')")
        self.run.src_info = o19etl.introspect_columns(self.plain, self.src)
        self.run.diagnostics = o19debug.Diagnostics(
            self.ledger.name, o19import.append_private, verbose=False, mode="import",
            resume=False, version="test", manifest="test", timeout=10)
        self.assert_collision_refused()
        text = Path(self.ledger.name, o19debug.FILENAME).read_text()
        error = json.loads(text)
        self.assertEqual((error["operation"], error["mariadb_errno"], error["sqlstate"]),
                         ("insert copied rows", 1062, "23000"))
        self.assertEqual(error["source_column_by_target"], {"id": "id", "name": "name"})
        self.assertNotIn("private name", text)
        self.assertNotIn("checkpoint_through", error)

    def test_should_refuse_target_collation_collisions(self):
        self.seed("(1,'Same'),(2,'same')")
        self.assert_collision_refused()

    def test_should_leave_failed_window_unconfirmed(self):
        self.entry["chunk_by"] = "id"
        self.seed("(1,'same'),(2,'same')")
        self.assert_collision_refused()

    def test_should_resume_refused_copy_after_source_correction(self):
        self.seed("(1,'same'),(2,'same')")
        self.assert_collision_refused()
        self.plain("UPDATE `{0}`.sample SET name='different' WHERE id=2".format(self.src))
        self.copy()
        self.assertEqual(self.target_count(), 2)
        self.assertTrue(self.state["done"])

    def test_should_copy_distinct_and_nullable_unique_values(self):
        self.seed("(1,'first'),(2,'second'),(3,NULL),(4,NULL)")
        self.copy()
        self.assertEqual(self.target_count(), 4)
        self.assertTrue(self.state["done"])

    def test_should_complete_an_empty_source(self):
        self.copy()
        self.assertEqual(self.target_count(), 0)
        self.assertTrue(self.state["done"])

    def test_should_fill_an_adaptive_column_from_the_dump_it_was_ruled_for(self):
        # A clinic on another OSCAR line carries `code`, which the map does
        # not read and CARLOS has under the same name. The copy fills
        # CARLOS's column from it, a narrower source width included, and the
        # column is no longer one to archive.
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN code VARCHAR(20)".format(self.dst))
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN code VARCHAR(10)".format(self.src))
        self.seed("(1,'first','A1'),(2,'second',NULL)")
        self.entry["adaptive"] = {"code": {"origin": "update-2018-01-08.sql",
                                           "type": "varchar(20)", "nullable": True}}
        self.columns = o19etl.introspect_columns(self.plain, self.dst)["sample"]
        source = o19etl.introspect_columns(self.plain, self.src)["sample"]
        self.run.src_info = {"sample": source}
        self.assertEqual(o19etl.unknown_columns(self.entry, source), [])
        self.assertEqual(o19etl.adaptive_report_lines("sample", self.entry, source), [
            "sample.code: to be filled from the dump's code (varchar(10) into CARLOS's "
            "varchar(20)); CARLOS has it from update-2018-01-08.sql"])
        self.entry, notes = o19etl.effective_entry("sample", self.entry, source)
        self.assertEqual(self.entry["cols"], ["id", "name", "code"])
        self.assertEqual(notes, [])
        self.assertEqual(self.entry[o19debug.ADAPTIVE_ENTRY_KEY]["code"]["source_charset"], "utf8mb4")

        self.copy()

        # the dump's NULL arrives as NULL, not as a stand-in value
        self.assertEqual(self.plain("SELECT id, name, IFNULL(code, ''), code IS NULL FROM "
                                    "`{0}`.sample ORDER BY id".format(self.dst)),
                         [["1", "first", "A1", "0"], ["2", "second", "", "1"]])
        self.assertTrue(self.state["done"])

    def test_should_trace_a_failed_copy_with_its_adaptive_columns_and_no_values(self):
        # CARLOS's newer unique index meets two equal codes from the dump:
        # the refusal must name the adaptive column and its declarations so
        # it can be read without the database, and must carry no value
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN code VARCHAR(20), "
                   "ADD UNIQUE KEY uq_code (code)".format(self.dst))
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN code VARCHAR(10)".format(self.src))
        self.seed("(1,'private-alpha','PRIVATE-77'),(2,'private-beta','PRIVATE-77')")
        self.entry["adaptive"] = {"code": {"origin": "update-2018-01-08.sql",
                                           "type": "varchar(20)", "nullable": True}}
        self.columns = o19etl.introspect_columns(self.plain, self.dst)["sample"]
        source = o19etl.introspect_columns(self.plain, self.src)["sample"]
        self.run.src_info = {"sample": source}
        self.entry, _notes = o19etl.effective_entry("sample", self.entry, source)
        self.run.diagnostics = o19debug.Diagnostics(
            self.ledger.name, o19import.append_private, verbose=False, mode="import",
            resume=False, version="test", manifest="test", timeout=10)

        self.assert_collision_refused()

        text = Path(self.ledger.name, o19debug.FILENAME).read_text()
        error = json.loads(text)
        self.assertEqual((error["event"], error["operation"], error["mariadb_errno"]),
                         ("failed", "insert copied rows", 1062))
        self.assertEqual(error["source_column_by_target"]["code"], "code")
        self.assertEqual(error["adaptive_columns"], {"code": {
            "source_column": "code", "source_type": "varchar(10)",
            "source_charset": "utf8mb4", "source_nullable": True,
            "carlos_type": "varchar(20)", "carlos_nullable": True,
            "carlos_primitive": False, "origin": "update-2018-01-08.sql"}})
        for value in ("PRIVATE-77", "private-alpha", "private-beta"):
            self.assertNotIn(value, text)

    def test_should_leave_an_adaptive_column_of_another_type_to_the_archive(self):
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN code VARCHAR(20)".format(self.dst))
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN code DATE".format(self.src))
        self.entry["adaptive"] = {"code": {"origin": "", "type": "varchar(20)",
                                           "nullable": True}}
        source = o19etl.introspect_columns(self.plain, self.src)["sample"]
        self.assertEqual(o19etl.unknown_columns(self.entry, source), ["code"])
        entry, _notes = o19etl.effective_entry("sample", self.entry, source)
        self.assertEqual(entry["cols"], ["id", "name"])
        self.assertNotIn(o19debug.ADAPTIVE_ENTRY_KEY, entry)

    def test_should_leave_a_wider_adaptive_column_to_the_archive(self):
        # a VARCHAR(40) could carry a value CARLOS's VARCHAR(20) cannot hold;
        # copied, it would meet the width check's refusal, which no --accept
        # clears, so it keeps the archive path it had before the rule
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN code VARCHAR(20)".format(self.dst))
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN code VARCHAR(40)".format(self.src))
        self.entry["adaptive"] = {"code": {"origin": "", "type": "varchar(20)",
                                           "nullable": True}}
        source = o19etl.introspect_columns(self.plain, self.src)["sample"]
        self.assertEqual(o19etl.unknown_columns(self.entry, source), ["code"])
        self.assertEqual(o19etl.adaptive_report_lines("sample", self.entry, source), [
            "sample.code: not to be filled from the dump's code (a varchar(40) can hold "
            "values CARLOS's varchar(20) cannot); to be archived as an unknown column "
            "instead"])

    def test_should_leave_an_enum_with_other_members_to_the_archive(self):
        # 'Not Set' is not 'NotSet': copied, the value CARLOS's list lacks
        # would become its empty error value under the non-strict copy, a
        # change no width check sees, so the column keeps the archive path
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN kind "
                   "ENUM('NotSet','Yes')".format(self.dst))
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN kind ENUM('Not Set','Yes') "
                   "CHARACTER SET latin1".format(self.src))
        carlos = o19etl.introspect_columns(self.plain, self.dst)["sample"]["kind"]
        self.entry["adaptive"] = {"kind": {"origin": "", "type": carlos["column_type"],
                                           "nullable": True}}
        source = o19etl.introspect_columns(self.plain, self.src)["sample"]
        self.assertEqual(o19etl.unknown_columns(self.entry, source), ["kind"])
        entry, _notes = o19etl.effective_entry("sample", self.entry, source)
        self.assertEqual(entry["cols"], ["id", "name"])
        self.assertNotIn(o19debug.ADAPTIVE_ENTRY_KEY, entry)
        # by kind and member count: a member can be a value, and the
        # report reaches the console and report.txt
        self.assertEqual(o19etl.adaptive_report_lines("sample", self.entry, source), [
            "sample.kind: not to be filled from the dump's kind (an enum (2 members) "
            "is copied only into one that lists the same members in the same order, "
            "each spelled the same, and CARLOS's enum (2 members) does not); "
            "to be archived as an unknown column instead"])

    def test_should_refuse_a_target_that_would_store_a_value_otherwise(self):
        # the rule decides from the manifest; P4 puts THIS target's own
        # declaration, as the server reports it, to the same tests
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN code VARCHAR(20) NOT NULL "
                   "DEFAULT '', ADD COLUMN fine VARCHAR(40), ADD COLUMN note "
                   "VARCHAR(40) CHARACTER SET latin1, ADD COLUMN tag VARCHAR(10), "
                   "ADD COLUMN wide VARCHAR(80)".format(self.dst))
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN code VARCHAR(20), ADD COLUMN "
                   "fine VARCHAR(40), ADD COLUMN note VARCHAR(40), ADD COLUMN tag "
                   "VARCHAR(20), ADD COLUMN wide VARCHAR(40)".format(self.src))
        self.entry["adaptive"] = dict(
            (c, {"origin": "", "type": t, "nullable": True})
            for c, t in (("code", "varchar(20)"), ("fine", "varchar(40)"),
                         ("note", "varchar(40)"), ("tag", "varchar(20)"),
                         ("wide", "varchar(40)")))
        source = o19etl.introspect_columns(self.plain, self.src)["sample"]
        target = o19etl.introspect_columns(self.plain, self.dst)["sample"]
        entry, _notes = o19etl.effective_entry("sample", self.entry, source)
        self.assertEqual(entry["cols"], ["id", "name", "code", "fine", "note", "tag", "wide"])
        where = (". Import into a CARLOS database at the schema the installed "
                 "manifest describes")
        self.assertEqual(o19etl.adaptive_target_refusals("sample", entry, target), [
            "sample.code: the adaptive rule planned to fill it from the dump's code as "
            "the manifest declares it, varchar(20) NULL, but this target declares it "
            "varchar(20) NOT NULL: a nullable varchar(20) can hold NULL, and CARLOS's "
            "varchar(20) NOT NULL cannot" + where,
            "sample.note: the adaptive rule planned to fill it from the dump's note as "
            "the manifest declares it, varchar(40) NULL, but this target declares it "
            "varchar(40) CHARACTER SET latin1 NULL: the adaptive rule copies text only "
            "into utf8mb4, as CARLOS declares it, which stores any character as it "
            "was, and this target stores it in latin1" + where,
            "sample.tag: the adaptive rule planned to fill it from the dump's tag as "
            "the manifest declares it, varchar(20) NULL, but this target declares it "
            "varchar(10) NULL: a varchar(20) can hold values CARLOS's varchar(10) "
            "cannot" + where])
        # a wider column takes every value as it was: reported, not refused
        self.assertEqual(o19etl.adaptive_drift_lines("sample", entry, target), [
            "sample.wide: this target declares it varchar(80) NULL, not the "
            "manifest's varchar(40) NULL, which the adaptive rule decided from; "
            "every value still arrives unchanged, and the copy writes it as this "
            "target declares it"])

    def test_should_refuse_a_generated_target_before_the_copy_writes(self):
        # `made` is declared as the manifest declares it, but this target
        # computes it: the copy cannot write the dump's value, and the
        # server's warning 1906 would abort P4 only after earlier writes
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN made VARCHAR(40) AS "
                   "(CONCAT(name, '!')) VIRTUAL, ADD COLUMN kept VARCHAR(40)"
                   .format(self.dst))
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN made VARCHAR(40), "
                   "ADD COLUMN kept VARCHAR(40)".format(self.src))
        self.seed("(1,'first','dump value','kept value')")
        self.entry["adaptive"] = {c: {"origin": "", "type": "varchar(40)",
                                      "nullable": True} for c in ("made", "kept")}
        source = o19etl.introspect_columns(self.plain, self.src)["sample"]
        self.columns = o19etl.introspect_columns(self.plain, self.dst)["sample"]
        self.assertEqual([c for c in ("id", "name", "made", "kept")
                          if self.columns[c]["generated"]], ["made"])
        self.assertFalse(source["made"]["generated"])
        self.run.src_info = {"sample": source}
        self.entry, _notes = o19etl.effective_entry("sample", self.entry, source)
        self.assertEqual(self.entry["cols"], ["id", "name", "kept", "made"])
        self.assertEqual(o19etl.adaptive_target_refusals("sample", self.entry, self.columns), [
            "sample.made: the adaptive rule planned to fill it from the dump's made as "
            "the manifest declares it, varchar(40) NULL, but this target declares it "
            "varchar(40) NULL: this target computes it (a generated column), so no "
            "copy can write the dump's value, and the server would keep its own. "
            "Import into a CARLOS database at the schema the installed manifest "
            "describes"])
        self.assertEqual(o19etl.adaptive_drift_lines("sample", self.entry, self.columns), [])

        # what the refusal spares the operator: the server's own answer
        with self.assertRaises(o19etl.QueryError) as raised:
            self.copy()
        self.assertIn("1906", str(raised.exception))

    def test_should_fill_an_enum_whose_members_are_spelled_the_same(self):
        # the same members, here in latin1 into utf8mb4: every value arrives
        # as it was and the width check has nothing to refuse
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN kind "
                   "ENUM('Not Set','Yes')".format(self.dst))
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN kind ENUM('Not Set', 'Yes') "
                   "CHARACTER SET latin1".format(self.src))
        self.seed("(1,'first','Not Set'),(2,'second','Yes'),(3,'third',NULL)")
        self.columns = o19etl.introspect_columns(self.plain, self.dst)["sample"]
        self.entry["adaptive"] = {"kind": {"origin": "",
                                           "type": self.columns["kind"]["column_type"],
                                           "nullable": self.columns["kind"]["nullable"]}}
        source = o19etl.introspect_columns(self.plain, self.src)["sample"]
        self.run.src_info = {"sample": source}
        self.assertEqual(o19etl.unknown_columns(self.entry, source), [])
        self.entry, notes = o19etl.effective_entry("sample", self.entry, source)
        self.assertEqual(self.entry["cols"], ["id", "name", "kind"])
        self.assertEqual(notes, [])
        self.assertEqual(o19etl.width_problems(self.run.query, "sample", self.entry, self.src,
                                               self.columns, source), [])

        self.copy()

        self.assertEqual(self.plain("SELECT id, IFNULL(kind, ''), kind IS NULL FROM "
                                    "`{0}`.sample ORDER BY id".format(self.dst)),
                         [["1", "Not Set", "0"], ["2", "Yes", "0"], ["3", "", "1"]])
        self.assertTrue(self.state["done"])

    def test_should_leave_a_zerofill_column_too_wide_for_a_signed_int_to_the_archive(self):
        # the server spells it `int(11) unsigned zerofill`: its top half
        # has no place in CARLOS's signed int(11)
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN code INT(11)".format(self.dst))
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN code INT(11) ZEROFILL".format(self.src))
        self.entry["adaptive"] = {"code": {"origin": "", "type": "int(11)", "nullable": True}}
        source = o19etl.introspect_columns(self.plain, self.src)["sample"]
        self.assertEqual(o19etl.unknown_columns(self.entry, source), ["code"])
        self.assertEqual(o19etl.adaptive_report_lines("sample", self.entry, source), [
            "sample.code: not to be filled from the dump's code (an int(11) unsigned "
            "zerofill can hold values CARLOS's int(11) cannot); to be archived as an "
            "unknown column instead"])
        # into a bigint every value fits, ZEROFILL or not
        self.entry["adaptive"] = {"code": {"origin": "", "type": "bigint(20)",
                                           "nullable": True}}
        self.assertEqual(o19etl.unknown_columns(self.entry, source), [])

    def test_should_leave_a_nullable_column_carlos_requires_to_the_archive(self):
        # the server's own declarations: a NULL in the dump's column would
        # become '' in CARLOS's NOT NULL one, so the rule refuses the copy
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN code VARCHAR(20) NOT NULL "
                   "DEFAULT ''".format(self.dst))
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN code VARCHAR(10)".format(self.src))
        carlos = o19etl.introspect_columns(self.plain, self.dst)["sample"]["code"]
        self.entry["adaptive"] = {"code": {"origin": "", "type": carlos["column_type"],
                                           "nullable": carlos["nullable"]}}
        source = o19etl.introspect_columns(self.plain, self.src)["sample"]
        self.assertIs(source["code"]["nullable"], True)
        self.assertEqual(o19etl.unknown_columns(self.entry, source), ["code"])
        self.assertEqual(o19etl.adaptive_report_lines("sample", self.entry, source), [
            "sample.code: not to be filled from the dump's code (a nullable "
            "varchar(10) can hold NULL, and CARLOS's varchar(20) NOT NULL cannot); "
            "to be archived as an unknown column instead"])
        entry, _notes = o19etl.effective_entry("sample", self.entry, source)
        self.assertEqual(entry["cols"], ["id", "name"])

    def test_should_fill_a_required_column_from_a_required_one(self):
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN code VARCHAR(20) NOT NULL "
                   "DEFAULT ''".format(self.dst))
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN code VARCHAR(10) NOT NULL "
                   "DEFAULT 'x'".format(self.src))
        self.seed("(1,'first','A1'),(2,'second','')")
        self.columns = o19etl.introspect_columns(self.plain, self.dst)["sample"]
        self.entry["adaptive"] = {"code": {"origin": "",
                                           "type": self.columns["code"]["column_type"],
                                           "nullable": False}}
        source = o19etl.introspect_columns(self.plain, self.src)["sample"]
        self.run.src_info = {"sample": source}
        self.assertEqual(o19etl.unknown_columns(self.entry, source), [])
        self.entry, _notes = o19etl.effective_entry("sample", self.entry, source)
        self.assertEqual(o19etl.adaptive_drift_lines("sample", self.entry, self.columns), [])

        self.copy()

        self.assertEqual(self.plain("SELECT id, code FROM `{0}`.sample ORDER BY id"
                                    .format(self.dst)), [["1", "A1"], ["2", ""]])

    def test_should_leave_a_date_whose_zero_would_become_null_to_the_archive(self):
        # a NOT NULL source DATE still holds 0000-00-00, which the copy
        # stores as NULL in CARLOS's nullable DATE
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN seen DATE".format(self.dst))
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN seen DATE NOT NULL".format(self.src))
        self.entry["adaptive"] = {"seen": {"origin": "", "type": "date", "nullable": True}}
        source = o19etl.introspect_columns(self.plain, self.src)["sample"]
        self.assertIs(source["seen"]["nullable"], False)
        self.assertEqual(o19etl.unknown_columns(self.entry, source), ["seen"])
        self.assertEqual(o19etl.adaptive_report_lines("sample", self.entry, source), [
            "sample.seen: not to be filled from the dump's seen (a date can hold a zero "
            "date, which the copy stores as NULL in CARLOS's nullable date); to be "
            "archived as an unknown column instead"])

    def test_should_keep_a_zero_date_in_a_date_carlos_requires(self):
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN seen DATE NOT NULL "
                   "DEFAULT '1970-01-01'".format(self.dst))
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN seen DATE NOT NULL".format(self.src))
        self.plain("SET SESSION sql_mode = ''; INSERT INTO `{0}`.sample (id, name, seen) "
                   "VALUES (1,'first','0000-00-00'),(2,'second','2019-03-01')".format(self.src))
        self.columns = o19etl.introspect_columns(self.plain, self.dst)["sample"]
        self.entry["adaptive"] = {"seen": {"origin": "", "type": "date", "nullable": False}}
        source = o19etl.introspect_columns(self.plain, self.src)["sample"]
        self.run.src_info = {"sample": source}
        self.assertEqual(o19etl.unknown_columns(self.entry, source), [])
        self.entry, _notes = o19etl.effective_entry("sample", self.entry, source)

        self.copy()

        self.assertEqual(self.plain("SELECT id, CAST(seen AS CHAR), seen IS NULL FROM "
                                    "`{0}`.sample ORDER BY id".format(self.dst)),
                         [["1", "0000-00-00", "0"], ["2", "2019-03-01", "0"]])

    def assert_zero_auto_increment_key_is_preserved(self, chunked):
        self.plain("ALTER TABLE `{0}`.sample MODIFY id INT NOT NULL AUTO_INCREMENT".format(self.dst))
        self.seed("(0,'zero'),(7,'seven')")
        if chunked:
            self.entry["chunk_by"] = "id"
        self.columns = o19etl.introspect_columns(self.plain, self.dst)["sample"]

        self.copy()

        self.assertEqual(self.plain("SELECT id,name FROM `{0}`.sample ORDER BY id".format(self.dst)),
                         [["0", "zero"], ["7", "seven"]])
        self.assertTrue(self.state["done"])
        if chunked:
            self.assertEqual(self.state["done_through"], 7)
        # NULL remains the request for a fresh identity; only explicit zero
        # must survive id-intact copying.
        self.run.query("INSERT INTO `{0}`.sample(id,name) VALUES(NULL,'generated')".format(self.dst))
        self.assertEqual(self.plain("SELECT id FROM `{0}`.sample WHERE name='generated'".format(self.dst)),
                         [["8"]])

    def test_should_copy_zero_auto_increment_key_without_renumbering(self):
        self.assert_zero_auto_increment_key_is_preserved(False)

    def test_should_checkpoint_zero_auto_increment_key_in_a_range_copy(self):
        self.assert_zero_auto_increment_key_is_preserved(True)

    def test_should_refuse_silent_float_narrowing_before_checkpoint(self):
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN dose DOUBLE".format(self.src))
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN dose FLOAT".format(self.dst))
        self.plain("INSERT INTO `{0}`.sample VALUES (1,'first',0.1)".format(self.src))
        self.entry["cols"].append("dose")
        self.columns = o19etl.introspect_columns(self.plain, self.dst)["sample"]
        with self.assertRaisesRegex(o19etl.QueryError, "no completion checkpoint"):
            self.copy()
        self.assertFalse(self.state.get("done"))

    def test_should_pair_text_keys_using_target_collation(self):
        for schema, collation in ((self.src, "utf8mb4_unicode_ci"), (self.dst, "utf8mb4_general_ci")):
            self.plain("ALTER TABLE `{0}`.sample MODIFY id VARCHAR(20) CHARACTER SET utf8mb4 COLLATE {1} NOT NULL".format(schema, collation))
        self.seed("('key','first')")
        self.columns = o19etl.introspect_columns(self.plain, self.dst)["sample"]
        self.copy()
        self.assertTrue(self.state["done"])

    def make_keyless(self):
        self.plain("ALTER TABLE `{0}`.sample DROP PRIMARY KEY".format(self.src))
        self.plain("ALTER TABLE `{0}`.sample DROP PRIMARY KEY, DROP INDEX uq_name".format(self.dst))

    def test_should_verify_keyless_duplicate_rows_and_trailing_spaces(self):
        self.make_keyless()
        self.seed("(1,'note '),(1,'note ')")
        self.copy()
        self.assertTrue(self.state["done"])
        self.plain("UPDATE `{0}`.sample SET name='note'".format(self.dst))
        failures = o19etl.copy_multiset_parity(self.plain, "sample", self.entry, self.src, self.dst, self.columns)
        self.assertTrue(any("CONTENT differs" in line for line in failures))

    def test_should_verify_keyless_decimal_values_across_scale_widening(self):
        self.make_keyless()
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN dose DECIMAL(8,2)".format(self.src))
        self.plain("ALTER TABLE `{0}`.sample ADD COLUMN dose DECIMAL(10,4)".format(self.dst))
        self.plain("INSERT INTO `{0}`.sample VALUES (1,'first',1.40)".format(self.src))
        self.entry["cols"].append("dose")
        self.columns = o19etl.introspect_columns(self.plain, self.dst)["sample"]
        self.copy()
        self.assertTrue(self.state["done"])

    def test_should_preserve_populated_keyless_targets_across_repeated_refusals(self):
        for chunked in (False, True):
            with self.subTest(chunked=chunked):
                # Reuse the same schema while exercising each branch; neither
                # refusal may record the marker that permits a retry's delete.
                if not chunked:
                    self.make_keyless()
                    self.seed("(1,'source')")
                    self.plain("INSERT INTO `{0}`.sample VALUES(99,'existing')".format(self.dst))
                else:
                    self.entry["chunk_by"] = "id"
                for _ in range(2):
                    with self.assertRaisesRegex(o19etl.QueryError, "without a declared replacement policy"):
                        self.copy()
                    self.assertFalse(self.state.get("started", False))
                    self.assertFalse(self.state.get("done", False))
                    self.assertEqual(self.plain("SELECT * FROM `{0}`.sample".format(self.dst)), [["99", "existing"]])

    def test_should_allow_declared_keyless_seed_replacement(self):
        self.make_keyless()
        self.seed("(1,'source')")
        self.plain("INSERT INTO `{0}`.sample VALUES(99,'existing')".format(self.dst))
        self.entry["replace_seed"] = True
        self.copy()
        self.assertTrue(self.state["done"])
        self.assertEqual(self.plain("SELECT * FROM `{0}`.sample".format(self.dst)), [["1", "source"]])

    def temporal_columns(self, source_type, target_type, value):
        for schema, ctype in ((self.src, source_type), (self.dst, target_type)):
            self.plain("ALTER TABLE `{0}`.sample ADD COLUMN occurred {1} NULL".format(schema, ctype))
        self.seed("(1,'first','{0}')".format(value))
        self.entry["cols"].append("occurred")
        self.columns = o19etl.introspect_columns(self.plain, self.dst)["sample"]
        return o19etl.temporal_capacity_precheck_sql(
            "sample", self.entry, self.src, self.columns)[0][1]

    def test_should_refuse_fractional_datetime_loss_before_a_keyed_copy(self):
        check = self.temporal_columns("DATETIME(6)", "DATETIME", "2026-10-05 09:36:01.123456")
        self.assertEqual(self.plain(check), [["1"]])
        self.assertEqual(self.target_count(), 0)
        with self.assertRaisesRegex(o19etl.QueryError, "no completion checkpoint"):
            self.copy()
        self.assertFalse(self.state.get("done", False))

    def test_should_not_certify_fractional_timestamp_loss_in_keyless_providerstudy(self):
        # This is a managed keyless table, not an artificial keyless copy.
        entry = dict(o19etl.o19map_schema.TABLES["providerstudy"])
        for schema, ctype in ((self.src, "TIMESTAMP(6)"), (self.dst, "TIMESTAMP")):
            self.plain("CREATE TABLE `{0}`.providerstudy(study_no INT, provider_no VARCHAR(6), "
                       "creator VARCHAR(6), timestamp {1} NULL)".format(schema, ctype))
        self.plain("INSERT INTO `{0}`.providerstudy VALUES(1,'1','2','2026-10-05 09:36:01.123456')".format(self.src))
        columns = o19etl.introspect_columns(self.plain, self.dst)["providerstudy"]
        check = o19etl.temporal_capacity_precheck_sql("providerstudy", entry, self.src, columns)[0][1]
        self.assertEqual(self.plain(check), [["1"]])
        self.assertEqual(self.plain("SELECT COUNT(*) FROM `{0}`.providerstudy".format(self.dst)), [["0"]])
        with self.assertRaisesRegex(o19etl.QueryError, "target temporal type"):
            o19etl.etl_copy_table(self.run, "providerstudy", entry, self.state, columns, set())
        self.assertFalse(self.state.get("done", False))
        self.assertTrue(o19etl.copy_multiset_parity(self.plain, "providerstudy", entry,
                                                   self.src, self.dst, columns))

    def test_should_preserve_keyless_fractional_seconds_at_matching_precision(self):
        self.make_keyless()
        check = self.temporal_columns("TIMESTAMP(6)", "TIMESTAMP(6)", "2026-10-05 09:36:01.123456")
        self.assertEqual(self.plain(check), [["0"]])
        self.copy()
        self.assertTrue(self.state["done"])
        self.assertEqual(o19etl.copy_multiset_parity(self.plain, "sample", self.entry,
                                                    self.src, self.dst, self.columns), [])

    def test_should_detect_time_removed_by_a_date_conversion(self):
        check = self.temporal_columns("DATETIME(6)", "DATE", "2026-10-05 09:36:01.123456")
        self.assertEqual(self.plain(check), [["1"]])
        self.plain("UPDATE `{0}`.sample SET occurred='2026-10-05 00:00:00'".format(self.src))
        self.assertEqual(self.plain(check), [["0"]])
        self.copy()
        self.assertTrue(self.state["done"])

    def test_should_detect_fractional_time_loss_without_limiting_hours_to_a_clock(self):
        check = self.temporal_columns("TIME(6)", "TIME", "-123:36:01.123456")
        self.assertEqual(self.plain(check), [["1"]])
        self.plain("UPDATE `{0}`.sample SET occurred='-123:36:01'".format(self.src))
        self.assertEqual(self.plain(check), [["0"]])
        self.copy()
        self.assertTrue(self.state["done"])

    def test_should_use_the_running_servers_timestamp_range(self):
        check = self.temporal_columns("DATETIME(6)", "TIMESTAMP(6)", "2107-01-01 00:00:00")
        self.assertEqual(self.plain(check), [["1"]])
        # MariaDB 11.5 extended TIMESTAMP beyond 2038; older supported servers
        # must retain their own bound rather than adopting the newer one.
        self.plain("UPDATE `{0}`.sample SET occurred='2040-01-01 00:00:00'".format(self.src))
        supported = self.plain("SELECT UNIX_TIMESTAMP('2040-01-01 00:00:00') IS NOT NULL")[0][0] == "1"
        self.assertEqual(self.plain(check), [["0" if supported else "1"]])
        self.plain("UPDATE `{0}`.sample SET occurred='0000-00-00 00:00:00'".format(self.src))
        self.assertEqual(self.plain(check), [["0"]])

    def test_should_refuse_the_exact_epoch_before_timestamp_copy(self):
        check = self.temporal_columns("DATETIME(6)", "TIMESTAMP(6)", "1970-01-01 00:00:00")
        query = self.run.query  # UTC with ETL warning checks enabled
        self.assertEqual(query(check), [["1"]])
        self.assertEqual(self.target_count(), 0)

        # An epoch wall time still fits a DATETIME, and even one microsecond
        # after the epoch is representable in a TIMESTAMP(6).
        wall = dict(self.columns, occurred={"type": "datetime", "column_type": "datetime(6)",
                                           "nullable": True})
        wall_check = o19etl.temporal_capacity_precheck_sql("sample", self.entry, self.src, wall)
        self.assertEqual(query(wall_check[0][1]), [["0"]])
        query(f"UPDATE `{self.src}`.sample SET occurred='1969-12-31 23:59:59.999999'")
        self.assertEqual(query(check), [["1"]])
        query(f"UPDATE `{self.src}`.sample SET occurred='1970-01-01 00:00:00.000001'")
        query(f"INSERT INTO `{self.src}`.sample VALUES (2,'absent',NULL),"
              "(3,'zero','0000-00-00 00:00:00')")
        self.assertEqual(query(check), [["0"]])
        query(o19etl.copy_statement("sample", self.entry, self.src, self.dst, self.columns))
        self.assertEqual(query(f"SELECT id,occurred FROM `{self.dst}`.sample ORDER BY id"),
                         [["1", "1970-01-01 00:00:00.000001"], ["2", "NULL"], ["3", "NULL"]])

    def test_should_preserve_a_completed_window_when_the_next_window_collides(self):
        self.entry["chunk_by"] = "id"
        last = o19etl.CHUNK_ROWS + 2
        self.seed("(1,'first'),(2,'second'),({0},'same'),({1},'same')".format(last - 1, last))
        with self.assertRaises(o19etl.QueryError):
            self.copy()
        persisted = o19etl.load_progress(self.ledger.name)["tables"]["sample"]
        self.assertEqual(persisted["done_through"], o19etl.CHUNK_ROWS)
        self.assertFalse(persisted.get("done", False))
        self.assertEqual(self.target_count(), 2)
        self.plain("UPDATE `{0}`.sample SET name='different' WHERE id={1}".format(self.src, last))
        self.copy()
        self.assertEqual(self.target_count(), 4)
        self.assertTrue(self.state["done"])

    def test_should_preserve_existing_target_rows_when_a_copy_collides(self):
        self.seed("(1,'same')")
        self.plain("INSERT INTO `{0}`.sample VALUES (9,'same')".format(self.dst))
        with self.assertRaises(o19etl.QueryError):
            self.copy()
        self.assertEqual(self.plain("SELECT id FROM `{0}`.sample".format(self.dst)), [["9"]])
        self.assertFalse(self.state.get("done", False))


@unittest.skipUnless(os.environ.get("CARLOS_TEST_MARIADB_SOCKET") and shutil.which("mariadb"),
                     "set CARLOS_TEST_MARIADB_SOCKET to run live OAuth migration checks")
class TestOAuthGrantMariaDB(unittest.TestCase):
    def setUp(self):
        self.base = ["mariadb", "--no-defaults", "--protocol=socket", "--user=root",
                     "--socket=" + os.environ["CARLOS_TEST_MARIADB_SOCKET"]]
        name = "carlos_oauth_test_" + uuid.uuid4().hex
        self.src, self.dst = name + "_src", name + "_dst"
        for schema in (self.src, self.dst):
            self.plain("CREATE DATABASE `{0}`".format(schema))
            self.addCleanup(self.plain, "DROP DATABASE `{0}`".format(schema))
            self.plain("CREATE TABLE `{0}`.ServiceClient (id INT PRIMARY KEY, name VARCHAR(255), "
                       "clientKey VARCHAR(255), clientSecret VARCHAR(255), uri VARCHAR(255), "
                       "dateCreated TIMESTAMP NULL, lifetime INT NULL)".format(schema))
            self.plain("CREATE TABLE `{0}`.ServiceAccessToken (id INT PRIMARY KEY, clientId INT, "
                       "tokenId VARCHAR(255), tokenSecret VARCHAR(255), issued INT, lifetime INT, "
                       "providerNo VARCHAR(25), scopes VARCHAR(255), dateCreated TIMESTAMP NULL)".format(schema))
        self.ledger = tempfile.TemporaryDirectory(prefix="oauth-import-test-")
        self.addCleanup(self.ledger.cleanup)
        self.run = SimpleNamespace(query=o19import.make_etl_query(self.base, statement_timeout=10),
            plain=self.plain, src=self.src, dst=self.dst, arch=self.dst,
            state_dir=self.ledger.name, progress={"tables": {}}, counts={"copy": 0},
            seed_group=set(), admin_user="unused", admin_pn=None)
        self.plain("INSERT INTO `{0}`.ServiceClient VALUES "
                   "(7,'fixture','fixture-o19-consumer','fixture-o19-consumer-secret',"
                   "'https://integration.example/callback','2019-02-12 19:33:20',-1)".format(self.src))
        self.plain("INSERT INTO `{0}`.ServiceAccessToken VALUES "
                   "(1,7,'fixture-o19-token','fixture-o19-token-secret',1550000000,-1,'999998','demographics.read',NULL),"
                   "(2,7,'fixture-finite','fixture-finite-secret',1550000000,86400,'999998','demographics.read',NULL),"
                   "(3,7,'fixture-expired','fixture-expired-secret',1,1,'999998','',NULL)".format(self.src))

    def plain(self, sql):
        cp = subprocess.run(self.base + ["--batch", "--skip-column-names"], input=sql,
                            text=True, capture_output=True, check=True, timeout=20)
        return o19import.batch_rows(cp.stdout)

    def copy(self, table):
        from carlos_ctl import o19map_schema
        entry = o19map_schema.TABLES[table]
        self.assertEqual(entry["class"], "copy")
        source = o19etl.introspect_columns(self.plain, self.src)[table]
        entry, _ = o19etl.effective_entry(table, entry, source)
        target = o19etl.introspect_columns(self.plain, self.dst)[table]
        state = self.run.progress["tables"].setdefault(table, {})
        o19etl.etl_copy_table(self.run, table, entry, state, target, set())

    def test_should_preserve_credentials_ownership_scopes_and_original_expiry(self):
        self.copy("ServiceClient")
        self.copy("ServiceAccessToken")
        fields = "id,clientId,HEX(tokenId),HEX(tokenSecret),issued,lifetime,providerNo,HEX(scopes)"
        self.assertEqual(self.plain("SELECT {0} FROM `{1}`.ServiceAccessToken ORDER BY id".format(fields,self.src)),
                         self.plain("SELECT {0} FROM `{1}`.ServiceAccessToken ORDER BY id".format(fields,self.dst)))
        self.assertEqual(self.plain("SELECT HEX(clientKey),HEX(clientSecret),lifetime FROM `{0}`.ServiceClient".format(self.src)),
                         self.plain("SELECT HEX(clientKey),HEX(clientSecret),lifetime FROM `{0}`.ServiceClient".format(self.dst)))
        self.copy("ServiceAccessToken")
        self.assertEqual(self.plain("SELECT COUNT(*) FROM `{0}`.ServiceAccessToken".format(self.dst)), [["3"]])

    def test_should_resume_an_unconfirmed_token_copy_without_duplicate_grants(self):
        self.copy("ServiceClient")
        self.copy("ServiceAccessToken")
        self.run.progress["tables"]["ServiceAccessToken"].pop("done")
        # An interrupted destination must be repaired, not merely left alone.
        self.plain("DELETE FROM `{0}`.ServiceAccessToken WHERE id=2".format(self.dst))
        self.plain("UPDATE `{0}`.ServiceAccessToken SET tokenSecret='damaged',issued=1 WHERE id=1".format(self.dst))
        self.copy("ServiceAccessToken")
        self.assertEqual(self.plain("SELECT COUNT(*) FROM `{0}`.ServiceAccessToken".format(self.dst)), [["3"]])
        self.assertEqual(self.plain("SELECT issued,lifetime FROM `{0}`.ServiceAccessToken WHERE id=1".format(self.dst)),
                         [["1550000000", "-1"]])
        fields = "id,clientId,HEX(tokenId),HEX(tokenSecret),issued,lifetime,providerNo,HEX(scopes)"
        self.assertEqual(self.plain("SELECT {0} FROM `{1}`.ServiceAccessToken ORDER BY id".format(fields,self.src)),
                         self.plain("SELECT {0} FROM `{1}`.ServiceAccessToken ORDER BY id".format(fields,self.dst)))

    def test_should_use_minus_one_only_when_the_old_source_column_is_absent(self):
        self.plain("ALTER TABLE `{0}`.ServiceClient DROP COLUMN lifetime".format(self.src))
        self.copy("ServiceClient")
        self.assertEqual(self.plain("SELECT lifetime FROM `{0}`.ServiceClient".format(self.dst)), [["-1"]])

    def test_should_preserve_a_present_null_setting_instead_of_inventing_a_default(self):
        self.plain("UPDATE `{0}`.ServiceClient SET lifetime=NULL".format(self.src))
        self.copy("ServiceClient")
        self.assertEqual(self.plain("SELECT lifetime IS NULL FROM `{0}`.ServiceClient".format(self.dst)), [["1"]])

    def test_should_detect_target_collation_ambiguity_without_disclosing_credentials(self):
        from carlos_ctl import o19_preflight as pf
        checks = []
        # The subquery runs in the staged database, just as standalone preflight does.
        def staged_count(table, where=None):
            return int(self.plain("USE `{0}`; SELECT COUNT(*) FROM `{1}` WHERE {2}".format(self.src,table,where or "1=1"))[0][0])
        self.plain("INSERT INTO `{0}`.ServiceAccessToken SELECT 4,clientId,UPPER(tokenId),tokenSecret,issued,lifetime,providerNo,scopes,dateCreated "
                   "FROM `{0}`.ServiceAccessToken WHERE id=1".format(self.src))
        pf.check_oauth_grants(SimpleNamespace(tables={"ServiceClient":"ServiceClient", "ServiceAccessToken":"ServiceAccessToken"},
                                             count_live=staged_count, findings=checks))
        self.assertTrue(any(f["id"] == "oauth-ambiguous-ServiceAccessToken" for f in checks))
        self.assertNotIn("fixture-o19-token", str(checks))

    def test_should_block_an_orphaned_grant_before_a_migration_admin_reuses_its_provider_number(self):
        from carlos_ctl import o19_preflight as pf
        for schema in (self.src, self.dst):
            self.plain("CREATE TABLE `{0}`.provider (provider_no VARCHAR(25) PRIMARY KEY)".format(schema))
        self.plain("INSERT INTO `{0}`.provider VALUES ('42')".format(self.src))
        next_admin = self.plain("SELECT MAX(CAST(provider_no AS SIGNED))+1 FROM `{0}`.provider".format(self.src))[0][0]
        self.assertEqual(next_admin, "43")
        self.plain("INSERT INTO `{0}`.provider VALUES ('43')".format(self.dst))
        self.plain("UPDATE `{0}`.ServiceAccessToken SET providerNo='43'".format(self.src))
        checks = []
        def staged_count(table, where=None):
            return int(self.plain("USE `{0}`; SELECT COUNT(*) FROM `{1}` WHERE {2}".format(self.src,table,where or "1=1"))[0][0])
        pf.check_oauth_grants(SimpleNamespace(
            tables={"ServiceClient":"ServiceClient", "ServiceAccessToken":"ServiceAccessToken", "provider":"provider"},
            count_live=staged_count, findings=checks))
        orphan = next(f for f in checks if f["id"] == "oauth-orphan-provider")
        self.assertEqual(orphan["severity"], pf.BLOCKER)
        self.assertNotIn("accept", orphan)
        self.assertEqual(orphan["data"], {"rows": 3})
        self.assertNotIn("fixture-o19-token", str(checks))

    def test_should_report_null_issuance_and_lifetime_without_rewriting_credentials(self):
        from carlos_ctl import o19_preflight as pf
        self.plain("UPDATE `{0}`.ServiceAccessToken SET issued=NULL WHERE id=1".format(self.src))
        self.plain("UPDATE `{0}`.ServiceAccessToken SET lifetime=NULL WHERE id=2".format(self.src))
        checks = []
        def staged_count(table, where=None):
            return int(self.plain("USE `{0}`; SELECT COUNT(*) FROM `{1}` WHERE {2}".format(self.src,table,where or "1=1"))[0][0])
        pf.check_oauth_grants(SimpleNamespace(
            tables={"ServiceClient":"ServiceClient", "ServiceAccessToken":"ServiceAccessToken"},
            count_live=staged_count, findings=checks))
        malformed = next(f for f in checks if f["id"] == "oauth-invalid-token-metadata")
        self.assertEqual(malformed["severity"], pf.ADVISORY)
        self.assertEqual(malformed["data"], {"rows": 2})
        self.assertNotIn("fixture-o19-token", str(checks))

# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""The import's verification, told what the phone conversion step did.

The conversion (carlos's PhoneNumberConversionCli, route `import`) rewrites
contact values in the target after the copy, archives each original in
`phone_number_original` and adds `demographicExt` rows. P7's three checks
(row count, copied values, merged values) must accept exactly those changes
and nothing else. These tests build a staging and a target schema on a live
MariaDB, play the step by SQL as the contract describes it, and run the
real checks.

Set CARLOS_TEST_MARIADB_SOCKET to a disposable MariaDB server accepting
root socket connections; each test creates and drops its own uniquely named
schemas. Without it the live class is skipped. The wiring tests (which phase
is told what) need no server.
"""

import os
import shutil
import tempfile
import unittest
import uuid
from unittest import mock

from carlos_ctl import o19etl, o19import, phones

SECTION = {
    "version": 1,
    "archive_table": "phone_number_original",
    "contact_columns": {"demographic": ["phone", "phone2"], "pharmacyInfo": ["fax"]},
    "contact_keys": {"demographicExt": ["demo_cell", "hPhoneExt", "wPhoneExt"],
                     "property": ["rxPhone", "faxnumber"]},
    "whole_columns": {"provider": ["comments"]},
    "notes_columns": {"pharmacyInfo": ["notes"]},
    "notes_keys": {"demographicExt": ["phoneComment"]},
    "added_row_keys": {"demographicExt": ["phone_preference", "phoneComment"]},
}
ARCH = "phone_number_original"
RUN_ID = 7
OLD_RUN_ID = 3

#: the archive table as the contract gives it (Task B7 creates it in CARLOS)
ARCHIVE_DDL = (
    "CREATE TABLE {0}.phone_number_original ("
    "id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY, run_id BIGINT NULL, "
    "route VARCHAR(20) NOT NULL, kind VARCHAR(16) NOT NULL, "
    "table_name VARCHAR(64) NOT NULL, field_name VARCHAR(64) NOT NULL, "
    "row_key VARCHAR(191) NOT NULL, value_before MEDIUMTEXT NULL, "
    "value_after MEDIUMTEXT NULL, fix CHAR(1) NULL, detail TEXT NULL, "
    "created_at DATETIME NOT NULL, "
    "KEY run_field (run_id, table_name, field_name, row_key), "
    "KEY field_row (table_name, field_name, row_key, id), KEY kind_id (kind, id)"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci")

PROVIDER_BEFORE = ("<xml_p_phone>604-555-3333</xml_p_phone>"
                   "<xml_p_fax>604-555-4444</xml_p_fax>")
PROVIDER_AFTER = ("<xml_p_phone>+16045553333</xml_p_phone>"
                  "<xml_p_fax>+16045554444</xml_p_fax>")


@unittest.skipUnless(os.environ.get("CARLOS_TEST_MARIADB_SOCKET")
                     and shutil.which("mariadb"),
                     "set CARLOS_TEST_MARIADB_SOCKET to run live SQL regressions")
class PhoneVerificationMariadbTest(unittest.TestCase):

    def setUp(self):
        name = "phones_verify_" + uuid.uuid4().hex
        self.src, self.dst, self.arc = name + "_stage", name + "_dst", name + "_arc"
        self.q = o19import.make_query([
            "--no-defaults", "--protocol=socket", "--user=root",
            "--socket=" + os.environ["CARLOS_TEST_MARIADB_SOCKET"]])
        for db in (self.src, self.dst, self.arc):
            # registered before the CREATE, so a failure part-way through
            # set-up still drops whatever was made
            self.addCleanup(self.q, "DROP DATABASE IF EXISTS `{0}`".format(db))
        # staging is an OSCAR 19 dump (latin1); the target is CARLOS's
        # utf8mb4 under a collation other than the connection's
        self.q("CREATE DATABASE `{0}` CHARACTER SET latin1 COLLATE latin1_swedish_ci"
               .format(self.src))
        self.q("CREATE DATABASE `{0}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
               .format(self.dst))
        self.q("CREATE DATABASE `{0}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
               .format(self.arc))
        self._build()

    # -- the fixture ---------------------------------------------------------

    def _tables(self, schema):
        return (
            "CREATE TABLE `{0}`.demographic (demographic_no INT NOT NULL PRIMARY KEY, "
            "phone VARCHAR(32) NULL, phone2 VARCHAR(32) NULL);"
            "CREATE TABLE `{0}`.demographicExt (id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
            # a key column under a collation other than the archive's, as an
            # adopted database can have: the pairing must not mix them
            "demographic_no INT NULL, key_val VARCHAR(64) CHARACTER SET utf8mb4 "
            "COLLATE utf8mb4_general_ci NULL, value TEXT NULL);"
            "CREATE TABLE `{0}`.pharmacyInfo (recordID INT NOT NULL PRIMARY KEY, "
            "fax VARCHAR(32) NULL, notes TEXT NULL);"
            "CREATE TABLE `{0}`.provider (provider_no VARCHAR(6) NOT NULL PRIMARY KEY, "
            "comments TEXT NULL);"
            "CREATE TABLE `{0}`.property (id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
            "name VARCHAR(255) NULL, value TEXT NULL, provider_no VARCHAR(6) NULL);"
        ).format(schema)

    def _build(self):
        s, d, a = self.src, self.dst, self.arc
        self.q(self._tables(s) + self._tables(d))
        # the clinic's OSCAR 19 rows
        self.q(
            "INSERT INTO `{0}`.demographic VALUES "
            "(1,'604-555-1234',''),(2,'N/A','+2505551234'),"
            "(3,'604-555-9999 (mom)',NULL),(4,'+16045550404',NULL);"
            "INSERT INTO `{0}`.demographicExt VALUES "
            "(10,1,'demo_cell','604 555 7777'),(11,1,'hPhoneExt','22'),"
            "(12,2,'phone_preference','cell');"
            "INSERT INTO `{0}`.pharmacyInfo VALUES "
            "(1,'604.555.2222 after 5','open late'),(2,'+16045550101',NULL);"
            "INSERT INTO `{0}`.provider VALUES ('999998','{1}'),('100001',NULL);"
            "INSERT INTO `{0}`.property VALUES "
            "(5,'faxnumber','604-555-8888','111'),(7,'someKey','x','111');"
            .format(s, PROVIDER_BEFORE))
        # the copy: id-intact for the copy class
        self.q(";".join(
            "INSERT INTO `{1}`.{0} SELECT * FROM `{2}`.{0}".format(t, d, s)
            for t in ("demographic", "demographicExt", "pharmacyInfo", "provider")))
        # the merge of property: CARLOS's seed row, its pre-merge snapshot,
        # the clinic's rows appended with fresh ids and the id map
        self.q(
            "INSERT INTO `{0}`.property VALUES (1,'rxPhone','+16045550000',NULL);"
            "CREATE TABLE `{1}`.property__preseed LIKE `{0}`.property;"
            "INSERT INTO `{1}`.property__preseed SELECT * FROM `{0}`.property;"
            "INSERT INTO `{0}`.property VALUES (2,'faxnumber','604-555-8888','111'),"
            "(3,'someKey','x','111');"
            "CREATE TABLE `{1}`.property__idmap (old_id BIGINT NOT NULL PRIMARY KEY, "
            "new_id BIGINT NOT NULL);"
            "INSERT INTO `{1}`.property__idmap VALUES (5,2),(7,3);".format(d, a))
        # the archive: an earlier run (the migration at install time, which
        # converted the seed) and the import's run
        self.q(ARCHIVE_DDL.format("`{0}`".format(d)))
        self.q(
            "INSERT INTO `{0}`.phone_number_original (id, run_id, route, kind, "
            "table_name, field_name, row_key, created_at) VALUES "
            "({1},{1},'migration','run','*','*','*',NOW()),"
            "({2},{2},'import','run','*','*','*',NOW());"
            "INSERT INTO `{0}`.phone_number_original (run_id, route, kind, "
            "table_name, field_name, row_key, value_before, value_after, created_at) "
            "VALUES ({1},'migration','converted','property','rxPhone','1',"
            "'604-555-0000','+16045550000',NOW());"
            .format(d, OLD_RUN_ID, RUN_ID))
        self.q("UPDATE `{0}`.phone_number_original SET detail=JSON_OBJECT('addedRows', "
               "JSON_OBJECT('demographicExt.phoneComment', 1, 'demographicExt.phone_preference', 1)) "
               "WHERE id={1}".format(d, RUN_ID))
        # the step itself: what the import's run changed, and its archive rows
        self.archive("converted", "demographic", "phone", "1",
                     "'604-555-1234'", "'+16045551234'")
        self.archive("cleared", "demographic", "phone", "2", "'N/A'", "''")
        self.archive("left", "demographic", "phone2", "2",
                     "'+2505551234'", "'+2505551234'")
        self.archive("text-moved", "demographic", "phone", "3",
                     "'604-555-9999 (mom)'", "'+16045559999'")
        self.archive("note-added", "demographicExt", "phoneComment", "100",
                     "NULL", "'Home phone: mom'")
        self.archive("converted", "demographicExt", "demo_cell", "10",
                     "'604 555 7777'", "'+16045557777'")
        self.archive("text-moved", "pharmacyInfo", "fax", "1",
                     "'604.555.2222 after 5'", "'+16045552222'")
        self.archive("note-added", "pharmacyInfo", "notes", "1", "'open late'",
                     "CONCAT('open late', CHAR(10), 'Fax: after 5')")
        self.archive("converted", "provider", "comments", "999998",
                     "'{0}'".format(PROVIDER_BEFORE), "'{0}'".format(PROVIDER_AFTER))
        self.archive("converted", "property", "faxnumber", "2",
                     "'604-555-8888'", "'+16045558888'")
        self.q(
            "UPDATE `{0}`.demographic SET phone='+16045551234' WHERE demographic_no=1;"
            "UPDATE `{0}`.demographic SET phone='' WHERE demographic_no=2;"
            "UPDATE `{0}`.demographic SET phone='+16045559999' WHERE demographic_no=3;"
            "INSERT INTO `{0}`.demographicExt VALUES (100,3,'phoneComment','Home phone: mom'),"
            "(101,1,'phone_preference','home');"
            "UPDATE `{0}`.demographicExt SET value='+16045557777' WHERE id=10;"
            "UPDATE `{0}`.pharmacyInfo SET fax='+16045552222', "
            "notes=CONCAT('open late', CHAR(10), 'Fax: after 5') WHERE recordID=1;"
            "UPDATE `{0}`.provider SET comments='{1}' WHERE provider_no='999998';"
            "UPDATE `{0}`.property SET value='+16045558888' WHERE id=2;"
            .format(d, PROVIDER_AFTER))

    def archive(self, kind, table, field, row_key, before, after, run_id=RUN_ID):
        self.q("INSERT INTO `{0}`.phone_number_original (run_id, route, kind, "
               "table_name, field_name, row_key, value_before, value_after, "
               "created_at) VALUES ({1},'import','{2}','{3}','{4}','{5}',{6},{7},NOW())"
               .format(self.dst, run_id, kind, table, field, row_key, before, after))

    # -- the checks, as P7 calls them ---------------------------------------

    def info(self):
        return (o19etl.introspect_columns(self.q, self.src),
                o19etl.introspect_columns(self.q, self.dst))

    def expectation(self, run_id=RUN_ID):
        _src_info, dst_info = self.info()
        return phones.post_copy(
            SECTION, run_id, ARCH, dst_schema=self.dst,
            dst_keys=o19etl.primary_key_columns(self.q, self.dst),
            dst_info=dst_info)

    def copy_check(self, post_copy):
        src_info, dst_info = self.info()
        return o19etl.copy_content_parity(
            self.q, self.src, self.dst, src_info, dst_info,
            archive_schema=self.arc, details=[], post_copy=post_copy)

    def merge_check(self, post_copy):
        src_info, dst_info = self.info()
        return o19etl.merge_content_parity(
            self.q, self.src, self.dst, self.arc, src_info, dst_info,
            details=[], post_copy=post_copy)

    def originals(self, table):
        src_info, dst_info = self.info()
        entry = o19etl.value_check_entry(
            table, o19etl.o19map_schema.TABLES[table], src_info, dst_info,
            o19etl.schema_tables(self.q, self.src))
        key = o19etl.primary_key_columns(self.q, self.dst)[table]
        return int(self.q(phones.archived_original_mismatch_sql(
            table, entry, self.src, self.dst, RUN_ID, section=SECTION, key=key,
            src_cols=src_info[table], dst_cols=dst_info[table],
            archive_schema=self.arc))[0][0])

    def rows(self, appended, where=True):
        _src_info, dst_info = self.info()
        return o19etl.row_parity(
            self.q, self.src, self.dst, appended=appended, dst_info=dst_info,
            archive_schema=self.arc,
            appended_where=phones.added_row_predicates(SECTION) if where else None)

    # -- the tests -----------------------------------------------------------

    def test_recover_committed_counts_without_copying_the_clinic_inventory(self):
        self.q(f"UPDATE `{self.dst}`.phone_number_original SET detail=JSON_SET(detail, "
               f"'$.mode', 'convert', '$.route', 'import', '$.runId', {RUN_ID}, "
               f"'$.changed', 3, '$.clinicSqlFindings', JSON_ARRAY('private')) WHERE id={RUN_ID}")
        ctx = {"query": self.q, "target_db": self.dst,
               "state": {"phases": {"phones": {"status": "in-progress", "previous_run_id": 0}}}}
        with mock.patch.object(o19import.HOST, "phone_conversion") as launch:
            report = o19import._committed_phone_report(ctx, SECTION, None)
        launch.assert_not_called()
        self.assertEqual(report["runId"], RUN_ID)
        self.assertEqual(report["changed"], 3)
        self.assertEqual(report["addedRows"]["demographicExt.phoneComment"], 1)
        self.assertNotIn("clinicSqlFindings", report)

    def test_new_notes_and_preferences_without_a_staged_demographic_ext(self):
        # Only the two generated rows remain in the fresh destination.
        self.q(f"DROP TABLE `{self.src}`.demographicExt; "
               f"DELETE FROM `{self.dst}`.demographicExt WHERE id < 100; "
               f"DELETE FROM `{self.dst}`.phone_number_original "
               "WHERE table_name='demographicExt' AND row_key='10'")

        def notes():
            return phones.added_note_parity(self.q, SECTION, RUN_ID, self.src, self.dst)[1]

        def originals():
            return phones.archived_original_parity(
                self.q, SECTION, RUN_ID, self.src, self.dst, self.arc, *self.info())[1]

        self.assertEqual(self.rows({"demographicExt": 2})[1], [])
        self.assertEqual(originals(), [])
        self.assertEqual(notes(), [])
        self.assertTrue(self.rows({"demographicExt": 1})[1])
        self.q(f"UPDATE `{self.dst}`.demographicExt SET key_val='other' WHERE id=101")
        self.assertTrue(self.rows({"demographicExt": 2})[1])
        self.q(f"UPDATE `{self.dst}`.demographicExt SET value='changed' WHERE id=100")
        self.assertTrue(notes())
        self.q(f"UPDATE `{self.dst}`.phone_number_original SET value_before='old' "
               "WHERE table_name='demographicExt' AND row_key='100'")
        self.assertTrue(originals())

    def test_generated_rows_keep_their_patient_and_value(self):
        expected = phones.added_row_digest(self.q, self.src, self.dst)
        self.assertEqual(expected[0], 2)

        def verify():
            return phones.added_note_parity(self.q, SECTION, RUN_ID, self.src, self.dst,
                                            expected_digest=expected)[1]

        self.assertEqual(verify(), [])
        for row, patient in ((100, 3), (101, 1)):
            self.q(f"UPDATE `{self.dst}`.demographicExt SET demographic_no=2 WHERE id={row}")
            self.assertIn("patient assignments", verify()[0])
            self.q(f"UPDATE `{self.dst}`.demographicExt SET demographic_no={patient} WHERE id={row}")
        self.assertEqual(verify(), [])
        self.q(f"UPDATE `{self.dst}`.demographicExt SET value='cell' WHERE id=101")
        self.assertIn("patient assignments", verify()[0])

    def test_omitted_column_uses_its_target_default_for_the_before_image(self):
        self.q(f"ALTER TABLE `{self.src}`.demographic DROP COLUMN phone2; "
               f"ALTER TABLE `{self.dst}`.demographic MODIFY phone2 VARCHAR(32) DEFAULT '604-555-0101'; "
               f"UPDATE `{self.dst}`.phone_number_original SET value_before='604-555-0101' "
               "WHERE table_name='demographic' AND field_name='phone2'")
        self.assertEqual(self.originals("demographic"), 0)
        self.q(f"UPDATE `{self.dst}`.phone_number_original SET value_before=NULL "
               "WHERE table_name='demographic' AND field_name='phone2'")
        self.assertEqual(self.originals("demographic"), 1)
        self.q(f"ALTER TABLE `{self.dst}`.demographic MODIFY phone2 VARCHAR(32) DEFAULT NULL")
        self.assertEqual(self.originals("demographic"), 0)

    def test_value_check_passes_with_every_change_archived(self):
        ok, bad = self.copy_check(self.expectation())
        self.assertEqual(bad, [])
        for table in ("demographic", "demographicExt", "pharmacyInfo", "provider"):
            self.assertFalse(any(line.startswith(o19etl.UNCHECKED_PREFIX + table)
                                 for line in ok), ok)
            self.assertIn("{0} (copy): copied values and the documented post-copy "
                          "changes match".format(table), ok)
        # and without the expectation every converted table is a mismatch:
        # the check is really looking
        _ok, bad = self.copy_check({})
        self.assertEqual(sorted(line.split(":")[0] for line in bad),
                         ["demographic", "demographicExt", "pharmacyInfo", "provider"])

    def test_value_check_fails_for_a_change_with_no_archive_row(self):
        self.q("UPDATE `{0}`.demographic SET phone='+16045550405' "
               "WHERE demographic_no=4".format(self.dst))
        _ok, bad = self.copy_check(self.expectation())
        self.assertEqual(bad, ["demographic: 1 copied row(s) whose target twin does "
                               "not hold the value the copy wrote"])

    def test_value_check_fails_when_the_stored_value_is_not_the_archived_after(self):
        self.q("UPDATE `{0}`.demographic SET phone='+16045551235' "
               "WHERE demographic_no=1".format(self.dst))
        _ok, bad = self.copy_check(self.expectation())
        self.assertEqual(bad, ["demographic: 1 copied row(s) whose target twin does "
                               "not hold the value the copy wrote"])

    def test_value_check_reads_only_this_runs_archive_rows(self):
        _ok, bad = self.copy_check(self.expectation(run_id=OLD_RUN_ID))
        self.assertEqual(len(bad), 4, bad)

    def test_a_left_value_is_expected_unchanged(self):
        # `left` and `noted` are kinds whose value was not changed, so the
        # stored value must still be the copy's own, whatever value_after holds
        self.q("UPDATE `{0}`.phone_number_original SET value_after=NULL "
               "WHERE kind='left'".format(self.dst))
        _ok, bad = self.copy_check(self.expectation())
        self.assertEqual(bad, [])
        self.q("UPDATE `{0}`.demographic SET phone2='+12505551234' "
               "WHERE demographic_no=2".format(self.dst))
        _ok, bad = self.copy_check(self.expectation())
        self.assertEqual(len(bad), 1, bad)

    def test_archived_original_must_equal_the_staged_value(self):
        for table in ("demographic", "demographicExt", "pharmacyInfo", "provider",
                      "property"):
            self.assertEqual(self.originals(table), 0, table)
        self.q("UPDATE `{0}`.phone_number_original SET value_before='604-555-1230' "
               "WHERE table_name='demographic' AND row_key='1'".format(self.dst))
        self.assertEqual(self.originals("demographic"), 1)
        # a trailing space is a different original, whatever the collation pads
        self.q("UPDATE `{0}`.phone_number_original SET value_before='604-555-1234 ' "
               "WHERE table_name='demographic' AND row_key='1'".format(self.dst))
        self.assertEqual(self.originals("demographic"), 1)
        self.q("UPDATE `{0}`.phone_number_original SET value_before='604-555-1234' "
               "WHERE table_name='demographic' AND row_key='1'".format(self.dst))
        self.assertEqual(self.originals("demographic"), 0)
        # the merged table: an appended row's original is the clinic's value
        self.q("UPDATE `{0}`.phone_number_original SET value_before='604-555-8880' "
               "WHERE table_name='property' AND run_id={1}".format(self.dst, RUN_ID))
        self.assertEqual(self.originals("property"), 1)

    def test_archived_original_of_a_key_value_row_must_name_its_own_key(self):
        self.q("UPDATE `{0}`.phone_number_original SET field_name='wPhoneExt' "
               "WHERE table_name='demographicExt' AND row_key='10'".format(self.dst))
        self.assertEqual(self.originals("demographicExt"), 1)

    def test_row_count_allows_exactly_the_added_rows(self):
        ok, bad = self.rows({"demographicExt": 2})
        self.assertEqual(bad, [])
        self.assertIn("demographicExt: staging 3 -> target 5 (+2 synthesised row(s))", ok)
        for recorded in (1, 3):
            _ok, bad = self.rows({"demographicExt": recorded})
            self.assertEqual(len(bad), 1, bad)
            self.assertTrue(bad[0].startswith("demographicExt: 2 target row(s) "
                                              "without a staging twin"), bad)
        self.q("UPDATE `{0}`.demographicExt SET key_val='demo_cell' WHERE id=101"
               .format(self.dst))
        _ok, bad = self.rows({"demographicExt": 2})
        self.assertEqual(bad, ["demographicExt: 1 target row(s) without a staging "
                               "twin are not rows the phone conversion adds"])
        # the same database without the phone step's rule: today's count
        _ok, bad = self.rows({"demographicExt": 2}, where=False)
        self.assertEqual(bad, [])

    def test_existing_null_note_is_an_update_alongside_a_real_insert(self):
        self.q("INSERT INTO `{0}`.demographicExt VALUES (20,1,'phoneComment',NULL)".format(self.src))
        self.q("INSERT INTO `{0}`.demographicExt VALUES (20,1,'phoneComment','Synthetic note')".format(self.dst))
        self.archive("note-added", "demographicExt", "phoneComment", "20", "NULL", "'Synthetic note'")
        ok, bad = phones.added_note_parity(self.q, SECTION, RUN_ID, self.src, self.dst)
        self.assertEqual(bad, [])
        self.assertEqual(len(ok), 1)
        self.assertIn("1 added phoneComment", ok[0])

    def test_copied_case_variant_cannot_explain_an_archived_note(self):
        for schema in (self.src, self.dst):
            self.q("INSERT INTO `{0}`.demographicExt VALUES (20,1,'PhoneComment',NULL)"
                   .format(schema))
        self.archive("note-added", "demographicExt", "phoneComment", "20", "NULL", "'Synthetic note'")
        _ok, bad = phones.added_note_parity(self.q, SECTION, RUN_ID, self.src, self.dst)
        self.assertEqual(bad, ["demographicExt: 1 added phoneComment row(s), but the "
                               "conversion archived 2 new note(s)"])

    def test_copied_native_notes_match_their_exact_original_and_result(self):
        # The converter updates the native key and archives the canonical field.
        for row_id, before in ((20, "NULL"), (21, "'Previous note '")):
            self.q("INSERT INTO `{0}`.demographicExt VALUES ({1},{1},'PHONECOMMENT',{2})"
                   .format(self.src, row_id, before))
            self.q("INSERT INTO `{0}`.demographicExt VALUES ({1},{1},'PHONECOMMENT','New note')"
                   .format(self.dst, row_id))
            self.archive("note-added", "demographicExt", "phoneComment", str(row_id),
                         before, "'New note'")
        self.assertEqual(self.originals("demographicExt"), 0)
        self.assertEqual(self.copy_check(self.expectation())[1], [])
        self.assertEqual(phones.added_note_parity(self.q, SECTION, RUN_ID, self.src, self.dst)[1], [])

        self.q("UPDATE `{0}`.phone_number_original SET value_before='Previous note' "
               "WHERE row_key='21'".format(self.dst))
        self.assertEqual(self.originals("demographicExt"), 1)
        self.q("UPDATE `{0}`.demographicExt SET value='New Note' WHERE id=21".format(self.dst))
        self.assertEqual(len(self.copy_check(self.expectation())[1]), 1)
        # An unmodified spelling is still a copied value in its own right.
        self.q("UPDATE `{0}`.demographicExt SET value='New note', key_val='phoneComment' "
               "WHERE id=21".format(self.dst))
        self.assertEqual(len(self.copy_check(self.expectation())[1]), 1)

    def test_only_a_native_note_of_the_archived_pk_explains_a_copied_update(self):
        self.q("INSERT INTO `{0}`.demographicExt VALUES (20,1,'otherKey',NULL)".format(self.src))
        self.q("INSERT INTO `{0}`.demographicExt VALUES (20,1,'otherKey','Synthetic note')"
               .format(self.dst))
        self.archive("note-added", "demographicExt", "phoneComment", "20", "NULL", "'Synthetic note'")
        self.assertTrue(phones.added_note_parity(self.q, SECTION, RUN_ID, self.src, self.dst)[1])
        self.assertTrue(self.copy_check(self.expectation())[1])
        for schema in (self.src, self.dst):
            self.q("UPDATE `{0}`.demographicExt SET key_val='PHONECOMMENT' WHERE id=20".format(schema))
        self.q("UPDATE `{0}`.phone_number_original SET row_key='200' WHERE row_key='20'".format(self.dst))
        self.assertTrue(phones.added_note_parity(self.q, SECTION, RUN_ID, self.src, self.dst)[1])
        self.assertTrue(self.copy_check(self.expectation())[1])

    def test_inserted_case_variant_is_not_a_copied_native_note(self):
        self.q("UPDATE `{0}`.demographicExt SET key_val='PHONECOMMENT' WHERE id=100".format(self.dst))
        self.assertTrue(self.rows({"demographicExt": 2})[1])
        self.assertTrue(phones.added_note_parity(self.q, SECTION, RUN_ID, self.src, self.dst)[1])

    def test_inserted_note_requires_the_exact_archived_kind(self):
        for kind in ("NOTE-ADDED", "note-added "):
            with self.subTest(kind=kind):
                self.q("UPDATE `{0}`.phone_number_original SET kind='{1}' "
                       "WHERE table_name='demographicExt' AND row_key='100'".format(self.dst, kind))
                ok, bad = phones.added_note_parity(self.q, SECTION, RUN_ID, self.src, self.dst)
                self.assertEqual(ok, [])
                self.assertEqual(bad, ["demographicExt: 1 added phoneComment row(s), but the "
                                       "conversion archived 0 new note(s); 1 added row(s) "
                                       "have no matching archived note by row key and value"])

    def test_copied_note_rejects_an_unrelated_kind_even_with_a_null_before_image(self):
        for schema in (self.src, self.dst):
            self.q("INSERT INTO `{0}`.demographicExt VALUES (20,1,'phoneComment','Existing note')"
                   .format(schema))
        self.archive("converted", "demographicExt", "phoneComment", "20", "NULL", "'Wrong result'")
        self.assertEqual(self.copy_check(self.expectation())[1], [])
        for kind in ("converted", "run", "NOTE-ADDED"):
            with self.subTest(kind=kind):
                self.q("UPDATE `{0}`.phone_number_original SET kind='{1}' "
                       "WHERE table_name='demographicExt' AND row_key='20'".format(self.dst, kind))
                self.assertEqual(self.originals("demographicExt"), 1)

    def test_only_note_keys_use_the_native_collation(self):
        # Even on a case-insensitive target, contact keys stay byte-exact.
        for schema in (self.src, self.dst):
            self.q("UPDATE `{0}`.demographicExt SET key_val='DEMO_CELL' WHERE id=10".format(schema))
        self.assertEqual(self.originals("demographicExt"), 1)
        self.assertTrue(self.copy_check(self.expectation())[1])

        # A native binary key cannot select the uppercase copy as a note.
        self.q("ALTER TABLE `{0}`.demographicExt MODIFY key_val VARCHAR(64) "
               "CHARACTER SET utf8mb4 COLLATE utf8mb4_bin".format(self.dst))
        self.q("INSERT INTO `{0}`.demographicExt VALUES (20,1,'PHONECOMMENT',NULL)".format(self.src))
        self.q("INSERT INTO `{0}`.demographicExt VALUES (20,1,'PHONECOMMENT','Synthetic note')"
               .format(self.dst))
        self.archive("note-added", "demographicExt", "phoneComment", "20", "NULL", "'Synthetic note'")
        self.assertTrue(phones.added_note_parity(self.q, SECTION, RUN_ID, self.src, self.dst)[1])

    def test_inserted_note_must_equal_archived_after_image(self):
        for live, archived, matches in (
                ("'Home phone: mom'", "'Home phone: mom'", True),
                ("'Home phone: Mom'", "'Home phone: mom'", False),
                ("'Home phone: mom '", "'Home phone: mom'", False),
                ("NULL", "''", False), ("''", "NULL", False), ("NULL", "NULL", True)):
            with self.subTest(live=live, archived=archived):
                self.q("UPDATE `{0}`.demographicExt SET value={1} WHERE id=100"
                       .format(self.dst, live))
                self.q("UPDATE `{0}`.phone_number_original SET value_after={1} "
                       "WHERE run_id={2} AND table_name='demographicExt' "
                       "AND field_name='phoneComment' AND row_key='100'"
                       .format(self.dst, archived, RUN_ID))
                ok, bad = phones.added_note_parity(self.q, SECTION, RUN_ID, self.src, self.dst)
                if matches:
                    self.assertEqual(bad, [])
                    self.assertEqual(len(ok), 1)
                else:
                    self.assertEqual(ok, [])
                    self.assertEqual(bad, ["demographicExt: 1 added phoneComment row(s), but the "
                                           "conversion archived 1 new note(s); 1 added row(s) "
                                           "have no matching archived note by row key and value"])

    def test_added_note_count_must_match_the_first_committed_report(self):
        self.q("UPDATE `{0}`.phone_number_original SET detail=JSON_OBJECT('addedRows', JSON_OBJECT()) "
               "WHERE id={1}".format(self.dst, RUN_ID))
        _ok, bad = phones.added_note_parity(self.q, SECTION, RUN_ID, self.src, self.dst)
        self.assertEqual(bad, ["demographicExt: added phoneComment rows differ from the phone conversion run report"])

    def test_added_phone_comments_pair_with_new_notes_in_the_archive(self):
        ok, bad = phones.added_note_parity(self.q, SECTION, RUN_ID, self.src, self.dst)
        self.assertEqual(bad, [])
        self.assertEqual(len(ok), 1)
        # an added comment the archive does not record
        self.q("INSERT INTO `{0}`.demographicExt VALUES (102,4,'phoneComment','x')"
               .format(self.dst))
        _ok, bad = phones.added_note_parity(self.q, SECTION, RUN_ID, self.src, self.dst)
        self.assertEqual(bad, ["demographicExt: 2 added phoneComment row(s), but the "
                               "conversion archived 1 new note(s); 1 added row(s) "
                               "have no matching archived note by row key and value"])
        self.q("DELETE FROM `{0}`.demographicExt WHERE id IN (100, 102)".format(self.dst))
        _ok, bad = phones.added_note_parity(self.q, SECTION, RUN_ID, self.src, self.dst)
        self.assertEqual(bad, ["demographicExt: 0 added phoneComment row(s), but the "
                               "conversion archived 1 new note(s)"])

    def test_merged_property_is_checked_not_excused(self):
        ok, bad = self.merge_check(self.expectation())
        self.assertEqual(bad, [])
        self.assertFalse(any(line.startswith(o19etl.UNCHECKED_PREFIX + "property")
                             for line in ok), ok)
        self.assertIn("property (merge): every appended row holds the value the "
                      "merge wrote, or its documented post-copy change", ok)
        self.q("DELETE FROM `{0}`.phone_number_original WHERE table_name='property' "
               "AND run_id={1}".format(self.dst, RUN_ID))
        _ok, bad = self.merge_check(self.expectation())
        self.assertEqual(bad, ["property: 1 appended row(s) do not hold the value "
                               "the merge wrote"])

    def test_a_converted_seed_row_is_checked_against_the_archive(self):
        self.q("UPDATE `{0}`.property SET value='+16045550001' WHERE id=1"
               .format(self.dst))
        _ok, bad = self.merge_check(self.expectation())
        self.assertEqual(bad, ["property: 1 pre-merge CARLOS row(s) were removed or "
                               "changed by the import; the merge must leave the seed "
                               "alone"])
        self.archive("converted", "property", "rxPhone", "1",
                     "'+16045550000'", "'+16045550001'")
        _ok, bad = self.merge_check(self.expectation())
        self.assertEqual(bad, [])
        self.assertEqual(self.originals("property"), 0)

    def test_key_value_rows_pair_on_the_key_as_well_as_the_row(self):
        # two rows of patient 1, one archived: the other is expected unchanged
        self.q("UPDATE `{0}`.demographicExt SET value='23' WHERE id=11".format(self.dst))
        _ok, bad = self.copy_check(self.expectation())
        self.assertEqual(bad, ["demographicExt: 1 copied row(s) whose target twin "
                               "does not hold the value the copy wrote"])
        self.q("UPDATE `{0}`.demographicExt SET value='22' WHERE id=11".format(self.dst))
        # the archive row of row 10 names another key: row 10 is no longer
        # expected to differ, so its conversion is a mismatch
        self.q("UPDATE `{0}`.phone_number_original SET field_name='hPhoneExt' "
               "WHERE table_name='demographicExt' AND row_key='10'".format(self.dst))
        _ok, bad = self.copy_check(self.expectation())
        self.assertEqual(bad, ["demographicExt: 1 copied row(s) whose target twin "
                               "does not hold the value the copy wrote"])

    def test_p4_parity_is_not_told_about_phones(self):
        calls = _drive_row_parity(self, "P4", phones_done=True)
        calls.post_copy.assert_not_called()
        self.assertEqual(calls.copy_kwargs["post_copy"], {})
        self.assertIsNone(calls.merge_kwargs["post_copy"])
        self.assertEqual(calls.row_kwargs["appended"], {"eform": 1})
        self.assertIsNone(calls.row_kwargs["appended_where"])


class _Calls:
    pass


def _drive_row_parity(test, phase, phones_done=True, section=SECTION,
                      roles=None, ledger=None):
    """Run `o19import._row_parity` with every check stubbed, and return what
    it passed to the checks that hear about the phone step."""
    state_dir = tempfile.mkdtemp(prefix="phones-verify-")
    test.addCleanup(shutil.rmtree, state_dir, True)
    state = {"phases": {}}
    if phones_done:
        state["phases"]["phones"] = ledger or {
            "status": "done", "run_id": RUN_ID,
            "appended": {"demographicExt": 2}, "added_digest": [2, 123, 456, 0], "report": {}}
    ctx = {"state_dir": state_dir, "state": state, "query": lambda *a, **k: [],
           "target_db": "carlos", "archive_schema": "o19_archive", "accepted": []}
    calls = _Calls()
    # fresh lists per call: _row_parity extends what a check returns
    empty = mock.Mock(side_effect=lambda *a, **k: ([], []))

    def recorder(name):
        def record(*args, **kwargs):
            setattr(calls, name, kwargs)
            return [], []
        return record

    progress = {"roles": {"appended": dict(roles or {"eform": 1})}}
    with mock.patch.object(o19import.o19etl, "load_progress", return_value=progress), \
            mock.patch.object(o19import.o19billing, "generation_tables", return_value=()), \
            mock.patch.object(o19import.o19billing, "recorded_plan", return_value=None), \
            mock.patch.object(o19import.o19billing, "verify", empty), \
            mock.patch.object(o19import.o19etl, "row_parity", recorder("row_kwargs")), \
            mock.patch.object(o19import.o19etl, "preserved_parity", empty), \
            mock.patch.object(o19import.o19etl, "preserved_content_parity", empty), \
            mock.patch.object(o19import.o19etl, "introspect_columns", return_value={}), \
            mock.patch.object(o19import.o19etl, "primary_key_columns", return_value={}), \
            mock.patch.object(o19import.o19etl, "dx_code_parity", empty), \
            mock.patch.object(o19import.o19etl, "measurement_mapping_parity", empty), \
            mock.patch.object(o19import.o19etl, "copy_content_parity",
                              recorder("copy_kwargs")), \
            mock.patch.object(o19import.o19etl, "merge_content_parity",
                              recorder("merge_kwargs")), \
            mock.patch.object(o19import.o19etl, "archived_column_parity", empty), \
            mock.patch.object(phones, "feature", return_value=section), \
            mock.patch.object(phones, "post_copy", return_value={"demographic": (
                "FALSE", {"phone": ("C", "E")})}) as post_copy, \
            mock.patch.object(phones, "archived_original_parity",
                              return_value=(["originals ok"], [])) as originals, \
            mock.patch.object(phones, "added_note_parity",
                              return_value=(["notes ok"], [])) as notes:
        calls.result = o19import._row_parity(ctx, phase=phase)
    calls.post_copy, calls.originals, calls.notes = post_copy, originals, notes
    return calls


class PhoneVerificationWiringTest(unittest.TestCase):
    """Which phase is told what. No server needed."""

    def test_p4_parity_is_not_told_about_phones(self):
        calls = _drive_row_parity(self, "P4", phones_done=True)
        calls.post_copy.assert_not_called()
        calls.originals.assert_not_called()
        calls.notes.assert_not_called()
        self.assertEqual(calls.copy_kwargs["post_copy"], {})
        self.assertIsNone(calls.merge_kwargs["post_copy"])
        self.assertEqual(calls.row_kwargs["appended"], {"eform": 1})
        self.assertIsNone(calls.row_kwargs["appended_where"])

    def test_p7_parity_is_told_what_the_step_did(self):
        calls = _drive_row_parity(self, "P7", phones_done=True)
        args, kwargs = calls.post_copy.call_args
        self.assertEqual(args[:3], (SECTION, RUN_ID, ARCH))
        self.assertEqual(kwargs["dst_schema"], "carlos")
        expected = {"demographic": ("FALSE", {"phone": ("C", "E")})}
        self.assertEqual(calls.copy_kwargs["post_copy"], expected)
        self.assertEqual(calls.merge_kwargs["post_copy"], expected)
        self.assertEqual(calls.row_kwargs["appended"],
                         {"eform": 1, "demographicExt": 2})
        self.assertEqual(calls.row_kwargs["appended_where"],
                         phones.added_row_predicates(SECTION))
        calls.originals.assert_called_once()
        calls.notes.assert_called_once()
        self.assertEqual(calls.notes.call_args.kwargs["expected_digest"], [2, 123, 456, 0])
        ok, bad = calls.result
        self.assertIn("originals ok", ok)
        self.assertIn("notes ok", ok)
        self.assertEqual(bad, [])

    def test_p7_without_a_done_phones_phase_verifies_as_today(self):
        calls = _drive_row_parity(self, "P7", phones_done=False)
        calls.post_copy.assert_not_called()
        calls.originals.assert_not_called()
        calls.notes.assert_not_called()
        self.assertEqual(calls.copy_kwargs["post_copy"], {})
        self.assertIsNone(calls.merge_kwargs["post_copy"])
        self.assertEqual(calls.row_kwargs["appended"], {"eform": 1})
        self.assertIsNone(calls.row_kwargs["appended_where"])

    def test_p7_without_the_marker_and_no_phones_phase_verifies_as_today(self):
        calls = _drive_row_parity(self, "P7", phones_done=False, section=None)
        calls.post_copy.assert_not_called()
        self.assertEqual(calls.result, ([], []))

    def test_a_recorded_conversion_with_no_marker_fails_loudly(self):
        # the ledger says the numbers were converted, but nothing says which
        # fields: verifying as today would hide that behind value mismatches
        calls = _drive_row_parity(self, "P7", phones_done=True, section=None)
        calls.post_copy.assert_not_called()
        _ok, bad = calls.result
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("phone conversion", bad[0])
        self.assertIn("marker", bad[0])

    def test_missing_patient_digest_fails_verification(self):
        calls = _drive_row_parity(self, "P7", phones_done=True, ledger={
            "status": "done", "run_id": RUN_ID, "appended": {"demographicExt": 1}})
        self.assertTrue(any("generated patient rows" in line for line in calls.result[1]))

    def test_a_malformed_phones_ledger_fails_loudly(self):
        calls = _drive_row_parity(self, "P7", phones_done=True,
                                  ledger={"status": "done", "run_id": None})
        calls.post_copy.assert_not_called()
        _ok, bad = calls.result
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("phone conversion", bad[0])

    def test_added_rows_add_to_what_the_roles_step_recorded(self):
        calls = _drive_row_parity(self, "P7", roles={"demographicExt": 1})
        self.assertEqual(calls.row_kwargs["appended"], {"demographicExt": 3})


def _varchar(collation="utf8mb4_unicode_ci"):
    return {"type": "varchar", "column_type": "varchar(64)", "nullable": True,
            "charset": "utf8mb4", "collation": collation}


class PhoneVerificationSqlTest(unittest.TestCase):
    """The builders' contract where no server is needed: what they refuse,
    which archive rows they read, and that they name no value."""

    DST_INFO = {
        ARCH: {"row_key": _varchar(), "field_name": _varchar()},
        "demographic": {"demographic_no": {"type": "int"}, "phone": _varchar(),
                        "phone2": _varchar()},
        "demographicExt": {"id": {"type": "int"}, "key_val": _varchar(),
                           "value": _varchar()},
    }
    KEYS = {"demographic": ["demographic_no"], "demographicExt": ["id"]}

    def build(self, **over):
        kw = {"dst_schema": "carlos", "dst_keys": self.KEYS, "dst_info": self.DST_INFO}
        kw.update(over)
        return phones.post_copy(SECTION, RUN_ID, ARCH, **kw)

    def test_fields_merge_the_marker_sections_per_table(self):
        fields = phones.table_fields(SECTION)
        self.assertEqual(fields["pharmacyInfo"], {"columns": ["fax", "notes"], "keys": []})
        self.assertEqual(fields["demographicExt"]["keys"],
                         ["demo_cell", "hPhoneExt", "wPhoneExt", "phoneComment"])

    def test_a_key_value_table_carlos_ctl_does_not_know_is_refused(self):
        with self.assertRaises(ValueError):
            phones.table_fields(dict(SECTION, contact_keys={"newTable": ["x"]}))
        with self.assertRaises(ValueError):
            phones.added_row_predicates(dict(SECTION, added_row_keys={"newTable": ["x"]}))

    def test_each_column_is_a_pair_read_by_run_table_field_and_row(self):
        built = self.build()
        self.assertEqual(sorted(built), ["demographic", "demographicExt"])
        condition, replacements = built["demographic"]
        self.assertEqual(condition, "FALSE")
        self.assertEqual(sorted(replacements), ["phone", "phone2"])
        exists, value = replacements["phone"]
        self.assertTrue(exists.startswith("EXISTS (SELECT 1 FROM `carlos`.`{0}` a "
                                          "WHERE a.run_id = 7 AND ".format(ARCH)))
        self.assertIn("a.table_name = 'demographic'", exists)
        self.assertIn("a.field_name = 'phone' AND BINARY a.field_name = 'phone'", exists)
        self.assertIn("a.row_key = CONVERT(CAST(d.`demographic_no` AS CHAR) USING "
                      "utf8mb4) COLLATE utf8mb4_unicode_ci", exists)
        # the run row and the kinds that leave a value unchanged are not
        # an expectation of change
        self.assertIn("a.kind NOT IN ('run', 'left', 'noted')", exists)
        self.assertIn("SELECT a.value_after FROM", value)
        self.assertTrue(value.endswith("COLLATE utf8mb4_bin"))

    def test_a_key_value_row_pairs_on_its_own_key_among_the_named_ones(self):
        _condition, replacements = self.build()["demographicExt"]
        self.assertEqual(sorted(replacements), ["value"])
        exists, _value = replacements["value"]
        self.assertIn("a.field_name = CONVERT(d.`key_val` USING utf8mb4) COLLATE "
                      "utf8mb4_unicode_ci", exists)
        self.assertIn("CAST(a.field_name AS BINARY) IN ('demo_cell', 'hPhoneExt', "
                      "'wPhoneExt')", exists)
        self.assertIn("BINARY a.kind = 'note-added'", exists)
        self.assertIn("CAST(a.field_name AS BINARY) IN ('phoneComment')", exists)

    def test_a_table_the_target_lacks_is_left_out(self):
        self.assertNotIn("pharmacyInfo", self.build())

    def test_a_target_without_the_archive_is_refused(self):
        info = {t: c for t, c in self.DST_INFO.items() if t != ARCH}
        with self.assertRaises(ValueError):
            self.build(dst_info=info)

    def test_a_table_without_a_one_column_key_is_refused(self):
        with self.assertRaises(ValueError):
            self.build(dst_keys={"demographic": ["a", "b"], "demographicExt": ["id"]})
        with self.assertRaises(ValueError):
            self.build(dst_keys={"demographicExt": ["id"]})

    def test_added_rows_must_carry_a_named_key_byte_for_byte(self):
        self.assertEqual(phones.added_row_predicates(SECTION), {"demographicExt": (
            "phone conversion",
            "d.`key_val` IS NOT NULL AND CAST(d.`key_val` AS BINARY) IN "
            "('phone_preference', 'phoneComment')")})

    def test_a_merged_table_without_its_id_map_is_refused(self):
        entry = {"class": "merge", "cols": ["id", "name", "value"],
                 "merge_keys": ["name"], "surrogate_pk": "id"}
        with self.assertRaises(ValueError):
            phones.archived_original_mismatch_sql(
                "property", entry, "s", "d", RUN_ID, section=SECTION, key=["id"],
                src_cols={}, dst_cols={}, archive_schema=None)

    def test_originals_read_only_the_named_fields_of_this_run(self):
        entry = {"class": "copy", "cols": ["demographic_no", "phone", "phone2"]}
        cols = self.DST_INFO["demographic"]
        sql = phones.archived_original_mismatch_sql(
            "demographic", entry, "stage", "carlos", RUN_ID, section=SECTION,
            key=["demographic_no"], src_cols=cols, dst_cols=cols)
        self.assertIn("a.run_id = 7 AND a.table_name = 'demographic'", sql)
        self.assertIn("a.kind <> 'run'", sql)
        self.assertIn("CAST(a.field_name AS BINARY) IN ('phone', 'phone2')", sql)
        self.assertIn("NOT (BINARY CONVERT(a.value_before USING utf8mb4) <=> "
                      "BINARY CONVERT(CASE WHEN BINARY a.field_name = 'phone' THEN", sql)


if __name__ == "__main__":
    unittest.main()

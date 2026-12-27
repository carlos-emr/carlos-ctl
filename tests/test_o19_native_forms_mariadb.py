# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Exercise native form import and verification on disposable MariaDB schemas."""
import os
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from carlos_ctl import o19etl, o19forms, o19import
from .test_o19_native_forms import BCAR, INVOICE, ROURKE, TYPES, entries, shape


def table_ddl(table, source):
    """Use Galaxy's short unique indexes on staging and full keys on the CARLOS side."""
    charset = "utf8mb3" if source else "utf8mb4"
    columns = []
    for column, kind in TYPES[table].items():
        nulls = "NULL" if shape(table, column, charset)["nullable"] else "NOT NULL"
        default = " DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP" if kind == "timestamp" else ""
        if table == INVOICE[0] and kind == "timestamp":
            default = " DEFAULT CURRENT_TIMESTAMP"
        columns.append(f"`{column}` {kind} {nulls}{default}")
    if table in (ROURKE[0], INVOICE[0]):
        columns.append("PRIMARY KEY (ID)")
    elif table == ROURKE[1]:
        columns.append("PRIMARY KEY (form_name, form_id, field_name)")
    elif table == BCAR[0]:
        columns.append("UNIQUE KEY id (id)")
    else:
        key = "`field`(20)" if source else "`field`"
        columns.append(f"UNIQUE KEY form_data (form_id, page_no, {key})")
    engine = "MyISAM" if source and table == ROURKE[0] else "InnoDB"
    return (f"CREATE TABLE `{table}` ({', '.join(columns)}) ENGINE={engine} "
            f"DEFAULT CHARSET={charset} COLLATE={charset}_general_ci")


@unittest.skipUnless(os.environ.get("CARLOS_TEST_MARIADB_SOCKET") and shutil.which("mariadb"),
                     "set CARLOS_TEST_MARIADB_SOCKET for native form import tests")
class TestNativeFormsMariaDB(unittest.TestCase):
    def setUp(self):
        self.client = ["mariadb", "--no-defaults", "--user=root", "--protocol=socket",
                       "--socket=" + os.environ["CARLOS_TEST_MARIADB_SOCKET"]]
        prefix = "forms_test_" + uuid.uuid4().hex
        self.src, self.dst, self.arch = prefix + "_src", prefix + "_dst", prefix + "_arch"
        for db in (self.src, self.dst, self.arch):
            self.plain(f"CREATE DATABASE `{db}`")
            self.addCleanup(self.plain, f"DROP DATABASE `{db}`")
        self.writer = o19import.make_etl_query(self.client, statement_timeout=20)

    def plain(self, sql):
        result = subprocess.run(self.client + ["--batch", "--skip-column-names", "--default-character-set=utf8mb4"],
                                input="SET time_zone='+00:00'; " + sql, text=True, capture_output=True,
                                check=True, timeout=30)
        return o19import.batch_rows(result.stdout)

    def prepare(self, family):
        self.rules = entries(family)
        for db in (self.src, self.dst):
            ddl = [f"USE `{db}`", "CREATE TABLE demographic (demographic_no INT PRIMARY KEY)",
                   "INSERT INTO demographic VALUES (41),(42)"]
            ddl.extend(table_ddl(table, db == self.src) for table in family)
            self.plain("; ".join(ddl))
        self.source = o19etl.introspect_columns(self.plain, self.src)
        self.target = o19etl.introspect_columns(self.plain, self.dst)

    def seed_rourke(self):
        self.writer(f"""
            USE `{self.src}`;
            INSERT INTO formRourke2017
                (ID, demographic_no, provider_no, formCreated, formEdited, c_birthDate,
                 c_birthRemarks, c_riskFactors, c_APGAR1min, c_length)
            VALUES (101,41,'000011','2019-05-05','2019-05-05 11:00:00','0000-00-00',
                    NULL,'',-1,'001.0'),
                   (102,41,'000012','2019-05-05','2019-05-06 11:01:02',NULL,
                    'Examen d''été  ',NULL,0,'0');
            INSERT INTO form_boolean_value (form_name,form_id,field_name,value)
            VALUES ('formRourke2017',101,'a',NULL), ('formRourke2017',101,'b',0),
                   ('formRourke2017',102,'a',1), ('formRourke2017',102,'c',2)
        """)

    def seed_bc(self):
        self.writer(f"""
            USE `{self.src}`;
            INSERT INTO formBCAR2020 (id,demographic_no,provider_no,formCreated,formEdited)
            VALUES (201,41,'000011','0000-00-00','2020-01-04 10:00:00'),
                   (202,41,'000012',NULL,'2020-02-05 10:00:00');
            INSERT INTO formBCAR2020Data (form_id,provider_no,page_no,field,val,field_edited)
            VALUES (201,'000011',0,'example','', '2020-01-04 09:00:00'),
                   (201,'000011',1,'example','001.00','2020-01-04 09:10:00'),
                   (202,'000012',0,'example','0','2020-02-05 09:00:00');
            INSERT INTO formBCAR2020Text (form_id,provider_no,page_no,field,val,field_edited)
            VALUES (202,'000012',6,'notes',CONCAT('Résumé',CHAR(13,10),REPEAT('x',400)),
                    '2020-02-05 09:00:00')
        """)

    def precheck(self, province):
        return o19forms.precheck(self.plain, self.src, self.source, self.target, self.rules, province)

    def verify(self, province):
        return o19forms.verify(self.plain, self.src, self.dst, self.source, self.target, self.rules, province)

    def raw(self, db, table):
        # Keep SQL NULL distinct from empty text and compare textual keys independently of collation.
        projection = ", ".join(f"IFNULL(HEX(CAST(`{c}` AS BINARY)), '-') " for c in TYPES[table])
        return sorted(self.plain(f"SELECT {projection} FROM `{db}`.`{table}`"))

    def copy(self, province):
        self.assertEqual(self.precheck(province), [])
        with tempfile.TemporaryDirectory() as state:
            run = SimpleNamespace(query=self.writer, plain=self.plain, src=self.src, dst=self.dst,
                                  arch=None, src_info=self.source, state_dir=state, progress={"tables": {}},
                                  counts={"copy": 0}, seed_group=set(), admin_user=None, admin_pn=None)
            for table, rule in self.rules.items():
                before = self.raw(self.src, table)
                progress = run.progress["tables"].setdefault(table, {})
                o19etl.etl_copy_table(run, table, rule, progress, self.target[table], set())
                self.assertTrue(progress["done"])
                self.assertEqual(self.raw(self.src, table), before)
                self.assertEqual(self.raw(self.dst, table), before)
        with patch.object(o19etl.o19map_schema, "TABLES", self.rules):
            checks = (o19etl.row_parity(self.plain, self.src, self.dst, dst_info=self.target),
                      o19etl.copy_content_parity(self.plain, self.src, self.dst, self.source, self.target),
                      self.verify(province))
            for ok, bad in checks:
                self.assertEqual(bad, [])
                self.assertEqual(len(ok), len(self.rules))
                self.assertNotIn("UNCHECKED", " ".join(ok))

    def test_ontario_revisions_zero_date_and_flags_are_verbatim(self):
        self.prepare(ROURKE)
        self.seed_rourke()
        self.copy("on")
        self.assertEqual(self.precheck("bc"), [])
        self.assertEqual(self.plain(f"SELECT c_birthDate FROM {self.dst}.formRourke2017 WHERE ID=101"),
                         [["0000-00-00"]])
        # Each mutation targets a different value. Restore it before testing the next change.
        for column, wrong, original in (("c_birthRemarks", "''", "NULL"), ("c_riskFactors", "NULL", "''"),
                                        ("demographic_no", "42", "41"), ("c_birthDate", "NULL", "'0000-00-00'")):
            with self.subTest(column=column):
                update = f"UPDATE {self.dst}.formRourke2017 SET formEdited=formEdited, {column}={{}} WHERE ID=101"
                self.writer(update.format(wrong))
                self.assertTrue(self.verify("on")[1])
                self.writer(update.format(original))
                self.assertEqual(self.verify("on")[1], [])
        self.writer(f"UPDATE {self.dst}.form_boolean_value SET value=0 WHERE form_id=101 AND field_name='a'")
        self.assertTrue(self.verify("on")[1])

    def run_copy(self, progress):
        """The copy of the Rourke family as P4 makes it. `progress` is what a stopped run leaves."""
        with tempfile.TemporaryDirectory() as state, patch.object(o19etl.o19map_schema, "TABLES", self.rules):
            run = SimpleNamespace(query=self.writer, plain=self.plain, src=self.src, dst=self.dst,
                                  arch=self.arch, src_info=self.source, state_dir=state, progress=progress,
                                  counts={"copy": 0}, seed_group=set(), admin_user=None, admin_pn=None,
                                  kept=progress.setdefault("report_lines", {}))
            for table, rule in self.rules.items():
                o19etl.etl_copy_table(run, table, rule, progress["tables"].setdefault(table, {}), self.target[table], set())

    def check_copy(self, province):
        """Every check that P4, P7 and --cleanup make of these tables."""
        with patch.object(o19etl.o19map_schema, "TABLES", self.rules):
            checks = (o19etl.row_parity(self.plain, self.src, self.dst, dst_info=self.target),
                      o19etl.copy_content_parity(self.plain, self.src, self.dst, self.source, self.target),
                      self.verify(province), o19etl.other_answers_parity(self.plain, self.src, self.dst, self.arch, self.source))
        return [line for ok, _ in checks for line in ok], [line for _, bad in checks for line in bad]

    def test_two_rourke_editions_and_archived_flags_never_cross_visit_boundaries(self):
        from carlos_ctl import o19chart, o19editions
        self.prepare(ROURKE)
        self.seed_rourke()
        original, flags = ROURKE
        later = o19editions.F20
        self.plain(f"""
            ALTER TABLE {self.src}.{original} ADD archived TINYINT(1) NOT NULL DEFAULT 0;
            ALTER TABLE {self.src}.{original} CONVERT TO CHARACTER SET latin1;
            ALTER TABLE {self.src}.{flags} CONVERT TO CHARACTER SET latin1;
            ALTER TABLE {self.dst}.{original} MODIFY ID INT(10) AUTO_INCREMENT;
            CREATE TABLE {self.src}.{later} LIKE {self.src}.{original};
            CREATE TABLE {self.dst}.{later} LIKE {self.dst}.{original};
            ALTER TABLE {self.dst}.{later} ADD archived TINYINT(1) NOT NULL DEFAULT 0, ADD extra_note TEXT;
        """)
        self.writer(f"""
            INSERT INTO {self.src}.{later} SELECT * FROM {self.src}.{original};
            UPDATE {self.src}.{original} SET archived=1 WHERE ID=101;
            UPDATE {self.src}.{later} SET archived=1 WHERE ID=102;
            INSERT INTO {self.src}.{flags} VALUES
            ('{later}',101,'a',7), ('{later}',101,'b',NULL), ('{later}',102,'a',0);
        """)
        self.source = o19etl.introspect_columns(self.plain, self.src)
        self.target = o19etl.introspect_columns(self.plain, self.dst)
        args = self.src, self.dst, self.source, self.target
        self.assertEqual(o19editions.precheck(self.plain, self.src, self.source, self.target, self.rules), [])
        self.assertEqual(self.precheck("on"), [])
        with patch.object(o19etl.o19map_schema, "TABLES", self.rules), tempfile.TemporaryDirectory() as state:
            effective = o19etl.fitted_entries(self.source, self.target)[0]
            run = SimpleNamespace(query=self.writer, plain=self.plain, src=self.src, dst=self.dst,
                                  arch=self.arch, src_info=self.source, state_dir=state, progress={"tables": {}},
                                  counts={"copy": 0, "unknown_archived": 0}, seed_group=set(), admin_user=None,
                                  admin_pn=None, kept={}, report=lambda line: None)
            for t, rule in effective.items():
                o19etl.etl_copy_table(run, t, rule, run.progress["tables"].setdefault(t, {}), self.target[t], set())
            o19etl.etl_unknown_tables(run)
            for _ in range(2):
                o19editions.copy(self.writer, *args)
                self.assertEqual(o19editions.verify(self.plain, *args), [])
            self.assertEqual(self.check_copy("on")[1], [])
            self.assertEqual(o19chart.verify(self.plain, self.src, self.dst, self.arch,
                                             self.source, self.rules)[1], [])
            self.assertEqual(self.plain(f"SELECT form_name,form_id,field_name,value FROM {self.dst}.{flags} "
                                        "ORDER BY form_name,field_name"),
                             [[original, "102", "a", "1"], [original, "102", "c", "2"],
                              [later, "101", "a", "7"], [later, "101", "b", "NULL"]])
            self.assertEqual(self.plain(f"SELECT COUNT(*) FROM {self.arch}.{flags}"), [["3"]])
            for t in (original, later):
                self.assertEqual(self.plain(f"SELECT COUNT(*) FROM {self.arch}.{t}"), [["2"]])
            self.plain(f"UPDATE {self.dst}.{later} SET extra_note='invented' WHERE ID=101")
            with self.assertRaises(RuntimeError):
                o19editions.copy(self.writer, *args)

    def test_archived_chart_rows_keep_complete_originals_and_distinct_ids(self):
        from carlos_ctl import o19chart
        for table in ("form2MinWalk", "formGrowth0_36"):
            with self.subTest(table=table), tempfile.TemporaryDirectory() as state:
                growth = table == "formGrowth0_36"
                cols = ["ID", "demographic_no", "formCreated", "formEdited", "note"]
                rules = {table: {"class": "copy", "cols": cols}}
                common = ("ID INT AUTO_INCREMENT PRIMARY KEY, demographic_no INT, formCreated DATE, "
                          "formEdited DATETIME, note TEXT")
                extra = ", Chart_Type VARCHAR(3) DEFAULT 'WHO'" if growth else ""
                self.plain(f"CREATE TABLE {self.src}.{table} ({common}, Archived TINYINT(1){extra}); "
                           f"CREATE TABLE {self.dst}.{table} ({common}); "
                           f"INSERT INTO {self.src}.{table} (ID, demographic_no, note, Archived) VALUES "
                           "(1,41,'FAKE active',0), (9,41,'FAKE hidden  ',1), (12,42,NULL,1)")
                if growth:
                    self.plain(f"UPDATE {self.src}.{table} SET Chart_Type='CDC', Archived=0 WHERE ID=9")
                src = o19etl.introspect_columns(self.plain, self.src)
                dst = o19etl.introspect_columns(self.plain, self.dst)
                for value in ("7", "NULL"):
                    self.plain(f"UPDATE {self.src}.{table} SET Archived={value} WHERE ID=12")
                    self.assertTrue(o19forms.precheck(self.plain, self.src, src, dst, rules, "bc"))
                self.plain(f"UPDATE {self.src}.{table} SET Archived=1 WHERE ID=12")
                self.assertEqual(o19forms.precheck(self.plain, self.src, src, dst, rules, "on"), [])
                entry, _ = o19etl.effective_entry(table, rules[table], src[table])
                self.assertEqual(o19etl.archived_column_plan(entry, src[table]), [])
                mark = {}
                run = SimpleNamespace(query=self.writer, plain=self.plain, src=self.src, dst=self.dst,
                                      arch=self.arch, src_info=src, state_dir=state, progress={"tables": {table: mark}},
                                      counts={"copy": 0}, seed_group=set(), admin_user=None, admin_pn=None,
                                      report=lambda line: None)

                def copy():
                    o19etl.etl_copy_table(run, table, entry, mark, dst[table], set())

                def verify(live=True):
                    return o19chart.verify(self.plain, self.src, self.dst, self.arch, {table: src[table]},
                                           rules, live=live)[1]

                copy()
                self.assertEqual(self.plain(f"SELECT ID FROM {self.dst}.{table}"), [["1"]])
                self.assertEqual(self.plain(f"SELECT * FROM {self.arch}.{table} ORDER BY ID"),
                                 self.plain(f"SELECT * FROM {self.src}.{table} ORDER BY ID"))
                self.assertEqual(verify(), [])
                with patch.object(o19etl.o19map_schema, "TABLES", rules):
                    self.assertEqual(o19etl.row_parity(self.plain, self.src, self.dst, dst_info=dst)[1], [])
                    self.assertEqual(o19etl.copy_content_parity(self.plain, self.src, self.dst, src, dst)[1], [])
                del mark["done"]
                copy()
                self.assertTrue(mark["done"])
                self.plain(f"INSERT INTO {self.dst}.{table} (demographic_no) VALUES (42)")
                self.assertEqual(self.plain(f"SELECT MAX(ID) FROM {self.dst}.{table}"), [["13"]])
                self.assertTrue(verify())
                self.assertEqual(verify(live=False), [])
                with self.assertRaises(o19etl.QueryError):
                    copy()
                self.assertEqual(self.plain(f"SELECT COUNT(*) FROM {self.dst}.{table}"), [["2"]])
                self.plain(f"UPDATE {self.arch}.{table} SET note=RTRIM(note) WHERE ID=9")
                self.assertTrue(verify(live=False))
                with self.assertRaises(o19etl.QueryError):
                    copy()

    def test_answers_without_a_saved_form_are_archived_and_the_others_copied(self):
        # OSCAR Pro keeps the answers of Rourke 2020 in the same table. Both programs commit the answers
        # before the form, so a failed save leaves answers alone. The ids of two editions can be equal.
        others = ("('formRourke2020',101,'a',1),('formRourke2020',7,'FAKE-question',NULL),"
                  "('formRourke2017',999,'a',1),('formRourke2017',999,'FAKE-question',0),"
                  "('formrourke2017',102,'spelling',1),('formRourke2017',102,'',1)")
        twin = "import_archived_form_boolean_value"
        for province in ("on", "bc"):
            with self.subTest(province=province):
                self.setUp()
                self.prepare(ROURKE)
                self.seed_rourke()
                owned = self.raw(self.src, ROURKE[1])
                self.writer(f"INSERT INTO {self.src}.form_boolean_value (form_name,form_id,field_name,value) VALUES {others}")
                everything = self.raw(self.src, ROURKE[1])
                left = [row for row in everything if row not in owned]
                self.assertEqual((len(owned), len(left)), (4, 6))
                self.assertEqual(self.precheck(province), [])
                progress = {"tables": {}}
                self.run_copy(progress)
                self.assertEqual(self.raw(self.dst, ROURKE[1]), owned)
                self.assertEqual(self.raw(self.src, ROURKE[1]), everything)
                self.assertEqual(progress["tables"][ROURKE[1]]["archived_rows"], 6)
                named = [f"form_boolean_value: {count} answer(s) {what}, preserved at {self.arch}.form_boolean_value and "
                         f"{self.dst}.{twin}" for count, what in (
                             (1, "under formRourke2017 without the name of a question"),
                             (2, "under formRourke2017 without their saved form"),
                             (2, "under the form name formRourke2020"), (1, "under the form name formrourke2017"))]
                self.assertEqual(progress["report_lines"]["form_answers"], named)
                for db, table in ((self.arch, ROURKE[1]), (self.dst, twin)):
                    projection = ", ".join(f"IFNULL(HEX(CAST(`{c}` AS BINARY)), '-') " for c in TYPES[ROURKE[1]])
                    self.assertEqual(sorted(self.plain(f"SELECT {projection} FROM {db}.{table}")), left)
                    self.assertEqual(self.plain(f"SELECT GROUP_CONCAT(column_name, column_type ORDER BY ordinal_position) FROM "
                                                f"information_schema.columns WHERE table_schema='{db}' AND table_name='{table}'"),
                                     self.plain(f"SELECT GROUP_CONCAT(column_name, column_type ORDER BY ordinal_position) FROM "
                                                f"information_schema.columns WHERE table_schema='{self.src}' AND table_name='{ROURKE[1]}'"))
                ok, bad = self.check_copy(province)
                self.assertEqual(bad, [])
                self.assertIn(f"form_boolean_value: 6 answer(s) outside the copy -> {self.arch}.form_boolean_value, "
                              f"{self.dst}.{twin}, every value matches", ok)
                self.assertTrue(any("(6 other answer(s) archived)" in line for line in ok), ok)

                # A run that stopped after the write and before its checkpoint, at both steps.
                del progress["tables"][ROURKE[1]]["done"]
                self.run_copy(progress)
                progress["tables"][ROURKE[1]] = {}
                self.writer(f"DELETE FROM {self.dst}.form_boolean_value; DELETE FROM {self.arch}.form_boolean_value")
                self.run_copy(progress)
                self.assertEqual(progress["report_lines"]["form_answers"], named)
                self.assertEqual(self.check_copy(province)[1], [])

                # Each damage is found: a changed or lost archived row, a foreign row beside the copied
                # ones, a lost archive.
                for db, table in ((self.arch, ROURKE[1]), (self.dst, twin)):
                    for damage, repair in (("UPDATE {0} SET value=0 WHERE form_id=101", "UPDATE {0} SET value=1 WHERE form_id=101"),
                                           ("UPDATE {0} SET value=0 WHERE form_id=7", "UPDATE {0} SET value=NULL WHERE form_id=7"),
                                           ("DELETE FROM {0} WHERE form_id=101", "INSERT INTO {0} VALUES ('formRourke2020',101,'a',1)"),
                                           ("INSERT INTO {0} VALUES ('FAKE',1,'a',1)", "DELETE FROM {0} WHERE form_name='FAKE'"),
                                           ("RENAME TABLE {0} TO {0}_gone", "RENAME TABLE {0}_gone TO {0}")):
                        with self.subTest(table=f"{db}.{table}", damage=damage):
                            self.writer(damage.format(f"{db}.{table}"))
                            bad = self.check_copy(province)[1]
                            self.assertEqual(len(bad), 1, bad)
                            self.assertIn("6 answer(s) outside the copy", bad[0])
                            self.writer(repair.format(f"{db}.{table}"))
                self.writer(f"INSERT INTO {self.dst}.form_boolean_value VALUES ('formRourke2020',101,'a',1)")
                self.assertTrue(any("form_boolean_value: staging" in line for line in self.check_copy(province)[1]))

    def test_no_archive_is_made_when_every_answer_has_its_form(self):
        self.prepare(ROURKE)
        self.seed_rourke()
        progress = {"tables": {}}
        self.run_copy(progress)
        self.assertEqual(progress["tables"][ROURKE[1]]["archived_rows"], 0)
        self.assertEqual(self.check_copy("on")[1], [])
        self.assertNotIn("form_answers", progress["report_lines"])
        self.assertEqual(self.plain(f"SHOW TABLES FROM {self.arch}"), [])
        self.assertEqual(self.plain(f"SHOW TABLES FROM {self.dst} LIKE 'import%'"), [])

    def test_a_form_without_its_patient_stops_copy(self):
        self.prepare(ROURKE)
        self.seed_rourke()
        self.writer(f"UPDATE {self.src}.formRourke2017 SET demographic_no=999 WHERE ID=101")
        self.assertTrue(self.precheck("on"))
        self.writer(f"UPDATE {self.src}.formRourke2017 SET demographic_no=41 WHERE ID=101")
        self.assertEqual(self.precheck("on"), [])
        self.assertEqual(self.raw(self.dst, ROURKE[0]), [])

    def refused(self, province):
        records = []
        problems = o19forms.precheck(self.plain, self.src, self.source, self.target, self.rules, province, records)
        self.assertEqual(sorted(problems), sorted(self.precheck(province)))
        return sorted(problems), sorted(records)

    def test_the_details_name_each_form_with_its_missing_patient(self):
        gone, none = "this patient is not in the source", "the form names no patient"
        for family, seed in ((ROURKE, self.seed_rourke), (BCAR, self.seed_bc), (INVOICE, self.seed_invoice)):
            table = family[0]
            key = o19forms.KEYS[table][0]
            for db in (self.src, self.dst):
                self.plain(f"DROP DATABASE `{db}`; CREATE DATABASE `{db}`")
            self.prepare(family)
            seed()
            one, two = [int(row[0]) for row in self.plain(f"SELECT {key} FROM {self.src}.{table} ORDER BY {key}")][:2]
            for province in ("on", "bc"):
                with self.subTest(table=table, province=province):
                    self.assertEqual(self.refused(province), ([], []))
                    self.writer(f"UPDATE {self.src}.{table} SET demographic_no=IF({key}={one},999,0) WHERE {key} IN ({one},{two})")
                    self.assertEqual(self.refused(province), (
                        [f"{table}: 2 invalid form, patient or answer links"],
                        [f"{table}: form {one}, patient number 999: {gone}", f"{table}: form {two}, patient number 0: {none}"]))
                    self.writer(f"UPDATE {self.src}.{table} SET demographic_no=41 WHERE {key} IN ({one},{two})")

    def test_the_details_name_the_form_number_of_answers_without_their_form(self):
        self.prepare(BCAR)
        self.seed_bc()
        self.writer(f"UPDATE {self.src}.formBCAR2020Data SET form_id=909 WHERE form_id=201; "
                    f"UPDATE {self.src}.formBCAR2020Text SET page_no=9")
        why = "the saved form is missing, or the page number or the name of the question is not valid"
        self.assertEqual(self.refused("bc"), (
            ["formBCAR2020Data: 2 invalid form, patient or answer links", "formBCAR2020Text: 1 invalid form, patient or answer links"],
            [f"formBCAR2020Data: 2 answer(s) with the form number 909: {why}",
             f"formBCAR2020Text: 1 answer(s) with the form number 202: {why}"]))

    def test_bc_history_page_zero_case_sensitive_keys_and_long_text(self):
        self.prepare(BCAR)
        self.assertEqual(self.precheck("on"), [])
        self.seed_bc()
        self.assertEqual(self.precheck("on"), [])
        self.copy("bc")
        update = (f"UPDATE {self.dst}.formBCAR2020Data SET field_edited=field_edited, field='{{}}' "
                  "WHERE form_id=201 AND page_no=0")
        self.writer(update.format("EXAMPLE"))
        self.assertTrue(self.verify("bc")[1])
        self.writer(update.format("example"))
        self.assertEqual(self.verify("bc")[1], [])
        self.writer(f"UPDATE {self.dst}.formBCAR2020Text SET field_edited=field_edited, "
                    "val=REPLACE(val,CHAR(13,10),CHAR(10)) WHERE form_id=202")
        self.assertTrue(self.verify("bc")[1])

    def test_ontario_antenatal_history_and_missing_destination(self):
        self.prepare(BCAR)
        self.seed_bc()
        with patch.dict(self.target, {BCAR[2]: {}}):
            self.assertTrue(self.precheck("on"))
        self.copy("on")
        self.assertEqual(self.raw(self.src, BCAR[2]), self.raw(self.dst, BCAR[2]))

    def seed_invoice(self):
        self.writer(f"""
            USE `{self.src}`;
            INSERT INTO formInvoice
                (ID, demographic_no, provider_no, formCreated, formEdited, patientName, c_phn,
                 date_invoice, invoiceTo, invoiceRef, date_service, amountBilled, comments)
            VALUES (31,41,711,NULL,'2020-02-05 09:00:00','Résumé','001023',
                    '0000-00-00','','  ',NULL,'001.20',CONCAT('note',CHAR(13,10),'line 2')),
                   (32,41,711,'2020-02-07','2020-02-07 11:10:00','Résumé','001023',
                    NULL,'  ','',NULL,'0.00',NULL)
        """)

    def test_invoice_identifiers_whitespace_nulls_and_zero_dates(self):
        self.prepare(INVOICE)
        self.seed_invoice()
        self.copy("on")
        self.assertEqual(self.verify("bc")[1], [])
        self.writer(f"UPDATE {self.dst}.formInvoice SET comments='',formEdited=formEdited WHERE ID=32")
        self.assertTrue(self.verify("on")[1])

    def test_native_copy_resume_preserves_existing_revisions_after_a_lost_checkpoint(self):
        self.prepare(INVOICE)
        self.seed_invoice()
        self.assertEqual(self.precheck("bc"), [])
        table = INVOICE[0]
        self.writer(f"INSERT INTO {self.dst}.formInvoice SELECT * FROM {self.src}.formInvoice")
        with tempfile.TemporaryDirectory() as state:
            run = SimpleNamespace(query=self.writer, plain=self.plain, src=self.src, dst=self.dst,
                                  arch=None, src_info=self.source, state_dir=state, progress={"tables": {}},
                                  counts={"copy": 0}, seed_group=set(), admin_user=None, admin_pn=None)

            def replay(progress):
                run.progress["tables"][table] = progress
                o19etl.etl_copy_table(run, table, self.rules[table], progress, self.target[table], set())

            # Even identical rows must not be claimed without a checkpoint.
            fresh = {}
            with self.assertRaisesRegex(o19etl.QueryError, "conflicting history"):
                replay(fresh)
            self.assertEqual(fresh, {})
            with self.assertRaisesRegex(o19etl.QueryError, "conflicting history"):
                replay({"started": "false"})
            # A matching post-COMMIT retry recognizes the full write without
            # issuing a DELETE or another INSERT.
            resume = {"started": True}
            with patch.object(run, "query", side_effect=AssertionError("unexpected write")):
                replay(resume)
            self.assertTrue(resume["done"])
            self.assertEqual(self.raw(self.src, table), self.raw(self.dst, table))
            # Simulate a new clinical edit and retry the prior checkpoint.
            self.writer(f"UPDATE {self.dst}.formInvoice SET comments='new' WHERE ID=31")
            changed = self.raw(self.dst, table)
            conflict = {"started": True}
            with self.assertRaisesRegex(o19etl.QueryError, "conflicting history"):
                replay(conflict)
            self.assertNotIn("done", conflict)
            self.assertEqual(self.raw(self.dst, table), changed)
            self.writer(f"DELETE FROM {self.dst}.formInvoice WHERE ID=31")
            with self.assertRaisesRegex(o19etl.QueryError, "conflicting history"):
                replay(conflict)
            self.assertEqual(len(self.raw(self.dst, table)), 1)

    def test_invalid_bc_page_keys_and_orphaned_text_stop_copy(self):
        self.prepare(BCAR)
        self.seed_bc()
        table = self.src + ".formBCAR2020Text"
        self.writer(f"UPDATE {table} SET page_no=7")
        self.assertTrue(self.precheck("bc"))
        self.writer(f"UPDATE {table} SET page_no=6, form_id=999")
        self.assertTrue(self.precheck("bc"))
        self.writer(f"UPDATE {table} SET form_id=202")
        self.assertEqual(self.precheck("bc"), [])
        self.writer(f"ALTER TABLE {table} DROP INDEX form_data; INSERT INTO {table} SELECT * FROM {table}")
        self.assertTrue(self.precheck("bc"))
        self.assertEqual(self.raw(self.dst, BCAR[2]), [])

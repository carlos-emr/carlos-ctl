"""Regression specifications for an isolated, disposable MariaDB 11.x server.

Only infrastructure names are patched: staging schemas and accounts are uniquely
named per test. The real restore, assessment and ETL functions execute unchanged.

Example in an Ubuntu 26.04 test container after installing carlos-ctl:
  export PYTHONPATH=/usr/lib/carlos-ctl
  export CARLOS_CTL_O19_MANIFEST_DIR=/path/to/manifest-fixture
  export CARLOS_TEST_MARIADB_SOCKET=/run/mysqld/mysqld.sock
  python3 -m unittest -v test_o19_compat_mariadb.py
"""
import contextlib
import csv
import io
import json
import os
import subprocess
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from carlos_ctl import o19_preflight as pf, o19debug, o19digest, o19docs, o19etl, o19forms, o19host, o19import, o19roles, o19sources
from tests.test_docs_driver import make_tar


@unittest.skipUnless(os.environ.get("CARLOS_TEST_MARIADB_SOCKET"),
                     "set CARLOS_TEST_MARIADB_SOCKET to an isolated test server")
class TestO19Compatibility(unittest.TestCase):
    def setUp(self):
        self.base = ["mariadb", "--no-defaults", "--protocol=socket", "--user=root",
                     "--socket=" + os.environ["CARLOS_TEST_MARIADB_SOCKET"]]
        self.src = "o19_review_" + uuid.uuid4().hex
        self.dst = self.src + "_dst"
        for module, key, value in ((o19import, "STAGING_SCHEMA", self.src + "_stage"),
                                   (o19import, "STAGING_USER", self.src + "_user"),
                                   (o19host, "STAGING_USER", self.src + "_user")):
            p = patch.object(module, key, value)
            p.start()
            self.addCleanup(p.stop)
        for db in (self.src, self.dst):
            self.q("CREATE DATABASE `{0}` CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci".format(db))
            self.addCleanup(self.q, "DROP DATABASE IF EXISTS `{0}`".format(db))
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.deployed_properties = Path(self.temp.name, "carlos.properties")
        self.deployed_properties.write_text("program=off\nFILTER_ON_FACILITY=false\n", encoding="utf-8")

    def q(self, sql):
        cp = subprocess.run(self.base + list(o19import.CLIENT_COMMON_ARGS), input=sql,
                            text=True, capture_output=True, timeout=30, check=True)
        return o19import.batch_rows(cp.stdout)

    def create_clinic_tables(self):
        self.q(f"""
            CREATE TABLE {self.dst}.Facility (disabled INT, enableDigitalSignatures INT,
                enableGroupNotes INT, enableEncounterTime INT, rxInteractionWarningLevel INT);
            INSERT INTO {self.dst}.Facility VALUES (0,0,1,0,4), (0,0,0,1,2), (1,1,0,0,0);
            CREATE TABLE {self.dst}.SystemPreferences
                (id INT AUTO_INCREMENT PRIMARY KEY, name VARCHAR(40), value VARCHAR(255),
                 updateDate DATETIME) ENGINE=InnoDB;
        """)

    def clinic_run(self):
        ledger = {}
        return SimpleNamespace(plain=self.q, query=o19import.make_etl_query(self.base),
                               ledger=ledger, dst=self.dst, report=lambda line: None,
                               mark=lambda key: ledger.update({key: True}))

    @patch.dict(o19roles.o19map_schema._DATA, format=6)
    def test_import_replaces_only_the_four_clinic_defaults_and_replays_cleanly(self):
        self.create_clinic_tables()
        table = f"{self.dst}.SystemPreferences"
        self.q(f"""INSERT INTO {table} (name, value, updateDate) VALUES
            ('enable_digital_signatures','true',NULL),
            ('enable_group_notes','false','2026-01-01'), ('Enable_Group_Notes ',NULL,'2026-01-01'),
            ('ENABLE_GROUP_NOTES','false',NULL), ('Rx_Interaction_Warning_Level','2',NULL),
            ('unrelated','keep',NULL), ('unrelated','also keep',NULL)""")
        run = self.clinic_run()
        read = f"SELECT id, name, value FROM {table} ORDER BY id"
        o19roles.roles_clinic_settings(run)
        self.assertTrue(run.ledger["clinic_settings"])
        self.assertEqual(self.q(read), [
            ["1", "enable_digital_signatures", "false"], ["3", "enable_group_notes", "true"],
            ["5", "rx_interaction_warning_level", "2"], ["6", "unrelated", "keep"],
            ["7", "unrelated", "also keep"], ["8", "enable_encounter_time", "true"]])
        # Simulate a crash after all writes but before persisting the mark.
        self.q(f"UPDATE {table} SET updateDate = NULL")
        run.ledger.clear()
        o19roles.roles_clinic_settings(run)
        self.assertEqual(self.q(f"SELECT COUNT(*), COUNT(updateDate) FROM {table}"), [["6", "0"]])
        self.q(f"UPDATE {self.dst}.Facility SET rxInteractionWarningLevel=5 WHERE enableGroupNotes=1")
        self.assertEqual(o19roles.clinic_settings(self.q, self.dst)["rx_interaction_warning_level"], "0")

    @patch.dict(o19roles.o19map_schema._DATA, format=6)
    def test_failed_clinic_insert_rolls_back_updates_and_duplicate_removal(self):
        self.create_clinic_tables()
        table = f"{self.dst}.SystemPreferences"
        self.q(f"""INSERT INTO {table} (name, value) VALUES
            ('Enable_Digital_Signatures','true'), ('enable_digital_signatures','true');
            ALTER TABLE {table} ADD CHECK (name <> 'enable_encounter_time')""")
        read = f"SELECT * FROM {table} ORDER BY id"
        before = self.q(read)
        run = self.clinic_run()
        with self.assertRaises(o19etl.QueryError):
            o19roles.roles_clinic_settings(run)
        self.assertNotIn("clinic_settings", run.ledger)
        self.assertEqual(self.q(read), before)

    @patch.dict(o19roles.o19map_schema._DATA, format=6)
    def test_overlapping_clinic_runs_fill_each_missing_preference_once(self):
        self.create_clinic_tables()
        start = Barrier(2, timeout=10)

        def reconcile():
            run = self.clinic_run()
            start.wait()
            o19roles.roles_clinic_settings(run)
            return run.ledger["clinic_settings"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            runs = [pool.submit(reconcile) for _ in range(2)]
            self.assertTrue(all(job.result() for job in runs))
        self.assertEqual(self.q(f"SELECT COUNT(*), COUNT(DISTINCT name) FROM {self.dst}.SystemPreferences"),
                         [["4", "4"]])
        # Even identical duplicates must fail verification under the table's collation.
        self.q(f"INSERT INTO {self.dst}.SystemPreferences (name, value) VALUES ('Enable_Group_Notes', 'true')")
        expected = o19roles.clinic_settings(self.q, self.dst)
        self.assertEqual(o19roles.clinic_settings_problems(self.q, self.dst, expected),
                         ["SystemPreferences: expected one row for enable_group_notes=true, found 2"])

    def test_transfer_digests_separate_distinct_stored_floats_with_the_same_display(self):
        columns = ["id", "dose"]
        types = {"id": "int", "dose": "float"}
        self.q("CREATE TABLE {0}.drugs (id INT PRIMARY KEY, dose FLOAT); "
               "CREATE TABLE {1}.drugs LIKE {0}.drugs; "
               "INSERT INTO {0}.drugs VALUES (1,1/3),(2,NULL),(3,0),(4,-1),"
               "(5,0.3333333730697632)".format(self.src, self.dst))
        dump = subprocess.check_output(["mariadb-dump"] + self.base[1:] + [
            "--single-transaction", "--skip-triggers", "--no-create-info", self.src, "drugs"])
        subprocess.run(self.base + [self.dst], input=dump, check=True)
        expected = self.q(pf.digest_sql(self.src, "drugs", columns, types))
        actual = o19digest.digest_sql(self.dst, "drugs", columns, types)
        # A repaired dump from a newer client can already match. Also exercise a
        # rounded staging value explicitly so the refusal holds on either client.
        source_values = self.q("SELECT id, dose + 0e0 FROM {0}.drugs ORDER BY id".format(self.src))
        restored_values = self.q("SELECT id, dose + 0e0 FROM {0}.drugs ORDER BY id".format(self.dst))
        self.assertEqual(self.q(actual) == expected, source_values == restored_values)
        self.assertNotEqual(source_values[0][1], source_values[4][1])
        self.q("UPDATE {0}.drugs SET dose=0.333333 WHERE id=1".format(self.dst))
        self.assertEqual(self.q("SELECT CONVERT(dose USING utf8mb4) FROM {0}.drugs WHERE id=1".format(self.src)),
                         self.q("SELECT CONVERT(dose USING utf8mb4) FROM {0}.drugs WHERE id=1".format(self.dst)))
        self.assertNotEqual(self.q(actual), expected)

    def diagnostics(self, mode="import", verbose=False, resume=False):
        return o19debug.Diagnostics(self.temp.name, o19import.append_private, verbose=verbose, mode=mode,
                                    resume=resume, version="test", manifest="test", timeout=0)

    def events(self):
        return [json.loads(line) for line in Path(self.temp.name, o19debug.FILENAME).read_text().splitlines()]

    def test_optional_dropped_columns_on_older_and_patched_sources(self):
        for table in ("document", "drugs", "favorites"):
            self.q(f"CREATE TABLE {self.src}.{table} (id INT PRIMARY KEY)")

        def assess():
            return pf.run_checks(lambda sql: self.q(f"USE {self.src}; " + sql), db_name=self.src)["findings"]

        # The other OSCAR tables are intentionally absent from this fixture.
        missing = assess()
        self.assertFalse(any(f["id"] == "B3-dropped-columns" for f in missing))
        self.assertNotIn("fileSignature", json.dumps(missing))
        self.assertNotIn("dispensingUnits", json.dumps(missing))

        for table, column, size in (("document", "fileSignature", 255),
                                    ("drugs", "dispensingUnits", 20), ("favorites", "dispensingUnits", 20)):
            self.q(f"ALTER TABLE {self.src}.{table} ADD `{column}` VARCHAR({size}); "
                   f"INSERT INTO {self.src}.{table} VALUES (1, NULL), (2, ''), (3, 'synthetic')")
        flagged, = [f for f in assess() if f["id"] == "B3-dropped-columns"]
        self.assertEqual(flagged["data"], {
            "document.fileSignature": 1, "drugs.dispensingUnits": 1, "favorites.dispensingUnits": 1})
        self.assertEqual(flagged["accept"], "dropped-columns")

    def test_audit_log_width_on_the_host_dry_run_and_before_copy(self):
        self.q("CREATE TABLE {0}.Log (id BIGINT PRIMARY KEY, data TEXT CHARACTER SET latin1); "
               "INSERT INTO {0}.Log VALUES (0, REPEAT(0x80, 65535)), (50001, 'last'); "
               "CREATE TABLE {1}.log (id BIGINT PRIMARY KEY, data MEDIUMTEXT CHARACTER SET utf8mb4)"
               .format(self.src, self.dst))
        queries = []
        etl_query = o19import.make_etl_query(self.base)

        def counted(sql):
            queries.append(sql)
            return etl_query(sql)

        ctx = {"state_dir": self.temp.name, "state": {}, "target_db": self.dst, "query": self.q,
               "query_etl": counted, "dry_run": True, "accepted": ["content-migration"], "province": "on",
               "diagnostics": self.diagnostics("dry-run"),
               "deploy_properties": str(self.deployed_properties)}

        def assess():
            with patch.object(pf, "run_checks", return_value={"schema_map_version": "test", "findings": []}), \
                    patch.object(o19import, "STAGING_SCHEMA", self.src):
                return o19import.run_p2(ctx)

        self.assertEqual(assess()["verdict"], "go")
        self.assertEqual(queries, [])
        self.assertEqual(self.q("SELECT LENGTH(CONVERT(data USING utf8mb4)) FROM {0}.Log WHERE id=0"
                                .format(self.src)), [["196605"]])
        self.q("ALTER TABLE {0}.Log MODIFY data MEDIUMTEXT CHARACTER SET latin1; "
               "UPDATE {0}.Log SET data=REPEAT(0x80, 6000000) WHERE id=50001".format(self.src))
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            report = assess()
        self.assertEqual((report["verdict"], report["exit_code"]), ("no-go", 2))
        finding, = report["findings"]
        self.assertNotIn("accept", finding)
        overflow = ("Log.data: 1 value(s) exceed the target limit of 16777215 bytes "
                    "(longest 18000000 bytes) — refusing to truncate. "
                    "First affected range (id 50000..50001)")
        self.assertEqual(finding["detail"], overflow)
        self.assertIn(overflow, errors.getvalue())
        self.assertIn(overflow, Path(self.temp.name, "preflight.txt").read_text(encoding="utf-8"))
        self.assertIn("preflight.txt", errors.getvalue())
        counts = [q for q in queries if "LENGTH(CONVERT(" in q]
        self.assertEqual(len(counts), 2)
        self.assertTrue(all(" AND s.`id` > " in q for q in counts))
        self.assertEqual(self.q("SELECT COUNT(*) FROM {0}.log".format(self.dst)), [["0"]])

        # An engine failure in a later range also withholds the verdict.
        def failed_read(sql):
            if "LENGTH(CONVERT(" in sql and "s.`id` > 49999" in sql:
                raise o19etl.QueryError('ERROR 1030 (HY000): Got error 168 from InnoDB')
            return etl_query(sql)
        ctx["query_etl"] = failed_read
        unreadable = assess()
        self.assertEqual(unreadable["exit_code"], 2)
        self.assertRegex(unreadable["findings"][0]["detail"], r"Log\.data \(id 50000\.\.50001\).*1030.*168")
        failed, = self.events()
        self.assertEqual((failed["phase"], failed["source_table"], failed["target_table"],
                          failed["first_id"], failed["last_id"]), ("P2", "Log", "log", 50000, 50001))
        self.assertEqual((failed["sqlstate"], failed["engine_errno"]), ("HY000", 168))
        self.assertEqual(self.q(failed["width_count_sql"]), [["1", "18000000"]])

        o19etl.normalize_table_case(self.q, self.src, ["Log"])
        src = o19etl.introspect_columns(self.q, self.src)
        dst = o19etl.introspect_columns(self.q, self.dst)
        entry, _ = o19etl.effective_entry("log", o19import.o19map_schema.TABLES["log"], src["log"])
        args = self.src, self.src + "_archive", src, dst, {"log": entry}, {}, "MigrationAdmin"
        problems = o19etl.etl_precheck_problems(ctx, self.q, etl_query, *args)
        self.assertTrue(any(p.startswith("log.data: 1 value(s)") for p in problems), problems)
        with self.assertRaisesRegex(o19etl.QueryError, r"log\.data \(id 50000\.\.50001\).*1030.*168"):
            o19etl.etl_precheck_problems(ctx, self.q, failed_read, *args)

    def test_preflight_keeps_completed_measurements_when_a_later_column_scan_fails(self):
        self.q(f"CREATE TABLE {self.src}.billing_on_header (provider_reg_num VARCHAR(300), specialty VARCHAR(300)); "
               f"INSERT INTO {self.src}.billing_on_header VALUES (REPEAT('x',270), '01'); "
               f"CREATE TABLE {self.dst}.billing_on_header (provider_reg_num VARCHAR(255), specialty VARCHAR(255))")

        def scan(sql):
            if "CHAR_LENGTH(s.`specialty`)" in sql:
                raise o19etl.QueryError("ERROR 1969 (70100): scan timed out")
            return self.q(sql)

        ctx = {"state_dir": self.temp.name, "state": {}, "target_db": self.dst, "query": self.q,
               "query_etl": scan, "dry_run": True, "accepted": [], "province": "on",
               "deploy_properties": str(self.deployed_properties)}
        errors = io.StringIO()
        with patch.object(pf, "run_checks", return_value={"schema_map_version": "test", "findings": []}), \
                patch.object(o19import, "STAGING_SCHEMA", self.src), contextlib.redirect_stderr(errors):
            report = o19import.run_p2(ctx)
        self.assertEqual(report["verdict"], "no-go")
        for output in (report["findings"][0]["detail"], errors.getvalue(),
                       Path(self.temp.name, "preflight.txt").read_text()):
            self.assertIn("provider_reg_num: 1 value(s) exceed the target limit of 255 characters "
                          "(longest 270 characters)", output)
            self.assertIn("billing_on_header.specialty could not be checked", output)
        self.assertNotIn("verified_width_sql", ctx)

    def test_width_report_keeps_an_overflow_after_a_later_column_read_fails(self):
        self.q(f"CREATE TABLE {self.src}.log (id INT PRIMARY KEY, data VARCHAR(20), details VARCHAR(20)); "
               f"INSERT INTO {self.src}.log VALUES (7, 'abcde', 'fghij'); "
               f"CREATE TABLE {self.dst}.log (id INT PRIMARY KEY, data VARCHAR(3), details VARCHAR(3))")
        query = o19import.make_etl_query(self.base)

        def failed_read(sql):
            if "CHAR_LENGTH(s.`details`)" in sql:
                raise o19etl.QueryError("ERROR 1030 (HY000): Got error 168 from InnoDB")
            return query(sql)

        ctx = {"state_dir": self.temp.name, "state": {}, "target_db": self.dst, "query": self.q,
               "query_etl": failed_read, "dry_run": True, "accepted": ["content-migration"], "province": "on",
               "deploy_properties": str(self.deployed_properties)}
        entry = {"class": "copy", "cols": ["id", "data", "details"], "chunk_by": "id"}
        errors = io.StringIO()
        with patch.object(pf, "run_checks", return_value={"schema_map_version": "test", "findings": []}), \
                patch.object(o19import, "STAGING_SCHEMA", self.src), \
                patch.object(o19import.o19map_schema, "TABLES", {"log": entry}), \
                contextlib.redirect_stderr(errors):
            report = o19import.run_p2(ctx)
        self.assertEqual((report["verdict"], report["exit_code"]), ("no-go", 2))
        finding, = report["findings"]
        lines = finding["detail"].splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("log.data: 1 value(s)"), lines)
        self.assertRegex(lines[1], r"^log\.details \(id 7\.\.7\).*1030.*168")
        saved = Path(self.temp.name, "preflight.txt").read_text(encoding="utf-8")
        for line in lines:
            self.assertIn(line, saved)
            self.assertIn(line, errors.getvalue())

    def rehearsal(self, accepted=(), rehearse=True, base=None, province="bc"):
        """The preflight of a dry run over the tables of this test, which are no whole clinic."""
        base = base or self.base
        ctx = {"state_dir": self.temp.name, "state": {}, "target_db": self.dst, "query": o19import.make_query(base[1:]),
               "query_etl": o19import.make_etl_query(base), "dry_run": True, "rehearse": rehearse, "accepted": {"no-content-digests", *accepted},
               "province": province, "deploy_properties": str(self.deployed_properties)}
        asked = {"schema_map_version": "test", "findings": [
            pf.finding("FAKE-sign-off", pf.BLOCKER, "a sign-off that is still missing", accept="dropped-columns")]}
        with patch.object(pf, "run_checks", return_value=asked), \
                patch.object(o19import, "STAGING_SCHEMA", self.src), contextlib.redirect_stdout(io.StringIO()), \
                patch.object(o19import, "log", side_effect=o19import.log) as said, \
                patch("carlos_ctl.util.log", side_effect=said):
            report = o19import.run_p2(ctx)
        self.said = [call.args[0] for call in said.call_args_list]
        return report

    def test_rourke_2009_keeps_nulls_and_detects_answers_absent_from_the_bc_source(self):
        table = o19forms.R2009
        entry = o19import.o19map_schema.PROFILES["bc"]["TABLES"][table]
        common, bc, absent = "p1_2ndhandsmoke", "p1_stoolUrine1wNo", "p1_stoolUrine1wNotDiscussed"
        # Exercise the complete BC destination map with a small source. Only
        # the header and two flags carry data, all other answers must stay NULL.
        header = ("ID INT PRIMARY KEY, demographic_no INT, provider_no VARCHAR(6), "
                  "formCreated DATE, formEdited DATETIME")
        for db in (self.src, self.dst):
            self.q(f"CREATE TABLE {db}.demographic (demographic_no INT PRIMARY KEY); "
                   f"INSERT INTO {db}.demographic VALUES (42)")
        flags = ", ".join(f"`{name}` TINYINT(1)" for name in entry["cols"][5:])
        self.q(f"CREATE TABLE {self.src}.{table} ({header}, {common} TINYINT(1), {bc} TINYINT(1)); "
               f"CREATE TABLE {self.dst}.{table} ({header}, {flags}) ENGINE=MyISAM; "
               f"INSERT INTO {self.src}.{table} (ID, demographic_no, {common}, {bc}) VALUES "
               "(1,42,NULL,7), (2,42,0,1), (3,42,1,0), (4,42,7,NULL)")
        src = o19etl.introspect_columns(self.q, self.src)
        dst = o19etl.introspect_columns(self.q, self.dst)
        self.assertTrue(dst[table][common]["primitive"])
        self.assertTrue(dst[table][absent]["primitive"])
        checks = src, dst, {table: entry}, "bc"
        self.assertEqual(o19forms.precheck(self.q, self.src, *checks), [])
        effective, _ = o19etl.effective_entry(table, entry, src[table])
        self.q(o19etl.copy_statement(table, effective, self.src, self.dst, dst[table]))
        self.assertEqual(self.q(f"SELECT {common}, {bc}, {absent} FROM {self.dst}.{table} ORDER BY ID"),
                         [["NULL", "7", "NULL"], ["0", "1", "NULL"],
                          ["1", "0", "NULL"], ["7", "NULL", "NULL"]])

        def committed():
            return o19forms.committed_copy(self.q, self.src, self.dst, table, src[table],
                                           started=True, destination=dst[table])

        self.assertTrue(committed())
        self.assertEqual(o19forms.verify(self.q, self.src, self.dst, *checks),
                         ([table + ": all native form values match"], []))
        for field, reason in ((common, "missing or changed"), (absent, "absent from the source")):
            with self.subTest(field=field):
                self.q(f"UPDATE {self.dst}.{table} SET {field}=0 WHERE ID=1")
                with self.assertRaises(ValueError):
                    committed()
                ok, bad = o19forms.verify(self.q, self.src, self.dst, *checks)
                self.assertEqual(ok, [])
                self.assertIn(reason, bad[0])
                self.q(f"UPDATE {self.dst}.{table} SET {field}=NULL WHERE ID=1")

    def test_a_dry_run_names_what_would_stop_the_copy(self):
        # The database of OSCAR 19 for BC creates another edition of this form. A clinic with saved
        # records must learn it from the dry run, not on the day of the change-over.
        self.q("CREATE TABLE {0}.formRourke2009 (ID INT PRIMARY KEY, c_pName VARCHAR(60), only_there TINYINT); "
               "CREATE TABLE {1}.formRourke2009 (ID INT PRIMARY KEY, c_pName VARCHAR(60)); "
               "CREATE TABLE {0}.appointment (appointment_no INT PRIMARY KEY, duration VARCHAR(10)); "
               "CREATE TABLE {1}.appointment (appointment_no INT PRIMARY KEY, duration INT)".format(self.src, self.dst))
        entries = {"formRourke2009": {"class": "copy", "cols": ["ID", "c_pName"], "twin_exempt": "FAKE"},
                   "appointment": {"class": "copy", "cols": ["appointment_no", "duration"]}}
        with patch.object(o19import.o19map_schema, "TABLES", entries):
            clean = self.rehearsal()
            self.assertEqual([f["id"] for f in clean["findings"]], ["FAKE-sign-off", "content-digests"])
            self.assertEqual(clean["exit_code"], 1)
            self.q("INSERT INTO {0}.formRourke2009 VALUES (1, 'FAKE-Child', NULL); "
                   "INSERT INTO {0}.appointment VALUES (1, 'FAKE-word')".format(self.src))
            before = self.q("SELECT * FROM {0}.formRourke2009".format(self.src))
            report = self.rehearsal()
            self.assertEqual(len([line for line in self.said if "checks before the copy" in line]), 4, self.said)
            silent = self.rehearsal(rehearse=False)
        self.assertEqual((report["verdict"], report["exit_code"]), ("no-go", 2))
        self.assertFalse([line for line in self.said if "checks before the copy" in line])
        found, = [f for f in report["findings"] if f["id"] == "copy-checks"]
        self.assertNotIn("accept", found)
        lines = found["detail"].splitlines()
        self.assertEqual(len(lines), 2, lines)
        self.assertRegex(lines[0], "^formRourke2009: the source has 1 saved .* 1 column.s. that CARLOS does not have")
        self.assertRegex(lines[1], r"^appointment\.duration: 1 non-numeric value")
        saved = Path(self.temp.name, "preflight.txt").read_text(encoding="utf-8")
        self.assertNotIn("FAKE-Child", saved + found["detail"])
        self.assertEqual(self.q("SELECT * FROM {0}.formRourke2009".format(self.src)), before)
        self.assertEqual(self.q("SELECT COUNT(*) FROM {0}.formRourke2009".format(self.dst)), [["0"]])
        self.assertNotIn("copy-checks", [f["id"] for f in silent["findings"]])

    def test_a_dry_run_counts_the_answers_that_are_archived(self):
        # Neither edition nor a lost form stops the import. The names of the tables are those of a clinic on Windows.
        self.q("; ".join("CREATE TABLE {0}.demographic (demographic_no INT PRIMARY KEY); "
                         "CREATE TABLE {0}.{1} (ID INT(10) PRIMARY KEY, demographic_no INT(10)); "
                         "CREATE TABLE {0}.form_boolean_value (form_name VARCHAR(50), form_id INT(10), field_name VARCHAR(50), "
                         "value TINYINT(1), PRIMARY KEY (form_name, form_id, field_name))".format(db, name)
                         for db, name in ((self.src, "formrourke2017"), (self.dst, "formRourke2017")))
               + "; INSERT INTO {0}.demographic VALUES (41); INSERT INTO {0}.formrourke2017 VALUES (1, 41); "
                 "INSERT INTO {0}.form_boolean_value VALUES ('formRourke2017', 1, 'FAKE-a', 1), ('formRourke2017', 1, 'FAKE-b', 0)"
                 .format(self.src))
        entries = {"formRourke2017": {"class": "copy", "native_form": "verbatim-v1", "cols": ["ID", "demographic_no"]},
                   "form_boolean_value": {"class": "copy", "native_form": "verbatim-v1",
                                          "cols": ["form_name", "form_id", "field_name", "value"]}}
        with patch.object(o19import.o19map_schema, "TABLES", entries), \
                patch.dict(o19forms.SIZES, {"formRourke2017": 2}):
            for province in ("on", "bc"):
                with self.subTest(province=province):
                    clean = self.rehearsal(province=province)
                    self.assertEqual([f["id"] for f in clean["findings"]], ["FAKE-sign-off", "content-digests"])
                    self.q("INSERT INTO {0}.form_boolean_value VALUES ('formRourke2020', 1, 'FAKE-a', 1), "
                           "('formRourke2020', 2, 'FAKE-a', 1), ('formRourke2017', 9, 'FAKE-a', 1)".format(self.src))
                    for rehearse in (True, False):
                        report = self.rehearsal(rehearse=rehearse, province=province)
                        self.assertNotIn("copy-checks", [f["id"] for f in report["findings"]])
                        found, = [f for f in report["findings"] if f["id"] == "form-answers-archived"]
                        self.assertEqual(found["severity"], "advisory")
                        self.assertEqual(found["title"], "3 saved answer(s) belong to no form that the import copies")
                        self.assertEqual(found["detail"].splitlines()[:2], [
                            "form_boolean_value: 1 answer(s) under formRourke2017 without their saved form",
                            "form_boolean_value: 2 answer(s) under the form name formRourke2020"])
                        self.assertNotIn("FAKE-a", Path(self.temp.name, "preflight.txt").read_text(encoding="utf-8"))
                    details = Path(self.temp.name, o19forms.UNLINKED)
                    self.assertEqual(details.read_text(encoding="utf-8"), "clean\n")

                    # A saved form without its patient does stop it. The file for root names the record.
                    self.q("INSERT INTO {0}.formrourke2017 VALUES (7, 990099)".format(self.src))
                    report = self.rehearsal(province=province)
                    self.assertEqual((report["verdict"], report["exit_code"]), ("no-go", 2))
                    found, = [f for f in report["findings"] if f["id"] == "copy-checks"]
                    self.assertNotIn("accept", found)
                    lines = found["detail"].splitlines()
                    self.assertEqual(len(lines), 2, lines)
                    self.assertEqual(lines[0], "formRourke2017: 1 invalid form, patient or answer links")
                    self.assertIn(str(details), lines[1])
                    self.assertEqual(details.read_text(encoding="utf-8"),
                                     "formRourke2017: form 7, patient number 990099: this patient is not in the source\n")
                    self.assertEqual(details.stat().st_mode & 0o777, 0o600)
                    for name in ("preflight.txt", "preflight.json", "report.txt"):
                        self.assertNotIn("990099", Path(self.temp.name, name).read_text(encoding="utf-8"))
                    self.assertNotIn("990099", " ".join(self.said))
                    self.q("DELETE FROM {0}.formrourke2017 WHERE ID = 7".format(self.src))
                    self.q("DELETE FROM {0}.form_boolean_value WHERE form_name <> 'formRourke2017' OR form_id = 9".format(self.src))
            self.q("ALTER TABLE {0}.form_boolean_value DROP PRIMARY KEY, DROP COLUMN field_name".format(self.src))
            report = self.rehearsal()
        self.assertIn("could not be counted", [f for f in report["findings"] if f["id"] == "form-answers-archived"][0]["title"])
        self.assertIn("form_boolean_value: source, manifest and destination columns must match exactly",
                      [f for f in report["findings"] if f["id"] == "copy-checks"][0]["detail"])

    def test_a_dry_run_only_reads(self):
        # The account of this run can read the two databases and nothing else: no table, no temporary table,
        # no archive database, no rename. A clinic on Windows writes every table name in small letters.
        self.q("CREATE TABLE {0}.formrourke2009 (ID INT PRIMARY KEY, only_there TINYINT); "
               "CREATE TABLE {1}.formRourke2009 (ID INT PRIMARY KEY); "
               "CREATE TABLE {0}.allergies (id INT PRIMARY KEY, note VARCHAR(20), gone INT); "
               "CREATE TABLE {1}.allergies (id INT PRIMARY KEY, note VARCHAR(20)); "
               "INSERT INTO {0}.formrourke2009 VALUES (1, NULL); INSERT INTO {0}.allergies VALUES (1, 'FAKE', 1); "
               "CREATE USER '{2}'@localhost; GRANT BINLOG ADMIN ON *.* TO '{2}'@localhost; "
               "GRANT SELECT ON {0}.* TO '{2}'@localhost; GRANT SELECT ON {1}.* TO '{2}'@localhost"
               .format(self.src, self.dst, "nf_ctl_" + self.src[-20:]))
        user = "nf_ctl_" + self.src[-20:]
        self.addCleanup(self.q, "DROP USER '{0}'@localhost".format(user))
        reader = ["--user=" + user if arg == "--user=root" else arg for arg in self.base]
        with self.assertRaisesRegex(RuntimeError, "denied"):
            o19import.make_etl_query(reader)("CREATE TEMPORARY TABLE {0}.t (id INT)".format(self.dst))
        entries = {"formRourke2009": {"class": "copy", "cols": ["ID"], "twin_exempt": "FAKE"},
                   "allergies": {"class": "copy", "cols": ["id", "note"], "src_only": ["gone"], "charset_scan": ["note"]}}

        def content():
            # UPDATE_TIME would not do: it is empty again when the server drops a table from its cache
            tables = self.q("SELECT CONCAT(TABLE_SCHEMA, '.', TABLE_NAME), CREATE_TIME FROM information_schema.TABLES "
                            "WHERE TABLE_SCHEMA IN ('{0}', '{1}') ORDER BY 1".format(self.src, self.dst))
            return tables, self.q("CHECKSUM TABLE " + ", ".join(name for name, _ in tables))
        before = content()
        self.assertEqual(len(before[1]), 4)
        with patch.object(o19import.o19map_schema, "TABLES", entries):
            report = self.rehearsal(base=reader)
        self.assertEqual(content(), before)
        found, = [f for f in report["findings"] if f["id"] == "copy-checks"]
        self.assertRegex(found["detail"], "^formRourke2009: the source has 1 saved")
        self.assertEqual(len(found["detail"].splitlines()), 1, found["detail"])
        self.assertFalse(Path(self.temp.name, "etl-progress.json").exists())

    def test_a_dry_run_refuses_to_send_a_statement_that_writes(self):
        sent = []
        read = o19etl.reader(sent.append, "stage", {"Consent": "consent"})
        read("SELECT * FROM `stage`.`Consent` s JOIN `stage`.other o JOIN `live`.`Consent` c")
        self.assertEqual(sent, ["SELECT * FROM `stage`.`consent` s JOIN `stage`.`other` o JOIN `live`.`Consent` c"])
        for sql in ("CREATE TEMPORARY TABLE t (id INT)", "RENAME TABLE a TO b", "SET @x = 1"):
            with self.assertRaises(RuntimeError):
                read(sql)
        self.assertEqual(len(sent), 1)

    def test_a_dry_run_lists_the_sign_off_for_a_dump_that_nobody_measured(self):
        with patch.object(o19import.o19map_schema, "TABLES", {}):
            report = self.rehearsal()
            found, = [f for f in report["findings"] if f["id"] == "content-digests"]
            self.assertEqual((found["accept"], report["acknowledged"]), ("no-content-digests", ["content-digests"]))
            with patch.object(o19import, "content_transfer_check", return_value={
                    "status": "compared", "summary": "FAKE", "failed": [["allergies", "differs"]], "unverified": [["log", "denied"]]}):
                report = self.rehearsal()
        self.assertEqual(report["required_accepts"], ["content-transfer", "dropped-columns"])
        self.assertEqual(report["exit_code"], 1)

    def test_a_dry_run_counts_the_consent_records_that_need_a_review(self):
        self.q("CREATE TABLE {0}.consent (id INT PRIMARY KEY, demographic_no INT, consent_type_id INT, "
               "`explicit` TINYINT, optout TINYINT, deleted TINYINT)".format(self.src))
        ctx = {"src_schema": self.src, "query": self.q}
        self.assertEqual(o19etl.consent_review_count(ctx), 0)
        # 1 to 3: one patient and type, two are too many. 4: deleted. 5: another patient. 6: no decision. 7: no patient.
        self.q("INSERT INTO {0}.consent VALUES (1, 1, 1, 1, 0, 0), (2, 1, 1, 1, 0, 0), (3, 1, 1, 1, 1, 0), "
               "(4, 1, 1, 1, 0, 1), (5, 2, 1, 1, 0, 0), (6, 3, 1, 1, NULL, 0), (7, NULL, 1, 1, 0, 0), "
               "(8, NULL, 1, 1, 0, 0)".format(self.src))
        self.assertEqual(o19etl.consent_review_count(ctx), 3)
        with patch.object(o19import, "STAGING_SCHEMA", self.src):
            found, = o19import.consent_review_findings(ctx)
        self.assertEqual((found["severity"], found["title"]), ("advisory", "at least 3 consent record(s) need a privacy review"))

    def test_a_dry_run_says_when_the_checks_before_the_copy_fail(self):
        with patch.object(o19etl, "copy_refusals", side_effect=o19etl.QueryError("ERROR 1030 (HY000): FAKE")):
            report = self.rehearsal()
        self.assertEqual(report["exit_code"], 2)
        self.assertIn("could not be made", [f for f in report["findings"] if f["id"] == "copy-checks"][0]["title"])

    def test_text_foreign_key_width_is_checked_when_its_parent_map_exists(self):
        for db in (self.src, self.dst):
            self.q("CREATE TABLE {0}.validations (id INT PRIMARY KEY); "
                   "CREATE TABLE {0}.measurementType (validation VARCHAR(100) NOT NULL)".format(db))
        ctx = {"query": self.q, "query_etl": o19import.make_etl_query(self.base), "target_db": self.dst}
        names = {"validations": "validations", "measurementtype": "measurementType"}
        findings = []
        with patch.object(o19import, "STAGING_SCHEMA", self.src):
            self.assertEqual(o19import.preflight_width_problems(ctx, names, findings, None), [])
            self.assertEqual(findings, [])
            self.q("ALTER TABLE {0}.measurementType MODIFY validation VARCHAR(200) NOT NULL; "
                   "INSERT INTO {0}.measurementType VALUES (CONCAT(REPEAT('0',100),'7'))".format(self.src))
            self.assertEqual(o19import.preflight_width_problems(ctx, names, findings, None), [])
        self.assertEqual(findings[0]["data"], ["measurementType.validation"])
        dst = o19etl.introspect_columns(self.q, self.dst)["measurementType"]
        src = o19etl.introspect_columns(self.q, self.src)["measurementType"]
        entry = dict(o19import.o19map_schema.TABLES["measurementType"], cols=["validation"])
        args = ctx["query_etl"], "measurementType", entry, self.src, dst, src
        self.q("CREATE TABLE {0}.validations__idmap (old_id BIGINT PRIMARY KEY, new_id BIGINT NOT NULL)"
               .format(self.dst))
        self.assertIn("1 value(s)", o19etl.width_problems(*args, archive_schema=self.dst)[0])
        self.q("INSERT INTO {0}.validations__idmap VALUES (7,23)".format(self.dst))
        self.assertEqual(o19etl.width_problems(*args, archive_schema=self.dst), [])

    def test_audit_log_resume_and_final_verification_cover_all_ranges(self):
        for schema in (self.src, self.dst):
            self.q("CREATE TABLE {0}.log (id BIGINT PRIMARY KEY, data TEXT)".format(schema))
        self.q("INSERT INTO {0}.log VALUES (-1, NULL), (0,'first'), (49998,'edge'), (50000,'last')"
               .format(self.src))
        src = o19etl.introspect_columns(self.q, self.src)
        dst = o19etl.introspect_columns(self.q, self.dst)
        entry, _ = o19etl.effective_entry("log", o19import.o19map_schema.TABLES["log"], src["log"])
        state = {}
        progress = {"tables": {"log": state}}
        query = o19import.make_etl_query(self.base)

        def interrupted(sql):
            if " JOIN " in sql and "s.`id` > 49998" in sql:
                raise o19etl.QueryError("ERROR 1030: Got error 168 from InnoDB")
            return query(sql)

        run = SimpleNamespace(query=interrupted, plain=self.q, src=self.src, dst=self.dst, arch=self.src,
                              state_dir=self.temp.name, progress=progress, counts={"copy": 0},
                              seed_group=set(), admin_user=None, admin_pn=None,
                              src_info=src, diagnostics=self.diagnostics())
        with self.assertRaisesRegex(o19etl.QueryError, r"log \(id 49999\.\.50000\).*1030.*168"):
            o19etl.etl_copy_table(run, "log", entry, state, dst["log"], set())
        self.assertEqual(o19etl.load_progress(self.temp.name)["tables"]["log"], {"started": True, "done_through": 49998})
        failed, = self.events()
        self.assertEqual((failed["phase"], failed["operation"], failed["checkpoint_through"]),
                         ("P4", "verify copied values before checkpoint", 49998))
        self.assertEqual(failed["source_column_by_target"], {"id": "id", "data": "data"})
        run.query = query
        run.diagnostics = self.diagnostics(verbose=True, resume=True)
        o19etl.etl_copy_table(run, "log", entry, state, dst["log"], set())
        self.assertTrue(state["done"])
        retried = [e for e in self.events() if e["event"] == "started" and "first_id" in e]
        self.assertEqual([e["operation"] for e in retried], ["clear unconfirmed range on resume", "insert copied rows",
                                                              "verify copied values before checkpoint"])
        self.assertTrue(all(e["resume"] and e["first_id"] == 49999 and e["last_id"] == 50000 for e in retried))
        args = self.src, self.dst, src, dst
        self.assertEqual(o19etl.copy_content_parity(query, *args)[1], [])
        ok, bad = o19etl.copy_content_parity(interrupted, *args, diagnostics=run.diagnostics)
        self.assertFalse(ok)
        self.assertRegex(bad[0], r"id 49999\.\.50000.*1030.*168")
        final = self.events()[-1]
        self.assertEqual((final["phase"], final["operation"], final["event"], final["engine_errno"]),
                         ("P7", "compare copied values", "failed", 168))
        # Same row count, but one changed value and one missing twin.
        self.q("UPDATE {0}.log SET data='changed' WHERE id=49998; "
               "UPDATE {0}.log SET id=50001 WHERE id=50000".format(self.dst))
        details = []
        ok, bad = o19etl.copy_content_parity(query, *args, details=details)
        self.assertFalse(ok)
        self.assertIn("log: 2 copied row(s)", bad[0])
        self.assertIn("id=49998", details[0])
        self.assertIn("id=50000", details[1])

        def blocked_detail(sql):
            if " JOIN " in sql and " LIMIT " in sql and not sql.startswith("SELECT COUNT("):
                raise o19etl.QueryError("ERROR 1030 (HY000): Got error 168 from InnoDB")
            return query(sql)

        missing_details = []
        self.assertEqual(o19etl.copy_content_parity(blocked_detail, *args, details=missing_details,
                                                   diagnostics=run.diagnostics)[1], bad)
        self.assertTrue(all("keys unavailable" in line for line in missing_details))
        failed_details = [e for e in self.events() if e.get("operation") == "collect mismatch details"
                          and e["event"] == "failed"]
        self.assertEqual([(e["first_id"], e["engine_errno"]) for e in failed_details], [(-1, 168), (49999, 168)])

    def test_hrm_and_chart_file_ownership_use_exact_linux_names(self):
        for schema, table, charset in ((self.src, "hrmDOCUMENT", "latin1"), (self.dst, "HRMDocument", "utf8mb4")):
            self.q(f"CREATE TABLE `{schema}`.`{table}` (id INT PRIMARY KEY, reportFile VARCHAR(255)) "
                   f"DEFAULT CHARSET={charset} COLLATE={charset}_{'swedish_ci' if charset == 'latin1' else 'general_ci'}")
            self.q(f"INSERT INTO `{schema}`.`{table}` VALUES "
                   "(1, '/HRM/A/café.hl7'), (2, '/HRM/a/café.hl7'), "
                   "(3, '/2010/Report.hl7'), (4, '/2020/report.hl7'), "
                   "(5, '/2012/Cafe.hl7'), (6, '/2013/Café.hl7')")
        self.assertEqual(self.q(o19docs.hrm_basename_twins_sql(self.dst)), [["café.hl7", "2"]])
        problems = o19docs.source_hrm_basename_problems(self.q, self.src, "hrmDOCUMENT", self.dst)
        self.assertEqual(len(problems), 1)
        self.assertIn("'café.hl7': 2 distinct source paths", problems[0])

        self.q(f"CREATE TABLE `{self.dst}`.document (docfilename VARCHAR(255)) "
               "DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci")
        self.q(f"INSERT INTO `{self.dst}`.document VALUES "
               "(NULL), (''), (' '), ('Resume.pdf'), ('resume.pdf'), ('résumé.pdf'), ('resume.pdf ')")
        self.assertEqual(o19docs.claimed_document_names(self.q, self.dst),
                         {" ", "Resume.pdf", "resume.pdf", "résumé.pdf", "resume.pdf "})

    def test_document_notice_resumes_and_preserves_exact_document_parity(self):
        for schema in (self.src, self.dst):
            self.q("CREATE TABLE {0}.document (document_no INT PRIMARY KEY, docfilename VARCHAR(255), "
                   "contenttype VARCHAR(255), number_of_pages INT, docdesc VARCHAR(255)); "
                   "INSERT INTO {0}.document VALUES(1,'present.pdf','application/pdf',2,'Original'), "
                   "(9,'source-scan.tiff','image/tiff',6,'Historic scan')".format(o19etl.ident(schema)))
        self.q("CREATE TABLE {0}.HRMDocument (id INT PRIMARY KEY, reportFile VARCHAR(255)); "
               "CREATE TABLE {0}.eform (fid INT PRIMARY KEY, form_name VARCHAR(255), form_html TEXT)"
               .format(o19etl.ident(self.dst)))
        state_dir = Path(self.temp.name, "state")
        state_dir.mkdir()
        documents_root = Path(self.temp.name, "documents")
        ctx_root = documents_root / o19docs.TARGET_CTX
        ctx_root.mkdir(parents=True)
        archive = make_tar(str(Path(self.temp.name, "source.tar.gz")),
                           {"document/present.pdf": "Original synthetic source bytes"})
        ctx = {"state_dir": str(state_dir), "state": {"phases": {}}, "query": self.q,
               "documents_root": str(documents_root), "documents": archive,
               "accepted": [], "dev_target": True, "target_db": self.dst,
               "archive_schema": self.src + "_archive"}
        with patch.object(o19import, "STAGING_SCHEMA", self.src):
            with self.assertRaises(SystemExit):
                o19docs.run_docs(ctx)
            ctx["accepted"] = [o19docs.MISSING_DOCUMENTS_ACCEPT]
            original_path = ctx_root / "document" / "source-scan.tiff"
            original_path.write_bytes(b"Recovered file")
            with self.assertRaises(SystemExit):
                o19docs.run_docs(ctx)
            self.assertEqual(original_path.read_bytes(), b"Recovered file")
            original_path.unlink()
            o19docs.run_docs(ctx)
            notice = ctx_root / "document" / o19docs.placeholder_name(9)
            inode = notice.stat().st_ino
            ctx["state"]["phases"]["documents"]["status"] = "in-progress"
            o19docs.run_docs(ctx)
            self.assertEqual(notice.stat().st_ino, inode)

        name = o19docs.placeholder_name(9)
        values = self.q("SELECT docfilename, contenttype, number_of_pages, docdesc "
                        "FROM {0}.document ORDER BY document_no".format(o19etl.ident(self.dst)))
        self.assertEqual(values, [["present.pdf", "application/pdf", "2", "Original"],
                                  [name, "application/pdf", "1", "Historic scan"]])
        self.assertEqual((ctx_root / "document" / "present.pdf").read_text(),
                         "Original synthetic source bytes")
        self.assertTrue(o19docs.is_placeholder(str(notice)))
        self.assertIn("Source document unavailable", notice.read_bytes().decode("ascii"))
        self.assertEqual(ctx["state"]["phases"]["documents"]["placeholders"], 1)
        self.assertIn("source-scan.tiff", (state_dir / "documents-details.txt").read_text())

        overrides = {"document": (o19docs.placeholder_predicate([9], "s"),
                                  o19docs.placeholder_values("s"))}
        source_columns = o19etl.introspect_columns(self.q, self.src)
        target_columns = o19etl.introspect_columns(self.q, self.dst)
        args = self.q, self.src, self.dst, source_columns, target_columns
        ok, bad = o19etl.copy_content_parity(*args, post_copy=overrides)
        self.assertEqual(bad, [])
        self.assertIn("document (copy): copied values and the documented post-copy changes match", ok)
        self.q("UPDATE {0}.document SET docdesc='Changed' WHERE document_no=9"
               .format(o19etl.ident(self.dst)))
        _ok, bad = o19etl.copy_content_parity(*args, post_copy=overrides)
        self.assertTrue(any("document: 1 copied row(s)" in finding for finding in bad))

        notice.write_bytes(b"Something else")
        problems, _lines, _private = o19docs.reconcile(
            self.q, self.dst, str(ctx_root), {"present.pdf"}, placeholders={9: "source-scan.tiff"})
        self.assertTrue(any("differs from the generated notice" in problem for problem in problems))

    def test_plain_and_etl_queries_pin_utc_for_temporal_conversions(self):
        base = self.base + ["--init-command=SET time_zone='+05:30'"]
        for query in (o19import.make_query(base[1:]), o19import.make_etl_query(base)):
            with self.subTest(query=query):
                self.assertEqual(query("SELECT @@session.time_zone"), [["+00:00"]])
                query("CREATE TABLE `{0}`.utc_value (value TIMESTAMP)".format(self.dst))
                try:
                    query("INSERT INTO `{0}`.utc_value SELECT CAST('2026-01-02 03:04:05' AS DATETIME)".format(self.dst))
                    self.assertEqual(self.q("SET time_zone='+00:00'; SELECT value FROM `{0}`.utc_value".format(self.dst)),
                                     [["2026-01-02 03:04:05"]])
                finally:
                    query("DROP TABLE `{0}`.utc_value".format(self.dst))

    def test_preservation_stream_pins_utc_and_keeps_statement_timeout(self):
        base = self.base[1:] + ["--init-command=SET time_zone='+05:30'"]
        stream = o19import.make_row_stream(base, statement_timeout=12)
        self.assertEqual(list(stream("SELECT @@session.time_zone, @@session.collation_connection, @@session.max_statement_time")),
                         [["+00:00", "utf8mb4_general_ci", "12.000000"]])
        self.q("CREATE TABLE `{0}`.utc_value (value TIMESTAMP); SET time_zone='+00:00'; "
               "INSERT INTO `{0}`.utc_value VALUES('2026-01-02 03:04:05')".format(self.src))
        self.assertEqual(list(stream("SELECT value FROM `{0}`.utc_value".format(self.src))),
                         [["2026-01-02 03:04:05"]])

    # The columns of two tables of OSCAR 19 for BC that an import archives, by type and number.
    WIDE = {
        "formIntakeHx": [("int(10) NOT NULL", 2), ("int(10)", 1), ("date", 1), ("timestamp NULL", 1), ("text(50)", 35),
                         ("tinyint(1)", 8), ("text(50)", 98), ("text", 1), ("text(50)", 85), ("text(250)", 6), ("text(50)", 4),
                         ("text", 15), ("text(50)", 19), ("text", 18)],
        "formovulation": [("bigint(11) NOT NULL", 2), ("bigint(11)", 1), ("date", 1), ("timestamp NULL", 1), ("text(30)", 2),
                          ("text(16)", 1), ("text(24)", 1), ("text(18)", 3), ("text(24)", 19), ("text(255)", 4), ("text(24)", 6),
                          ("char(3)", 1), ("text(5)", 3), ("text(24)", 18), ("text(16)", 12), ("text(8)", 12), ("text(12)", 72),
                          ("text(8)", 72), ("text(24)", 72), ("text(12)", 12), ("text(255)", 49)]}

    def exported(self, table, base=None):
        """The lines of the CSV of one archived table, written as P5 writes it."""
        out = Path(self.temp.name, "export")
        base = base or self.base[1:]
        o19docs.export_archive_csv(o19import.make_query(base), self.src, str(out), stream=o19import.make_row_stream(base))
        with open(out / (table + ".csv"), encoding="utf-8", newline="") as fh:
            return list(csv.reader(fh))

    def test_archived_tables_with_hundreds_of_texts_are_exported(self):
        # MariaDB refuses to sort by so many texts with the 4 MB of the packaged server, also when the
        # table has no row. The account may only read: a value for the own session needs no right.
        user = "nf_ctl_" + self.src[-20:]
        self.q("CREATE USER '{1}'@localhost; GRANT SELECT ON {0}.* TO '{1}'@localhost".format(self.src, user))
        self.addCleanup(self.q, "DROP USER '{0}'@localhost".format(user))
        reader = ["--user=" + user if arg == "--user=root" else arg for arg in self.base[1:]]
        self.assertEqual(o19import.make_query(reader)("SELECT CURRENT_USER()"), [[user + "@localhost"]])
        shared = self.q("SELECT @@GLOBAL.sort_buffer_size")
        late = ["FAKE " + "x" * 1500 + end for end in ("a", "b", "c")]
        for table, runs in self.WIDE.items():
            types = [kind for kind, number in runs for _ in range(number)]
            names = ["ID", "demographic_no", "provider_no"] + ["c{0}".format(n) for n in range(3, len(types))]
            self.assertEqual(len(types), {"formIntakeHx": 294, "formovulation": 364}[table])
            self.q("SET SESSION innodb_strict_mode=0; CREATE TABLE {0}.{1} ({2}, PRIMARY KEY (ID)) DEFAULT CHARSET=utf8mb3".format(
                self.src, table, ", ".join(name + " " + kind for name, kind in zip(names, types))))
            old = "SET SESSION sort_buffer_size=4194304; SELECT * FROM {0}.{1} ORDER BY {2}".format(self.src, table, ", ".join(names))
            with self.subTest(table=table):
                with self.assertRaisesRegex(RuntimeError, "ERROR 1038"):
                    o19import.make_query(reader)(old)
                self.assertEqual(self.exported(table, reader), [names])
                last = names[-1]
                self.q("ALTER TABLE {0}.{1} MODIFY {2} text; INSERT INTO {0}.{1} (ID, demographic_no, {2}) VALUES "
                       "(3, 41, '{3}'), (1, 41, '{4}'), (2, 41, '{5}')".format(self.src, table, last, *late))
                rows = self.exported(table, reader)
                self.assertEqual([(row[0], row[-1]) for row in rows[1:]], [("1", late[1]), ("2", late[2]), ("3", late[0])])
        self.assertEqual(self.q("SELECT @@GLOBAL.sort_buffer_size"), shared)

    def test_the_export_of_a_narrow_table_keeps_its_order(self):
        # The order by all columns is the order of the clinic's earlier file. Rows that MariaDB finds
        # equal had none; they now have one, whatever the order in which they were stored.
        self.q("CREATE TABLE {0}.narrow (ID INT, note TEXT, kind VARCHAR(20), at DATE) DEFAULT CHARSET=utf8mb3".format(self.src))
        rows = [[str(n % 7), "FAKE " + note, kind, day] for n, (note, kind, day) in enumerate(
            (note, kind, day) for note in ("b", "a", "", "é") for kind in ("z", "y") for day in ("2020-01-02", "2019-05-06"))]
        def fill(values):
            self.q("SET NAMES utf8mb4; TRUNCATE {0}.narrow; INSERT INTO {0}.narrow VALUES {1}".format(
                self.src, ", ".join("({0}, '{1}', '{2}', '{3}')".format(*row) for row in values)))
        fill(rows)
        before = o19import.make_query(self.base[1:])("SELECT * FROM {0}.narrow ORDER BY 1, 2, 3, 4".format(self.src))
        self.assertEqual(len(before), 16)
        self.assertEqual(self.exported("narrow")[1:], before)
        same = [["1", "FAKE " + "x" * 1500 + end, "z", "2020-01-02"] for end in "cab"] + [["1", "FAKE", kind, "2020-01-02"] for kind in "Zz"]
        found = []
        for values in (same, same[::-1], same[2:] + same[:2]):
            fill(values)
            found.append(self.exported("narrow")[1:])
        self.assertEqual(sorted(found[0]), sorted(same))
        self.assertEqual(found[1:], found[:1] * 2)

    def test_dump_cannot_disable_note_diagnostics(self):
        import io
        source = b"/*!40111 SET @OLD_SQL_NOTES=@@SQL_NOTES, SQL_NOTES=0 */; SELECT @@session.sql_notes;"
        restored = b"".join(o19sources.restore_chunks(io.BytesIO(source))).decode()
        self.assertEqual(self.q(restored), [["1"]])

    def test_staging_refuses_note_level_decimal_truncation_after_dump_disables_notes(self):
        path = Path(self.temp.name) / "lossy.sql"
        path.write_text("SET sql_mode='';\n/*!40111 SET @OLD_SQL_NOTES=@@SQL_NOTES, SQL_NOTES=0 */;\n"
                        "CREATE TABLE loss (value DECIMAL(3,0)); INSERT INTO loss VALUES(1.1);\n-- Dump completed\n")
        _, _, _, refusal = o19import._stream_dump(["cat", str(path)],
            self.base + list(o19import.CLIENT_COMMON_ARGS) + [self.src],
            diagnostics_path=str(Path(self.temp.name) / "diagnostics.txt"))
        self.assertIsNotNone(refusal)
        self.assertIn("1265", refusal)
        self.assertNotIn("1287", refusal)

    def test_only_an_empty_wide_pro_chart_definition_may_report_row_capacity(self):
        if int(self.q("SELECT @@innodb_page_size")[0][0]) not in (16384, 32768):
            self.skipTest("tests the 16 KiB and 32 KiB CARLOS profiles")
        columns = ", ".join(f"`note{i}` varchar(200) DEFAULT NULL" for i in range(100))

        def restore(table, value):
            path = Path(self.temp.name) / (table + ".sql")
            path.write_text("SET SESSION innodb_strict_mode=0;\n"
                            f"CREATE TABLE `{table}` (\n  `ID` int NOT NULL, {columns},\n"
                            "  `archived` tinyint(1) NOT NULL DEFAULT 0, PRIMARY KEY (`ID`)\n"
                            ") ENGINE=InnoDB DEFAULT CHARSET=latin1 COLLATE=latin1_swedish_ci;\n"
                            f"INSERT INTO `{table}` (ID, note1, archived) VALUES (1, 'first', {value});\n"
                            "-- Dump completed\n")
            diagnostics = path.with_suffix(".log")
            argv = self.base + list(o19import.CLIENT_COMMON_ARGS) + [
                "--init-command=" + o19import.staging_init_command(10), self.src]
            left, right, _, refusal = o19import._stream_dump(
                ["cat", str(path)], argv, diagnostics_path=str(diagnostics))
            self.assertEqual((left, right), (0, 0))
            self.assertIn("139", o19import.sql_warning_codes(diagnostics.read_text()))
            return refusal

        self.assertIsNone(restore("formPalliativeCare", 1))
        self.assertEqual(self.q(f"SELECT ID,note1,archived FROM {self.src}.formPalliativeCare"),
                         [["1", "first", "1"]])
        self.assertIn("139", restore("someOtherTable", 1))
        self.assertIn("1264", restore("formRourke", 999))

    def test_staging_preserves_zero_auto_increment_keys_with_or_without_a_mode_header(self):
        headers = ("", "/*!40101 SET @OLD_SQL_MODE=@@SQL_MODE, SQL_MODE='NO_AUTO_VALUE_ON_ZERO' */;\n")
        for index, header in enumerate(headers):
            with self.subTest(mode_header=bool(header)):
                table = "zero_identity_{0}".format(index)
                path = Path(self.temp.name) / (table + ".sql")
                footer = "/*!40101 SET SQL_MODE=@OLD_SQL_MODE */;\n" if header else ""
                path.write_text(header + "CREATE TABLE {0} (id INT AUTO_INCREMENT PRIMARY KEY, name VARCHAR(20));\n"
                                "INSERT INTO {0} VALUES(0,'zero'),(7,'seven');\n".format(table)
                                + footer + "-- Dump completed\n")
                argv = self.base + list(o19import.CLIENT_COMMON_ARGS) + [
                    "--init-command=" + o19import.staging_init_command(10), self.src]
                source_rc, client_rc, _, refusal = o19import._stream_dump(["cat", str(path)], argv,
                    diagnostics_path=str(Path(self.temp.name) / (table + "-diagnostics.txt")))
                self.assertEqual((source_rc, client_rc), (0, 0))
                self.assertIsNone(refusal)
                self.assertEqual(self.q("SELECT id,name FROM `{0}`.`{1}` ORDER BY id".format(self.src, table)),
                                 [["0", "zero"], ["7", "seven"]])

    def test_dump_mode_changes_and_saved_restoration_keep_zero_keys_and_other_modes(self):
        cases = (
            ("SET SQL_MODE='';\n", "", {"NO_AUTO_VALUE_ON_ZERO"}),
            ("SET SQL_MODE='', @OLD_SQL_MODE=@@SQL_MODE;\n"
             "SET SQL_MODE='STRICT_TRANS_TABLES,NO_ZERO_DATE';\n",
             "SET SQL_MODE=@OLD_SQL_MODE;\n",
             {"NO_AUTO_VALUE_ON_ZERO", "STRICT_TRANS_TABLES", "NO_ZERO_DATE"}),
        )
        for index, (header, footer, expected_before) in enumerate(cases):
            with self.subTest(saved_mode=bool(footer)):
                tables = ["mode_zero_{0}_{1}".format(index, phase) for phase in ("before", "after")]
                observations = "mode_values_{0}".format(index)
                body = header + "CREATE TABLE {0}(phase VARCHAR(10), modes TEXT);\n".format(observations)
                for phase, table in zip(("before", "after"), tables):
                    if phase == "after":
                        body += footer
                    body += ("CREATE TABLE {0}(id INT AUTO_INCREMENT PRIMARY KEY, name VARCHAR(20));\n"
                             "INSERT INTO {0} VALUES(0,'zero'),(7,'seven');\n"
                             "INSERT INTO {1} VALUES('{2}',@@SESSION.sql_mode);\n").format(table, observations, phase)
                path = Path(self.temp.name) / (observations + ".sql")
                path.write_text(body + "-- Dump completed\n")
                argv = self.base + list(o19import.CLIENT_COMMON_ARGS) + [
                    "--init-command=" + o19import.staging_init_command(10), self.src]

                source_rc, client_rc, _, refusal = o19import._stream_dump(["cat", str(path)], argv,
                    diagnostics_path=str(Path(self.temp.name) / (observations + "-diagnostics.txt")))

                self.assertEqual((source_rc, client_rc), (0, 0))
                self.assertIsNone(refusal)
                for table in tables:
                    self.assertEqual(self.q("SELECT id,name FROM `{0}`.`{1}` ORDER BY id".format(self.src, table)),
                                     [["0", "zero"], ["7", "seven"]])
                observed = dict(self.q("SELECT phase,modes FROM `{0}`.`{1}`".format(self.src, observations)))
                self.assertEqual(set(observed["before"].split(",")), expected_before)
                self.assertEqual(set(observed["after"].split(",")), {"NO_AUTO_VALUE_ON_ZERO"})

    def stage(self, padding):
        self.q("DROP DATABASE IF EXISTS `{0}`".format(o19import.STAGING_SCHEMA))
        self.addCleanup(self.q, "DROP DATABASE IF EXISTS `{0}`".format(o19import.STAGING_SCHEMA))
        dump = ("SET NAMES utf8mb4;\n/*!40111 SET @OLD_SQL_NOTES=@@SQL_NOTES, SQL_NOTES=0 */;\n" + "-- padding\n" * padding +
                "CREATE TABLE casemgmt_note (note_id INT PRIMARY KEY, locked CHAR(1), password VARCHAR(255), note TEXT) "
                "ENGINE=MyISAM DEFAULT CHARSET=utf8 COLLATE=utf8_general_ci;\n"
                "INSERT INTO casemgmt_note VALUES (1,'0','NULL','Readable synthetic café');\n"
                "-- Dump completed on 2026-10-05 09:35:00\n")
        path = Path(self.temp.name) / "o19.sql"
        path.write_text(dump, encoding="utf-8")
        def query(sql):
            return self.q(sql)
        query.base_argv = self.base
        ctx = dict(query=query, dump=str(path), state={"phases": {}}, restage=False,
                   state_dir=self.temp.name, dump_uncompressed=os.path.getsize(path))
        try:
            o19import.run_p1(ctx)
        except SystemExit as exc:
            self.fail("The server accepts utf8_general_ci, but P1 refused it (exit {0})".format(exc.code))
        self.assertEqual(self.q("SELECT note FROM `{0}`.casemgmt_note".format(o19import.STAGING_SCHEMA)),
                         [["Readable synthetic café"]])

    def test_utf8_general_ci_in_head_restores(self):
        self.stage(0)

    def test_utf8_general_ci_after_head_restores(self):
        self.stage(7000)

    def note_blockers(self, locked, password):
        self.q("CREATE TABLE `{0}`.casemgmt_note (locked CHAR(1), password VARCHAR(255), note TEXT) ENGINE=MyISAM".format(self.src))
        self.q("INSERT INTO `{0}`.casemgmt_note VALUES ('{1}',{2},'Readable synthetic note')".format(self.src, locked, password))
        def count_live(table, where=None):
            return int(self.q("SELECT COUNT(*) FROM `{0}`.`{1}`{2}".format(self.src, table, " WHERE " + where if where else ""))[0][0])
        state = SimpleNamespace(count_live=count_live, findings=[], tables={"casemgmt_note": "casemgmt_note"})
        return pf.check_locked_notes(state), state.findings

    def test_unlocked_placeholder_is_not_encrypted(self):
        count, findings = self.note_blockers("0", "'NULL'")
        self.assertEqual(count, 0)
        self.assertEqual(findings, [])

    def test_unlocked_sql_null_is_not_encrypted(self):
        self.assertEqual(self.note_blockers("0", "NULL"), (0, []))

    def test_real_password_and_lock_remain_blocked(self):
        count, findings = self.note_blockers("1", "'synthetic-protected'")
        self.assertEqual(count, 1)
        self.assertTrue(findings[0]["id"].startswith("B4-"))
        self.assertEqual(findings[0]["severity"], pf.BLOCKER)
        self.assertEqual(findings[0]["accept"], pf.LOCKED_NOTES_ACCEPT)

    def test_locked_literal_NULL_password_remains_blocked(self):
        # Upstream accepts any nonblank password and compares it literally.
        # Excluding the string NULL on a locked row would bypass a real lock.
        count, findings = self.note_blockers("1", "'NULL'")
        self.assertEqual(count, 1)
        self.assertEqual(findings[0]["severity"], pf.BLOCKER)

    def test_locked_note_with_missing_password_remains_blocked(self):
        self.assertEqual(self.note_blockers("1", "NULL")[0], 1)

    def text_tables(self):
        for db, coll in ((self.src, "utf8mb4_unicode_ci"), (self.dst, "utf8mb4_general_ci")):
            self.q("CREATE TABLE `{0}`.sample (id INT PRIMARY KEY, name VARCHAR(40)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE={1}".format(db, coll))
        self.q("INSERT INTO `{0}`.sample VALUES (2,'café')".format(self.src))
        self.q("INSERT INTO `{0}`.sample VALUES (1,'seed')".format(self.dst))
        return o19etl.introspect_columns(self.q, self.dst)["sample"]

    @unittest.skipUnless(os.environ.get("CARLOS_SRC"), "set CARLOS_SRC to test the packaged Consent migration")
    def test_consent_upgrade_preserves_rows_audits_flags_and_is_repeatable(self):
        """Replay the migration twice and verify every flag and audit attribution."""
        migration = next((Path(os.environ["CARLOS_SRC"]) / "database/mysql/migration/common").glob(
            "*__one_live_consent_per_type.sql")).read_text()
        self.q("CREATE TABLE `{0}`.Consent(id INT PRIMARY KEY, demographic_no INT, consent_type_id INT, "
               "explicit TINYINT NULL, optout TINYINT NULL, deleted TINYINT NULL, edit_date DATETIME NULL);"
               "INSERT INTO `{0}`.Consent VALUES"
               "(1,100,1,1,0,0,'2024-01-01'),(2,100,1,0,1,0,'2023-01-01'),"
               "(3,100,1,1,0,1,'2026-01-01'),(4,101,1,0,NULL,0,NULL),"
               "(5,102,1,0,0,NULL,NULL),(6,103,1,NULL,0,0,NULL),"
               "(7,104,1,0,0,0,NULL),(8,104,1,0,0,0,NULL)".format(self.dst))
        for attempt in range(2):
            self.q("USE `{0}`; ".format(self.dst) + migration)
            self.assertEqual(self.q("SELECT id,deleted FROM `{0}`.Consent ORDER BY id".format(self.dst)),
                             [["1", "1"], ["2", "0"], ["3", "1"], ["4", "1"],
                              ["5", "1"], ["6", "0"], ["7", "1"], ["8", "0"]])
            self.assertEqual(self.q("SELECT COUNT(*) FROM `{0}`.Consent".format(self.dst)), [["8"]])
            self.assertEqual(self.q("SELECT consent_id,reason FROM `{0}`.Consent_migration_audit ORDER BY consent_id".format(self.dst)),
                             [["1", "duplicate_retired"], ["4", "null_flag"], ["5", "null_flag"],
                              ["6", "null_flag"], ["7", "duplicate_retired"]])
        self.assertEqual(self.q("SELECT COUNT(*) FROM `{0}`.Consent_migration_audit WHERE lastUpdateUser IS NULL OR lastUpdateUser <> 'system' OR lastUpdateDate IS NULL".format(self.dst)), [["0"]])
        with self.assertRaises(subprocess.CalledProcessError):
            self.q("INSERT INTO `{0}`.Consent(id,demographic_no,consent_type_id,deleted) VALUES(9,100,1,0)".format(self.dst))

    @unittest.skipUnless(os.environ.get("CARLOS_TEST_O19_REFERENCE_DB"),
                         "set CARLOS_TEST_O19_REFERENCE_DB to a freshly migrated CARLOS database")
    def test_migrated_capacity_preserves_long_values_through_real_etl(self):
        """Copy oversized legacy values through actual SQL into migrated columns."""
        reference = os.environ["CARLOS_TEST_O19_REFERENCE_DB"]
        self.assertRegex(reference, r"^[A-Za-z0-9_]+$")
        cases = (("demographic", "sourceOfIncome", "VARCHAR(255)", "REPEAT('guardian details ',8)"),
                 ("favorites", "BN", "VARCHAR(255)", "REPEAT('B',255)"),
                 ("property", "value", "VARCHAR(4000)", "REPEAT('P',3974)"),
                 ("demographic", "previousAddress", "VARCHAR(255)", "REPEAT('A',255)"),
                 ("formMentalHealthForm1", "datetimeOfDetention", "VARCHAR(50)", "REPEAT('D',50)"),
                 ("pharmacyInfo", "city", "VARCHAR(255)", "REPEAT('C',255)"),
                 ("pharmacyInfo", "notes", "TEXT", "REPEAT(CONVERT(0xE9 USING latin1),50000)"),
                 ("admission", "admission_notes", "TEXT", "REPEAT(CONVERT(0xE9 USING latin1),50000)"))
        execute = o19import.make_etl_query(self.base)
        for table, column, source_type, expression in cases:
            with self.subTest(column=table + "." + column):
                target_type = self.q("SELECT COLUMN_TYPE FROM information_schema.COLUMNS "
                                     "WHERE TABLE_SCHEMA='{0}' AND TABLE_NAME='{1}' AND COLUMN_NAME='{2}'".format(
                                         reference, table, column))[0][0]
                self.q("CREATE TABLE `{0}`.sample(id INT PRIMARY KEY, value {2}) DEFAULT CHARSET=latin1;"
                       "CREATE TABLE `{1}`.sample(id INT PRIMARY KEY, value {3}) DEFAULT CHARSET=utf8mb4;"
                       "INSERT INTO `{0}`.sample VALUES(1,{4})".format(
                           self.src, self.dst, source_type, target_type, expression))
                try:
                    target = o19etl.introspect_columns(self.q, self.dst)["sample"]
                    execute(o19etl.copy_statement("sample", {"class": "copy", "cols": ["id", "value"]},
                                                 self.src, self.dst, target))
                    self.assertEqual(self.q("SELECT CHAR_LENGTH(s.value), CHAR_LENGTH(d.value), "
                                            "SHA2(CONVERT(s.value USING utf8mb4),256)=SHA2(d.value,256) "
                                            "FROM `{0}`.sample s JOIN `{1}`.sample d USING(id)".format(self.src, self.dst)),
                                     self.q("SELECT CHAR_LENGTH(value),CHAR_LENGTH(value),1 FROM `{0}`.sample".format(self.src)))
                finally:
                    self.q("DROP TABLE `{0}`.sample; DROP TABLE `{1}`.sample".format(self.src, self.dst))

    def test_merge_uses_carlos_collation_across_source_collations(self):
        cols = self.text_tables()
        entry = {"class": "merge", "cols": ["id", "name"], "merge_keys": ["name"]}
        o19import.make_etl_query(self.base)(o19etl.merge_statement("sample", entry, self.src, self.dst, cols))
        self.assertEqual(self.q("SELECT name, COLLATION(name) FROM `{0}`.sample WHERE id=2".format(self.dst)),
                         [["café", "utf8mb4_general_ci"]])

    def test_copy_preserves_text_in_carlos_collation(self):
        cols = self.text_tables()
        self.q("DELETE FROM `{0}`.sample".format(self.dst))
        entry = {"class": "copy", "cols": ["id", "name"]}
        o19import.make_etl_query(self.base)(o19etl.copy_statement("sample", entry, self.src, self.dst, cols))
        self.assertEqual(self.q("SELECT name, COLLATION(name) FROM `{0}`.sample".format(self.dst)),
                         [["café", "utf8mb4_general_ci"]])

    def test_verification_detects_lost_trailing_spaces(self):
        cols = self.text_tables()
        self.q("UPDATE `{0}`.sample SET name='note '".format(self.src))
        self.q("UPDATE `{0}`.sample SET name='note'".format(self.dst))
        comparison = o19etl.value_comparison("name", "s.name", cols["name"])
        self.assertEqual(self.q("SELECT {0} FROM `{1}`.sample s CROSS JOIN `{2}`.sample d".format(
            comparison, self.src, self.dst)), [["0"]])

    def test_numeric_narrowing_is_detected_before_copy(self):
        self.text_tables()
        self.q("ALTER TABLE `{0}`.sample MODIFY id TINYINT".format(self.dst))
        self.q("UPDATE `{0}`.sample SET id=128".format(self.src))
        source = o19etl.introspect_columns(self.q, self.src)["sample"]
        target = o19etl.introspect_columns(self.q, self.dst)["sample"]
        checks = o19etl.numeric_capacity_precheck_sql("sample", {"cols": ["id"]}, self.src, target, source)
        self.assertEqual(self.q(checks[0][1]), [["1"]])
        self.assertEqual(self.q("SELECT id FROM `{0}`.sample".format(self.dst)), [["1"]])

    def test_acknowledged_repair_preserves_correct_accents_without_conversion_warnings(self):
        self.text_tables()
        self.q("DELETE FROM `{0}`.sample; INSERT INTO `{0}`.sample VALUES(1,'cafÃ©'),(2,'café'),(3,'😀')".format(self.src))
        execute = o19import.make_etl_query(self.base)
        rows = execute("SELECT id,{0} FROM `{1}`.sample s ORDER BY id".format(o19etl.repair_expr("s.name"), self.src))
        self.assertEqual(rows, [["1", "café"], ["2", "café"], ["3", "😀"]])
        self.assertEqual(execute("SELECT BINARY REPEAT('a',9000000) REGEXP '{0}'".format(o19etl.UTF8_BYTE_PATTERN.replace("\\", "\\\\"))), [["1"]])
        self.assertEqual(execute("SELECT SUM(NOT (BINARY CONVERT(CHAR(seq USING latin1) USING utf8mb4) REGEXP '{0}')) FROM `{1}`.seq_0_to_255".format(o19etl.LATIN1_UTF8_BYTE_PATTERN.replace("\\", "\\\\"), self.src)), [["0"]])

    def test_numeric_foreign_keys_are_checked_after_the_parent_map_exists(self):
        self.text_tables()
        self.q("UPDATE `{0}`.sample SET id=1000; ALTER TABLE `{1}`.sample MODIFY id TINYINT".format(self.src, self.dst))
        source = o19etl.introspect_columns(self.q, self.src)["sample"]
        target = o19etl.introspect_columns(self.q, self.dst)["sample"]
        entry = {"cols": ["id"], "fk_remap": {"id": "parent"}}
        self.assertEqual(o19etl.numeric_capacity_precheck_sql("sample", entry, self.src, target, source), [])
        archive = self.src + "_archive"
        self.q("CREATE DATABASE `{0}`; CREATE TABLE `{0}`.parent__idmap(old_id INT, new_id INT);"
               "INSERT INTO `{0}`.parent__idmap VALUES(1000,1)".format(archive))
        self.addCleanup(self.q, "DROP DATABASE `{0}`".format(archive))
        checks = o19etl.numeric_capacity_precheck_sql("sample", entry, self.src, target, source, archive_schema=archive)
        self.assertEqual(self.q(checks[0][1]), [["0"]])
        self.q("UPDATE `{0}`.parent__idmap SET new_id=128".format(archive))
        self.assertEqual(self.q(checks[0][1]), [["1"]])

    def test_numeric_warning_does_not_complete_a_copy(self):
        self.text_tables()
        self.q("DELETE FROM `{0}`.sample".format(self.dst))
        self.q("ALTER TABLE `{0}`.sample MODIFY id TINYINT".format(self.dst))
        self.q("UPDATE `{0}`.sample SET id=128".format(self.src))
        target = o19etl.introspect_columns(self.q, self.dst)["sample"]
        with self.assertRaisesRegex(o19etl.QueryError, "warning.*1264"):
            o19import.make_etl_query(self.base)(o19etl.copy_statement(
                "sample", {"class": "copy", "cols": ["id", "name"]}, self.src, self.dst, target))

    def test_numeric_string_merge_twins_receive_distinct_id_maps(self):
        archive = self.src + "_archive"
        self.q("CREATE DATABASE `{0}`".format(archive))
        self.addCleanup(self.q, "DROP DATABASE `{0}`".format(archive))
        self.q("CREATE TABLE `{0}`.sample(id INT PRIMARY KEY, code VARCHAR(10));"
               "CREATE TABLE `{1}`.sample(id INT AUTO_INCREMENT PRIMARY KEY, code INT);"
               "INSERT INTO `{0}`.sample VALUES(1,'01'),(2,'1');".format(self.src, self.dst))
        target = o19etl.introspect_columns(self.q, self.dst)["sample"]
        entry = {"class": "merge", "cols": ["id", "code"], "merge_keys": ["code"], "surrogate_pk": "id"}
        execute = o19import.make_etl_query(self.base)
        execute(o19etl.merge_statement("sample", entry, self.src, self.dst, target))
        for statement in o19etl.idmap_statements("sample", entry, self.src, self.dst, archive, target):
            execute(statement)
        self.assertEqual(self.q("SELECT COUNT(*),COUNT(DISTINCT new_id) FROM `{0}`.sample__idmap".format(archive)), [["2", "2"]])


if __name__ == "__main__":
    unittest.main(verbosity=2)

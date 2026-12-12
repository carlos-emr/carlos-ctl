# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Live regressions for carlos issue #6479, in disposable schemas.

A. appointment_status: a clinic row that is not a stock OSCAR row wins
   over CARLOS's placeholder on the same code, codes compare exactly, and
   the P7 merge checks accept exactly that write.
B. measurementMap: the merged mappings must not introduce competing
   destinations when filing a lab result to the flowsheet.
C. dxresearch: an entry whose code has no row in its code table is a
   verification failure, and says whether the import lost the code.
D. the merge-differences review file names clinic rows that differ from
   the live row, and only those.

Set CARLOS_TEST_MARIADB_SOCKET to enable. Temporary ledger files follow
TMPDIR.
"""

import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from carlos_ctl import o19etl, o19import, o19map_schema

from . import MANIFEST_FIXTURES

STATUS_DDL = (
    "CREATE TABLE `{0}`.appointment_status (id INT NOT NULL AUTO_INCREMENT "
    "PRIMARY KEY, status CHAR(2) {1} NOT NULL, description CHAR(30) NOT NULL "
    "DEFAULT 'no description', color CHAR(7) NOT NULL DEFAULT '#cccccc', "
    "icon CHAR(30) NOT NULL DEFAULT '', active INT(1) NOT NULL DEFAULT 1, "
    "editable INT(1) NOT NULL DEFAULT 0, short_letter_colour INT DEFAULT "
    "NULL, short_letters VARCHAR(5) DEFAULT NULL) ENGINE=InnoDB DEFAULT "
    "CHARSET={2}")

#: a slice of CARLOS's seed (database/mysql/migration/on/V1.0.2__on_data.sql)
CARLOS_STATUSES = (
    "(3,'H','Here','#00ee00','here.gif',1,1,0,'HERE'),"
    "(6,'a','Customized 1','#897DF8','1.gif',1,1,0,'CUST1'),"
    "(11,'f','Customized 6','#897DF8','5.gif',1,1,0,'CUST6'),"
    "(12,'h','Confirmed','#2fcccf','thumb.png',1,1,0,'CONF'),"
    "(15,'B','Billed','#3ea4e1','billed.gif',1,0,0,'BILL')")

#: what an upgraded OSCAR 19 clinic holds: legacy stock rows (no short
#: letters, the old `f`), a renamed `a`, its own `h`, and `A` beside `a`
CLINIC_STATUSES = (
    "(1,'a','Telephone','#897DF8','1.gif',1,1,0,'CUST1'),"
    "(2,'B','Billed','#3ea4e1','billed.gif',1,0,0,'BILL'),"
    "(3,'f','Custumized 6','#897DF8','6.gif',0,1,NULL,NULL),"
    "(4,'h','Housecall','#123456','h.gif',1,1,0,'HC'),"
    "(5,'A','Arrived','#00ff00','x.gif',1,1,0,'ARR'),"
    "(6,'H','Here','#00ee00','here.gif',1,0,NULL,NULL)")


@unittest.skipUnless(os.environ.get("CARLOS_TEST_MARIADB_SOCKET")
                     and shutil.which("mariadb"),
                     "set CARLOS_TEST_MARIADB_SOCKET to run live SQL regressions")
class TestClinicWinsMariaDB(unittest.TestCase):

    def setUp(self):
        if not o19map_schema.APPOINTMENT_STATUS_RULES:
            # The live feature cases use the newer mapping even when the
            # cross-repo suite runs against an older installed manifest.
            with open(os.path.join(MANIFEST_FIXTURES, "o19map_schema.json"), encoding="utf-8") as fixture:
                mapped = json.load(fixture)["TABLES"]
            names = ("appointment_status", "measurementMap", "measurementType")
            self.enterContext(patch.dict(o19map_schema.TABLES, {name: mapped[name] for name in names}))
        self.base = ["mariadb", "--no-defaults", "--protocol=socket",
                     "--user=root",
                     "--socket=" + os.environ["CARLOS_TEST_MARIADB_SOCKET"]]
        prefix = "carlos_wins_test_" + uuid.uuid4().hex
        self.src, self.dst, self.arch = (prefix + "_src", prefix + "_dst",
                                         prefix + "_arch")
        for schema in (self.src, self.dst, self.arch):
            self.plain("CREATE DATABASE `{0}`".format(schema))
            self.addCleanup(self.plain, "DROP DATABASE `{0}`".format(schema))
        # OSCAR 19's status is a case-insensitive latin1 column; CARLOS's
        # is utf8mb4_bin since V1.0.59.6
        self.plain(STATUS_DDL.format(self.src, "", "latin1"))
        self.plain(STATUS_DDL.format(self.dst, "COLLATE utf8mb4_bin",
                                     "utf8mb4"))
        self.plain("INSERT INTO `{0}`.appointment_status VALUES {1}".format(
            self.dst, CARLOS_STATUSES))
        self.plain("INSERT INTO `{0}`.appointment_status VALUES {1}".format(
            self.src, CLINIC_STATUSES))
        self.ledger = tempfile.TemporaryDirectory(prefix="clinic-wins-test-")
        self.addCleanup(self.ledger.cleanup)

    def plain(self, sql):
        cp = subprocess.run(self.base + ["--batch", "--skip-column-names"],
                            input=sql, text=True, capture_output=True,
                            check=True, timeout=30)
        return o19import.batch_rows(cp.stdout)

    def statuses(self):
        return {r[0]: r[1:] for r in self.plain(
            "SELECT status, description, color, short_letters, id FROM "
            "`{0}`.appointment_status".format(self.dst))}

    def merge(self, table="appointment_status"):
        src_info = o19etl.introspect_columns(self.plain, self.src)
        dst_info = o19etl.introspect_columns(self.plain, self.dst)
        entry, _notes = o19etl.effective_entry(
            table, o19map_schema.TABLES[table], src_info[table],
            set(src_info))
        progress = {"tables": {table: {}}}
        kept = {}
        run = SimpleNamespace(
            query=o19import.make_etl_query(self.base, statement_timeout=30),
            plain=self.plain, src=self.src, dst=self.dst, arch=self.arch,
            state_dir=self.ledger.name, progress=progress,
            counts={"merge": 0, "merge_overridden": 0},
            merge_lines=kept.setdefault("merge", []),
            idmap_lines=kept.setdefault("idmap", []),
            differing_lines=kept.setdefault("merge_differing", []),
            differing_keys={})
        o19etl.etl_merge_table(run, table, entry,
                               progress["tables"][table],
                               dst_info[table], set())
        return run, progress["tables"][table]

    def parity(self):
        src_info = o19etl.introspect_columns(self.plain, self.src)
        dst_info = o19etl.introspect_columns(self.plain, self.dst)
        details = []
        ok, bad = o19etl.merge_content_parity(
            self.plain, self.src, self.dst, self.arch, src_info, dst_info,
            details=details)
        return ok, bad, details

    def test_should_let_customised_rows_win_and_keep_stock_ones_carlos(self):
        run, tstate = self.merge()
        live = self.statuses()
        # renamed and own-meaning rows win on the shared code, CARLOS's id
        self.assertEqual(live["a"][:3], ["Telephone", "#897DF8", "CUST1"])
        self.assertEqual(live["a"][3], "6")
        self.assertEqual(live["h"][:3], ["Housecall", "#123456", "HC"])
        self.assertEqual(live["h"][3], "12")
        # stock rows, old generation included, leave CARLOS's alone
        self.assertEqual(live["f"][:3], ["Customized 6", "#897DF8", "CUST6"])
        self.assertEqual(live["H"][:3], ["Here", "#00ee00", "HERE"])
        self.assertEqual(live["B"][:3], ["Billed", "#3ea4e1", "BILL"])
        # an exact key: `A` is its own status beside CARLOS's `a`
        self.assertEqual(live["A"][:3], ["Arrived", "#00ff00", "ARR"])
        self.assertEqual(len(live), 6)
        self.assertEqual(tstate["overridden"], 5)
        self.assertEqual(tstate["clinic_won"], 2)
        self.assertTrue(any("on 2 key(s)" in line
                            for line in run.merge_lines), run.merge_lines)

    def test_should_pass_the_p7_merge_checks_on_the_clinic_wins_write(self):
        self.merge()
        ok, bad, _details = self.parity()
        self.assertEqual(bad, [])
        self.assertTrue(any("clinic-customised row won holds" in line
                            for line in ok), ok)

    def test_should_carry_a_cleared_stock_string_and_verify_it(self):
        # The cleared `a` is otherwise pristine stock, but the old stock
        # variant with NULL letters also has a NULL colour. `H` still
        # exactly matches the old stock variant and keeps CARLOS's HERE.
        self.plain("UPDATE `{0}`.appointment_status SET description = "
                   "'Customized 1', short_letters = NULL WHERE BINARY "
                   "status = 'a'".format(self.src))
        self.merge()
        live = self.statuses()
        self.assertEqual(live["a"][:3], ["Customized 1", "#897DF8", "NULL"])
        self.assertEqual(live["H"][:3], ["Here", "#00ee00", "HERE"])
        _ok, bad, _details = self.parity()
        self.assertEqual(bad, [])

        self.plain("UPDATE `{0}`.appointment_status SET short_letters = "
                   "'CUST1' WHERE status = 'a'".format(self.dst))
        _ok, bad, details = self.parity()
        self.assertTrue(any("do not hold the clinic's values" in line
                            for line in bad), bad)
        self.assertTrue(any("merge/clinic-wins" in line for line in details))

    def test_should_fail_p7_when_a_won_row_is_changed_after_the_merge(self):
        self.merge()
        self.plain("UPDATE `{0}`.appointment_status SET description = "
                   "'Tampered' WHERE status = 'h'".format(self.dst))
        self.plain("UPDATE `{0}`.appointment_status SET description = "
                   "'Tampered' WHERE status = 'B'".format(self.dst))
        _ok, bad, details = self.parity()
        self.assertTrue(any("do not hold the clinic's values" in line
                            for line in bad), bad)
        self.assertTrue(any("removed or changed" in line for line in bad),
                        bad)
        self.assertTrue(any("merge/clinic-wins" in line for line in details))

    def test_should_be_idempotent_when_the_merge_runs_again(self):
        self.merge()
        first = self.statuses()
        self.merge()
        self.assertEqual(self.statuses(), first)

    def test_should_list_only_rows_that_differ_from_the_live_row(self):
        run, _tstate = self.merge()
        # `a` and `h` won, so they no longer differ; the legacy `f` and
        # `H` differ from CARLOS's live row (short letters, the old name);
        # `B` is identical and `A` was appended
        listed = run.differing_keys["appointment_status"]
        self.assertEqual(sorted(listed), [
            "appointment_status: (status=H)",
            "appointment_status: (status=f)"])
        path = o19etl.write_merge_differences(self.ledger.name,
                                              run.differing_keys)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path, encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("appointment_status: (status=f)", body)
        self.assertTrue(any("2 clinic row(s)" in line
                            for line in run.differing_lines))
        # a clean pass removes a stale file
        self.assertIsNone(o19etl.write_merge_differences(self.ledger.name, {}))
        self.assertFalse(os.path.exists(path))

    def test_should_list_byte_different_mapping_keys_when_the_seed_wins(self):
        for schema in (self.src, self.dst):
            self.plain(f"CREATE TABLE `{schema}`.measurementMap (id INT PRIMARY KEY AUTO_INCREMENT, "
                       "lab_type VARCHAR(255), ident_code VARCHAR(20), loinc_code VARCHAR(20), "
                       "name VARCHAR(255)) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci")
            self.plain(f"INSERT INTO `{schema}`.measurementMap VALUES "
                       "(221, 'MDS', '-ESR', '4537-7', 'SEDIMENTATION RATE (ESR)')")
        self.plain(f"UPDATE `{self.src}`.measurementMap SET lab_type=RPAD(lab_type,255,' ')")
        run, _ = self.merge("measurementMap")
        self.assertEqual(self.plain(f"SELECT HEX(lab_type) FROM `{self.dst}`.measurementMap"), [["4D4453"]])
        path = o19etl.write_merge_differences(self.ledger.name, run.differing_keys)
        with open(path, encoding="utf-8") as report:
            self.assertIn("measurementMap: (lab_type=MDS" + " " * 252 + ", ident_code=-ESR, loinc_code=4537-7)",
                          report.read())

    def test_should_block_new_ambiguous_measurement_filing_destinations(self):
        for schema, map_table in ((self.dst, "measurementMap"),
                                  (self.arch, "measurementMap__preseed")):
            maps = f"`{schema}`.`{map_table}`"
            self.plain(f"CREATE TABLE {maps} (ident_code VARCHAR(20), name VARCHAR(20), "
                       "loinc_code VARCHAR(20), lab_type VARCHAR(10)) "
                       "DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci")
            self.plain(f"INSERT INTO {maps} VALUES ('Seed','Order','1-1','PATHL7'),"
                       "('Old','Order','1-1','PATHL7'),('OLD','Order','2-2','OTHER'),"
                       "('TypeA','First','1-1','FLOWSHEET'),('TypeB','Second','2-2','FLOWSHEET')")
        types = f"`{self.dst}`.measurementType"
        self.plain(f"CREATE TABLE {types} (type VARCHAR(20), measuringInstruction VARCHAR(20)) "
                   "DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci")
        self.plain(f"INSERT INTO {types} VALUES ('TypeA','instruction A'),('TypeB','instruction B')")

        src_info = {"measurementMap": {}, "measurementType": {}}
        dst_info = o19etl.introspect_columns(self.plain, self.dst)
        details = []

        def check():
            return o19etl.measurement_mapping_parity(
                self.plain, self.dst, self.arch, src_info, dst_info, details)

        # The existing ambiguity (Old/OLD) remains. A legacy instruction
        # added independently by the type merge does not change the map.
        self.plain(f"INSERT INTO {types} VALUES ('TypeA','legacy instruction')")
        self.assertEqual(check()[1], [])
        self.assertEqual(details, [])

        # A second path to the same filing destinations remains safe.
        self.plain(f"INSERT INTO `{self.dst}`.measurementMap VALUES "
                   "('seed','Duplicate','1-1','CLINIC')")
        self.assertEqual(check()[1], [])
        self.assertEqual(details, [])

        self.plain(f"INSERT INTO `{self.dst}`.measurementMap VALUES "
                   "('SEED','Local order','2-2','CLINIC')")
        ok, bad = check()
        self.assertEqual(ok, [])
        self.assertEqual(len(bad), 1)
        self.assertIn("1 identifier(s) gained ambiguous flowsheet destinations", bad[0])
        self.assertEqual(len(details), 1)
        self.assertIn("seed", details[0].lower())
        self.assertNotIn("seed", bad[0].lower())

        # An unreadable seed snapshot must not turn into a passing check.
        self.plain(f"DROP TABLE `{self.arch}`.measurementMap__preseed")
        self.assertIn("could not be verified", check()[1][0])


@unittest.skipUnless(os.environ.get("CARLOS_TEST_MARIADB_SOCKET")
                     and shutil.which("mariadb"),
                     "set CARLOS_TEST_MARIADB_SOCKET to run live SQL regressions")
class TestRegistryCodesMariaDB(unittest.TestCase):

    def setUp(self):
        if not o19map_schema.DX_CODE_TABLES:
            with open(os.path.join(MANIFEST_FIXTURES, "o19map_schema.json"), encoding="utf-8") as fixture:
                tables = json.load(fixture)["DX_CODE_TABLES"]
            self.enterContext(patch.object(o19map_schema, "DX_CODE_TABLES", tables))
        self.base = ["mariadb", "--no-defaults", "--protocol=socket",
                     "--user=root",
                     "--socket=" + os.environ["CARLOS_TEST_MARIADB_SOCKET"]]
        prefix = "carlos_dx_test_" + uuid.uuid4().hex
        self.src, self.dst = prefix + "_src", prefix + "_dst"
        for schema in (self.src, self.dst):
            self.plain("CREATE DATABASE `{0}`".format(schema))
            self.addCleanup(self.plain, "DROP DATABASE `{0}`".format(schema))
            self.plain("CREATE TABLE `{0}`.icd9 (id INT AUTO_INCREMENT "
                       "PRIMARY KEY, icd9 VARCHAR(10) NOT NULL, description "
                       "VARCHAR(255)) DEFAULT CHARSET=utf8mb4".format(schema))
        self.plain("CREATE TABLE `{0}`.dxresearch (dxresearch_no INT "
                   "AUTO_INCREMENT PRIMARY KEY, demographic_no INT, "
                   "dxresearch_code VARCHAR(10), coding_system VARCHAR(20), "
                   "status CHAR(1)) DEFAULT CHARSET=utf8mb4".format(self.dst))
        # 250.0 is CARLOS's; 999.1 the clinic's own and carried; 777.7
        # had a row only in OSCAR 19 (the import lost it); 555.5 was
        # missing in OSCAR 19 already
        self.plain("INSERT INTO `{0}`.icd9 (icd9) VALUES ('250.0'),('999.1')"
                   .format(self.dst))
        self.plain("INSERT INTO `{0}`.icd9 (icd9) VALUES ('250.0'),('999.1'),"
                   "('777.7')".format(self.src))
        self.plain("CREATE TABLE `{0}`.ichppccode (ichppccode VARCHAR(10) "
                   "NOT NULL) DEFAULT CHARSET=utf8mb4".format(self.src))
        self.plain("INSERT INTO `{0}`.ichppccode VALUES ('250.0')".format(self.src))
        self.plain("INSERT INTO `{0}`.dxresearch (demographic_no, "
                   "dxresearch_code, coding_system, status) VALUES "
                   "(1,'250.0','icd9','A'),(2,'999.1','icd9','A'),"
                   "(3,'777.7','icd9','A'),(4,'555.5','icd9','A'),"
                   "(5,'555.5','icd9','A'),(6,'555.5','icd9','D'),"
                   "(7,'250.0','ichppccode','A')".format(self.dst))

    def plain(self, sql):
        cp = subprocess.run(self.base + ["--batch", "--skip-column-names"],
                            input=sql, text=True, capture_output=True,
                            check=True, timeout=30)
        return o19import.batch_rows(cp.stdout)

    def check(self):
        dst_info = o19etl.introspect_columns(self.plain, self.dst)
        details = []
        ok, bad = o19etl.dx_code_parity(
            self.plain, self.src, self.dst, dst_info,
            src_tables=o19etl.schema_tables(self.plain, self.src),
            details=details)
        return ok, bad, details

    def test_should_fail_for_registry_entries_whose_code_has_no_row(self):
        _ok, bad, details = self.check()
        self.assertEqual(len(bad), 2, bad)
        registry, lookup = bad
        self.assertIn("dxresearch (ichppccode): 1 registry entr(ies) have no "
                      "lookup table ichppccode", lookup)
        self.assertIn("1 had a code row in OSCAR 19, 0 did not", lookup)
        self.assertIn("dxresearch (icd9): 3 registry entr(ies)", registry)
        self.assertIn("1 had one in OSCAR 19, 2 did not", registry)
        # The deleted entry and the codes CARLOS has are not counted.
        self.assertCountEqual(details, [
            "dxresearch (ichppccode): codes with no row in ichppccode: "
            "250.0 (1 entr(ies))",
            "dxresearch (icd9): codes with no row in icd9: "
            "555.5 (2 entr(ies)), 777.7 (1 entr(ies))"])

    def test_should_pass_once_the_code_rows_are_added(self):
        self.plain("INSERT INTO `{0}`.icd9 (icd9) VALUES ('555.5'),('777.7')"
                   .format(self.dst))
        self.plain("CREATE TABLE `{0}`.ichppccode (ichppccode VARCHAR(10) "
                   "NOT NULL) DEFAULT CHARSET=utf8mb4".format(self.dst))
        self.plain("INSERT INTO `{0}`.ichppccode VALUES ('250.0')"
                   .format(self.dst))
        ok, bad, details = self.check()
        self.assertEqual(bad, [])
        self.assertEqual(details, [])
        self.assertIn("dxresearch (icd9): every registry entry has a row in "
                      "icd9", ok)

    def test_legacy_manifest_discloses_absence_of_a_registry_visibility_check(self):
        with patch.object(o19map_schema, "DX_CODE_TABLES", {}):
            ok, bad, details = self.check()
        self.assertEqual(bad, [])
        self.assertEqual(details, [])
        self.assertIn("registry visibility could not be checked", "\n".join(ok))


if __name__ == "__main__":
    unittest.main()

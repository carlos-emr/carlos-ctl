# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""The adaptation ledger (o19ledger) and the preflight's source
fingerprint: what an operator is told about a dump that is not the
OSCAR 19 commit the manifest was generated from.

Run (from the repository root):
    python3 -m unittest tests.test_adaptation_ledger -v
"""

import json
import os
import stat
import tempfile
import types
import unittest
from unittest import mock

from carlos_ctl import o19_preflight, o19etl, o19import, o19ledger


def col(column_type):
    return {"type": column_type.split("(")[0], "column_type": column_type,
            "nullable": True, "char_len": 0, "octet_len": 0,
            "has_default": False, "auto_increment": False,
            "primitive": False, "default": None}


TABLES = {
    "preventions": {
        "class": "copy", "cols": ["id", "demographic_no", "prevention_type"],
        "dropped": {"legacy_flag": {"nondefault": "s.`legacy_flag` <> 0"}},
        "adaptive": {"snomedId": {"origin": "update-2018-01-08.sql",
                                  "type": "varchar(255)"},
                     "updated": {"origin": "", "type": "datetime"}},
        "held": {"lastUpdateUser": "added by CARLOS (V1.0.9__x.sql); no "
                                   "OSCAR line has it"},
    },
    "security": {
        "class": "copy", "cols": ["security_no", "user_name"],
        "held": {"mfaSecret": "login table (sign-in credentials)"},
        "archive_twins": False,
    },
    "consentType": {"class": "merge", "cols": ["id", "type"],
                    "merge_keys": ["type"], "surrogate_pk": "id"},
    "icd9": {"class": "reference", "cols": ["icd9", "description"]},
    "formOld": {"class": "archive"},
    "caisi_thing": {"class": "drop"},
    "notInDump": {"class": "copy", "cols": ["id"]},
}

STAGED = {
    "preventions": {"id": col("int(10)"), "demographic_no": col("int(10)"),
                    "SNOMEDID": col("varchar(100)"),
                    "updated": col("timestamp"),
                    "lastUpdateUser": col("varchar(6)"),
                    "legacy_flag": col("tinyint(1)"),
                    "vendor_note": col("text")},
    "security": {"security_no": col("int(6)"), "user_name": col("varchar(30)"),
                 "mfaSecret": col("varchar(255)")},
    "consenttype": {"id": col("int(10)"), "type": col("varchar(50)")},
    "icd9": {"icd9": col("varchar(10)"), "description": col("text")},
    "formOld": {"ID": col("int(10)")},
    "caisi_thing": {"id": col("int(10)")},
    "vendor_table": {"id": col("int(10)")},
}


class TestTheLedger(unittest.TestCase):

    def setUp(self):
        self.ledger = o19ledger.build(TABLES, STAGED, "on", "o19map-test",
                                      {"patch_level": "update-2016-03-30.sql",
                                       "later_line_scripts": {"present": 2}})

    def table(self, name):
        return next(t for t in self.ledger["tables"] if t["table"] == name)

    def column(self, table, name):
        return next(c for c in self.table(table)["columns"]
                    if c["column"] == name)

    def test_every_staged_table_has_one_line(self):
        self.assertEqual(
            [t["table"] for t in self.ledger["tables"]],
            ["caisi_thing", "consentType", "formOld", "icd9", "preventions",
             "security", "vendor_table"])
        self.assertEqual(self.table("consentType")["staged_as"],
                         "consenttype")
        self.assertEqual(self.table("vendor_table")["decision"], "unknown")
        self.assertIn("unknown-as-archive",
                      self.table("vendor_table")["reason"])
        self.assertEqual(self.ledger["manifest_tables_absent"], ["notInDump"])

    def test_each_class_says_where_the_rows_go(self):
        self.assertEqual(self.table("icd9")["decision"], "reference")
        self.assertIn("o19_archive.icd9", self.table("icd9")["reason"])
        self.assertIn("import_archived_formOld",
                      self.table("formOld")["reason"])
        self.assertIn("not migrated", self.table("caisi_thing")["reason"])
        self.assertIn("on type", self.table("consentType")["reason"])

    def test_the_columns_are_ruled_as_the_copy_rules_them(self):
        snomed = self.column("preventions", "snomedId")
        self.assertEqual(snomed["decision"], "adaptive")
        self.assertEqual(snomed["source_column"], "SNOMEDID")
        self.assertEqual(snomed["origin"], "update-2018-01-08.sql")
        self.assertEqual(
            (snomed["source_type"], snomed["carlos_type"]),
            ("varchar(100)", "varchar(255)"))
        updated = self.column("preventions", "updated")
        self.assertEqual(updated["decision"], "needs-ruling")
        self.assertIn("timestamp", updated["reason"])
        held = self.column("preventions", "lastUpdateUser")
        self.assertEqual(held["decision"], "needs-ruling")
        self.assertIn("V1.0.9__x.sql", held["reason"])
        self.assertEqual(self.column("preventions", "vendor_note")["decision"],
                         "archived")
        self.assertEqual(self.column("preventions", "legacy_flag")["decision"],
                         "dropped")
        self.assertEqual(
            self.column("preventions", "prevention_type")["decision"],
            "absent")
        # routine copies are not listed
        self.assertNotIn("demographic_no", [
            c["column"] for c in self.table("preventions")["columns"]])

    def test_it_agrees_with_the_copy_plan(self):
        effective, _ = o19etl.effective_entry(
            "preventions", TABLES["preventions"], STAGED["preventions"])
        self.assertIn("snomedId", effective["cols"])
        archived = sorted(s for s, _t, _c in o19etl.archived_column_plan(
            TABLES["preventions"], STAGED["preventions"]))
        ledger = sorted(
            c.get("source_column", c["column"])
            for c in self.table("preventions")["columns"]
            if c["decision"] in ("needs-ruling", "archived", "dropped"))
        self.assertEqual(archived, ledger)

    def test_a_table_without_twins_points_at_its_shadow(self):
        mfa = self.column("security", "mfaSecret")
        self.assertEqual(mfa["decision"], "needs-ruling")
        self.assertEqual(mfa["preserved_as"],
                         "o19_archive.security__unknown_cols")

    def test_the_counts_and_summary_add_up(self):
        counts = self.ledger["counts"]
        self.assertEqual(counts["columns"]["adaptive"], 1)
        self.assertEqual(counts["columns"]["needs-ruling"], 3)
        self.assertEqual(counts["columns"]["archived"], 1)
        self.assertEqual(counts["tables"]["unknown"], 1)
        line = o19ledger.summary(self.ledger)
        self.assertIn("7 table(s) (1 unknown to the manifest)", line)
        self.assertIn("1 adaptive, 3 needs-ruling, 1 archived", line)
        # the same counts, in the same words, as the text ledger's header
        header = [x for x in o19ledger.render_text(self.ledger).splitlines()
                  if x.startswith("columns: ")]
        self.assertEqual(header, [line.split("; ", 1)[1]])

    def test_the_text_has_a_line_per_table_and_ruled_column(self):
        text = o19ledger.render_text(self.ledger)
        self.assertIn("through update-2016-03-30.sql", text)
        self.assertIn("2 script(s) only later lines", text)
        for needle in ("preventions.snomedId", "preventions.updated",
                       "security.mfaSecret", "vendor_table ", "notInDump"):
            self.assertIn(needle, text)
        json.dumps(self.ledger)   # serialisable as written

    def test_no_fingerprint_is_said_plainly(self):
        ledger = o19ledger.build(TABLES, {}, "on", "o19map-test", None)
        self.assertIn("not identified", o19ledger.render_text(ledger))


class TestTheLedgerIsWrittenAtP2(unittest.TestCase):

    def test_written_private_and_summarised(self):
        with tempfile.TemporaryDirectory() as d:
            ctx = {"query": None, "state_dir": d, "province": "on"}
            report = {"findings": [{"id": "source-fingerprint",
                                    "data": {"patch_level": "none"}}]}
            with mock.patch.object(o19etl, "introspect_columns",
                                   return_value=STAGED), \
                    mock.patch.object(o19import.o19map_schema, "TABLES",
                                      TABLES):
                ledger = o19import.write_adaptation_ledger(ctx, report)
            self.assertIsNotNone(ledger)
            for name in (o19ledger.TEXT_FILE, o19ledger.JSON_FILE):
                path = os.path.join(d, name)
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
                self.assertIn(name, o19import.RUN_FILES)
            with open(os.path.join(d, o19ledger.JSON_FILE)) as fh:
                self.assertEqual(json.load(fh)["kind"], o19ledger.KIND)
            with open(os.path.join(d, "report.txt")) as fh:
                self.assertIn("adaptation ledger:", fh.read())

    def test_a_metadata_failure_is_logged_not_fatal(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, o19ledger.TEXT_FILE), "w") as fh:
                fh.write("an earlier run's ledger")
            ctx = {"query": None, "state_dir": d, "province": "on"}
            with mock.patch.object(o19etl, "introspect_columns",
                                   side_effect=RuntimeError("denied")):
                self.assertIsNone(o19import.write_adaptation_ledger(
                    ctx, {"findings": []}))
            self.assertFalse(os.path.exists(
                os.path.join(d, o19ledger.TEXT_FILE)))


    def test_a_ledger_that_cannot_be_built_is_logged_not_fatal(self):
        with tempfile.TemporaryDirectory() as d:
            # an earlier run's pair must not stand in for this run's
            for name in (o19ledger.TEXT_FILE, o19ledger.JSON_FILE):
                with open(os.path.join(d, name), "w") as fh:
                    fh.write("stale")
            ctx = {"query": None, "state_dir": d, "province": "on"}
            with mock.patch.object(o19etl, "introspect_columns",
                                   return_value=STAGED), \
                    mock.patch.object(o19ledger, "build",
                                      side_effect=TypeError("bad entry")), \
                    mock.patch.object(o19import, "log") as log:
                self.assertIsNone(o19import.write_adaptation_ledger(
                    ctx, {"findings": []}))
            self.assertIn("not written: TypeError", log.call_args[0][0])
            for name in (o19ledger.TEXT_FILE, o19ledger.JSON_FILE):
                self.assertFalse(os.path.exists(os.path.join(d, name)))


class TestTheSourceFingerprint(unittest.TestCase):

    PATCHES = (
        ("update-2010-01-01.sql", "oscar", "", ("a",)),
        ("update-2011-01-01.sql", "oscar", "", ("a.x", "a.y")),
        ("update-2012-01-01.sql", "oscar", "bc", ("bconly",)),
        ("update-2013-01-01.sql", "oscar", "", ("b",)),
        ("update-2014-01-01.sql", "oscar", "", ("c",)),
        ("update-2014-06-01.sql", "oscar", "", ("f",)),
        ("update-2015-01-01.sql", "later", "", ("d.z",)),
        ("update-2016-01-01.sql", "oscar", "", ("e",)),
    )

    def fingerprint(self, tables):
        live = list(tables)
        columns = dict((t, dict((c, "int(11)") for c in cols))
                       for t, cols in tables.items())
        with mock.patch.object(o19_preflight, "SCHEMA_PATCHES",
                               self.PATCHES):
            return o19_preflight.source_fingerprint(live, columns, "on")

    def test_the_level_is_where_the_scripts_stop_being_present(self):
        fp = self.fingerprint({"a": ["x", "y"], "b": ["id"], "e": ["id"]})
        self.assertEqual(fp["patch_level"], "update-2013-01-01.sql")
        self.assertEqual(fp["present_after_level"],
                         ["update-2016-01-01.sql"])
        self.assertEqual(fp["oscar_scripts"],
                         {"present": 4, "absent": 2, "partial": 0})

    def test_a_tie_goes_to_the_later_script(self):
        # one absent script before one present one: either cut explains
        # the source equally well, and the later one is reported
        fp = self.fingerprint({"a": ["x", "y"], "b": ["id"], "c": ["id"],
                               "e": ["id"]})
        self.assertEqual(fp["patch_level"], "update-2016-01-01.sql")
        self.assertEqual(fp["absent_before_level"], ["update-2014-06-01.sql"])

    def test_a_partial_script_and_a_later_one_are_named(self):
        fp = self.fingerprint({"a": ["x"], "b": [], "c": ["id"],
                               "d": ["z"]})
        self.assertEqual(fp["partial"], ["update-2011-01-01.sql"])
        self.assertEqual(fp["later_line_present"], ["update-2015-01-01.sql"])
        self.assertEqual(fp["later_line_scripts"]["present"], 1)

    def test_another_provinces_script_is_not_counted(self):
        fp = self.fingerprint({"a": ["x", "y"]})
        total = sum(fp["oscar_scripts"].values())
        self.assertEqual(total, 6)

    def test_no_script_present_reads_as_none(self):
        fp = self.fingerprint({"zzz": ["id"]})
        self.assertEqual(fp["patch_level"], "none")

    def test_lists_are_cut_with_a_count(self):
        names = ["n{0}".format(i) for i in range(20)]
        out = o19_preflight._capped(names)
        self.assertEqual(len(out), o19_preflight.FINGERPRINT_LIST_LIMIT + 1)
        self.assertEqual(out[-1], "... 8 more")

    def test_the_finding_is_informational_and_needs_columns(self):
        c = types.SimpleNamespace(live_names=["a"], columns={}, findings=[])
        o19_preflight.check_source_fingerprint(c, "on")
        self.assertEqual(c.findings, [])
        c.columns = {"a": {"x": "int(11)", "y": "int(11)"}}
        with mock.patch.object(o19_preflight, "SCHEMA_PATCHES",
                               self.PATCHES):
            o19_preflight.check_source_fingerprint(c, "on")
        (f,) = c.findings
        self.assertEqual((f["id"], f["severity"]),
                         ("source-fingerprint", o19_preflight.INFO))
        self.assertIn("update-2011-01-01.sql", f["title"])
        self.assertEqual(o19_preflight.preflight_verdict(c.findings, ())[0],
                         "go")

    def test_the_shipped_scripts_are_well_formed(self):
        self.assertGreater(len(o19_preflight.SCHEMA_PATCHES), 100)
        seen = set()
        for name, origin, province, markers in o19_preflight.SCHEMA_PATCHES:
            self.assertRegex(name, r"^update-\d{4}-\d{2}-\d{2}.*\.sql$")
            self.assertIn(origin, ("oscar", "later"))
            self.assertIn(province, ("", "on", "bc"))
            self.assertTrue(markers, name)
            self.assertLessEqual(len(markers), 6)
            for m in markers:
                self.assertEqual(m, m.lower())
                self.assertNotIn(m, seen, "{0} marks two scripts".format(m))
                seen.add(m)
        names = [p[0] for p in o19_preflight.SCHEMA_PATCHES]
        self.assertEqual(names, sorted(
            names, key=lambda n: (n[7:17], n)))


if __name__ == "__main__":
    unittest.main()

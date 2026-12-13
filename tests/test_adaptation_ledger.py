# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""The adaptation ledger (o19ledger) and the preflight's source
fingerprint: what an operator is told about a dump that is not the
OSCAR 19 commit the manifest was generated from.

Run (from the repository root):
    python3 -m unittest tests.test_adaptation_ledger -v
"""

import contextlib
import io
import json
import os
import stat
import tempfile
import types
import unittest
from unittest import mock

from carlos_ctl import o19_preflight, o19debug, o19etl, o19import, o19ledger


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
                                  "type": "varchar(255)", "nullable": True},
                     "updated": {"origin": "", "type": "datetime",
                                 "nullable": True}},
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

    def test_an_absent_table_says_whether_its_rows_stand(self):
        tables = dict(TABLES, auditTrail={"class": "copy", "cols": ["id"]},
                      seededList={"class": "reference", "cols": ["id"]})
        ledger = o19ledger.build(tables, STAGED, "on", "o19map-test",
                                 tolerated=["auditTrail", "seededList"])
        self.assertEqual(ledger["manifest_tables_absent"],
                         ["auditTrail", "notInDump", "seededList"])
        # P4's own decision (etl_absent_table): only a tolerated copied or
        # merged table is emptied
        self.assertEqual(ledger["manifest_tables_absent_cleared"],
                         ["auditTrail"])
        self.assertEqual(ledger["counts"]["manifest_tables_absent_cleared"],
                         1)
        for table in tables:
            cleared, _note = o19etl.absent_table_disposition(
                table, tables[table].get("class"),
                ["auditTrail", "seededList"], True)
            self.assertEqual(
                table in ledger["manifest_tables_absent_cleared"],
                cleared and table in ledger["manifest_tables_absent"],
                table)
        text = o19ledger.render_text(ledger)
        self.assertIn(
            "3 table(s) of the manifest are not in this dump.\n"
            "CARLOS's own (empty or seeded) tables stand:\n"
            "  notInDump seededList\n"
            "emptied instead: P4 deletes the rows this CARLOS host wrote "
            "there itself, so none stands in for the clinic's:\n"
            "  auditTrail\n", text)

    def test_the_bound_manifest_says_which_absent_tables_are_cleared(self):
        tolerated = list(o19etl.o19map_schema.PRISTINE_TOLERATED_TABLES)
        self.assertTrue(tolerated)
        tables = {t: {"class": "copy", "cols": ["id"]} for t in tolerated}
        ledger = o19ledger.build(tables, {}, "on", "o19map-test")
        self.assertEqual(ledger["manifest_tables_absent_cleared"],
                         sorted(tolerated, key=lambda t: (t.lower(), t)))

    def test_a_name_cannot_start_a_line_of_its_own(self):
        staged = dict(STAGED)
        staged["evil\nFORGED  copy  looks fine\x1b[2J"] = {
            "id": col("int(10)")}
        text = o19ledger.render_text(o19ledger.build(
            TABLES, staged, "on", "o19map-test"))
        self.assertNotIn("\nFORGED", text)
        self.assertNotIn("\x1b", text)
        self.assertIn("evil\\nFORGED  copy  looks fine\\x1b[2J", text)
        for line in text.splitlines():
            self.assertFalse(line.startswith("FORGED"), line)

    def test_an_estimated_patch_level_is_called_an_estimate(self):
        ledger = o19ledger.build(TABLES, STAGED, "on", "o19map-test", {
            "patch_level": "update-2014-01-01.sql",
            "patch_level_estimated": True,
            "later_line_scripts": {"present": 0}})
        self.assertIn("source: patch level estimated at "
                      "update-2014-01-01.sql (no dated script up to it is "
                      "wholly present)\n", o19ledger.render_text(ledger))

    def test_no_fingerprint_is_said_plainly(self):
        ledger = o19ledger.build(TABLES, {}, "on", "o19map-test", None)
        self.assertIn("not identified", o19ledger.render_text(ledger))

    def test_an_adaptive_line_names_both_declarations(self):
        self.assertEqual(
            self.column("preventions", "snomedId")["reason"],
            "not in the OSCAR 19 map; the dump's varchar(100) fills "
            "CARLOS's own varchar(255) (CARLOS has it from "
            "update-2018-01-08.sql)")

    def test_a_refused_column_says_why_and_a_held_one_says_whose_rule(self):
        updated = self.column("preventions", "updated")
        self.assertEqual(
            updated["reason"],
            "CARLOS has a column of this name, but a timestamp value would "
            "be converted to fit CARLOS's datetime; preserved as the live "
            "column import_archived_updated")
        self.assertEqual((updated["source_type"], updated["carlos_type"]),
                         ("timestamp", "datetime"))
        held = self.column("preventions", "lastUpdateUser")
        self.assertEqual(held["held_reason"],
                         TABLES["preventions"]["held"]["lastUpdateUser"])

    def test_a_text_column_is_ruled_in_its_own_character_set(self):
        tables = {"FlowSheetUserCreated": {
            "class": "copy", "cols": ["id"],
            "adaptive": {"xmlContent": {"origin": "update-2019-03-07.sql",
                                        "type": "text", "nullable": True}}}}
        for charset, decision in (("latin1", "needs-ruling"),
                                  ("utf8", "adaptive")):
            staged = {"FlowSheetUserCreated": {
                "id": col("int(10)"),
                "xmlContent": dict(col("text"), charset=charset)}}
            ledger = o19ledger.build(tables, staged, "on", "o19map-test")
            row = ledger["tables"][0]["columns"][0]
            self.assertEqual(row["decision"], decision, charset)
            self.assertEqual(row["source_charset"], charset)
            if decision == "needs-ruling":
                self.assertIn("a text in latin1 can hold values CARLOS's "
                              "text cannot once in utf8mb4", row["reason"])

    def test_the_report_block_names_the_columns(self):
        self.assertEqual(o19ledger.report_lines(self.ledger), [
            o19ledger.summary(self.ledger),
            "source: OSCAR dated scripts through update-2016-03-30.sql; "
            "2 script(s) only later lines (stable, Open-O) carry",
            "filled from the dump by the adaptive rule (1): "
            "preventions.snomedId",
            "awaiting a manifest ruling, archived meanwhile (3): "
            "preventions.lastUpdateUser, preventions.updated, "
            "security.mfaSecret"])

    def test_the_trace_fields_hold_names_and_declarations_only(self):
        fields = o19ledger.trace_fields(self.ledger)
        self.assertEqual(fields["adaptive_by_column"], {
            "preventions.snomedId": {
                "source_column": "SNOMEDID", "source_type": "varchar(100)",
                "source_charset": None, "source_nullable": True,
                "carlos_type": "varchar(255)", "carlos_nullable": True,
                "carlos_primitive": False,
                "origin": "update-2018-01-08.sql"}})
        self.assertEqual(fields["needs_ruling_by_column"], {
            "preventions.lastUpdateUser": {
                "held": TABLES["preventions"]["held"]["lastUpdateUser"]},
            "preventions.updated": {
                "source_column": "updated", "source_type": "timestamp",
                "source_charset": None, "source_nullable": True,
                "carlos_type": "datetime", "carlos_nullable": True,
                "carlos_primitive": False},
            "security.mfaSecret": {
                "held": TABLES["security"]["held"]["mfaSecret"]}})
        self.assertEqual(fields["ledger_columns"],
                         self.ledger["counts"]["columns"])
        self.assertEqual(fields["source_patch_level"],
                         "update-2016-03-30.sql")
        self.assertEqual(fields["later_line_scripts_present"], 2)
        json.dumps(fields)

    def test_an_enum_is_traced_by_its_kind_alone(self):
        # its members can be values, like a column default
        tables = {"t": {"class": "copy", "cols": ["id"], "adaptive": {
            "status": {"origin": "", "type": "enum('Dr Smith','Dr Jones')",
                       "nullable": True},
            "kind": {"origin": "", "type": "enum('a','b')",
                     "nullable": True}}}}
        staged = {"t": {"id": col("int(10)"),
                        "status": col("enum('Dr Smith','Dr Jones')"),
                        "kind": col("enum('a','c')")}}
        ledger = o19ledger.build(tables, staged, "on", "o19map-test")
        fields = o19ledger.trace_fields(ledger)
        self.assertEqual(fields["adaptive_by_column"]["t.status"]
                         ["source_type"], "enum")
        self.assertEqual(fields["needs_ruling_by_column"]["t.kind"]
                         ["carlos_type"], "enum")
        self.assertNotIn("Smith", json.dumps(fields))
        self.assertNotIn("'c'", json.dumps(fields))


@mock.patch.object(o19import.o19map_schema, "clinical_defaults_supported", new=lambda: False)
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
                written = json.load(fh)
            self.assertEqual(written["kind"], o19ledger.KIND)
            # the file is the ledger returned, whole
            self.assertEqual(written, json.loads(json.dumps(ledger)))
            with open(os.path.join(d, o19ledger.TEXT_FILE)) as fh:
                self.assertEqual(fh.read(), o19ledger.render_text(ledger))
            self.assertEqual(
                [n for n in os.listdir(d) if n.endswith(".partial")], [])
            with open(os.path.join(d, "report.txt")) as fh:
                text = fh.read()
            self.assertIn("== P2 adaptation ledger ==\nadaptation ledger:",
                          text)
            self.assertIn("source: none of OSCAR's dated scripts found", text)
            self.assertIn("filled from the dump by the adaptive rule (1): "
                          "preventions.snomedId", text)
            self.assertIn("awaiting a manifest ruling, archived meanwhile "
                          "(3):", text)
            self.assertIn("details: " + os.path.join(d, o19ledger.TEXT_FILE),
                          text)

    def trace(self, d, verbose):
        return o19debug.Diagnostics(d, o19import.append_private,
                                    verbose=verbose, mode="dry-run",
                                    resume=False, version="1.4.0",
                                    manifest="o19map-test", timeout=90)

    def events(self, d):
        path = os.path.join(d, o19debug.FILENAME)
        if not os.path.exists(path):
            return []
        with open(path) as fh:
            return [json.loads(line) for line in fh]

    def test_the_trace_records_the_plan_under_debug_only(self):
        for verbose in (True, False):
            with tempfile.TemporaryDirectory() as d:
                ctx = {"query": None, "state_dir": d, "province": "on",
                       "diagnostics": self.trace(d, verbose)}
                with mock.patch.object(o19etl, "introspect_columns",
                                       return_value=STAGED), \
                        mock.patch.object(o19import.o19map_schema,
                                          "TABLES", TABLES):
                    o19import.write_adaptation_ledger(ctx, {"findings": []})
                planned = [e for e in self.events(d)
                           if e["event"] == "adaptation_planned"]
                if not verbose:
                    self.assertEqual(planned, [])
                    continue
                self.assertEqual(len(planned), 1)
                record = planned[0]
                self.assertEqual(record["phase"], "P2")
                self.assertEqual(record["carlos_ctl_version"], "1.4.0")
                self.assertEqual(
                    sorted(record["adaptive_by_column"]),
                    ["preventions.snomedId"])
                self.assertEqual(
                    sorted(record["needs_ruling_by_column"]),
                    ["preventions.lastUpdateUser", "preventions.updated",
                     "security.mfaSecret"])
                # the metadata read is an operation like any other
                operations = [e.get("operation") for e in self.events(d)
                              if e["event"] in ("started", "completed")]
                self.assertIn("read staged column definitions for the "
                              "adaptation ledger", operations)

    def test_a_metadata_failure_is_traced_and_reported(self):
        with tempfile.TemporaryDirectory() as d:
            ctx = {"query": None, "state_dir": d, "province": "on",
                   "diagnostics": self.trace(d, False)}
            denied = o19etl.QueryError(
                "SELECT ...", "ERROR 1142 (42000) at line 1: SELECT command "
                "denied to user 'x'@'localhost' for table 'COLUMNS'")
            with mock.patch.object(o19etl, "introspect_columns",
                                   side_effect=denied), \
                    mock.patch.object(o19debug, "warn") as warned, \
                    mock.patch.object(o19import, "log") as log:
                self.assertIsNone(o19import.write_adaptation_ledger(
                    ctx, {"findings": []}))
            failed = [e for e in self.events(d) if e["event"] == "failed"]
            self.assertEqual(len(failed), 1)
            self.assertEqual(failed[0]["phase"], "P2")
            self.assertEqual(failed[0]["operation"], "read staged column "
                             "definitions for the adaptation ledger")
            self.assertEqual(failed[0]["mariadb_errno"], 1142)
            self.assertNotIn("denied to user", json.dumps(failed[0]))
            self.assertIn("Database diagnostics recorded in",
                          warned.call_args[0][0])
            self.assertIn("adaptation ledger not written",
                          log.call_args[0][0])
            with open(os.path.join(d, "report.txt")) as fh:
                self.assertIn("== P2 adaptation ledger ==\nnot written: the "
                              "staged column definitions could not be read",
                              fh.read())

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

    @staticmethod
    def cannot_start(sql, db=None):
        """ctx["query"] when the database client cannot be started at all:
        util.run starts it with subprocess, so the failure is an OSError,
        which no query wrapper turns into a RuntimeError."""
        raise FileNotFoundError(2, "No such file or directory", "mariadb")

    def test_a_client_that_cannot_start_is_logged_not_fatal(self):
        with tempfile.TemporaryDirectory() as d:
            # an earlier run's pair must not stand in for this run's
            for name in (o19ledger.TEXT_FILE, o19ledger.JSON_FILE):
                with open(os.path.join(d, name), "w") as fh:
                    fh.write("stale")
            ctx = {"query": self.cannot_start, "state_dir": d,
                   "province": "on", "diagnostics": self.trace(d, False)}
            with mock.patch.object(o19debug, "warn"), \
                    mock.patch.object(o19import, "log") as log:
                self.assertIsNone(o19import.write_adaptation_ledger(
                    ctx, {"findings": []}))
            self.assertEqual(
                log.call_args[0][0],
                "adaptation ledger not written: could not read the staged "
                "column definitions ([Errno 2] No such file or directory: "
                "'mariadb')")
            for name in (o19ledger.TEXT_FILE, o19ledger.JSON_FILE):
                self.assertFalse(os.path.exists(os.path.join(d, name)))
            failed = [e for e in self.events(d) if e["event"] == "failed"]
            self.assertEqual([(e["operation"], e["exception"]) for e in failed],
                             [("read staged column definitions for the "
                               "adaptation ledger", "FileNotFoundError")])
            with open(os.path.join(d, "report.txt")) as fh:
                self.assertIn("== P2 adaptation ledger ==\nnot written: the "
                              "staged column definitions could not be read",
                              fh.read())

    def test_p2_records_its_verdict_when_the_ledger_cannot_be_read(self):
        # the ledger explains the plan and decides nothing: a client that
        # fails to start for its one read must not cost the run its verdict
        report = {"verdict": "go", "exit_code": 0, "acknowledged": [],
                  "required_accepts": [], "findings": []}
        with tempfile.TemporaryDirectory() as d:
            ctx = {"state_dir": d, "state": {"phases": {}},
                   "query": lambda sql, db=None: [], "province": "on",
                   "accepted": [], "properties": None, "dry_run": True}
            out = io.StringIO()
            with mock.patch.object(o19import.o19_preflight, "run_checks",
                                   lambda *a, **k: report), \
                    mock.patch.object(o19import.o19_preflight, "render_text",
                                      lambda r: "PREFLIGHT TEXT\n"), \
                    mock.patch.object(o19import, "preflight_width_problems",
                                      return_value=[]), \
                    mock.patch.object(o19etl, "introspect_columns",
                                      side_effect=lambda query, schema:
                                      self.cannot_start("")), \
                    mock.patch.object(o19import, "content_transfer_check",
                                      lambda ctx: {"summary": "clean"}), \
                    mock.patch.object(o19import, "report_content_transfer",
                                      lambda ctx, content: None), \
                    mock.patch.object(o19import, "log"), \
                    contextlib.redirect_stdout(out):
                returned = o19import.run_p2(ctx)
            self.assertEqual(returned["verdict"], "go")
            self.assertEqual(out.getvalue(), "PREFLIGHT TEXT\n")
            with open(os.path.join(d, "report.txt")) as fh:
                text = fh.read()
            self.assertIn("== P2 adaptation ledger ==\nnot written", text)
            self.assertIn("== P2 preflight ==\nverdict: go;", text)

    @staticmethod
    def full_for_the_ledger(real):
        """report_append as a workspace left full by the ledger's own
        files: the verdict's block fits, the ledger's does not."""
        def append(state_dir, title, body):
            if title == "P2 adaptation ledger":
                raise OSError(28, "No space left on device")
            return real(state_dir, title, body)
        return append

    def test_a_block_that_does_not_fit_gives_the_space_back(self):
        with tempfile.TemporaryDirectory() as d:
            ctx = {"query": None, "state_dir": d, "province": "on"}
            with mock.patch.object(o19etl, "introspect_columns",
                                   return_value=STAGED), \
                    mock.patch.object(o19import.o19map_schema, "TABLES",
                                      TABLES), \
                    mock.patch.object(o19import, "report_append",
                                      self.full_for_the_ledger(
                                          o19import.report_append)), \
                    mock.patch.object(o19import, "log") as log:
                self.assertIsNone(o19import.write_adaptation_ledger(
                    ctx, {"findings": []}))
            self.assertEqual([c[0][0] for c in log.call_args_list], [
                "adaptation ledger: its block could not be added to "
                "report.txt (OSError: [Errno 28] No space left on device)",
                "adaptation ledger not kept: its files are removed to "
                "leave the workspace's space to the rest of P2"])
            self.assertEqual(os.listdir(d), [])

    def test_a_not_written_block_that_does_not_fit_is_logged_not_fatal(self):
        with tempfile.TemporaryDirectory() as d:
            ctx = {"query": None, "state_dir": d, "province": "on"}
            with mock.patch.object(o19etl, "introspect_columns",
                                   side_effect=RuntimeError("denied")), \
                    mock.patch.object(o19import, "report_append",
                                      self.full_for_the_ledger(
                                          o19import.report_append)), \
                    mock.patch.object(o19import, "log") as log:
                self.assertIsNone(o19import.write_adaptation_ledger(
                    ctx, {"findings": []}))
            self.assertIn("could not be added to report.txt",
                          log.call_args[0][0])

    def test_p2_records_its_verdict_when_the_ledger_block_does_not_fit(self):
        # the ledger's files leave too little room for its block: P2 has
        # already recorded the verdict, and still returns its result
        report = {"verdict": "go", "exit_code": 0, "acknowledged": [],
                  "required_accepts": [], "findings": []}
        with tempfile.TemporaryDirectory() as d:
            ctx = {"state_dir": d, "state": {"phases": {}},
                   "query": lambda sql, db=None: [], "province": "on",
                   "accepted": [], "properties": None, "dry_run": True}
            with mock.patch.object(o19import.o19_preflight, "run_checks",
                                   lambda *a, **k: report), \
                    mock.patch.object(o19import.o19_preflight, "render_text",
                                      lambda r: "PREFLIGHT TEXT\n"), \
                    mock.patch.object(o19import, "preflight_width_problems",
                                      return_value=[]), \
                    mock.patch.object(o19etl, "introspect_columns",
                                      side_effect=lambda query, schema:
                                      STAGED if schema == o19import.STAGING_SCHEMA
                                      else {}), \
                    mock.patch.object(o19import.o19map_schema, "TABLES",
                                      TABLES), \
                    mock.patch.object(o19import, "report_append",
                                      self.full_for_the_ledger(
                                          o19import.report_append)), \
                    mock.patch.object(o19import, "content_transfer_check",
                                      lambda ctx: {"summary": "clean"}), \
                    mock.patch.object(o19import, "report_content_transfer",
                                      lambda ctx, content: None), \
                    mock.patch.object(o19import, "log"), \
                    contextlib.redirect_stdout(io.StringIO()):
                returned = o19import.run_p2(ctx)
            self.assertIs(returned, report)
            with open(os.path.join(d, "report.txt")) as fh:
                self.assertEqual(fh.read(), "== P2 preflight ==\n"
                                 "verdict: go; acknowledged: none\n\n")
            for name in (o19ledger.TEXT_FILE, o19ledger.JSON_FILE):
                self.assertFalse(os.path.exists(os.path.join(d, name)))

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
            with open(os.path.join(d, "report.txt")) as fh:
                self.assertIn("not written: TypeError: bad entry", fh.read())

    @staticmethod
    def volume(free):
        """_statvfs_nearest for a volume with `free` bytes available, in
        4 KiB blocks."""
        return lambda path: types.SimpleNamespace(f_frsize=4096,
                                                  f_bavail=free // 4096)

    def test_the_reserve_is_counted_in_whole_blocks(self):
        reserve = o19import.LEDGER_RESERVE_BYTES
        texts = ["x" * 5000, ""]     # two blocks, and none for nothing
        with mock.patch.object(o19import, "_statvfs_nearest",
                               self.volume(reserve + 8192)):
            self.assertIsNone(o19import.ledger_space_refusal("/w", texts))
        with mock.patch.object(o19import, "_statvfs_nearest",
                               self.volume(reserve + 4096)):
            self.assertEqual(
                o19import.ledger_space_refusal("/w", texts),
                "the workspace's volume has 16 MiB free, and the ledger's "
                "8 KiB would leave less than the 16 MiB P2 keeps for the "
                "writes after it")

    def test_a_ledger_that_would_crowd_the_rest_of_p2_is_not_written(self):
        with tempfile.TemporaryDirectory() as d:
            # an earlier run's pair and a stopped write's staging files
            # must not stand in for this run's ledger either
            for name in o19import.LEDGER_FILES + o19import.LEDGER_STAGING:
                with open(os.path.join(d, name), "w") as fh:
                    fh.write("stale")
            ctx = {"query": None, "state_dir": d, "province": "on"}
            with mock.patch.object(o19etl, "introspect_columns",
                                   return_value=STAGED), \
                    mock.patch.object(o19import.o19map_schema, "TABLES",
                                      TABLES), \
                    mock.patch.object(o19import, "_statvfs_nearest",
                                      self.volume(
                                          o19import.LEDGER_RESERVE_BYTES)), \
                    mock.patch.object(o19import, "write_private") as written, \
                    mock.patch.object(o19import, "log") as log:
                self.assertIsNone(o19import.write_adaptation_ledger(
                    ctx, {"findings": []}))
            written.assert_not_called()
            self.assertEqual(os.listdir(d), ["report.txt"])
            self.assertRegex(
                log.call_args[0][0],
                r"^adaptation ledger not written: the workspace's volume has "
                r"16 MiB free, and the ledger's [1-9][0-9]* KiB would leave "
                r"less than the 16 MiB P2 keeps for the writes after it$")
            with open(os.path.join(d, "report.txt")) as fh:
                self.assertEqual(
                    fh.read(), "== P2 adaptation ledger ==\nnot written: "
                    + log.call_args[0][0][len("adaptation ledger not "
                                              "written: "):] + "\n\n")

    def test_p2_goes_on_to_its_content_check_without_a_crowding_ledger(self):
        # the workspace keeps no more than P2's reserve: the verdict is
        # recorded, the ledger is not written, and the content check and
        # its report still run
        report = {"verdict": "go", "exit_code": 0, "acknowledged": [],
                  "required_accepts": [], "findings": []}
        with tempfile.TemporaryDirectory() as d:
            ctx = {"state_dir": d, "state": {"phases": {}},
                   "query": lambda sql, db=None: [], "province": "on",
                   "accepted": [], "properties": None, "dry_run": True}
            checked = []
            with mock.patch.object(o19import.o19_preflight, "run_checks",
                                   lambda *a, **k: report), \
                    mock.patch.object(o19import.o19_preflight, "render_text",
                                      lambda r: "PREFLIGHT TEXT\n"), \
                    mock.patch.object(o19import, "preflight_width_problems",
                                      return_value=[]), \
                    mock.patch.object(o19etl, "introspect_columns",
                                      side_effect=lambda query, schema:
                                      STAGED if schema == o19import.STAGING_SCHEMA
                                      else {}), \
                    mock.patch.object(o19import.o19map_schema, "TABLES",
                                      TABLES), \
                    mock.patch.object(o19import, "_statvfs_nearest",
                                      self.volume(
                                          o19import.LEDGER_RESERVE_BYTES)), \
                    mock.patch.object(o19import, "content_transfer_check",
                                      lambda ctx: {"summary": "clean"}), \
                    mock.patch.object(o19import, "report_content_transfer",
                                      lambda ctx, content:
                                      checked.append(content)), \
                    mock.patch.object(o19import, "log"), \
                    contextlib.redirect_stdout(io.StringIO()):
                returned = o19import.run_p2(ctx)
            self.assertIs(returned, report)
            self.assertEqual(checked, [{"summary": "clean"}])
            with open(os.path.join(d, "report.txt")) as fh:
                text = fh.read()
            self.assertTrue(text.startswith(
                "== P2 preflight ==\nverdict: go; acknowledged: none\n\n"
                "== P2 adaptation ledger ==\nnot written: the workspace's "
                "volume has 16 MiB free"), text)
            for name in o19import.LEDGER_FILES + o19import.LEDGER_STAGING:
                self.assertFalse(os.path.exists(os.path.join(d, name)))

    def test_a_stopped_writes_staging_files_are_retired_with_the_run(self):
        # a P2 stopped between writing the two files and publishing them
        # (a kill, or the operator's Ctrl-C) leaves the staging names;
        # cleanup retires them with the rest of the run
        with tempfile.TemporaryDirectory() as d:
            ctx = {"query": None, "state_dir": d, "province": "on"}
            with mock.patch.object(o19etl, "introspect_columns",
                                   return_value=STAGED), \
                    mock.patch.object(o19import.o19map_schema, "TABLES",
                                      TABLES), \
                    mock.patch.object(o19import.os, "replace",
                                      side_effect=KeyboardInterrupt), \
                    self.assertRaises(KeyboardInterrupt):
                o19import.write_adaptation_ledger(ctx, {"findings": []})
            self.assertEqual(sorted(os.listdir(d)),
                             sorted(o19import.LEDGER_STAGING))
            o19import.save_state(d, {"phases": {"verify": {"status": "done"}}})
            suffix = o19import.archive_state(d)[len("state.json"):]
            self.assertEqual(sorted(os.listdir(d)), sorted(
                name + suffix for name in
                o19import.LEDGER_STAGING + ("state.json",)))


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

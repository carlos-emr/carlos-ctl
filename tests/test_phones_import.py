# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""The phone conversion step of import-o19 (contract: the carlos
repository's PhoneNumberConversionCli, route `import`). The Java launch is
faked; these tests pin where the step runs, what it passes, what the ledger
records and that no value ever reaches a report."""

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from carlos_ctl import o19host, o19import, o19props, phones

SECTION = {
    "version": 1,
    "archive_table": "phone_number_original",
    "contact_columns": {"demographic": ["phone"], "pharmacyInfo": ["fax"]},
    "contact_keys": {"demographicExt": ["demo_cell"], "property": ["rxPhone"]},
    "whole_columns": {"provider": ["comments"], "clinic": ["clinic_delim_phone"]},
    "notes_columns": {"Contact": ["note"]},
    "notes_keys": {"demographicExt": ["phoneComment"]},
    "added_row_keys": {"demographicExt": ["phone_preference", "phoneComment"]},
}
TABLES = {"demographic": {"class": "copy"}, "pharmacyInfo": {"class": "copy"},
          "demographicExt": {"class": "copy"}, "property": {"class": "merge"},
          "provider": {"class": "copy"}, "clinic": {"class": "copy"}}
REPORT = {"mode": "convert", "route": "import", "runId": 99, "changed": 5,
          "notStored": 0, "sevenDigit": 2,
          "byKind": {"converted": 4, "cleared": 1}, "byFix": {"A": 1},
          "zerosOrX": 0, "skipped": [], "addedRows": {}}
RUN_ID_SQL = "WHERE kind='run' AND route='import'"


class _Host(o19host.Host):
    def __init__(self, report=None):
        self.calls = []
        self.report = report if report is not None else dict(REPORT)

    def phone_conversion(self, mode, route, **kw):
        self.calls.append((mode, route, kw))
        return dict(self.report)


class _Base(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="phones-import-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.properties = os.path.join(self.root, "oscar.properties")
        with open(self.properties, "w", encoding="latin-1") as fh:
            fh.write("phoneprefix = 604-\n")
        self.queries = []
        self.host = _Host()
        self.staged = set(TABLES)
        self.run_rows = {}
        self.digest = ["12", "123", "456", "0"]
        self.added = {"demographicExt.phoneComment": 2, "demographicExt.phone_preference": 10}
        launch = self.host.phone_conversion

        def launch_and_record(mode, route, **kw):
            report = launch(mode, route, **kw)
            if mode == "convert":
                run_id = max(self.run_rows, default=6) + 1
                self.run_rows[run_id] = dict(report, runId=run_id, addedRows=self.added)
            return report

        self.host.phone_conversion = launch_and_record

    def query(self, sql, db=None):
        self.queries.append(sql)
        if "BIT_XOR" in sql:
            return [self.digest]
        if "information_schema.TABLES" in sql:
            return [[name] for name in self.staged]
        if RUN_ID_SQL in sql:
            if "MAX(id)" in sql:
                return [[str(max(self.run_rows, default=0))]]
            self.assertIn("JSON_REMOVE(detail, '$.clinicSqlFindings')", sql)
            previous = int(sql.split("AND id > ")[1].split()[0])
            return [[str(i), json.dumps(self.run_rows[i])]
                    for i in sorted(self.run_rows) if i > previous][:1]
        return []

    def ctx(self, **extra):
        ctx = {"state_dir": self.root, "state": {"phases": {}},
               "query": self.query, "target_db": "carlos",
               "dev_target": False, "dry_run": False,
               "properties": self.properties, "local_area_code": "604",
               "province": "on"}
        ctx.update(extra)
        return ctx

    @contextlib.contextmanager
    def patched(self, section=SECTION):
        err = io.StringIO()
        with mock.patch.object(o19import, "HOST", self.host), \
                mock.patch.object(phones, "feature", return_value=section), \
                mock.patch.object(o19import.o19map_schema, "TABLES", TABLES), \
                mock.patch.object(o19import, "save_state"), \
                mock.patch.object(o19import, "report_append") as append, \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(err):
            self.append = append
            self.err = err
            yield


class RunPhonesTest(_Base):

    def test_step_is_skipped_silently_without_the_marker(self):
        ctx = self.ctx()
        with self.patched(section=None):
            o19import.run_phones(ctx)
        self.assertEqual(self.host.calls, [])
        self.assertNotIn("phones", ctx["state"]["phases"])
        self.append.assert_not_called()
        self.assertEqual(self.err.getvalue(), "")
        self.assertEqual(self.queries, [])

    def test_step_passes_route_area_code_prefix_and_stale_tables(self):
        with self.patched():
            o19import.run_phones(self.ctx())
        self.assertEqual(len(self.host.calls), 1)
        mode, route, kw = self.host.calls[0]
        self.assertEqual((mode, route), ("convert", "import"))
        self.assertEqual(kw["area_code"], "604")
        self.assertNotIn("clinic_prefix", kw)
        self.assertEqual(sorted(kw["stale_tables"]),
                         ["clinic", "demographic", "demographicExt",
                          "pharmacyInfo", "provider"])
        self.assertNotIn("property", kw["stale_tables"])
        self.assertNotIn("schema", kw)

    def test_step_without_an_area_code_passes_none(self):
        ctx = self.ctx(local_area_code=None, statement_timeout=18)
        with self.patched(), mock.patch.dict(o19import._DB_OWNERSHIP_LOCK, fd=17), \
                mock.patch.dict(o19import._WORKSPACE_LOCK, fd=19):
            o19import.run_phones(ctx)
        kw = self.host.calls[0][2]
        self.assertIsNone(kw["area_code"])
        self.assertEqual(kw["statement_timeout"], 18)
        self.assertEqual(kw["lock_fds"], (17, 19))
        self.assertIsNone(ctx["state"]["phases"]["phones"]["area_code"])

    def test_no_area_code_is_durable_before_dispatch(self):
        ctx = self.ctx(local_area_code=None)
        self.host.phone_conversion = mock.Mock(side_effect=InterruptedError)
        with self.patched(), self.assertRaises(InterruptedError):
            o19import.run_phones(ctx)
        self.assertIsNone(ctx["state"]["phases"]["phones"]["area_code"])

    def test_step_records_run_id_and_added_rows_from_the_database(self):
        ctx = self.ctx()
        with self.patched():
            o19import.run_phones(ctx)
        entry = ctx["state"]["phases"]["phones"]
        self.assertEqual(entry["status"], "done")
        # the report says runId 99 and 0 added rows; the database says 7 and 12
        self.assertEqual(entry["run_id"], 7)
        self.assertEqual(entry["appended"], {"demographicExt": 12})
        self.assertEqual(entry["report"]["runId"], 7)
        self.assertTrue(any("`carlos`" in q and RUN_ID_SQL in q
                            for q in self.queries))

    def test_absent_tables_keep_their_archive_and_new_rows_are_recorded(self):
        self.staged -= {"pharmacyInfo", "demographicExt"}
        ctx = self.ctx()
        with self.patched():
            o19import.run_phones(ctx)
        self.assertEqual(self.host.calls[0][2]["stale_tables"], ["demographic", "provider", "clinic"])
        self.assertEqual(ctx["state"]["phases"]["phones"]["appended"], {"demographicExt": 12})
        self.assertFalse(any("`o19_import`.`demographicExt`" in q for q in self.queries))

    def test_step_dies_when_the_database_holds_no_run_row(self):
        ctx = self.ctx()
        self.host.phone_conversion = mock.Mock(return_value=REPORT)
        with self.patched(), self.assertRaises(SystemExit):
            o19import.run_phones(ctx)
        self.assertFalse(o19import.phase_done(ctx["state"], "phones"))

    def test_missing_verification_key_stops_the_step_before_conversion(self):
        ctx = self.ctx()
        with self.patched(), mock.patch.object(o19import.o19etl, "APPENDED_ROW_KEYS", {}), \
                self.assertRaises(SystemExit):
            o19import.run_phones(ctx)
        self.assertEqual(self.host.calls, [])
        self.assertNotIn("phones", ctx["state"]["phases"])

    def test_step_refuses_invalid_committed_counts(self):
        ctx = self.ctx()
        self.added["demographicExt.phoneComment"] = -1
        with self.patched(), self.assertRaises(SystemExit):
            o19import.run_phones(ctx)
        self.assertFalse(o19import.phase_done(ctx["state"], "phones"))

    def test_added_rows_are_counted_by_id_the_way_parity_counts_them(self):
        # P7 independently verifies inserts by id, because the table
        # keeps older rows of a key, so a natural key can find a "twin" for
        # a row the step added
        self.assertEqual(o19import.o19etl.APPENDED_ROW_KEYS["demographicExt"], ["id"])
        sql = o19import.o19etl.appended_row_count_sql(
            "demographicExt", o19import.STAGING_SCHEMA, "carlos")
        self.assertEqual(sql, "SELECT COUNT(*) FROM `carlos`.`demographicExt` d "
                              "WHERE NOT EXISTS (SELECT 1 FROM `o19_import`."
                              "`demographicExt` s WHERE d.`id` <=> s.`id`)")
        for table in SECTION["added_row_keys"]:
            self.assertIn(table, o19import.o19etl.APPENDED_ROW_KEYS)

    def test_step_reports_counts_and_no_value(self):
        with self.patched():
            o19import.run_phones(self.ctx())
        title, body = self.append.call_args[0][1:3]
        self.assertEqual(title, "Phone numbers")
        self.assertIn("converted: 4", body)
        self.assertIn("phoneprefix: 604-", body)

    def test_resumed_import_does_not_repeat_a_finished_step(self):
        ctx = self.ctx(state={"phases": {"phones": {"status": "done"}}})
        with self.patched():
            o19import.run_phones(ctx)
        self.assertEqual(self.host.calls, [])
        self.assertEqual(self.queries, [])

    def test_resume_recovers_the_committed_report_after_an_older_import(self):
        ctx = self.ctx()
        self.run_rows[12] = dict(REPORT, changed=42, runId=12)
        with self.patched(), mock.patch.object(o19import, "mark_done", side_effect=InterruptedError), \
                self.assertRaises(InterruptedError):
            o19import.run_phones(ctx)
        self.assertEqual(ctx["state"]["phases"]["phones"]["previous_run_id"], 12)
        self.digest = ["12", "0", "0", "0"]
        self.host.report = dict(REPORT, changed=0)
        with self.patched():
            o19import.run_phones(ctx)
        entry = ctx["state"]["phases"]["phones"]
        self.assertEqual(len(self.host.calls), 1)
        self.assertEqual(entry["run_id"], 13)
        self.assertEqual(entry["added_digest"], [12, 123, 456, 0])
        self.assertEqual(entry["appended"], {"demographicExt": 12})
        self.assertEqual(entry["report"]["changed"], 5)
        self.assertEqual(entry["report"], self.run_rows[13])

    def test_dev_target_is_not_converted_and_says_so(self):
        ctx = self.ctx(dev_target=True)
        with self.patched():
            o19import.run_phones(ctx)
        self.assertEqual(self.host.calls, [])
        self.assertNotIn("phones", ctx["state"]["phases"])
        self.assertIn("NOT converted", self.err.getvalue())
        self.assertIn("legacy form", self.err.getvalue())
        self.assertIn("No carlos-ctl command", self.err.getvalue())
        self.assertNotIn("phone-convert", self.err.getvalue())
        self.append.assert_called_once()

    def test_resume_retries_after_rollback(self):
        ctx = self.ctx()
        with self.patched(), mock.patch.object(self.host, "phone_conversion", side_effect=SystemExit(1)), \
                self.assertRaises(SystemExit):
            o19import.run_phones(ctx)
        self.assertEqual(ctx["state"]["phases"]["phones"]["status"], "in-progress")
        with self.patched():
            o19import.run_phones(ctx)
        self.assertEqual(len(self.host.calls), 1)
        self.assertEqual(ctx["state"]["phases"]["phones"]["run_id"], 7)


class DryRunPhonesTest(_Base):

    def test_dry_run_reports_counts_from_the_staged_dump(self):
        self.host.report = dict(REPORT, mode="dry-run", changed=3, sevenDigit=1,
                                byKind={"converted": 1, "completed": 1, "note-added": 1})
        with self.patched(), mock.patch.object(o19import, "genpw", return_value="preview-pw"):
            o19import.run_phones_dry_run(self.ctx(dry_run=True, statement_timeout=23))
        self.assertEqual(self.host.calls, [(
            "dry-run", "import",
            {"schema": "o19_import", "area_code": "604",
             "staging_login": (o19import.STAGING_USER, "preview-pw"),
             "statement_timeout": 23, "lock_fds": ()})])
        grants = [q for q in self.queries if "GRANT" in q]
        self.assertEqual(len(grants), len(o19import.STAGING_ACCOUNT_HOSTS))
        self.assertTrue(all(r"GRANT SELECT ON `o19\_import`.*" in q for q in grants))
        self.assertIn("DROP USER", self.queries[-1])
        title, body = self.append.call_args[0][1:3]
        self.assertNotIn("preview-pw", body + self.err.getvalue())
        self.assertEqual(title, "Phone numbers (dry run)")
        for text in ("would change 3 values", "converted: 1", "by fix A: 1", "seven-digit phone numbers: 1",
                     "phoneprefix: 604-"):
            self.assertIn(text, body)

    def test_dry_run_retires_the_reader_when_the_converter_fails(self):
        self.host.phone_conversion = mock.Mock(side_effect=SystemExit(1))
        with self.patched(), self.assertRaises(SystemExit):
            o19import.run_phones_dry_run(self.ctx(dry_run=True))
        self.assertIn("DROP USER", self.queries[-1])
        self.append.assert_not_called()

    def test_dry_run_is_silent_without_the_marker(self):
        with self.patched(section=None):
            o19import.run_phones_dry_run(self.ctx(dry_run=True))
        self.assertEqual(self.host.calls, [])
        self.append.assert_not_called()
        self.assertEqual(self.err.getvalue(), "")

    def test_dry_run_with_dev_target_says_the_count_was_not_run(self):
        with self.patched():
            o19import.run_phones_dry_run(self.ctx(dry_run=True, dev_target=True))
        self.assertEqual(self.host.calls, [])
        title, body = self.append.call_args[0][1:3]
        self.assertEqual(title, "Phone numbers (dry run)")
        self.assertIn("not run", body)
        self.assertEqual(len(body.strip().splitlines()), 1)


class HelpersTest(unittest.TestCase):

    def test_stale_tables_are_the_contact_tables_the_import_replaced(self):
        self.assertEqual(
            phones.stale_tables(SECTION, TABLES, set(TABLES)),
            ["demographic", "pharmacyInfo", "demographicExt", "provider", "clinic"])

    def test_stale_tables_skips_a_table_the_manifest_does_not_know(self):
        section = dict(SECTION, contact_columns={"mystery": ["phone"]})
        self.assertNotIn("mystery", phones.stale_tables(section, TABLES, {"mystery"}))

    def test_stale_tables_include_copied_notes_and_skip_reference_tables(self):
        tables = dict(TABLES, Contact={"class": "copy"}, clinic={"class": "reference"})
        self.assertEqual(phones.stale_tables(SECTION, tables, {"Contact", "clinic"}), ["Contact"])

    def test_bundle_prefix_reads_the_property_and_defaults(self):
        self.assertEqual(phones.bundle_prefix({"phoneprefix": " 604- "}), "604-")
        self.assertEqual(phones.bundle_prefix({}), "905-")
        self.assertEqual(phones.bundle_prefix({"phoneprefix": "  "}), "905-")
        self.assertEqual(phones.bundle_prefix(None), "905-")


class VerbOrderTest(unittest.TestCase):
    """The real `_cmd_import_o19` with every phase faked."""

    BASE = ["--skip-documents",
            "--admin-user", "brk", "--dump", "/x", "--properties", "/y"]

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="phones-verb-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(o19import.release_db_ownership_lock)
        self.addCleanup(o19import._WORKSPACE_LOCK.clear)
        self.events = []

    def run_verb(self, argv, section, dry_run=False, state=None):
        if state is not None:
            o19import.save_state(os.path.join(self.root, "ws"), state)
        ctx = {"state_dir": os.path.join(self.root, "ws"),
               "state": dict(state or {"phases": {}}),
               "province": "on", "dev_target": False, "dry_run": dry_run,
               "query": mock.Mock(), "target_db": "carlos",
               "properties": "/y", "local_area_code": None}

        def phase(name, result=None):
            def call(*a, **k):
                self.events.append(name)
                return result
            return call

        lock = os.path.join(self.root, "var", ".lock")
        err = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                o19host.Host, "db_ownership_lock_path", lambda _s: lock))
            stack.enter_context(mock.patch.object(
                o19host, "STATE_DIR", os.path.join(self.root, "ws")))
            stack.enter_context(mock.patch.object(
                phones, "feature", return_value=section))
            stack.enter_context(mock.patch.object(
                o19import.os, "geteuid", return_value=0))

            def make_ctx(args, import_mode):
                self.args = args
                ctx["local_area_code"] = args.local_area_code
                return ctx
            stack.enter_context(mock.patch.object(
                o19import, "_make_ctx", side_effect=make_ctx))
            stack.enter_context(mock.patch.object(
                o19import, "webapp_running_refusal", return_value=None))
            for name in ("run_p0", "run_p3", "run_p1", "run_p4", "run_p5",
                         "run_p6", "run_phones", "run_phones_dry_run",
                         "run_p7"):
                stack.enter_context(mock.patch.object(
                    o19import, name, side_effect=phase(name)))
            stack.enter_context(mock.patch.object(
                o19import, "run_p2",
                side_effect=phase("run_p2", {"exit_code": 0})))
            stack.enter_context(mock.patch.object(
                o19props, "run_props", side_effect=phase("run_props")))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(contextlib.redirect_stderr(err))
            try:
                code = o19import._cmd_import_o19(argv)
            except SystemExit as exc:
                code = exc.code if exc.code is not None else 0
        return code, err.getvalue()

    def test_step_runs_after_props_and_before_verify(self):
        code, _ = self.run_verb(self.BASE, SECTION)
        self.assertEqual(code, 0)
        self.assertEqual(self.events,
                         ["run_p0", "run_p3", "run_p1", "run_p2", "run_p4",
                          "run_p5", "run_p6", "run_phones", "run_p7"])

    def test_dry_run_adds_the_count_after_the_props_report(self):
        code, _ = self.run_verb(self.BASE + ["--dry-run"], SECTION, dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.events, ["run_p0", "run_p1", "run_p2", "run_props",
                                       "run_phones_dry_run"])

    def test_area_code_without_the_marker_refuses_before_anything_runs(self):
        code, message = self.run_verb(
            self.BASE + ["--local-area-code", "604"], None)
        self.assertNotIn(code, (0, None))
        self.assertIn("the installed CARLOS has no phone conversion", message)
        self.assertEqual(self.events, [])

    def test_bad_area_code_refuses_before_anything_runs(self):
        code, message = self.run_verb(
            self.BASE + ["--local-area-code", "911"], SECTION)
        self.assertNotIn(code, (0, None))
        self.assertIn("not an area code", message)
        self.assertEqual(self.events, [])

    def test_dev_target_refuses_an_area_code_before_anything_runs(self):
        for flag in (["--dev-target"], ["--mariadb-arg=--protocol=socket"]):
            with self.subTest(flag=flag):
                self.events.clear()
                code, message = self.run_verb(
                    self.BASE + flag + ["--local-area-code", "604"], SECTION)
                self.assertNotIn(code, (0, None))
                self.assertIn("cannot be used with --dev-target", message)
                self.assertEqual(self.events, [])

    def test_the_area_code_is_recorded_when_the_import_starts(self):
        self.run_verb(self.BASE + ["--local-area-code", "604"], SECTION)
        saved = o19import.load_state(os.path.join(self.root, "ws"))
        self.assertEqual(saved["phone_area_code"], "604")

    def test_no_area_code_records_none(self):
        self.run_verb(self.BASE, SECTION)
        saved = o19import.load_state(os.path.join(self.root, "ws"))
        self.assertNotIn("phone_area_code", saved)

    def test_a_dry_run_records_nothing(self):
        self.run_verb(self.BASE + ["--dry-run", "--local-area-code", "604"],
                      SECTION, dry_run=True)
        saved = o19import.load_state(os.path.join(self.root, "ws"))
        self.assertNotIn("phone_area_code", saved)

    RUNNING = {"phases": {"backup": {"status": "done"}},
               "phone_area_code": "604", "accepted": [], "inputs": {}}

    def test_resume_without_the_option_uses_the_recorded_area_code(self):
        code, _ = self.run_verb(self.BASE + ["--resume"], SECTION,
                                state=dict(self.RUNNING))
        self.assertEqual(code, 0)
        self.assertEqual(self.args.local_area_code, "604")

    def test_resume_with_the_same_area_code_continues(self):
        code, _ = self.run_verb(
            self.BASE + ["--resume", "--local-area-code", "604"], SECTION,
            state=dict(self.RUNNING))
        self.assertEqual(code, 0)

    def test_resume_with_a_conflicting_area_code_dies_before_any_phase(self):
        code, message = self.run_verb(
            self.BASE + ["--resume", "--local-area-code", "416"], SECTION,
            state=dict(self.RUNNING))
        self.assertNotIn(code, (0, None))
        self.assertIn("differs from the 604 recorded", message)
        self.assertEqual(self.events, [])

    def test_resume_cannot_add_an_area_code_after_dispatch(self):
        for status in ("in-progress", "done"):
            state = {"phases": {"phones": {"status": status, "area_code": None}},
                     "accepted": [], "inputs": {}}
            code, message = self.run_verb(
                self.BASE + ["--resume", "--local-area-code", "604"], SECTION, state=state)
            self.assertNotIn(code, (0, None))
            self.assertIn("without an area code", message)
            self.assertEqual(self.events, [])

    def test_a_fresh_start_over_a_failed_one_takes_the_new_area_code(self):
        # state with no phase is not a run: nothing carries over
        code, _ = self.run_verb(
            self.BASE + ["--local-area-code", "416"], SECTION,
            state={"phases": {}, "phone_area_code": "604", "accepted": [],
                   "inputs": {}})
        self.assertEqual(code, 0)
        self.assertEqual(self.args.local_area_code, "416")

    def test_parser_takes_the_area_code_for_an_import_only(self):
        args = o19import._parser("x", import_mode=True).parse_args(
            ["--local-area-code", "604"])
        self.assertEqual(args.local_area_code, "604")
        self.assertIsNone(o19import._parser("x", import_mode=True)
                          .parse_args([]).local_area_code)


if __name__ == "__main__":
    unittest.main()

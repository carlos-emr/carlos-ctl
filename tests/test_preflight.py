# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Preflight verdict contract tests (docs plan §6.1).

A fake query callable serves canned information_schema and COUNT results,
so every blocker/advisory classification and the verdict/exit-code/accept
contract is pinned without a database.

Run (from the repository root):
    python3 -m unittest discover -v -s tests -t .
"""

import contextlib
import io
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from carlos_ctl import o19_preflight as pf
from carlos_ctl import o19etl

from . import MANIFEST_FIXTURES
from .carlos_src import carlos_path, requires_carlos_src


class FakeDb(object):
    """Serves the exact SQL shapes run_checks() issues."""

    def __init__(self, tables=None, where_counts=None, columns=None,
                 rows=None, grants=None, charset=None, regexp_hex=True):
        # tables: {name: rowcount}; where_counts: {(table, substring): n};
        # rows: {sql substring: canned rows} for non-COUNT queries.
        # grants: what SHOW GRANTS answers; the default is the documented
        # -uroot account, so every other test keeps measuring what it
        # was written to measure
        self.grants = ([["GRANT ALL PRIVILEGES ON *.* TO `root`@`localhost`"]]
                       if grants is None else grants)
        # charset: {(table, column): {"n": .., "multi": .., "partial": .., "bad": ..}}
        # Several counts share the same round-trip predicate. Distinguish
        # them by the whole query shape. Old regex engines skip markers.
        self.charset = dict(charset or {})
        self.regexp_hex = regexp_hex
        self.tables = dict(tables or {})
        self.where_counts = dict(where_counts or {})
        # every Facility row is enabled unless a test says otherwise
        if "Facility" in self.tables and not any(
                t == "Facility" for t, _ in self.where_counts):
            self.where_counts[("Facility", "disabled = 0")] = \
                self.tables["Facility"]
        self.columns = dict(columns or {})
        for table, key in (("document", "document_no"), ("drugs", "drugid"), ("favorites", "id")):
            if table in self.tables:
                self.columns.setdefault(table, [key])
        self.rows = dict(rows or {})
        self.queries = []

    def __call__(self, sql):
        self.queries.append(sql)
        if sql.endswith("; SHOW COUNT(*) WARNINGS"):
            return self(sql.rsplit(";", 1)[0]) + [["0"]]
        if sql.startswith("SELECT HEX(CASE WHEN "):
            return [["436166C3A9"]]
        if sql.startswith("SELECT COUNT(*) FROM (SELECT "):
            match = re.search(r" FROM `drugs`\) enc WHERE (.+)$", sql)
            if not match:
                raise AssertionError("unexpected exact-scan relation: " + sql)
            where = match.group(1)
            spec = self.charset.get(("drugs", "special"), {})
            if " OR NOT (BINARY candidate <=>" in where:
                n = max(0, spec.get("n", 0) + spec.get("exact", 0)
                        - spec.get("rejected_candidates", spec.get("bad", 0) + spec.get("multi", 0)))
            elif where.startswith("candidate IS NOT NULL AND "):
                n = spec.get("bad", 0) + spec.get("multi", 0)
            elif where.startswith(pf.exact_charset_match("original", (pf.EXACT_CHARSET_RULES[0],))):
                n = spec.get("dash", 0)
            elif where.startswith(pf.exact_charset_match("original", (pf.EXACT_CHARSET_RULES[1],))):
                n = spec.get("le", 0)
            else:
                raise AssertionError("unexpected exact-scan predicate: " + where)
            return [[str(n)]]
        for frag, canned in self.rows.items():
            if frag in sql:
                return canned
        if sql == pf.MOJIBAKE_MARKER_PROBE:
            return [["1", "0"]] if self.regexp_hex else [["0", "0"]]
        if sql.startswith("SHOW GRANTS"):
            # grants=False stands for a server that refuses the
            # statement at all
            if self.grants is False:
                raise RuntimeError("ERROR 1045 (28000): access denied")
            return list(self.grants)
        if "information_schema.TABLES" in sql and "TABLE_NAME" in sql \
                and "SUM(" not in sql:
            return [[t] for t in sorted(self.tables)]
        if "information_schema.COLUMNS" in sql:
            out = []
            for t in sorted(self.columns):
                for c in self.columns[t]:
                    out.append([t, c])
            return out
        if "SUM(DATA_LENGTH" in sql:
            return [["123"]]
        if sql.startswith("SELECT COUNT(*) FROM `"):
            table = sql.split("`")[1]
            if " WHERE " in sql:
                where = sql.split(" WHERE ", 1)[1]
                lane = None
                # the charset scan's "bad" lane is `col IS NOT NULL AND
                # col REGEXP ...`; the login-name check's `NOT REGEXP`
                # is an ordinary where_counts predicate
                if where.startswith("(") and " REGEXP " in where:
                    lane = "partial"
                elif " IS NOT NULL AND " in where and " REGEXP " in where:
                    lane = "bad"
                elif ") AND (" in where:
                    lane = "multi"
                elif "CHAR_LENGTH(CONVERT(" in where:
                    lane = "n"
                if lane:
                    col = where.split("`")[1]
                    spec = self.charset.get((table, col), {})
                    return [[str(spec.get(lane, 0))]]
                for (t, frag), n in self.where_counts.items():
                    if t == table and frag in where:
                        return [[str(n)]]
                return [["0"]]
            return [[str(self.tables.get(table, 0))]]
        if "information_schema.VIEWS" in sql:
            # no views unless a test passes rows= for this query; a
            # stock OSCAR 19 schema has none
            return []
        if sql == "SELECT 1":
            return [["1"]]
        if sql.startswith("SELECT role_name FROM "):
            return []       # no clinic-custom roles unless a test says so
        raise AssertionError("unexpected SQL: " + sql)


def clean_props():
    return {"billregion": "ON"}


def base_tables(**extra):
    t = {"demographic": 40, "provider": 3, "appointment": 100,
         "casemgmt_note": 200, "document": 10, "drugs": 50,
         "Facility": 1, "clinic": 1}
    # every table the import cannot run without: a real clinic dump has
    # them, and their absence is now its own blocker
    for name in pf.REQUIRED_TABLES:
        t.setdefault(name, 1)
    t.update(extra)
    return t


class TestVerdicts(unittest.TestCase):

    """The go / go-with-acknowledgements / no-go decision.

    The verdict is what a clinic signs off on, so each blocker class is
    driven with the condition that raises it and the flag that clears
    it -- and a typo'd flag is refused rather than recorded."""
    def test_clean_database_is_go(self):
        report = pf.run_checks(FakeDb(base_tables()),
                               properties=clean_props())
        self.assertEqual(report["verdict"], "go")
        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(report["required_accepts"], [])

    def test_unassigned_signatures_are_reported_without_changing_their_values(self):
        db = FakeDb(base_tables(DigitalSignature=7),
                    where_counts={("DigitalSignature", "`demographicId` = -1"): 7})
        report = pf.run_checks(db, properties=clean_props())
        self.assertEqual(report["verdict"], "go")
        self.assertTrue(any(f["id"] == "signature-unassigned" and
                            "7 unassigned" in f["title"]
                            for f in report["findings"]))

    def test_signature_values_that_would_be_coerced_are_hard_blockers(self):
        db = FakeDb(base_tables(DigitalSignature=3),
                    columns={"DigitalSignature": ["ModuleType"]},
                    where_counts={
                        ("DigitalSignature", "`demographicId` IS NULL"): 1,
                        ("DigitalSignature", "`demographicId` <> -1 AND NOT"): 1,
                        ("DigitalSignature", "BINARY `ModuleType` NOT IN"): 1,
                    })
        report = pf.run_checks(db, properties=clean_props())
        self.assertEqual(report["verdict"], "no-go")
        self.assertTrue({"signature-null-patient", "signature-invalid-patient",
                         "signature-module-type"}.issubset(
                             {f["id"] for f in report["findings"]}))

    def test_real_demographic_minus_one_blocks_sentinel_projection(self):
        db = FakeDb(base_tables(DigitalSignature=1),
                    where_counts={("demographic", "`demographic_no` = -1"): 1})
        report = pf.run_checks(db, properties=clean_props())
        self.assertEqual(report["verdict"], "no-go")
        self.assertIn("signature-sentinel-ambiguous",
                      {f["id"] for f in report["findings"]})

    def test_patient_data_table_blocks_with_accept_flag(self):
        db = FakeDb(base_tables(formONAR=12))
        report = pf.run_checks(db, properties=clean_props())
        self.assertEqual(report["verdict"], "go-with-acknowledgements")
        self.assertEqual(report["exit_code"], 1)
        self.assertIn("archived-forms", report["required_accepts"])
        f = [x for x in report["findings"] if x["id"] == "B1-patient-data"][0]
        self.assertEqual(f["data"], {"formONAR": 12})

    def test_accept_flag_acknowledges_the_blocker(self):
        db = FakeDb(base_tables(formONAR=12))
        report = pf.run_checks(db, properties=clean_props(),
                               accepted=["archived-forms"])
        self.assertEqual(report["verdict"], "go")
        self.assertIn("B1-patient-data", report["acknowledged"])

    def test_empty_patient_table_is_not_a_blocker(self):
        report = pf.run_checks(FakeDb(base_tables(formONAR=0)),
                               properties=clean_props())
        self.assertEqual(report["verdict"], "go")

    def test_unknown_chart_status_or_growth_standard_cannot_be_accepted(self):
        for table, condition in (("formgrowth0_36", "`chart_type` IS NULL"), ("FORM2MINWALK", "`archived` IS NULL"),
                                 ("formRourke2020", "`archived` IS NULL")):
            with self.subTest(table=table):
                columns = ["id", "Demographic_No", "formCreated", "FORMEDITED", "Archived"]
                if table == "formgrowth0_36":
                    columns.append("Chart_Type")
                db = FakeDb(base_tables(**{table: 1}), columns={table: columns},
                            where_counts={(table, condition): 1})
                report = pf.run_checks(db, clean_props(), accepted=["unknown-as-archive", "archived-forms"])
                self.assertEqual(report["verdict"], "no-go")
                refusal, = [f for f in report["findings"] if f["id"] == "unsupported-form-history"]
                self.assertNotIn("accept", refusal)
                self.assertIn(table.lower(), refusal["detail"].lower())

    def test_archived_chart_rows_report_their_separate_originals(self):
        db = FakeDb(base_tables(form2MinWalk=3),
                    columns={"form2MinWalk": ["ID", "demographic_no", "formCreated", "formEdited", "archived"]},
                    where_counts={("form2MinWalk", "`archived` = '1'"): 2})
        report = pf.run_checks(db, clean_props())
        self.assertEqual(report["verdict"], "go")
        finding, = [f for f in report["findings"] if f["id"] == "archived-chart-forms"]
        self.assertIn("form2MinWalk: 2", finding["detail"])

    def test_unknown_table_with_rows_blocks(self):
        db = FakeDb(base_tables(well_custom_widget=7))
        report = pf.run_checks(db, properties=clean_props())
        self.assertEqual(report["verdict"], "go-with-acknowledgements")
        self.assertIn("unknown-as-archive", report["required_accepts"])

    def test_unknown_table_with_unusual_name_is_still_counted(self):
        db = FakeDb(base_tables(**{"custom$table": 3}))
        report = pf.run_checks(db, clean_props())
        ids = {f["id"] for f in report["findings"]}
        self.assertIn("B2-unknown-tables", ids)
        self.assertTrue(any("`custom$table`" in q for q in db.queries))

    def test_a_dump_missing_a_required_table_is_refused_here(self):
        # the ETL refuses it too, but only at P4 — after the pre-import
        # snapshot and the full staging restore
        tables = base_tables()
        del tables["secObjectName"]
        report = pf.run_checks(FakeDb(tables), properties=clean_props())
        f = [x for x in report["findings"]
             if x["id"] == "required-tables-missing"][0]
        self.assertEqual(f["severity"], pf.BLOCKER)
        self.assertIsNone(f.get("accept"))
        self.assertIn("secObjectName", f["data"])
        self.assertEqual(report["verdict"], "no-go")

    def test_a_name_outside_the_identifier_class_is_refused_here(self):
        # the ETL refuses it before its first write and no flag clears
        # it, so counting it as "unknown, acknowledge it" would send the
        # operator to a refusal the sign-off cannot reach
        db = FakeDb(base_tables(**{"demographic bak 2019": 3}))
        report = pf.run_checks(db, properties=clean_props(),
                               accepted=["unknown-as-archive"])
        f = [x for x in report["findings"]
             if x["id"] == "identifier-class"][0]
        self.assertIn("demographic bak 2019", f["data"])
        self.assertIsNone(f.get("accept"))
        self.assertEqual(report["verdict"], "no-go")

    def test_an_odd_column_name_is_refused_here_like_an_odd_table(self):
        """o19etl.unsafe_identifiers applies the same regex to every
        COLUMN and o19etl.py die()s on the result at the top of run_etl
        (P4), after the pre-import snapshot and the full staging restore,
        with no --accept. Only table names were scanned. Measured on
        MariaDB 10.11 before the fix: `vendorlabs`.`result-value` gave
        verdict `go`, exit 0 and no identifier finding, while
        o19etl.unsafe_identifiers over the same schema returned
        ['vendorlabs.result-value']."""
        db = FakeDb(base_tables(vendorlabs=1),
                    columns={"vendorlabs": ["id", "result-value"]})
        report = pf.run_checks(db, properties=clean_props(),
                               accepted=["unknown-as-archive"])
        f = [x for x in report["findings"]
             if x["id"] == "identifier-class"][0]
        self.assertIn("vendorlabs.result-value", f["data"])
        self.assertIsNone(f.get("accept"))
        self.assertEqual(report["verdict"], "no-go")

    def test_a_view_column_is_not_an_identifier_the_import_will_meet(self):
        """information_schema.COLUMNS spans views; the import does not.

        `live_names` is BASE TABLE only, the documented dump command
        leaves views out (--ignore-table, because their DEFINER clause
        aborts the staging restore), and the ETL introspects base tables
        only. A view's odd column name raised the identifier blocker --
        a no-go with no --accept and nothing to rename that would help,
        on a schema the import handles fine."""
        db = FakeDb(base_tables(),
                    columns={"v_billing": ["total-amount"],
                             "demographic": ["demographic_no"]},
                    rows={"information_schema.VIEWS": [["v_billing"]]})
        report = pf.run_checks(db, properties=clean_props())
        ids = {f["id"] for f in report["findings"]}
        self.assertNotIn("identifier-class", ids)
        # the view itself is still the blocker it always was
        self.assertIn(pf.VIEWS_FINDING, ids)

    def test_a_view_that_case_twins_a_table_is_still_a_view(self):
        # MySQL allows `Foo` (a table) beside `foo` (a view). Matched
        # case-insensitively, the view's columns are read as the table's
        # and the no-go comes back on a schema the import handles.
        db = FakeDb(base_tables(Vendorlabs=1),
                    columns={"vendorlabs": ["result-value"],
                             "Vendorlabs": ["id"]},
                    rows={"information_schema.VIEWS": [["vendorlabs"]]})
        report = pf.run_checks(db, properties=clean_props(),
                               accepted=["unknown-as-archive"])
        ids = {f["id"] for f in report["findings"]}
        self.assertNotIn("identifier-class", ids)

    def test_an_unreadable_column_listing_is_a_hard_no_go(self):
        # a check that could not run is never "no odd columns"
        class NoColumns(FakeDb):
            def __call__(self, sql):
                if "information_schema.COLUMNS" in sql:
                    raise RuntimeError("ERROR 1142: SELECT command denied")
                return FakeDb.__call__(self, sql)
        report = pf.run_checks(NoColumns(base_tables()),
                               properties=clean_props())
        self.assertEqual(report["verdict"], "no-go")
        f = [x for x in report["findings"] if x["id"] == "query-errors"][0]
        self.assertIn("information_schema.COLUMNS", f["data"])

    def test_an_absent_column_is_reported_not_a_no_go(self):
        # the general policy: a lower patch level simply lacks columns
        # the manifest superset knows, o19etl.effective_entry skips
        # them, and the assessment must neither refuse that clinic nor
        # diagnose it as a privilege problem
        class NoActiveyn(FakeDb):
            """A dump whose secUserRole predates `activeyn`."""

            def __call__(self, sql):
                if "`secUserRole`" in sql and "activeyn" in sql:
                    raise RuntimeError(
                        "ERROR 1054 (42S22): Unknown column 'activeyn' "
                        "in 'where clause'")
                return FakeDb.__call__(self, sql)
        report = pf.run_checks(NoActiveyn(base_tables()),
                               properties=clean_props())
        ids = {f["id"]: f for f in report["findings"]}
        self.assertNotIn("query-errors", ids)
        self.assertEqual(ids["absent-objects"]["severity"], pf.INFO)
        self.assertEqual(report["verdict"], "go")

    def test_a_facility_without_disabled_is_the_refusal_p4_will_make(self):
        """The one absent column that is NOT patch-level variance to wave
        through. o19etl.etl_precheck_problems refuses a Facility with no
        `disabled` ("a patch level older than the import supports") and
        die()s inside run_etl at P4, after the pre-import snapshot and
        the full staging restore, with no --accept. Filing it as INFO
        also short-circuited the row-count arm, so a Facility that was
        both column-less and empty verdicted `go` twice over. Measured on
        MariaDB 10.11 before the fix: verdict `go`, exit 0."""
        class NoDisabled(FakeDb):
            """A dump whose Facility table predates the `disabled` column."""

            def __call__(self, sql):
                if "`Facility`" in sql and "disabled" in sql:
                    raise RuntimeError(
                        "ERROR 1054 (42S22): Unknown column 'disabled' "
                        "in 'where clause'")
                return FakeDb.__call__(self, sql)
        report = pf.run_checks(NoDisabled(base_tables()),
                               properties=clean_props())
        self.assertEqual(report["verdict"], "no-go")
        self.assertEqual(report["exit_code"], 2)
        f = [x for x in report["findings"]
             if x["id"] == "facility-no-disabled-column"][0]
        self.assertIsNone(f.get("accept"))
        # still not a privilege diagnosis
        self.assertEqual([x["id"] for x in report["findings"]
                          if x["id"] == "query-errors"], [])

    def test_a_missing_properties_file_is_refused(self):
        # ldap.enabled is a no-accept refusal at import time, so an
        # assessment that skipped the file could return "go" for a clinic
        # whose every staff login breaks at cutover
        report = pf.run_checks(FakeDb(base_tables()), properties=None)
        f = [x for x in report["findings"] if x["id"] == "no-properties"][0]
        self.assertEqual(f["severity"], pf.BLOCKER)
        self.assertIsNone(f.get("accept"))
        self.assertEqual(report["verdict"], "no-go")

    def test_drop_class_rows_are_reported(self):
        # dropped with no archive and no CSV: the only silent loss in the
        # design, so it must at least be visible
        drop = sorted(t for t, c in pf.KNOWN_TABLES.items()
                      if c == "drop" and not t.upper().startswith("OLIS"))
        report = pf.run_checks(
            FakeDb(base_tables(**{drop[0]: 4})), properties=clean_props())
        f = [x for x in report["findings"]
             if x["id"] == "drop-tables-with-rows"][0]
        self.assertEqual(f["data"], {drop[0]: 4})
        self.assertEqual(f["severity"], pf.ADVISORY)

    def test_an_olis_nomenclature_table_raises_the_olis_blocker(self):
        # those two are drop-class, so an OLIS clinic that never wrote a
        # preference row used to raise nothing at all
        report = pf.run_checks(
            FakeDb(base_tables(OLISResultNomenclature=9)),
            properties=clean_props())
        self.assertIn("olis-gone", report["required_accepts"])

    def test_uncountable_table_is_a_hard_no_go(self):
        class Denied(FakeDb):
            """A server that refuses to count one table: not the same as
            counting zero."""

            def __call__(self, sql):
                if sql.startswith("SELECT COUNT(*) FROM `vendor_x`"):
                    raise RuntimeError("ERROR 1142: SELECT command denied")
                return FakeDb.__call__(self, sql)
        db = Denied(base_tables(vendor_x=5))
        report = pf.run_checks(db, clean_props(),
                               accepted=["unknown-as-archive"])
        self.assertEqual(report["verdict"], "no-go")
        errors = [f for f in report["findings"] if f["id"] == "query-errors"]
        self.assertEqual(len(errors), 1)
        self.assertIsNone(errors[0].get("accept"))
        self.assertIn("vendor_x", errors[0]["data"])

    def test_a_privilege_filtered_table_listing_is_a_hard_no_go(self):
        """information_schema.TABLES is filtered BY PRIVILEGE, so a table
        the assessment account holds nothing on is simply not listed --
        and every check begins `if t not in tables: continue`. Measured
        on MariaDB 10.11: the same 18-table database gave three blockers
        as root and a clean `go` under an account granted SELECT on 15 of
        them. There is no way to enumerate what was hidden, so the reach
        itself must be proved before any verdict is offered."""
        db = FakeDb(base_tables(), grants=[
            ["GRANT USAGE ON *.* TO `reporting`@`localhost`"],
            ["GRANT SELECT ON `oscar`.`demographic` TO "
             "`reporting`@`localhost`"],
        ])
        report = pf.run_checks(db, properties=clean_props(),
                               db_name="oscar")
        self.assertEqual(report["verdict"], "no-go")
        self.assertEqual(report["exit_code"], 2)
        f = [x for x in report["findings"]
             if x["id"] == "account-reach-partial"]
        self.assertEqual(len(f), 1)
        # no flag may sign this off: nobody knows what was not seen
        self.assertIsNone(f[0].get("accept"))

    def test_a_schema_wide_select_grant_leaves_the_verdict_alone(self):
        """The consultant handed a `GRANT SELECT ON `oscar`.*` account
        CAN see every table, so proving the reach must not cost that
        clinic a false no-go."""
        db = FakeDb(base_tables(), grants=[
            ["GRANT USAGE ON *.* TO `reporting`@`localhost`"],
            ["GRANT SELECT ON `oscar`.* TO `reporting`@`localhost`"],
        ])
        report = pf.run_checks(db, properties=clean_props(),
                               db_name="oscar")
        self.assertEqual(report["verdict"], "go")
        self.assertEqual([x["id"] for x in report["findings"]
                          if x["id"].startswith("account-reach")], [])

    def test_a_server_that_refuses_show_grants_is_a_hard_no_go(self):
        """Unproved reach is not proved reach: a server that will not
        answer SHOW GRANTS leaves the listing just as unexplained."""
        report = pf.run_checks(FakeDb(base_tables(), grants=False),
                               properties=clean_props(), db_name="oscar")
        self.assertEqual(report["verdict"], "no-go")
        f = [x for x in report["findings"]
             if x["id"] == "account-reach-unknown"]
        self.assertEqual(len(f), 1)
        self.assertIsNone(f[0].get("accept"))

    def test_empty_unknown_table_is_ignored(self):
        report = pf.run_checks(FakeDb(base_tables(well_custom_widget=0)),
                               properties=clean_props())
        self.assertEqual(report["verdict"], "go")

    def test_dropped_column_usage_blocks(self):
        db = FakeDb(base_tables(favorites=1),
                    columns={"drugs": ["dispensingunits"], "document": ["fileSignature"],
                             "favorites": ["DISPENSINGUNITS"]},
                    where_counts={("drugs", "`dispensingUnits`"): 5,
                                  ("document", "`fileSignature`"): 1,
                                  ("favorites", "`dispensingUnits`"): 1})
        report = pf.run_checks(db, properties=clean_props())
        self.assertIn("dropped-columns", report["required_accepts"])
        f = [x for x in report["findings"]
             if x["id"] == "B3-dropped-columns"][0]
        self.assertEqual(f["data"], {
            "drugs.dispensingUnits": 5, "document.fileSignature": 1, "favorites.dispensingUnits": 1})

    def test_missing_optional_columns_are_never_queried(self):
        db = FakeDb(base_tables(favorites=2))
        report = pf.run_checks(db, properties=clean_props())
        self.assertEqual(report["verdict"], "go")
        self.assertFalse(any("fileSignature" in q or "dispensingUnits" in q for q in db.queries))

    def test_olis_preferences_block_with_olis_gone(self):
        db = FakeDb(base_tables(OLISSystemPreferences=1))
        report = pf.run_checks(db, properties=clean_props())
        self.assertIn("olis-gone", report["required_accepts"])

    def test_ldap_is_a_hard_no_go(self):
        props = clean_props()
        props["ldap.enabled"] = "true"
        report = pf.run_checks(FakeDb(base_tables()), properties=props)
        self.assertEqual(report["verdict"], "no-go")
        self.assertEqual(report["exit_code"], 2)
        # no accept flag clears it, even if every flag is thrown at it
        report = pf.run_checks(
            FakeDb(base_tables()), properties=props,
            accepted=["archived-forms", "unknown-as-archive",
                      "dropped-columns", "olis-gone", "charset-repair"])
        self.assertEqual(report["verdict"], "no-go")

    def locked_note_db(self, count=3):
        return FakeDb(base_tables(),
                      where_counts={("casemgmt_note", "locked = '1'"): count})

    def test_locked_notes_stop_the_import_until_the_clinic_accepts_them(self):
        report = pf.run_checks(self.locked_note_db(), properties=clean_props())
        self.assertEqual(report["verdict"], "go-with-acknowledgements")
        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["required_accepts"], ["locked-notes"])
        finding = {f["id"]: f for f in report["findings"]}["B4-encrypted-notes"]
        self.assertEqual(finding["severity"], pf.BLOCKER)
        self.assertEqual(finding["accept"], pf.LOCKED_NOTES_ACCEPT)
        self.assertEqual(finding["data"], {"locked_notes": 3})
        self.assertIn("3 locked casemgmt note(s)", finding["title"])

    def test_the_locked_note_finding_says_what_carlos_will_do_with_them(self):
        report = pf.run_checks(self.locked_note_db(), properties=clean_props())
        finding = {f["id"]: f for f in report["findings"]}["B4-encrypted-notes"]
        detail = " ".join(finding["detail"].split())
        # the operator is told, before accepting, what the clinic is agreeing to
        self.assertIn("CARLOS cannot lock a note", detail)
        self.assertIn("everyone who can read the patient's notes", detail)
        self.assertIn("locked flag and its old password unchanged", detail)
        self.assertIn("--accept locked-notes", pf.render_text(report))

    def test_accepting_locked_notes_acknowledges_the_blocker(self):
        report = pf.run_checks(self.locked_note_db(), properties=clean_props(),
                               accepted=["locked-notes"])
        self.assertEqual(report["verdict"], "go")
        self.assertEqual(report["exit_code"], 0)
        self.assertIn("B4-encrypted-notes", report["acknowledged"])
        self.assertEqual(report["required_accepts"], [])

    def test_no_other_sign_off_clears_locked_notes(self):
        others = [i for i in pf.ACCEPT_IDS if i != "locked-notes"]
        report = pf.run_checks(self.locked_note_db(), properties=clean_props(),
                               accepted=others)
        self.assertEqual(report["verdict"], "go-with-acknowledgements")
        self.assertEqual(report["required_accepts"], ["locked-notes"])

    def test_accepting_locked_notes_clears_nothing_else(self):
        props = clean_props()
        props["ldap.enabled"] = "true"
        report = pf.run_checks(self.locked_note_db(), properties=props,
                               accepted=["locked-notes"])
        self.assertEqual(report["verdict"], "no-go")
        report = pf.run_checks(FakeDb(base_tables(formONAR=12)),
                               properties=clean_props(), accepted=["locked-notes"])
        self.assertEqual(report["required_accepts"], ["archived-forms"])

    def test_a_chart_without_locked_notes_needs_no_sign_off(self):
        report = pf.run_checks(self.locked_note_db(0), properties=clean_props())
        self.assertEqual(report["verdict"], "go")
        self.assertNotIn("B4-encrypted-notes",
                         {f["id"] for f in report["findings"]})

    def test_stock_note_password_property_alone_is_not_a_blocker(self):
        # casemgmt.note.password.enabled=true is the shipped O19 default:
        # with no locked note it is an advisory, never a no-go
        props = clean_props()
        props["casemgmt.note.password.enabled"] = "true"
        report = pf.run_checks(FakeDb(base_tables()), properties=props)
        self.assertEqual(report["verdict"], "go")
        ids = {f["id"]: f for f in report["findings"]}
        self.assertNotIn("B4-encrypted-notes", ids)
        self.assertEqual(ids["notes-password-enabled"]["severity"],
                         pf.ADVISORY)

    def test_accept_typo_is_refused_not_recorded(self):
        with contextlib.redirect_stderr(io.StringIO()):
            rc = pf.main(["--db", "x", "--accept", "archive-forms"])
        self.assertEqual(rc, pf.EXIT_TOOL_ERROR)
        self.assertEqual(set(pf.ACCEPT_IDS),
                         {"archived-forms", "unknown-as-archive",
                          "olis-gone", "dropped-columns",
                          "carry-credentials", "charset-repair",
                          "keep-unrepairable-text",
                          "appointment-status-codes", "locked-notes"})

    def test_ambiguous_oauth_identifiers_are_not_clearable_by_credential_acceptance(self):
        report = pf.run_checks(FakeDb(base_tables(ServiceAccessToken=2),
                               where_counts={("ServiceAccessToken", "oauth_duplicates"): 2}),
                               properties=clean_props(), accepted=["carry-credentials"])
        self.assertEqual(report["verdict"], "no-go")
        finding = next(f for f in report["findings"] if f["id"] == "oauth-ambiguous-ServiceAccessToken")
        self.assertEqual(finding["data"]["rows"], 2)

    def test_access_tokens_share_the_existing_credential_acknowledgement(self):
        report = pf.run_checks(FakeDb(base_tables(ServiceClient=1, ServiceAccessToken=3)),
                               properties=clean_props())
        carried = [f for f in report["findings"] if f["id"] == "B9-credentials-carried"]
        self.assertEqual(len(carried), 1)
        self.assertEqual(carried[0]["data"], {"ServiceClient": 1, "ServiceAccessToken": 3})
        self.assertEqual(carried[0]["severity"], pf.BLOCKER)
        self.assertEqual(carried[0]["accept"], "carry-credentials")
        self.assertEqual(report["verdict"], "go-with-acknowledgements")
        self.assertIn("carry-credentials", report["required_accepts"])
        report = pf.run_checks(FakeDb(base_tables(ServiceClient=1, ServiceAccessToken=3)),
                               properties=clean_props(), accepted=["carry-credentials"])
        self.assertEqual(report["verdict"], "go")

    def test_orphaned_oauth_grants_cannot_be_accepted_as_carried_credentials(self):
        for parent, key in (("provider", "provider_no"), ("ServiceClient", "id")):
            with self.subTest(parent=parent):
                report = pf.run_checks(FakeDb(
                    base_tables(ServiceClient=1, ServiceAccessToken=3),
                    where_counts={("ServiceAccessToken", "oauth_parent.`{0}`".format(key)): 1}),
                    properties=clean_props(), accepted=["carry-credentials"])
                orphan = next(f for f in report["findings"] if f["id"] == "oauth-orphan-" + parent)
                self.assertEqual(orphan["severity"], pf.BLOCKER)
                self.assertNotIn("accept", orphan)
                self.assertEqual(orphan["data"], {"rows": 1})
                self.assertEqual(report["verdict"], "no-go")

    def test_grants_with_an_absent_client_table_cannot_acquire_a_target_client(self):
        report = pf.run_checks(FakeDb(base_tables(ServiceAccessToken=1)),
                               properties=clean_props(), accepted=["carry-credentials"])
        orphan = next(f for f in report["findings"] if f["id"] == "oauth-orphan-ServiceClient")
        self.assertEqual(orphan["severity"], pf.BLOCKER)
        self.assertNotIn("accept", orphan)
        self.assertEqual(orphan["data"], {"rows": 1})
        self.assertEqual(report["verdict"], "no-go")

    def test_null_oauth_issuance_or_lifetime_is_reported_without_inventing_metadata(self):
        for field in ("issued", "lifetime"):
            with self.subTest(field=field):
                report = pf.run_checks(FakeDb(
                    base_tables(ServiceClient=1, ServiceAccessToken=2),
                    where_counts={("ServiceAccessToken", "`{0}` IS NULL".format(field)): 1}),
                    properties=clean_props(), accepted=["carry-credentials"])
                malformed = next(f for f in report["findings"] if f["id"] == "oauth-invalid-token-metadata")
                self.assertEqual(malformed["severity"], pf.ADVISORY)
                self.assertEqual(malformed["data"], {"rows": 1})

    def test_live_credentials_are_a_blocker_cleared_by_sign_off(self):
        report = pf.run_checks(FakeDb(base_tables(ServiceClient=2,
                                                  oscarKeys=1)),
                               properties=clean_props())
        self.assertEqual(report["verdict"], "go-with-acknowledgements")
        ids = {f["id"]: f for f in report["findings"]}
        b9 = ids["B9-credentials-carried"]
        self.assertEqual(b9["severity"], pf.BLOCKER)
        self.assertEqual(b9["accept"], "carry-credentials")
        self.assertEqual(b9["data"], {"ServiceClient": 2, "oscarKeys": 1})
        self.assertIn("carry-credentials", report["required_accepts"])
        report = pf.run_checks(FakeDb(base_tables(ServiceClient=2)),
                               properties=clean_props(),
                               accepted=["carry-credentials"])
        self.assertEqual(report["verdict"], "go")
        # empty credential tables are not a finding
        report = pf.run_checks(FakeDb(base_tables(ServiceClient=0)),
                               properties=clean_props())
        self.assertNotIn("B9-credentials-carried",
                         {f["id"] for f in report["findings"]})

    def test_a_province_the_manifest_was_not_curated_for_is_a_no_go(self):
        """The gate is the PROFILE, not the string 'on'.

        Every ruling in the generated block -- table class, patient-data
        list, dropped columns -- was decided against one province's
        CARLOS schema. Assessing another province against it would not
        fail loudly; each ruling would still be a ruling, and a wrong
        one. Written as an assertion rather than a string test so it is
        the same check when a second profile ships, and so a profile
        that does not match the host cannot be dropped in unnoticed."""
        # a province this build carries NO profile for: 'bc' is a
        # shipped profile now, so using it here would test bind(), not
        # the gate
        other = "ab"
        self.assertNotIn(other, pf.PROFILES)
        self.assertNotEqual(other, pf.O19_PROFILE)
        report = pf.run_checks(FakeDb(base_tables()),
                               properties=clean_props(), province=other)
        self.assertEqual(report["verdict"], "no-go")
        blocker = next(f for f in report["findings"]
                       if f["id"] == "province")
        self.assertIn(pf.O19_PROFILE, blocker["title"])
        self.assertIn(other, blocker["title"])

    def test_the_manifests_own_province_passes_the_gate(self):
        report = pf.run_checks(FakeDb(base_tables()),
                               properties=clean_props(),
                               province=pf.O19_PROFILE)
        self.assertNotIn("province",
                         {f["id"] for f in report["findings"]})

    def test_the_gate_follows_the_profile_not_a_hardcoded_province(self):
        """EVERY shipped profile passes its own gate, and a province with
        no profile is refused.

        Two failures hide behind one another here. A gate written as
        `province != "on"` refuses a BC host outright. A run_checks that
        binds but does not gate assesses an UNCARRIED province against
        whichever profile happened to be loaded -- silently, since each
        ruling is still a ruling. Both directions are checked against
        the profiles the package actually ships, not a patched
        constant."""
        default = pf._DEFAULT_PROFILE["O19_PROFILE"]
        carried = sorted({default} | set(pf.PROFILES))
        self.assertGreater(len(carried), 1, "only one profile shipped")
        original_supported = pf.SUPPORTED_PROVINCES
        try:
            # every carried province is treated as supported here: this
            # test is about the PROFILE gate. The support gate, which
            # refuses a carried-but-unrehearsed province, has its own.
            pf.SUPPORTED_PROVINCES = tuple(carried)
            for province in carried:
                report = pf.run_checks(FakeDb(base_tables()),
                                       properties=clean_props(),
                                       province=province)
                self.assertNotIn(
                    "province", {f["id"] for f in report["findings"]},
                    province)
                # the gate passed because the DATA moved, not because
                # the comparison was skipped
                self.assertEqual(pf.O19_PROFILE, province)
            refused = pf.run_checks(FakeDb(base_tables()),
                                    properties=clean_props(),
                                    province="ab")
        finally:
            pf.SUPPORTED_PROVINCES = original_supported
            pf.bind(default)
        self.assertIn("province", {f["id"] for f in refused["findings"]})
        self.assertEqual(refused["verdict"], "no-go")

    def test_a_carried_but_unrehearsed_province_is_a_no_go(self):
        """A shipped profile is not a supported migration.

        The profile gate above passes for every province the package
        carries, which is correct -- the rulings really are that
        province's. It says nothing about whether they have ever moved a
        clinic database, and an assessment that answered `go` on that
        basis would send an operator into an unrehearsed import. The two
        refusals are deliberately distinguishable: one says the wrong
        manifest is installed, this one says the right manifest has not
        been rehearsed."""
        default = pf._DEFAULT_PROFILE["O19_PROFILE"]
        carried = [p for p in sorted(pf.PROFILES) if p != default]
        self.assertTrue(carried, "only one profile shipped")
        province = carried[0]
        original = pf.SUPPORTED_PROVINCES
        try:
            # every carried profile is supported today, so the gap is
            # made rather than waited for: a profile is CARRIED from the
            # day its rulings are curated and SUPPORTED only after a
            # rehearsal, and this is the window between the two
            pf.SUPPORTED_PROVINCES = (default,)
            report = pf.run_checks(FakeDb(base_tables()),
                                   properties=clean_props(),
                                   province=province)
        finally:
            pf.SUPPORTED_PROVINCES = original
            pf.bind(default)
        self.assertEqual(report["verdict"], "no-go")
        blocker = next(f for f in report["findings"]
                       if f["id"] == "province")
        self.assertIn("rehearsal", blocker["title"])
        self.assertIn(province, blocker["title"])
        # and it is NOT the mismatched-manifest refusal
        self.assertNotIn("curated", blocker["title"])

    def test_binding_a_second_profile_changes_the_rulings(self):
        """bind() has to move the data, not just the profile name.

        Everything above would still pass if PROFILES carried a copy of
        the default profile under another province's key -- the gate
        would agree, and every ruling would be Ontario's. This is the
        check that the second profile is a second CURATION."""
        default = pf._DEFAULT_PROFILE["O19_PROFILE"]
        self.assertTrue(pf.PROFILES, "no second profile shipped")
        for province in sorted(pf.PROFILES):
            try:
                pf.bind(province)
                self.assertEqual(pf.O19_PROFILE, province)
                self.assertNotEqual(
                    pf.KNOWN_TABLES, pf._DEFAULT_PROFILE["KNOWN_TABLES"],
                    "the {0!r} profile classifies exactly as {1!r} does"
                    .format(province, default))
                self.assertNotEqual(
                    pf.SCHEMA_MAP_VERSION,
                    pf._DEFAULT_PROFILE["SCHEMA_MAP_VERSION"])
            finally:
                pf.bind(default)
        # and back: bind() is not a one-way switch, or a process that
        # assesses two hosts would carry the first one's rulings
        self.assertEqual(pf.O19_PROFILE, default)
        self.assertEqual(pf.KNOWN_TABLES,
                         pf._DEFAULT_PROFILE["KNOWN_TABLES"])

    def test_a_province_with_no_profile_leaves_the_data_alone(self):
        """bind() of an uncarried province must not half-apply anything:
        the gate that refuses the host reads these same names."""
        default = pf._DEFAULT_PROFILE["O19_PROFILE"]
        before = dict(pf.KNOWN_TABLES)
        self.assertEqual(pf.bind("ab"), default)
        self.assertEqual(pf.KNOWN_TABLES, before)


STATUS_COLUMNS = ["status", "description", "color", "icon", "active",
                  "short_letter_colour", "short_letters"]


def status_db(rows, columns=None):
    """A FakeDb whose appointment_status holds `rows`, each a list of
    Python values in pf.APPOINTMENT_STATUS_RULES' column order, served
    the way check_appointment_statuses reads them: strings as HEX of
    their utf8mb4 bytes, numbers as text, NULL as '-'."""
    columns = list(STATUS_COLUMNS if columns is None else columns)
    order = pf.APPOINTMENT_STATUS_RULES["columns"]
    served = []
    for row in rows:
        out = []
        for col, value in zip(order, row):
            if col not in columns:
                continue
            if value is None:
                out.append("-")
            elif isinstance(value, int):
                out.append(str(value))
            else:
                out.append(value.encode("utf-8").hex().upper())
        served.append(out)
    return FakeDb(base_tables(appointment_status=len(rows)), rows={
        "TABLE_NAME = 'appointment_status'": [[c] for c in columns],
        "IFNULL(HEX(CONVERT(`status`": served})


class TestAppointmentStatusCodes(unittest.TestCase):

    """carlos issue #6479 A: a clinic's own status labels win over
    CARLOS's, but a code CARLOS gives a meaning of its own (`f`, `h`) or
    a code differing from a CARLOS code only by case is a decision."""

    def setUp(self):
        if not pf.APPOINTMENT_STATUS_RULES:
            fixture = Path(MANIFEST_FIXTURES) / "o19_preflight.json"
            rules = json.loads(fixture.read_text(encoding="utf-8"))["APPOINTMENT_STATUS_RULES"]
            self.enterContext(patch.object(pf, "APPOINTMENT_STATUS_RULES", rules))

    def stock(self, code):
        return [list(r) for r in pf.APPOINTMENT_STATUS_RULES["stock"]
                if r[0] == code][0]

    def ids(self, report):
        return {f["id"] for f in report["findings"]}

    def test_the_rules_carry_carlos_codes_and_the_ones_it_adds(self):
        rules = pf.APPOINTMENT_STATUS_RULES
        self.assertEqual(rules["columns"][0], "status")
        self.assertEqual(rules["carlos_added"], ["f", "h"])
        self.assertIn("H", rules["carlos"])
        self.assertIn("h", rules["carlos"])

    def test_stock_and_renamed_statuses_need_no_decision(self):
        renamed = self.stock("a")
        renamed[1] = "Telephone visit"
        report = pf.run_checks(status_db([self.stock("B"), renamed,
                                          self.stock("f"), self.stock("T"),
                                          self.stock("t")]),
                               properties=clean_props())
        self.assertNotIn("appointment-status-codes", self.ids(report))
        self.assertEqual(report["verdict"], "go")

    def test_a_clinic_h_blocks_until_accepted(self):
        db = status_db([self.stock("H"),
                        ["h", "Housecall", "#123456", "h.gif", 1, 0, "HC"]])
        report = pf.run_checks(db, properties=clean_props())
        self.assertEqual(report["verdict"], "go-with-acknowledgements")
        self.assertIn("appointment-status-codes", report["required_accepts"])
        f = [x for x in report["findings"]
             if x["id"] == "appointment-status-codes"][0]
        self.assertEqual(f["data"]["carlos_added"],
                         [{"code": "h", "description": "Housecall"}])
        self.assertIn("'h' (Housecall)", f["title"])
        report = pf.run_checks(db, properties=clean_props(),
                               accepted=["appointment-status-codes"])
        self.assertEqual(report["verdict"], "go")

    def test_a_relabelled_f_blocks(self):
        own = self.stock("f")
        own[1] = "Virtual"
        report = pf.run_checks(status_db([own]), properties=clean_props())
        self.assertIn("appointment-status-codes", self.ids(report))

    def test_a_case_variant_of_a_carlos_code_blocks(self):
        report = pf.run_checks(status_db([
            ["A", "Arrived", "#00ff00", "1.gif", 1, 0, "ARR"]]),
            properties=clean_props())
        f = [x for x in report["findings"]
             if x["id"] == "appointment-status-codes"][0]
        self.assertEqual(f["data"]["case_variants"], [
            {"code": "A", "description": "Arrived", "carlos_code": "a"}])

    def test_a_code_carlos_does_not_know_at_all_is_not_a_decision(self):
        report = pf.run_checks(status_db([
            ["X", "Extra", "#00ff00", "x.gif", 1, 0, "EXT"]]),
            properties=clean_props())
        self.assertNotIn("appointment-status-codes", self.ids(report))

    def test_a_column_the_patch_level_lacks_is_left_out(self):
        # an older OSCAR 19 without the short-letter columns: its stock
        # `f` row is still stock on the columns it has
        cols = STATUS_COLUMNS[:5]
        report = pf.run_checks(status_db([self.stock("f")], columns=cols),
                               properties=clean_props())
        self.assertNotIn("appointment-status-codes", self.ids(report))
        own = ["h", "Here too", "#000000", "x.gif", 1, None, None]
        report = pf.run_checks(status_db([own], columns=cols),
                               properties=clean_props())
        self.assertIn("appointment-status-codes", self.ids(report))

    def test_an_unreadable_status_table_is_a_query_error(self):
        db = status_db([])

        def boom(sql, inner=db.__call__):
            if "IFNULL(HEX(CONVERT(`status`" in sql:
                raise RuntimeError("ERROR 1142: denied")
            return inner(sql)
        report = pf.run_checks(boom, properties=clean_props())
        self.assertEqual(report["verdict"], "no-go")
        self.assertIn("appointment_status [codes]",
                      json.dumps(report["findings"]))


class TestAdvisories(unittest.TestCase):

    """Findings that inform rather than block."""
    def test_removed_module_properties_group_as_advisory(self):
        props = clean_props()
        props["born_sftp_host"] = "x"
        props["born_sftp_password"] = "y"
        props["util.erx.enabled"] = "true"
        report = pf.run_checks(FakeDb(base_tables()), properties=props)
        self.assertEqual(report["verdict"], "go")
        f = [x for x in report["findings"]
             if x["id"] == "dropped-properties"][0]
        self.assertEqual(sorted(f["data"]["born"]),
                         ["born_sftp_host", "born_sftp_password"])
        self.assertIn("util.erx.", f["data"])

    def test_exact_named_dropped_keys_are_counted_too(self):
        # most removed-module keys are classified by prefix, but a good
        # number by exact name. The import prunes both, so an assessment
        # that counted only the prefixes understated what the clinic
        # loses — and the operator sees this list, not the manifest.
        exact = [k for k in pf.DROPPED_PROP_KEYS
                 if not any(k.startswith(p)
                            for p in pf.DROPPED_PROP_PREFIXES)]
        self.assertTrue(exact, "no exact-only dropped key in the manifest")
        props = clean_props()
        props[exact[0]] = "whatever"
        report = pf.run_checks(FakeDb(base_tables()), properties=props)
        self.assertEqual(report["verdict"], "go")
        f = [x for x in report["findings"]
             if x["id"] == "dropped-properties"][0]
        self.assertEqual(f["data"]["(exact keys)"], [exact[0]])

    def test_exact_named_property_rows_are_counted_too(self):
        # the same gap on the property TABLE side: `name IN (...)`, not
        # just the prefix LIKEs
        db = FakeDb(base_tables(),
                    where_counts={("property", "name IN ("): 3})
        report = pf.run_checks(db, properties=clean_props())
        f = [x for x in report["findings"]
             if x["id"] == "property-removed-module-keys"][0]
        self.assertEqual(f["data"]["(exact keys)"], 3)
        self.assertEqual(f["severity"], pf.ADVISORY)

    def test_archive_config_rows_are_advisory_not_blocking(self):
        db = FakeDb(base_tables(report_template=4))
        report = pf.run_checks(db, properties=clean_props())
        self.assertEqual(report["verdict"], "go")
        f = [x for x in report["findings"] if x["id"] == "archive-config"][0]
        self.assertEqual(f["data"], {"report_template": 4})

    def test_mojibake_blocks_until_the_repair_is_acknowledged(self):
        # the ETL refuses outright without --accept charset-repair, and
        # it refuses at P4 — after the pre-import snapshot and the full
        # staging restore. A "go" here costs the clinic a cutover window.
        db = FakeDb(base_tables(),
                    charset={("demographic", "last_name"): {"n": 3}})
        report = pf.run_checks(db, properties=clean_props())
        f = [x for x in report["findings"]
             if x["id"] == "charset-mojibake"][0]
        self.assertEqual(f["severity"], pf.BLOCKER)
        self.assertEqual(f["accept"], "charset-repair")
        self.assertIn("demographic.last_name", f["data"])
        # a blocker with an accept class: the assessment now names the
        # flag the operator must carry into the import
        self.assertEqual(report["verdict"], "go-with-acknowledgements")
        self.assertIn("charset-repair", report["required_accepts"])
        cleared = pf.run_checks(db, properties=clean_props(),
                                accepted=("charset-repair",))
        self.assertEqual(cleared["verdict"], "go")


class TestTheB8CharsetStop(unittest.TestCase):

    """The half of the ETL's charset scan the assessment used to skip.

    o19etl.detect_repairs runs THREE counts per scanned column; the
    assessment ran one. The other two are B8 -- `die("...no flag
    overrides it")` at P4, after the pre-import snapshot and the full
    staging restore -- so a clinic measured only on the repairable
    predicate is told `go` and loses the cutover window.

    Reproduced on MariaDB 10.11 before the fix: latin1 bytes
    C3 83 C2 A9 (thrice-encoded) gave verdict `go` with
    --accept charset-repair, and 54 72 6C C3 A9 20 6D E9
    (mixed-encoding) gave a clean `go` with no charset finding at all;
    o19etl.detect_repairs over the same rows exited 1 with B8 both
    times."""

    def test_thrice_encoded_text_requires_only_the_keep_text_signoff(self):
        # it SATISFIES the repairable predicate, so it used to be
        # reported as ordinary mojibake -- and the flag the report
        # offered could not clear the stop it was offered for
        db = FakeDb(base_tables(),
                    charset={("demographic", "last_name"):
                             {"n": 1, "multi": 1}})
        report = pf.run_checks(db, properties=clean_props(),
                               accepted=["charset-repair"])
        self.assertEqual(report["verdict"], "go-with-acknowledgements")
        self.assertEqual(report["required_accepts"], [pf.KEEP_UNREPAIRABLE_TEXT])
        f = [x for x in report["findings"]
             if x["id"] == "B8-charset-unrepairable"][0]
        self.assertEqual(f.get("accept"), pf.KEEP_UNREPAIRABLE_TEXT)
        self.assertIn("encoded more than twice",
                      f["data"]["demographic.last_name"])
        self.assertEqual(pf.run_checks(db, properties=clean_props(),
                                      accepted=[pf.KEEP_UNREPAIRABLE_TEXT])["verdict"], "go")

    def test_mixed_encoding_text_blocks_although_it_never_round_trips(self):
        # counts 0 on the repairable predicate: the assessment used to
        # say nothing at all about it
        db = FakeDb(base_tables(),
                    charset={("casemgmt_note", "note"): {"bad": 2}})
        report = pf.run_checks(db, properties=clean_props())
        self.assertEqual(report["verdict"], "go-with-acknowledgements")
        f = [x for x in report["findings"]
             if x["id"] == "B8-charset-unrepairable"][0]
        self.assertEqual(f.get("accept"), pf.KEEP_UNREPAIRABLE_TEXT)
        self.assertIn("do not round-trip", f["data"]["casemgmt_note.note"])
        self.assertEqual([x["id"] for x in report["findings"]
                          if x["id"] == "charset-mojibake"], [])

    def test_a_partial_repair_requires_only_the_keep_text_signoff(self):
        db = FakeDb(base_tables(),
                    charset={("casemgmt_note", "note"): {"n": 1, "partial": 1}})
        report = pf.run_checks(db, properties=clean_props())
        self.assertEqual(report["required_accepts"], [pf.KEEP_UNREPAIRABLE_TEXT])
        finding = next(f for f in report["findings"] if f["id"] == "B8-charset-unrepairable")
        self.assertIn("retain mixed encoding", finding["data"]["casemgmt_note.note"])

    def test_a_spencer_engine_server_says_the_stop_was_not_measured(self):
        """The byte-signature half needs \\x{NN} escapes, which MySQL < 8
        and MariaDB < 10.0.5 read as a literal bracket expression. The
        answer there would be confident and wrong, so it is not asked --
        and the report says which class it could not predict."""
        db = FakeDb(base_tables(), regexp_hex=False,
                    charset={("demographic", "last_name"): {"bad": 5}})
        report = pf.run_checks(db, properties=clean_props())
        f = [x for x in report["findings"]
             if x["id"] == "charset-b8-unmeasured"][0]
        self.assertEqual(f["severity"], pf.ADVISORY)
        self.assertIn("mixed-encoding", f["detail"])
        # the untrusted scan was not run, so it raised nothing
        self.assertEqual([x["id"] for x in report["findings"]
                          if x["id"] == "B8-charset-unrepairable"], [])

    def test_a_modern_server_is_not_told_the_stop_was_unmeasured(self):
        report = pf.run_checks(FakeDb(base_tables()),
                               properties=clean_props())
        self.assertEqual(report["verdict"], "go")
        self.assertEqual([x["id"] for x in report["findings"]
                          if x["id"] == "charset-b8-unmeasured"], [])

    def test_exact_only_rows_require_ack_and_keep_per_rule_counts(self):
        db = FakeDb(base_tables(), charset={
            ("drugs", "special"): {"exact": 2, "dash": 1, "le": 2}})
        report = pf.run_checks(db, properties=clean_props())
        self.assertEqual(report["verdict"], "go-with-acknowledgements")
        f = next(x for x in report["findings"] if x["id"] == "charset-mojibake")
        self.assertEqual(f["data"]["drugs.special"], 2)
        self.assertEqual(report["required_accepts"], ["charset-repair"])
        info = next(x for x in report["findings"] if x["id"] == "charset-exact-rules")
        self.assertEqual(info["data"]["columns"]["drugs.special"]["rules"], {
            "iso8859-1-en-dash": 1, "iso8859-1-less-or-equal": 2})
        self.assertEqual(pf.run_checks(db, properties=clean_props(),
                                      accepted=["charset-repair"])["verdict"], "go")

    def test_an_exact_match_cannot_mask_a_residual_refusal(self):
        db = FakeDb(base_tables(), charset={
            ("drugs", "special"): {"exact": 1, "bad": 1, "dash": 1}})
        report = pf.run_checks(db, properties=clean_props(), accepted=["charset-repair"])
        self.assertEqual(report["required_accepts"], [pf.KEEP_UNREPAIRABLE_TEXT])
        f = next(x for x in report["findings"] if x["id"] == "B8-charset-unrepairable")
        self.assertEqual(f.get("accept"), pf.KEEP_UNREPAIRABLE_TEXT)

    def test_an_invalid_derived_scan_is_not_a_clean_database(self):
        class BrokenExactDb(FakeDb):
            def __call__(self, sql):
                if sql.startswith("SELECT COUNT(*) FROM (SELECT "):
                    raise RuntimeError("ERROR 1064: invalid exact-scan SQL")
                return super().__call__(sql)
        report = pf.run_checks(BrokenExactDb(base_tables()), properties=clean_props())
        self.assertEqual(report["verdict"], "no-go")
        self.assertTrue(any(x["id"] == "query-errors" for x in report["findings"]))


class TestRoleAdvisories(unittest.TestCase):
    """The M8 role/privilege findings inform the reconciliation the import
    performs; none of them may ever block."""

    def db(self):
        return FakeDb(
            base_tables(secRole=5, secUserRole=4, security=3, preventions=2,
                        eform=1, property=2, indicatorTemplate=1, Facility=1,
                        clinic=1),
            where_counts={
                ("secUserRole", "activeyn IS NULL"): 3,
                ("provider", "NOT IN (SELECT provider_no"): 2,
                ("security", "b_ExpireSet = 1"): 1,
                ("security", "BINARY user_name NOT REGEXP"): 2,
                ("preventions", "BINARY prevention_type IN ('"): 2,
                ("Facility", "disabled = 0"): 1,
                ("eform", "Rich Text Letter"): 1,
                ("property", "name LIKE 'INTEGRATOR\\_%'"): 2,
            },
            rows={
                "SELECT role_name FROM `secRole`": [
                    ["doctor"], ["Triage Nurse"]],
                "FROM `indicatorTemplate`": [
                    ["1", "Old dashboard", "SELECT 1 FROM phr_documents"],
                    ["2", "Fine", "SELECT 1 FROM demographic"]],
            })

    def test_role_advisories_never_block(self):
        report = pf.run_checks(self.db(), properties=clean_props())
        self.assertEqual(report["verdict"], "go")
        ids = {f["id"]: f for f in report["findings"]}
        for fid in ("roles-custom", "roles-activeyn-null",
                    "roles-providers-without-active-role", "security-locked",
                    "security-login-name",
                    "prevention-legacy-types", "rtl-legacy-form",
                    "property-removed-module-keys",
                    "indicator-templates-dropped-refs"):
            self.assertIn(fid, ids, fid)
            self.assertEqual(ids[fid]["severity"], pf.ADVISORY, fid)
        # a list: a role name may carry a comma
        self.assertEqual(ids["roles-custom"]["data"]["roles"],
                         ["Triage Nurse"])
        self.assertTrue(ids["security-login-name"]["title"]
                        .startswith("2 login(s) will be refused"))
        self.assertEqual(ids["property-removed-module-keys"]["data"],
                         {"INTEGRATOR_": 2})
        self.assertEqual(ids["indicator-templates-dropped-refs"]["data"],
                         {"Old dashboard (id 1)": "phr_documents"})

    def test_clean_role_data_raises_no_role_advisory(self):
        db = FakeDb(base_tables(secRole=2, secUserRole=2, security=3),
                    rows={"SELECT role_name FROM `secRole`": [
                        ["doctor"], ["admin"]]})
        report = pf.run_checks(db, properties=clean_props())
        ids = {f["id"] for f in report["findings"]}
        for fid in ("roles-custom", "roles-activeyn-null", "security-locked",
                    "security-login-name", "rtl-legacy-form",
                    "prevention-legacy-types"):
            self.assertNotIn(fid, ids)

    def test_login_name_rule_is_one_rule_in_both_python_copies(self):
        # the standalone preflight (imports nothing) and the engine carry
        # the same rule; the Java authority is pinned separately below
        self.assertEqual(pf.LOGIN_NAME_PATTERN,
                         o19etl.LOGIN_NAME_PATTERN)
        rule = re.compile(pf.LOGIN_NAME_PATTERN)
        for ok_name in ("carlosdoc", "A", "x" * 30, "Dr2"):
            self.assertTrue(rule.match(ok_name), ok_name)
        for bad in ("dr.smith", "j_doe", "it@clinic", "ops-2", "x" * 31,
                    "", "a b"):
            self.assertFalse(rule.match(bad), bad)

    @requires_carlos_src
    def test_login_name_rule_matches_the_engine_and_the_login(self):
        # three copies of one rule: the standalone preflight (imports
        # nothing), the engine, and the Java login they both describe.
        # The Java class is the authority; the Python copies are pinned to
        # it so a change there fails here instead of at a clinic's login.
        # A contract with carlos-emr/carlos: runs in its CI (CARLOS_SRC).
        # The class was called Login2Action until CARLOS left Struts and is
        # LoginController since; this suite runs against both.
        self.assertEqual(pf.LOGIN_NAME_PATTERN,
                         o19etl.LOGIN_NAME_PATTERN)
        login = Path(carlos_path(
            "src/main/java/io/github/carlos_emr/carlos/login"))
        sources = [login / name
                   for name in ("LoginController.java", "Login2Action.java")
                   if (login / name).is_file()]
        self.assertEqual(len(sources), 1,
                         "exactly one login class under either name")
        java = sources[0].read_text()
        m = re.search(r'Pattern\.matches\("([^"]+)", userName\)', java)
        self.assertIsNotNone(m, "the login's user-name rule moved")
        self.assertEqual("^" + m.group(1) + "$", pf.LOGIN_NAME_PATTERN)
        self.assertEqual(java.count('Pattern.matches("[a-zA-Z0-9]{1,30}"'),
                         2, "the login and the forced-reset re-auth both")
        rule = re.compile(pf.LOGIN_NAME_PATTERN)
        for ok_name in ("carlosdoc", "A", "x" * 30, "Dr2"):
            self.assertTrue(rule.match(ok_name), ok_name)
        for bad in ("dr.smith", "j_doe", "it@clinic", "ops-2", "x" * 31,
                    "", "a b"):
            self.assertFalse(rule.match(bad), bad)

    def test_missing_facility_or_clinic_blocks(self):
        db = FakeDb(base_tables(Facility=1, clinic=0),
                    where_counts={("Facility", "disabled = 0"): 0})
        report = pf.run_checks(db, properties=clean_props())
        ids = {f["id"]: f for f in report["findings"]}
        self.assertEqual(ids["facility-none-enabled"]["severity"], pf.BLOCKER)
        self.assertEqual(ids["clinic-missing"]["severity"], pf.BLOCKER)
        self.assertEqual(report["verdict"], "no-go")
        # a dump without the tables at all is the same refusal
        db = FakeDb({"demographic": 40, "provider": 3})
        report = pf.run_checks(db, properties=clean_props())
        ids = {f["id"]: f for f in report["findings"]}
        self.assertEqual(ids["facility-none-enabled"]["severity"], pf.BLOCKER)
        self.assertEqual(ids["clinic-missing"]["severity"], pf.BLOCKER)
        self.assertEqual(report["verdict"], "no-go")
        self.assertEqual(ids["facility-none-enabled"]["title"],
                         "no Facility table")
        self.assertEqual(ids["clinic-missing"]["title"], "no clinic table")

    def test_stock_roles_are_recognised_case_insensitively(self):
        db = FakeDb(base_tables(secRole=2),
                    rows={"SELECT role_name FROM `secRole`": [
                        ["Doctor"], ["ADMIN"]]})
        report = pf.run_checks(db, properties=clean_props())
        self.assertNotIn("roles-custom",
                         {f["id"] for f in report["findings"]})

    def test_client_batch_escapes_are_decoded_per_value(self):
        self.assertEqual(pf._unescape_batch("a\\tb\\nc\\\\d"),
                         "a\tb\nc\\d")
        # the client prints SQL NULL as the word NULL; a stored backslash-N
        # arrives escaped and decodes to the two characters
        self.assertEqual(pf._unescape_batch("NULL"), "NULL")
        self.assertEqual(pf._unescape_batch("\\\\N"), "\\N")
        # the reason it matters: a line break before the table name
        self.assertEqual(pf.dropped_table_references(
            pf._unescape_batch("SELECT 1\\nFROM\\tphr_documents"),
            ["phr_documents"]), ["phr_documents"])
        self.assertEqual(pf.dropped_table_references(
            "SELECT 1\\nFROM\\tphr_documents", ["phr_documents"]), [])

    def test_role_advisory_texts_state_the_exceptions(self):
        report = pf.run_checks(self.db(), properties=clean_props())
        ids = {f["id"]: f for f in report["findings"]}
        self.assertIn("granting nothing is left",
                      ids["roles-custom"]["detail"])
        self.assertIn("cannot render",
                      ids["prevention-legacy-types"]["detail"])
        # the same predicate as P7: only providers WITH a login
        self.assertIn("account(s)",
                      ids["roles-providers-without-active-role"]["title"])

    def test_dropped_table_scan_matches_whole_words_only(self):
        self.assertEqual(pf.dropped_table_references(
            "select * from phr_documents_x, phr_documents", ["phr_documents"]),
            ["phr_documents"])
        # case-insensitive: lower_case_table_names hosts spell either way
        self.assertEqual(pf.dropped_table_references(
            "select * from PHR_DOCUMENTS", ["phr_documents"]),
            ["phr_documents"])
        self.assertEqual(pf.dropped_table_references(None, ["x"]), [])
        self.assertEqual(pf._like_prefix("util.erx."), "util.erx.%")
        self.assertEqual(pf._like_prefix("INTEGRATOR_"), "INTEGRATOR\\_%")


class TestTableCaseHandling(unittest.TestCase):

    """Servers that fold table names, and servers that do not.

    A lower-cased dump must still fold onto the manifest; two tables
    differing only in case on a case-sensitive server are a blocker,
    because one of them will be lost on a folding target."""
    def test_lower_cased_tables_fold_onto_the_manifest_with_columns(self):
        # lower_case_table_names=1: information_schema reports
        # `hl7textmessage`; counts AND column metadata must map onto the
        # manifest spelling
        from carlos_ctl import o19map_schema
        t = base_tables()
        t["hl7textmessage"] = 3
        cols = {"hl7textmessage": set(
            o19map_schema.TABLES["hl7TextMessage"]["cols"]) | {"vendor_x"}}
        db = FakeDb(t, columns=cols)
        report = pf.run_checks(db, properties=clean_props(),
                               schema_map=o19map_schema)
        inv = [x for x in report["findings"] if x["id"] == "inventory"][0]
        self.assertEqual(inv["data"].get("hl7TextMessage"), 3)
        f = [x for x in report["findings"]
             if x["id"] == "B2-unknown-columns"][0]
        self.assertEqual(f["data"], {"hl7TextMessage": ["vendor_x"]})
        self.assertFalse(any(x["id"] == "case-colliding-tables"
                             for x in report["findings"]))

    def test_case_twins_on_a_sensitive_server_are_a_blocker(self):
        t = base_tables()
        t["Demographic"] = 5  # vendor twin next to the real `demographic`
        report = pf.run_checks(FakeDb(t), properties=clean_props())
        f = [x for x in report["findings"]
             if x["id"] == "case-colliding-tables"][0]
        self.assertEqual(f["severity"], pf.BLOCKER)
        self.assertEqual(f["data"], {"demographic": ["Demographic"]})
        self.assertEqual(report["verdict"], "no-go")
        # the exact spelling still counts as the manifest table
        inv = [x for x in report["findings"] if x["id"] == "inventory"][0]
        self.assertEqual(inv["data"].get("demographic"), 40)


class TestImportMode(unittest.TestCase):

    """What the built-in mode checks that the standalone one cannot."""
    def test_unknown_columns_block_when_schema_map_given(self):
        from carlos_ctl import o19map_schema
        cols = {"demographic": set(
            o19map_schema.TABLES["demographic"]["cols"])}
        cols["demographic"].add("well_extra_field")
        db = FakeDb(base_tables(), columns=cols)
        report = pf.run_checks(db, properties=clean_props(),
                               schema_map=o19map_schema)
        f = [x for x in report["findings"]
             if x["id"] == "B2-unknown-columns"][0]
        self.assertEqual(f["data"], {"demographic": ["well_extra_field"]})
        self.assertIn("unknown-as-archive", report["required_accepts"])

    def test_standalone_mode_says_what_it_could_not_predict(self):
        """The gap is wider than the finding used to admit.

        o19etl.etl_precheck_problems collects two no-flag P4 refusals
        that compare source VALUES against TARGET column capacity --
        overlength_precheck_sql ("N value(s) longer than the target
        column -- refusing to truncate") and coercion_precheck_sql -- and
        the standalone assessment can evaluate neither: the generated
        block carries table classes, column lists and predicates, never
        target widths or types (o19map_schema entry keys are class /
        cols / charset_scan and, where present, renames / dropped /
        value_exprs -- no widths anywhere). "column-level unknown
        detection runs in import mode" reads as "the vendor-column
        inventory happens later", not as "a whole class of
        unacknowledgeable refusals is unmeasured"."""
        report = pf.run_checks(FakeDb(base_tables()),
                               properties=clean_props())
        f = [x for x in report["findings"]
             if x["id"] == "column-checks-deferred"][0]
        # visible where an operator reads, not filed under INFO
        self.assertEqual(f["severity"], pf.ADVISORY)
        self.assertIn("overlength", f["detail"])
        self.assertIn("coercion", f["detail"])
        self.assertIn("no --accept", f["detail"])

    def test_the_go_recipe_repeats_what_was_not_measured(self):
        """render_text prints the bundling recipe under "Next step on a
        'go'". A `go` printed straight above it reads as a green light
        for the whole import, including the P4 refusals nothing here
        could look for."""
        report = pf.run_checks(FakeDb(base_tables()),
                               properties=clean_props())
        self.assertEqual(report["verdict"], "go")
        text = pf.render_text(report)
        caveat = text.index("NOT MEASURED HERE")
        recipe = text.index("Next step on a 'go'")
        # the caveat must reach the operator BEFORE the recipe does
        self.assertLess(caveat, recipe)
        self.assertIn("The target completes these checks before copying", text)

    def test_import_mode_makes_no_such_excuse(self):
        # carlos-ctl HAS the schema map and the target, so the caveat
        # would be a false one there
        from carlos_ctl import o19map_schema
        cols = {"demographic": set(
            o19map_schema.TABLES["demographic"]["cols"])}
        report = pf.run_checks(FakeDb(base_tables(), columns=cols),
                               properties=clean_props(),
                               schema_map=o19map_schema)
        self.assertEqual([x["id"] for x in report["findings"]
                          if x["id"] == "column-checks-deferred"], [])
        self.assertNotIn("NOT MEASURED HERE", pf.render_text(report))


class TestReportContract(unittest.TestCase):

    """The report's own shape, and what it must never echo.

    A password passed on the command line is a tool error naming the
    argument -- never its value."""
    def test_report_carries_manifest_version_and_inventory(self):
        report = pf.run_checks(FakeDb(base_tables()),
                               properties=clean_props())
        self.assertEqual(report["schema_map_version"], pf.SCHEMA_MAP_VERSION)
        inv = [x for x in report["findings"] if x["id"] == "inventory"][0]
        self.assertEqual(inv["data"]["demographic"], 40)
        self.assertEqual(inv["data"]["_database_mb"], 123)
        self.assertNotIn("_database_mb_unavailable", inv["data"])

    def test_an_unavailable_size_is_recorded_rather_than_swallowed(self):
        # A locked-down account refused information_schema, and a schema
        # whose tables hold no data pages answers NULL. Neither may abort
        # the assessment, and neither may vanish from the inventory: an
        # absent line reads as "no size", which is a different claim.
        class Refused(FakeDb):
            def __call__(self, sql):
                if "SUM(DATA_LENGTH" in sql:
                    raise RuntimeError("SELECT command denied to user")
                return FakeDb.__call__(self, sql)

        class Null(FakeDb):
            def __call__(self, sql):
                if "SUM(DATA_LENGTH" in sql:
                    return [["NULL"]]
                return FakeDb.__call__(self, sql)

        for db, needle in ((Refused(base_tables()), "denied"),
                           (Null(base_tables()), "NULL")):
            report = pf.run_checks(db, properties=clean_props())
            inv = [x for x in report["findings"]
                   if x["id"] == "inventory"][0]
            self.assertNotIn("_database_mb", inv["data"])
            self.assertIn(needle, inv["data"]["_database_mb_unavailable"])
            # the rest of the inventory still lands
            self.assertEqual(inv["data"]["demographic"], 40)

    def test_text_rendering_names_accept_flags_and_review_note(self):
        db = FakeDb(base_tables(formONAR=12))
        text = pf.render_text(pf.run_checks(db, properties=clean_props()))
        self.assertIn("--accept archived-forms", text)
        self.assertIn("technical review", text)
        self.assertIn("go-with-acknowledgements", text)

    def verdict_lines(self, report):
        """What the report prints between the verdict and the recipe."""
        lines = pf.render_text(report).splitlines()
        start = lines.index("VERDICT: " + report["verdict"])
        return lines[start:lines.index("", start)]

    def test_flags_alone_are_offered_only_when_they_are_enough(self):
        report = pf.run_checks(FakeDb(base_tables(formONAR=12)),
                               properties=clean_props())
        self.assertEqual(self.verdict_lines(report), [
            "VERDICT: go-with-acknowledgements",
            "would proceed with: --accept archived-forms"])

    def test_a_no_go_names_what_no_flag_clears_before_any_flag(self):
        """A blocker without an --accept needs the source corrected.

        The flags used to be printed alone under the no-go as "would
        proceed with", which an operator read as the whole remedy."""
        props = clean_props()
        props["ldap.enabled"] = "true"
        report = pf.run_checks(FakeDb(base_tables(formONAR=12)),
                               properties=props)
        self.assertEqual(report["verdict"], "no-go")
        uncleared = [f["title"] for f in report["findings"]
                     if f["severity"] == pf.BLOCKER and not f.get("accept")]
        self.assertEqual(len(uncleared), 1)
        self.assertEqual(self.verdict_lines(report), [
            "VERDICT: no-go",
            "needs correction first — no --accept clears:",
            "  - " + uncleared[0],
            "once corrected, also needs: --accept archived-forms"])
        self.assertNotIn("would proceed with", pf.render_text(report))

    def test_a_no_go_with_nothing_to_sign_off_offers_no_flag(self):
        props = clean_props()
        props["ldap.enabled"] = "true"
        report = pf.run_checks(FakeDb(base_tables()), properties=props)
        self.assertEqual(report["required_accepts"], [])
        lines = self.verdict_lines(report)
        self.assertEqual(lines[:2], [
            "VERDICT: no-go", "needs correction first — no --accept clears:"])
        # the blocker itself, and no line after it naming a flag to pass
        self.assertEqual(len(lines), 3, lines)
        self.assertTrue(lines[2].startswith("  - "), lines)

    def test_blockers_sharing_a_title_are_listed_once_with_their_count(self):
        # import mode adds one finding per problem under a single title
        report = pf.run_checks(FakeDb(base_tables()),
                               properties=clean_props())
        for detail in ("first", "second"):
            report["findings"].append(pf.finding(
                "clinical-defaults", pf.BLOCKER, "settings need review",
                detail))
        report["findings"].append(pf.finding(
            "views", pf.BLOCKER, "one view cannot be restored"))
        report["verdict"] = "no-go"
        self.assertEqual(self.verdict_lines(report), [
            "VERDICT: no-go",
            "needs correction first — no --accept clears:",
            "  - settings need review (2 findings)",
            "  - one view cannot be restored"])

    def test_an_acknowledged_blocker_is_not_listed_for_correction(self):
        report = pf.run_checks(FakeDb(base_tables(formONAR=12)),
                               properties=clean_props(),
                               accepted=["archived-forms"])
        self.assertEqual(report["verdict"], "go")
        lines = self.verdict_lines(report)
        self.assertEqual(lines[0], "VERDICT: go")
        self.assertTrue(lines[1].startswith("acknowledged: "), lines)
        self.assertEqual(len(lines), 2)

    def test_interactive_password_arg_is_detected(self):
        self.assertEqual(pf.interactive_password_arg(["-uroot", "-p"]), "-p")
        self.assertEqual(pf.interactive_password_arg(["--password"]),
                         "--password")
        self.assertIsNone(pf.interactive_password_arg(
            ["-uroot", "--defaults-extra-file=/root/.my.cnf"]))

    # the fake credential is assembled at runtime so the source never holds
    # a literal "--password=<value>" (secret scanners flag the pattern)
    FAKE_PASSWORD = "fixture" + "-only-value"

    def test_refused_client_arg_shape_never_echoes_the_value(self):
        self.assertIn("interactive", pf.refused_client_arg_shape(["-p"]))
        self.assertEqual(pf.refused_client_arg_shape(["--password"]),
                         "'--password' (interactive prompt)")
        # the description is one of this module's own constants: no
        # substring of argv reaches the printed refusal (CodeQL
        # py/clear-text-logging-sensitive-data traced argv into it)
        self.assertEqual(pf.refused_client_arg_shape(["-p", "-uroot"]),
                         "'-p' (interactive prompt)")
        for args in (["-p" + self.FAKE_PASSWORD],
                     ["--password=" + self.FAKE_PASSWORD]):
            problem = pf.refused_client_arg_shape(args)
            self.assertIn("password in argv", problem)
            self.assertNotIn(self.FAKE_PASSWORD, problem)
        self.assertIsNone(pf.refused_client_arg_shape(
            ["-uroot", "--protocol=socket", "--defaults-extra-file=/x"]))

    def test_main_refuses_password_arguments_as_a_tool_error(self):
        import io
        import contextlib
        for bad in ("-p", "--password=" + self.FAKE_PASSWORD,
                    "-p" + self.FAKE_PASSWORD):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = pf.main(["--db", "x", "--mysql-arg=-uroot",
                              "--mysql-arg=" + bad])
            # exit 3 is reserved for tool errors so it can never be read
            # as a verdict (0 go / 1 acknowledgements / 2 no-go)
            self.assertEqual(rc, pf.EXIT_TOOL_ERROR)
            self.assertIn("--mysql-password-file", err.getvalue())
            self.assertNotIn(self.FAKE_PASSWORD, err.getvalue())

    def test_bad_cli_argument_is_a_tool_error_and_help_exits_zero(self):
        import io
        import contextlib
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = pf.main(["--no-such-flag"])
        self.assertEqual(rc, pf.EXIT_TOOL_ERROR)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(pf.main(["--help"]), 0)
        self.assertIn("--db", out.getvalue())

    def test_unreadable_properties_is_a_tool_error(self):
        import io
        import contextlib
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = pf.main(["--db", "x", "--properties",
                          "/nonexistent/oscar.properties"])
        self.assertEqual(rc, pf.EXIT_TOOL_ERROR)

    def test_double_encoded_predicate_is_byte_aligned(self):
        p = pf.double_encoded_predicate("last_name")
        # the value is normalised to utf8mb4 before every comparison: O19
        # tables are usually latin1, and BINARY-comparing across charsets
        # would compare different byte strings (every row 'clean')
        # a byte-vs-character length test, never REGEXP: the Spencer
        # engine of MySQL < 8 / MariaDB < 10.0.5 (the assessment hosts)
        # reads a \x class as a literal bracket expression
        self.assertIn("LENGTH(CONVERT(`last_name` USING utf8mb4)) <> "
                      "CHAR_LENGTH(CONVERT(`last_name` USING utf8mb4))", p)
        self.assertNotIn("REGEXP", p)
        self.assertIn("CONVERT(CONVERT(`last_name` USING utf8mb4) USING "
                      "latin1)", p)
        self.assertNotIn("HEX(", p)
        self.assertNotIn("C383", p)

    def test_properties_parser_line_terminators_match_java(self):
        # only \n, \r, \r\n end a line: a Windows-1252 ellipsis (0x85 read
        # through latin-1) or a form feed stays inside the value; leading
        # NBSP is part of the key; a final continuation keeps the record
        props = pf.parse_properties_text(
            "Support_Contact=Call us\x85 ext 12\r\nk2=a\x0cb\r\n"
            "\xa0odd=1\nlast=v\\")
        self.assertEqual(props["Support_Contact"], "Call us\x85 ext 12")
        self.assertEqual(props["k2"], "a\x0cb")
        self.assertIn("\xa0odd", props)
        self.assertEqual(props["last"], "v")
        self.assertNotIn("ext", props)
        # a \uD83D\uDE00 pair is one character, as in Java
        self.assertEqual(pf.parse_properties_text(
            "smile=\\uD83D\\uDE00")["smile"], "\U0001F600")

    def test_properties_parser_has_java_semantics(self):
        props = pf.parse_properties_text(
            "a=1 \nb : two\nc=x\\\n  y\n#z=9\nd=\\u0041\n")
        self.assertEqual(props, {"a": "1 ", "b": "two", "c": "xy",
                                 "d": "A"})

    def test_generated_data_is_populated(self):
        self.assertNotEqual(pf.SCHEMA_MAP_VERSION, "unpopulated")
        self.assertTrue(pf.PATIENT_DATA_TABLES)
        self.assertTrue(pf.KNOWN_TABLES)


class TestTheMachineReportIsPrivate(unittest.TestCase):

    """`--json` is the one artifact this tool writes, and this tool is
    the one in the set that runs on the SOURCE OSCAR 19 server, as an
    ordinary user on a host the clinic still works on. "Root-only
    anyway" is the import workspace's excuse, not this one's: the
    report's `data` carries the clinic's table names, role names,
    dashboard indicator names and property keys."""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="o19json-")
        self.addCleanup(shutil.rmtree, self.work)

    def test_the_json_report_is_written_0600(self):
        path = os.path.join(self.work, "preflight.json")
        pf.write_private_json(path, {"findings": []})
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_rewriting_an_existing_report_tightens_its_mode(self):
        # the mode passed to os.open applies to a NEW file only, so a
        # re-run over a world-readable report left it that way
        path = os.path.join(self.work, "preflight.json")
        with open(path, "w") as fh:
            fh.write("{}")
        os.chmod(path, 0o644)
        pf.write_private_json(path, {"findings": []})
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_the_content_is_the_report(self):
        path = os.path.join(self.work, "preflight.json")
        pf.write_private_json(path, {"verdict": "GO", "n": 1})
        with open(path) as fh:
            self.assertEqual(json.load(fh), {"verdict": "GO", "n": 1})


class TestAViewStopsTheRestoreBeforeTheCutover(unittest.TestCase):

    """A view anywhere in the clinic schema aborts P1's restore.

    mysqldump writes every view with a DEFINER clause and the staging
    account has no SUPER, so the restore dies with ERROR 1227 -- after
    the pre-import snapshot, inside the cutover window. Measured on
    MariaDB 10.11: the documented dump command restored as a
    schema-scoped account gives

        ERROR 1227 (42000) at line 67: Access denied; you need (at
        least one of) the SUPER, SET USER privilege(s)

    and the same dump taken with --ignore-table for the view restores
    cleanly. No mysqldump flag strips a DEFINER, so the assessment must
    find the views while there is still time to re-take the dump."""

    def report(self, views=None):
        rows = {}
        if views is not None:
            rows["information_schema.VIEWS"] = [[v] for v in views]
        db = FakeDb(tables=base_tables(), rows=rows)
        return pf.run_checks(db, clean_props())

    def finding(self, report):
        found = [f for f in report["findings"]
                 if f["id"] == pf.VIEWS_FINDING]
        return found[0] if found else None

    def test_a_view_is_a_hard_no_go_naming_every_view(self):
        report = self.report(["v_billing_summary", "v_report"])
        self.assertEqual(report["verdict"], "no-go")
        f = self.finding(report)
        self.assertEqual(f["severity"], pf.BLOCKER)
        self.assertEqual(f["data"], ["v_billing_summary", "v_report"])
        # no --accept can clear it: the dump has to be re-taken
        self.assertIsNone(f.get("accept"))

    def test_the_remedy_is_the_flags_that_actually_work(self):
        f = self.finding(self.report(["v_report"]))
        self.assertIn("--ignore-table=<db>.v_report", f["detail"])
        # the three flags P1 used to name are all already true of the
        # documented recipe and none of them strips a view's DEFINER
        self.assertNotIn("--skip-triggers", f["detail"])

    def test_the_bundling_recipe_carries_the_flags(self):
        text = pf.render_text(self.report(["v_a", "v_b"]))
        line = [ln for ln in text.splitlines()
                if ln.startswith("  mysqldump --single-transaction")]
        self.assertTrue(line, text)
        self.assertIn("--ignore-table=<db>.v_a", line[0])
        self.assertIn("--ignore-table=<db>.v_b", line[0])
        self.assertTrue(line[0].endswith("<db> |"))
        self.assertIn("export-medication-floats.py --complete-dump --db <db> | gzip > o19.sql.gz.tmp", text)
        self.assertIn("mv o19.sql.gz.tmp o19.sql.gz", text)

    def test_a_hostile_view_name_cannot_break_out_of_the_recipe(self):
        """The recipe is copied into a shell by an operator.

        A view name is an arbitrary MySQL identifier read off the
        clinic's own database: backquoted, MySQL accepts a space, a
        quote, a `$` or a `;`. Emitted raw, `v;rm -rf /` was a second
        command in the line the operator pastes. Every flag must survive
        the shell as ONE argument."""
        import shlex
        nasty = "v_a;rm -rf /"
        text = pf.render_text(self.report([nasty, "v ' b", "v_ok"]))
        line = [ln for ln in text.splitlines()
                if ln.startswith("  mysqldump --single-transaction")][0]
        argv = shlex.split(line.strip())
        for name in (nasty, "v ' b", "v_ok"):
            self.assertIn("--ignore-table=<db>.{0}".format(name), argv)
        # nothing after the pipe but the documented gzip redirect: the
        # `;` never became a command separator
        self.assertNotIn("rm", argv)
        # and the same for the finding's own remedy line
        detail = self.finding(self.report([nasty]))["detail"]
        self.assertIn("'--ignore-table=<db>.v_a;rm -rf /'", detail)

    def test_a_schema_with_no_views_says_nothing_and_keeps_the_recipe(self):
        report = self.report([])
        self.assertIsNone(self.finding(report))
        line = [ln for ln in pf.render_text(report).splitlines()
                if ln.startswith("  mysqldump --single-transaction")]
        self.assertNotIn("--ignore-table", line[0])

    def test_a_refused_view_listing_is_a_hard_no_go_not_a_silence(self):
        # "the check could not run" must never read as "no views"
        class Refusing(FakeDb):
            def __call__(self, sql):
                if "information_schema.VIEWS" in sql:
                    raise RuntimeError(
                        "ERROR 1142 (42000): SELECT command denied")
                return FakeDb.__call__(self, sql)

        report = pf.run_checks(Refusing(tables=base_tables()),
                               clean_props())
        self.assertEqual(report["verdict"], "no-go")
        errors = [f for f in report["findings"] if f["id"] == "query-errors"]
        self.assertTrue(errors, report["findings"])
        self.assertIn("information_schema.VIEWS", errors[0]["data"])


if __name__ == "__main__":
    unittest.main()

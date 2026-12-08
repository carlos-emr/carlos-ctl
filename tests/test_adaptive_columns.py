# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""The adaptive column rule: a column the OSCAR 19 map does not carry,
that CARLOS has under the same name, is copied into it when the manifest
allows it and the source's type holds every value unchanged.

Run (from the repository root):
    python3 -m unittest tests.test_adaptive_columns -v
"""

import types
import unittest
from unittest import mock

from carlos_ctl import o19_preflight, o19debug, o19etl, o19map_schema


def col(column_type, dtype=None, nullable=True):
    """An introspected source or target column, as introspect_columns
    describes it."""
    return {"type": dtype or column_type.split("(")[0].split(" ")[0],
            "column_type": column_type, "nullable": nullable,
            "char_len": 0, "octet_len": 0, "has_default": False,
            "auto_increment": False, "primitive": False, "default": None}


ENTRY = {
    "class": "copy",
    "cols": ["id", "name"],
    "adaptive": {
        "snomedId": {"origin": "update-2018-01-08.sql",
                     "type": "varchar(255)"},
        "providerNo": {"origin": "", "type": "varchar(6)"},
        "updated": {"origin": "update-2017-10-24.sql", "type": "datetime"},
    },
    "held": {"mfaSecret": "login table (sign-in credentials)"},
}


class TestAdaptiveTypeOk(unittest.TestCase):

    """What may fill a CARLOS column unchanged, judged from the two
    declarations alone: a column taken here must never meet the width
    check's refusal, which no --accept clears."""

    def test_the_same_type_fills_it(self):
        for t in ("varchar(255)", "datetime", "decimal(10,2)", "date",
                  "enum('a','b')", "bit(1)", "double", "char(3)",
                  "binary(16)", "varbinary(16)", "tinyblob", "blob",
                  "longblob"):
            self.assertTrue(o19etl.adaptive_type_ok(t, t), t)

    def test_the_same_text_type_fills_it_from_a_utf8_source(self):
        # a TEXT stores bytes, and utf8/utf8mb4 bytes stay as they are
        for t in ("tinytext", "text", "mediumtext", "longtext"):
            for charset in ("utf8mb4", "utf8mb3", "utf8", "UTF8MB4"):
                self.assertTrue(o19etl.adaptive_type_ok(t, t, charset),
                                "{0} in {1}".format(t, charset))

    def test_integer_display_width_is_not_a_difference(self):
        self.assertTrue(o19etl.adaptive_type_ok("int", "int(11)"))
        self.assertTrue(o19etl.adaptive_type_ok("int(11)", "int(4)"))
        self.assertTrue(o19etl.adaptive_type_ok("integer", "int(11)"))

    def test_an_integer_fills_a_wider_integer_but_not_a_narrower_one(self):
        self.assertTrue(o19etl.adaptive_type_ok("tinyint(1)", "int(11)"))
        self.assertTrue(o19etl.adaptive_type_ok("int(11)", "bigint(20)"))
        self.assertFalse(o19etl.adaptive_type_ok("int(11)", "tinyint(1)"))
        self.assertFalse(o19etl.adaptive_type_ok("bigint(20)", "int(11)"))

    def test_an_unsigned_integer_needs_the_next_type_up_when_signed(self):
        self.assertFalse(o19etl.adaptive_type_ok("int(10) unsigned",
                                                 "int(11)"))
        self.assertTrue(o19etl.adaptive_type_ok("int(10) unsigned",
                                                "bigint(20)"))
        self.assertTrue(o19etl.adaptive_type_ok("int(10) unsigned",
                                                "int(10) unsigned"))
        # a negative value has nowhere to go in an unsigned column
        self.assertFalse(o19etl.adaptive_type_ok("int(11)",
                                                 "bigint(20) unsigned"))

    def test_text_fills_text_that_holds_as_many_characters(self):
        ok = o19etl.adaptive_type_ok
        self.assertTrue(ok("varchar(40)", "varchar(255)"))
        self.assertTrue(ok("varchar(255)", "varchar(255)"))
        self.assertFalse(ok("varchar(255)", "varchar(40)"))
        self.assertTrue(ok("char(2)", "varchar(2)"))
        # a TINYTEXT holds at most 255 bytes, so 255 characters
        self.assertTrue(ok("tinytext", "varchar(255)"))
        self.assertFalse(ok("tinytext", "varchar(254)"))
        self.assertFalse(ok("text", "varchar(255)"))

    def test_a_text_type_is_measured_in_utf8mb4_bytes(self):
        ok = o19etl.adaptive_type_ok
        # 255 characters of up to four bytes each
        self.assertTrue(ok("varchar(255)", "text"))
        self.assertFalse(ok("varchar(255)", "tinytext"))
        self.assertTrue(ok("varchar(63)", "tinytext", "latin1"))
        self.assertFalse(ok("varchar(64)", "tinytext", "latin1"))
        self.assertTrue(ok("varchar(16383)", "text", "utf8mb4"))
        self.assertFalse(ok("varchar(16384)", "text", "utf8mb4"))
        # utf8mb3 takes at most three bytes a character
        self.assertTrue(ok("varchar(21845)", "text", "utf8"))
        self.assertFalse(ok("varchar(21845)", "text", "latin1"))

    def test_a_text_in_another_charset_is_counted_at_four_bytes_a_byte(self):
        ok = o19etl.adaptive_type_ok
        # a latin1 byte can become three in utf8mb4: a full latin1 TEXT
        # need not fit CARLOS's TEXT, but always fits a MEDIUMTEXT
        self.assertFalse(ok("text", "text", "latin1"))
        self.assertTrue(ok("text", "mediumtext", "latin1"))
        self.assertFalse(ok("mediumtext", "mediumtext", "latin1"))
        self.assertTrue(ok("mediumtext", "longtext", "latin1"))
        # an unreported character set is counted the same way
        self.assertFalse(ok("text", "text"))
        self.assertFalse(ok("text", "text", None))
        self.assertTrue(ok("text", "text", "utf8mb4"))
        self.assertFalse(ok("mediumtext", "text", "utf8mb4"))

    def test_char_is_filled_only_from_char(self):
        ok = o19etl.adaptive_type_ok
        self.assertTrue(ok("char(1)", "char(1)"))
        self.assertTrue(ok("char(1)", "char(2)"))
        self.assertFalse(ok("char(2)", "char(1)"))
        # CHAR drops trailing spaces a VARCHAR or TEXT keeps
        self.assertFalse(ok("varchar(1)", "char(1)"))
        self.assertFalse(ok("tinytext", "char(255)", "utf8mb4"))

    def test_bytes_fill_bytes_that_hold_as_many(self):
        ok = o19etl.adaptive_type_ok
        self.assertTrue(ok("varbinary(10)", "blob"))
        self.assertTrue(ok("varbinary(10)", "varbinary(10)"))
        self.assertFalse(ok("varbinary(10)", "varbinary(9)"))
        self.assertTrue(ok("blob", "varbinary(65535)"))
        self.assertFalse(ok("blob", "tinyblob"))
        self.assertTrue(ok("tinyblob", "blob"))
        self.assertTrue(ok("binary(16)", "varbinary(16)"))
        # BINARY pads a shorter value to its own length
        self.assertTrue(ok("binary(16)", "binary(16)"))
        self.assertFalse(ok("binary(8)", "binary(16)"))
        self.assertFalse(ok("binary(16)", "binary(8)"))
        self.assertFalse(ok("varbinary(16)", "binary(16)"))
        self.assertFalse(ok("tinyblob", "binary(255)"))

    def test_text_and_bytes_never_fill_each_other(self):
        for source, carlos in (("blob", "text"), ("text", "blob"),
                               ("varbinary(10)", "varchar(255)"),
                               ("varchar(10)", "varbinary(255)")):
            self.assertFalse(o19etl.adaptive_type_ok(source, carlos,
                                                     "utf8mb4"),
                             "{0} into {1}".format(source, carlos))

    def test_any_other_difference_is_refused(self):
        for source, carlos in (("datetime(6)", "datetime"),
                               ("timestamp", "datetime"),
                               ("date", "datetime"),
                               ("decimal(10,2)", "decimal(12,2)"),
                               ("double", "float"),
                               ("int(11)", "varchar(255)"),
                               ("varchar(10)", "int(11)"),
                               ("enum('a','b')", "enum('a','b','c')"),
                               ("enum('A')", "enum('a')"),
                               ("tinyint(1)", "bit(1)")):
            self.assertFalse(o19etl.adaptive_type_ok(source, carlos),
                             "{0} into {1}".format(source, carlos))

    def test_an_unknown_type_is_never_taken_as_fitting(self):
        self.assertFalse(o19etl.adaptive_type_ok("", "int(11)"))
        self.assertFalse(o19etl.adaptive_type_ok("int(11)", ""))
        self.assertFalse(o19etl.adaptive_type_ok(None, None))
        self.assertFalse(o19etl.adaptive_type_ok("varchar", "varchar(10)"))
        # a length with no type before it is no type at all
        self.assertFalse(o19etl.adaptive_type_ok("(10)", "int(11)"))
        self.assertFalse(o19etl.adaptive_type_ok("int(11)", "(10)"))

    def test_an_enum_or_set_needs_the_same_members_spelled_exactly(self):
        ok = o19etl.adaptive_type_ok
        # a member is a value: its inner spaces and its case are part of
        # it, and a value CARLOS's list lacks becomes its empty error
        # value under the non-strict copy
        for source, carlos in (
                ("enum('Not Set','Yes')", "enum('NotSet','Yes')"),
                ("enum('Not Set','Yes')", "enum('Not  Set','Yes')"),
                ("enum('Not  Set')", "enum('Not Set')"),
                ("enum('yes','no')", "enum('Yes','No')"),
                ("enum('a','b')", "enum('b','a')"),
                ("enum('a,b','c')", "enum('a','b,c')"),
                ("enum('it''s')", "enum('its')"),
                ("set('a b')", "set('ab')"),
                ("set('a','b')", "enum('a','b')")):
            self.assertFalse(ok(source, carlos),
                             "{0} into {1}".format(source, carlos))
            self.assertFalse(ok(carlos, source),
                             "{0} into {1}".format(carlos, source))

    def test_an_enum_or_set_is_read_however_its_list_is_written(self):
        ok = o19etl.adaptive_type_ok
        # the spacing between members, the keyword's case and the quoting
        # are spelling, not members: COLUMN_TYPE writes `''` and `\\`,
        # a dump's DDL may write "x" and \'
        for source, carlos in (
                ("enum('Not Set','Yes')", "enum('Not Set','Yes')"),
                ("enum('a', 'b')", "enum('a','b')"),
                ("ENUM( 'a' ,'b' )", "enum('a','b')"),
                ('enum("a","b")', "enum('a','b')"),
                ("enum('it''s')", "enum('it\\'s')"),
                ("enum('it''s')", 'enum("it\'s")'),
                ("enum('a\\\\b')", "enum('a\\\\b')"),
                ("set('a','b')", "SET('a', 'b')")):
            self.assertTrue(ok(source, carlos),
                            "{0} into {1}".format(source, carlos))
            self.assertTrue(ok(carlos, source),
                            "{0} into {1}".format(carlos, source))
        # one backslash member is not two, nor a quote
        self.assertFalse(ok("enum('a\\\\b')", "enum('a\\\\\\\\b')"))
        self.assertFalse(ok("enum('a\\\\b')", "enum('a''b')"))

    def test_an_enum_list_that_cannot_be_read_matches_only_itself(self):
        ok = o19etl.adaptive_type_ok
        for unreadable in ("enum('a'", "enum('a')x", "enum(a,b)",
                           "enum('a\\nb')", "enum('a',)", "enum"):
            self.assertTrue(ok(unreadable, unreadable), unreadable)
            self.assertFalse(ok(unreadable, "enum('a')"), unreadable)
            self.assertFalse(ok("enum('a')", unreadable), unreadable)

    def test_zerofill_is_unsigned(self):
        ok = o19etl.adaptive_type_ok
        # the server spells it `int(11) unsigned zerofill`; a dump or a
        # manifest may leave the `unsigned` out
        self.assertTrue(ok("int(11) zerofill", "int(11) unsigned zerofill"))
        self.assertTrue(ok("int(11) unsigned zerofill", "int(11) zerofill"))
        self.assertTrue(ok("int(11) unsigned zerofill", "int(10) unsigned"))
        self.assertTrue(ok("int(10) zerofill", "bigint(20)"))
        self.assertTrue(ok("int(5) ZEROFILL", "int(11) unsigned"))
        # an unsigned int's top half does not fit a signed int
        self.assertFalse(ok("int(11) zerofill", "int(11)"))
        self.assertFalse(ok("int(11) unsigned zerofill", "int(11)"))
        # and a signed int's negative values do not fit a zerofill one
        self.assertFalse(ok("int(11)", "int(11) zerofill"))
        self.assertFalse(ok("int(11)", "bigint(20) zerofill"))

    def test_every_refusal_says_why_in_names_and_types(self):
        why = o19etl.adaptive_type_refusal
        self.assertIsNone(why("varchar(40)", "varchar(255)"))
        self.assertEqual(why("varchar(255)", "varchar(20)"),
                         "a varchar(255) can hold values CARLOS's "
                         "varchar(20) cannot")
        self.assertEqual(why("int(10)  unsigned", "int(11)"),
                         "an int(10) unsigned can hold values CARLOS's "
                         "int(11) cannot")
        self.assertEqual(why("enum('a')", "enum('b')"),
                         "an enum('a') value would be converted to fit "
                         "CARLOS's enum('b')")
        # the members as they are, so the two lists can be told apart,
        # in the one spelling whatever the list's own spacing and quotes
        self.assertEqual(why("enum('Not  Set', 'Yes')", "enum('Not Set','Yes')"),
                         "an enum('Not  Set','Yes') value would be converted "
                         "to fit CARLOS's enum('Not Set','Yes')")
        self.assertEqual(why('SET("a", "b")', "set('a','c')"),
                         "a set('a','b') value would be converted to fit "
                         "CARLOS's set('a','c')")
        self.assertEqual(why("int(11)   zerofill", "int(11)"),
                         "an int(11) zerofill can hold values CARLOS's "
                         "int(11) cannot")
        self.assertEqual(why("text", "text", "latin1"),
                         "a text in latin1 can hold values CARLOS's text "
                         "cannot once in utf8mb4")
        self.assertIn("an unreported character set", why("text", "text"))
        self.assertEqual(why("varchar(1)", "char(1)"),
                         "CARLOS's char(1) drops the trailing spaces a "
                         "varchar(1) keeps")
        self.assertEqual(why("varbinary(16)", "binary(16)"),
                         "CARLOS's binary(16) would pad a varbinary(16) "
                         "value to its own length")
        self.assertEqual(why("timestamp", "datetime"),
                         "a timestamp value would be converted to fit "
                         "CARLOS's datetime")
        self.assertEqual(why("", "int(11)"),
                         "the dump does not report its type")
        self.assertEqual(why("int(11)", None),
                         "the manifest records no type for CARLOS's column")


class TestTheCopyPlan(unittest.TestCase):

    """What the ETL writes for a dump that carries adaptive columns."""

    SOURCE = {"id": col("int(11)"), "name": col("varchar(60)"),
              "SNOMEDID": col("varchar(255)"),
              "updated": col("timestamp"),
              "mfaSecret": col("varchar(255)"),
              "vendor_note": col("text")}

    def test_a_fitting_column_is_copied_under_the_carlos_spelling(self):
        self.assertEqual(o19etl.adaptive_columns(ENTRY, self.SOURCE),
                         [("SNOMEDID", "snomedId")])

    def test_the_copy_names_it_and_marks_where_it_came_from(self):
        adjusted, notes = o19etl.effective_entry("preventions", ENTRY,
                                                 self.SOURCE)
        self.assertEqual(adjusted["cols"], ["id", "name", "snomedId"])
        self.assertNotIn("snomedId", ENTRY["cols"])
        # the patch-level notes are about what the dump lacks; what it
        # brings is marked on the entry, for the trace, and reported apart
        self.assertEqual(notes, [])
        self.assertEqual(adjusted[o19debug.ADAPTIVE_ENTRY_KEY], {
            "snomedId": {"source_column": "SNOMEDID",
                         "source_type": "varchar(255)",
                         "source_charset": None,
                         "carlos_type": "varchar(255)",
                         "origin": "update-2018-01-08.sql"}})
        self.assertNotIn(o19debug.ADAPTIVE_ENTRY_KEY, ENTRY)

    def test_the_report_says_what_was_filled_and_what_was_not(self):
        lines = o19etl.adaptive_report_lines("preventions", ENTRY,
                                             self.SOURCE)
        self.assertEqual(lines, [
            "preventions.snomedId: filled from the dump's SNOMEDID "
            "(varchar(255) into CARLOS's varchar(255)); CARLOS has it "
            "from update-2018-01-08.sql",
            "preventions.updated: not filled from the dump's updated "
            "(a timestamp value would be converted to fit CARLOS's "
            "datetime); archived as an unknown column instead"])

    def test_a_wider_text_column_is_archived_not_copied(self):
        # CARLOS's providerNo holds 6 characters; a dump's varchar(255)
        # could carry a longer value, which the width check would refuse
        # with no override -- so it keeps the archive path instead
        source = dict(self.SOURCE, providerNo=col("varchar(255)"))
        self.assertNotIn(("providerNo", "providerNo"),
                         o19etl.adaptive_columns(ENTRY, source))
        self.assertIn("providerNo", o19etl.unknown_columns(ENTRY, source))
        adjusted, _ = o19etl.effective_entry("preventions", ENTRY, source)
        self.assertNotIn("providerNo", adjusted["cols"])
        self.assertIn("providerNo", [
            s for s, _t, _c in o19etl.archived_column_plan(adjusted,
                                                           source)])
        self.assertIn("a varchar(255) can hold values CARLOS's varchar(6) "
                      "cannot", "\n".join(o19etl.adaptive_report_lines(
                          "preventions", ENTRY, source)))
        fitting = dict(self.SOURCE, providerNo=col("varchar(6)"))
        self.assertIn(("providerNo", "providerNo"),
                      o19etl.adaptive_columns(ENTRY, fitting))

    def test_a_text_column_is_judged_in_its_own_character_set(self):
        entry = {"class": "copy", "cols": ["id"], "adaptive": {
            "xmlContent": {"origin": "update-2019-03-07.sql",
                           "type": "text"}}}
        for charset, taken in (("utf8", True), ("utf8mb4", True),
                               ("latin1", False), (None, False)):
            source = {"id": col("int(11)"),
                      "xmlContent": dict(col("text"), charset=charset)}
            self.assertEqual(bool(o19etl.adaptive_columns(entry, source)),
                             taken, charset)

    def test_an_absent_adaptive_column_changes_nothing(self):
        source = {"id": col("int(11)"), "name": col("varchar(60)")}
        adjusted, notes = o19etl.effective_entry("preventions", ENTRY,
                                                 source)
        self.assertIs(adjusted, ENTRY)
        self.assertEqual(notes, [])

    def test_a_copied_column_is_neither_unknown_nor_archived(self):
        unknown = o19etl.unknown_columns(ENTRY, self.SOURCE)
        self.assertNotIn("SNOMEDID", unknown)
        plan = o19etl.archived_column_plan(ENTRY, self.SOURCE)
        self.assertNotIn("SNOMEDID", [s for s, _t, _c in plan])
        adjusted, _ = o19etl.effective_entry("preventions", ENTRY,
                                             self.SOURCE)
        self.assertNotIn("SNOMEDID", [
            s for s, _t, _c in o19etl.archived_column_plan(adjusted,
                                                           self.SOURCE)])

    def test_a_misfit_or_held_column_keeps_the_archive_path(self):
        # `updated` is a timestamp where CARLOS has a datetime; mfaSecret
        # is held by the manifest; vendor_note is the clinic's own
        unknown = o19etl.unknown_columns(ENTRY, self.SOURCE)
        self.assertEqual(unknown, ["mfaSecret", "updated", "vendor_note"])
        plan = o19etl.archived_column_plan(ENTRY, self.SOURCE)
        self.assertEqual(sorted(s for s, _t, _c in plan),
                         ["mfaSecret", "updated", "vendor_note"])

    def test_the_shadow_capture_leaves_a_copied_column_out(self):
        stmts = o19etl.unknown_column_shadow_statements(
            "preventions", ENTRY, "o19_import", "o19_archive", self.SOURCE)
        joined = " ".join(stmts)
        self.assertIn("`vendor_note`", joined)
        self.assertNotIn("SNOMEDID", joined)

    def test_a_merge_table_never_takes_one(self):
        merge = dict(ENTRY, **{"class": "merge"})
        self.assertEqual(o19etl.adaptive_columns(merge, self.SOURCE), [])
        adjusted, _ = o19etl.effective_entry("t", merge, self.SOURCE)
        self.assertNotIn("snomedId", adjusted["cols"])
        self.assertIn("SNOMEDID", o19etl.unknown_columns(merge,
                                                         self.SOURCE))

    def test_a_mapped_column_is_not_added_twice(self):
        entry = dict(ENTRY, cols=["id", "name", "snomedId"])
        adjusted, notes = o19etl.effective_entry("preventions", entry,
                                                 self.SOURCE)
        self.assertEqual(adjusted["cols"].count("snomedId"), 1)
        self.assertNotIn("snomedId", adjusted.get(
            o19debug.ADAPTIVE_ENTRY_KEY, {}))
        self.assertFalse(any("snomedId" in n for n in notes))


class TestThePreflightFindings(unittest.TestCase):

    """What the operator is told before signing off."""

    def context(self, columns):
        return types.SimpleNamespace(
            columns={"preventions": columns},
            tables={"preventions": "preventions"}, findings=[])

    def schema(self):
        return types.SimpleNamespace(TABLES={"preventions": ENTRY})

    def test_copied_and_ruled_out_columns_are_both_listed(self):
        c = self.context({"id": "int(11)", "name": "varchar(60)",
                          "snomedid": "varchar(255)",
                          "updated": "timestamp",
                          "mfaSecret": "varchar(255)",
                          "vendor_note": "text"})
        o19_preflight.check_adaptive_columns(c, self.schema())
        found = dict((f["id"], f) for f in c.findings)
        self.assertEqual(found["adaptive-columns"]["severity"],
                         o19_preflight.INFO)
        self.assertEqual(found["adaptive-columns"]["data"],
                         {"preventions": ["snomedId"]})
        ruling = found["columns-need-ruling"]
        self.assertEqual(ruling["severity"], o19_preflight.ADVISORY)
        self.assertEqual(sorted(ruling["data"]),
                         ["preventions.mfaSecret", "preventions.updated"])
        self.assertIn("login table", ruling["data"]["preventions.mfaSecret"])
        self.assertIn("timestamp", ruling["data"]["preventions.updated"])
        self.assertIn("datetime", ruling["data"]["preventions.updated"])

    def test_a_source_without_them_is_told_nothing(self):
        c = self.context({"id": "int(11)", "name": "varchar(60)"})
        o19_preflight.check_adaptive_columns(c, self.schema())
        self.assertEqual(c.findings, [])

    def test_neither_finding_changes_the_verdict(self):
        c = self.context({"id": "int(11)", "snomedid": "varchar(255)",
                          "updated": "timestamp"})
        o19_preflight.check_adaptive_columns(c, self.schema())
        self.assertEqual(o19_preflight.preflight_verdict(c.findings, ())[0],
                         "go")

    def test_the_blocker_counts_only_what_is_not_copied(self):
        c = self.context({"id": "int(11)", "name": "varchar(60)",
                          "snomedid": "varchar(255)",
                          "vendor_note": "text"})
        self.assertEqual(o19_preflight.unknown_columns(
            ENTRY, c.columns["preventions"]), ["vendor_note"])

    def test_the_inventory_carries_the_declaration(self):
        asked = []

        def query(sql):
            asked.append(sql)
            return [["preventions", "snomedId", "varchar(255)", "utf8"],
                    ["preventions", "id", "int(11)", ""],
                    ["a_view", "x", "int(11)", ""]]
        c = types.SimpleNamespace(
            schema_expr="'oscar'", live_names=["preventions"],
            query_errors={}, query=query)
        self.assertEqual(o19_preflight.live_column_inventory(c), {
            "preventions": {
                "snomedId": {"column_type": "varchar(255)",
                             "charset": "utf8"},
                "id": {"column_type": "int(11)", "charset": None}}})
        self.assertIn("CHARACTER_SET_NAME", asked[0])

    def test_an_inventory_without_types_copies_nothing(self):
        c = types.SimpleNamespace(
            schema_expr="'oscar'", live_names=["preventions"],
            query_errors={},
            query=lambda sql: [["preventions", "snomedId"]])
        columns = o19_preflight.live_column_inventory(c)
        self.assertEqual(columns, {"preventions": {
            "snomedId": {"column_type": "", "charset": None}}})
        self.assertEqual(o19_preflight.adaptive_columns(
            ENTRY, columns["preventions"]), [])
        _copied, ruling = o19_preflight.adaptation_columns(
            ENTRY, columns["preventions"])
        self.assertEqual(ruling, {
            "snomedId": "the dump does not report its type"})

    def test_the_character_set_decides_a_text_column(self):
        entry = {"class": "copy", "cols": ["id"], "adaptive": {
            "xmlContent": {"origin": "update-2019-03-07.sql",
                           "type": "text"}}}
        c = types.SimpleNamespace(
            columns={"FlowSheetUserCreated": {
                "id": {"column_type": "int(11)", "charset": None},
                "xmlContent": {"column_type": "text",
                               "charset": "latin1"}}},
            tables={"FlowSheetUserCreated": "FlowSheetUserCreated"},
            findings=[])
        o19_preflight.check_adaptive_columns(c, types.SimpleNamespace(
            TABLES={"FlowSheetUserCreated": entry}))
        found = dict((f["id"], f) for f in c.findings)
        self.assertNotIn("adaptive-columns", found)
        self.assertEqual(found["columns-need-ruling"]["data"], {
            "FlowSheetUserCreated.xmlContent":
                "a text in latin1 can hold values CARLOS's text cannot "
                "once in utf8mb4"})
        c.columns["FlowSheetUserCreated"]["xmlContent"]["charset"] = "utf8"
        c.findings = []
        o19_preflight.check_adaptive_columns(c, types.SimpleNamespace(
            TABLES={"FlowSheetUserCreated": entry}))
        self.assertEqual([f["id"] for f in c.findings], ["adaptive-columns"])


class TestTheTrace(unittest.TestCase):

    """What import-debug.jsonl says about a table with adaptive columns:
    every database operation on it names them, with their declarations."""

    SOURCE = {"id": col("int(11)"), "name": col("varchar(60)"),
              "SNOMEDID": dict(col("varchar(255)"), char_len=255,
                               charset="utf8")}
    TARGET = {"id": dict(col("int(11)"), nullable=False),
              "name": dict(col("varchar(60)"), char_len=60),
              "snomedId": dict(col("varchar(255)"), char_len=255,
                               charset="utf8mb4")}

    def effective(self):
        adjusted, _ = o19etl.effective_entry("preventions", ENTRY,
                                             self.SOURCE)
        return adjusted

    def test_a_table_context_names_its_adaptive_columns(self):
        entry = self.effective()
        fields = o19etl._table_diagnostic(
            "o19_import", "preventions", "carlos", "preventions", entry,
            self.SOURCE, self.TARGET, entry["cols"], "o19_archive")
        self.assertEqual(fields["source_column_by_target"]["snomedId"],
                         "SNOMEDID")
        self.assertEqual(fields["adaptive_columns"], {
            "snomedId": {"source_column": "SNOMEDID",
                         "source_type": "varchar(255)",
                         "source_charset": "utf8",
                         "carlos_type": "varchar(255)",
                         "origin": "update-2018-01-08.sql"}})

    def test_a_table_without_them_says_nothing_of_them(self):
        fields = o19etl._table_diagnostic(
            "o19_import", "preventions", "carlos", "preventions", ENTRY,
            self.SOURCE, self.TARGET, ["id", "name"], "o19_archive")
        self.assertNotIn("adaptive_columns", fields)

    def test_a_width_record_names_only_its_own_column(self):
        entry = self.effective()
        context = o19etl._table_diagnostic(
            "o19_import", "preventions", "carlos", "preventions", entry,
            self.SOURCE, self.TARGET, entry["cols"], "o19_archive")
        name = o19etl._width_diagnostic(context, "name", self.SOURCE,
                                        self.TARGET["name"])
        self.assertNotIn("adaptive_columns", name)
        snomed = o19etl._width_diagnostic(context, "snomedId", self.SOURCE,
                                          self.TARGET["snomedId"])
        self.assertEqual(list(snomed["adaptive_columns"]), ["snomedId"])

    def test_a_width_refusal_says_which_rule_put_the_column_there(self):
        # metadata that contradicts itself (a varchar(6) claiming 300
        # characters) is the one way an adaptive column reaches a count
        entry = {"class": "copy", "cols": ["id"], "adaptive": {
            "providerNo": {"origin": "", "type": "varchar(6)"}}}
        source = {"id": col("int(11)"),
                  "providerNo": dict(col("varchar(6)"), char_len=300)}
        target = {"id": dict(col("int(11)"), nullable=False),
                  "providerNo": dict(col("varchar(6)"), char_len=6,
                                     charset="utf8mb4")}
        adjusted, _ = o19etl.effective_entry("t", entry, source)
        query = mock.Mock(return_value=[["2", "9"]])
        problems = o19etl.width_problems(query, "t", adjusted, "o19_import",
                                         target, source)
        self.assertEqual(problems, [
            "t.providerNo (not in the OSCAR 19 map: filled from the dump's "
            "providerNo, declared varchar(6), by the adaptive rule): 2 "
            "value(s) exceed the target limit of 6 characters (longest 9 "
            "characters) — refusing to truncate"])


class TestTheShippedManifest(unittest.TestCase):

    """The generated lists, read the way the CLI reads them."""

    def test_every_rule_names_a_type_and_an_origin(self):
        for table, entry in o19map_schema.TABLES.items():
            for col, rule in (entry.get("adaptive") or {}).items():
                self.assertEqual(entry["class"], "copy", table)
                self.assertTrue(rule.get("type"), "{0}.{1}".format(
                    table, col))
                self.assertIn("origin", rule)
                # CARLOS's own declaration, from a utf8mb4 source like
                # CARLOS's, always fills it
                self.assertTrue(o19etl.adaptive_type_ok(rule["type"],
                                                        rule["type"],
                                                        "utf8mb4"),
                                "{0}.{1} {2}".format(table, col,
                                                     rule["type"]))

    def test_login_tables_copy_nothing(self):
        for table in ("security", "SecurityArchive", "secUserRole",
                      "secRole"):
            entry = o19map_schema.TABLES.get(table) or {}
            self.assertFalse(entry.get("adaptive"), table)

    def test_known_columns_are_never_also_adaptive_or_held(self):
        for table, entry in o19map_schema.TABLES.items():
            known = set(c.lower() for c in entry.get("cols", []))
            known.update(c.lower() for c in entry.get("dropped", {}))
            known.update(c.lower()
                         for c in entry.get("renames", {}).values())
            ruled = set(c.lower() for c in entry.get("adaptive", {}))
            ruled.update(c.lower() for c in entry.get("held", {}))
            self.assertFalse(known & ruled, table)


if __name__ == "__main__":
    unittest.main()

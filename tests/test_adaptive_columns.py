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

from carlos_ctl import o19_preflight, o19etl, o19map_schema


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

    """What may fill a CARLOS column unchanged."""

    def test_the_same_type_fills_it(self):
        for t in ("varchar(255)", "datetime", "decimal(10,2)", "date",
                  "enum('a','b')", "bit(1)", "double"):
            self.assertTrue(o19etl.adaptive_type_ok(t, t), t)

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

    def test_text_fills_text_and_bytes_fill_bytes_whatever_the_length(self):
        # the width check measures each value against the target first
        self.assertTrue(o19etl.adaptive_type_ok("text", "varchar(255)"))
        self.assertTrue(o19etl.adaptive_type_ok("varchar(255)", "char(1)"))
        self.assertTrue(o19etl.adaptive_type_ok("varbinary(10)", "blob"))
        self.assertFalse(o19etl.adaptive_type_ok("blob", "text"))
        self.assertFalse(o19etl.adaptive_type_ok("text", "blob"))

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

    def test_the_copy_names_it_and_says_where_it_came_from(self):
        adjusted, notes = o19etl.effective_entry("preventions", ENTRY,
                                                 self.SOURCE)
        self.assertEqual(adjusted["cols"], ["id", "name", "snomedId"])
        self.assertNotIn("snomedId", ENTRY["cols"])
        self.assertTrue(any(
            "preventions.snomedId" in n and "update-2018-01-08.sql" in n
            for n in notes), notes)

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

    def test_the_inventory_carries_the_declared_type(self):
        c = types.SimpleNamespace(
            schema_expr="'oscar'", live_names=["preventions"],
            query_errors={},
            query=lambda sql: [["preventions", "snomedId", "varchar(255)"],
                               ["preventions", "id", "int(11)"],
                               ["a_view", "x", "int(11)"]])
        self.assertEqual(o19_preflight.live_column_inventory(c),
                         {"preventions": {"snomedId": "varchar(255)",
                                          "id": "int(11)"}})

    def test_an_inventory_without_types_copies_nothing(self):
        c = types.SimpleNamespace(
            schema_expr="'oscar'", live_names=["preventions"],
            query_errors={},
            query=lambda sql: [["preventions", "snomedId"]])
        columns = o19_preflight.live_column_inventory(c)
        self.assertEqual(columns, {"preventions": {"snomedId": ""}})
        self.assertEqual(o19_preflight.adaptive_columns(
            ENTRY, columns["preventions"]), [])


class TestTheShippedManifest(unittest.TestCase):

    """The generated lists, read the way the CLI reads them."""

    def test_every_rule_names_a_type_and_an_origin(self):
        for table, entry in o19map_schema.TABLES.items():
            for col, rule in (entry.get("adaptive") or {}).items():
                self.assertEqual(entry["class"], "copy", table)
                self.assertTrue(rule.get("type"), "{0}.{1}".format(
                    table, col))
                self.assertIn("origin", rule)
                self.assertTrue(o19etl.adaptive_type_ok(rule["type"],
                                                        rule["type"]),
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

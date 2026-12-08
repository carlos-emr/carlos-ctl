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
                     "type": "varchar(255)", "nullable": True},
        "providerNo": {"origin": "", "type": "varchar(6)", "nullable": True},
        "updated": {"origin": "update-2017-10-24.sql", "type": "datetime",
                    "nullable": True},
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
        # an ENUM or SET by its kind and member count, never a member:
        # a member can be a value, and a reason reaches the console, the
        # run report and the preflight's printed report
        self.assertEqual(why("enum('a')", "enum('b')"),
                         "an enum (1 member) is copied only into one that "
                         "lists the same members in the same order, each "
                         "spelled the same, and CARLOS's enum (1 member) "
                         "does not")
        self.assertEqual(why("enum('Not  Set', 'Yes')", "enum('Not Set','Yes')"),
                         "an enum (2 members) is copied only into one that "
                         "lists the same members in the same order, each "
                         "spelled the same, and CARLOS's enum (2 members) "
                         "does not")
        self.assertEqual(why('SET("a", "b")', "set('a','c')"),
                         "a set (2 members) is copied only into one that "
                         "lists the same members in the same order, each "
                         "spelled the same, and CARLOS's set (2 members) "
                         "does not")
        self.assertEqual(why("set('a','b')", "enum('a','b')"),
                         "a set (2 members) value would be converted to fit "
                         "CARLOS's enum (2 members)")
        self.assertEqual(why("enum('a'", "enum('a')"),
                         "an enum (a member list this cannot read) is copied "
                         "only into one that lists the same members in the "
                         "same order, each spelled the same, and CARLOS's "
                         "enum (1 member) does not")
        for member in ("Not  Set", "Not Set", "'a'", '"a"', "'c'"):
            for pair in (("enum('Not  Set', 'Yes')", "enum('Not Set','Yes')"),
                         ('SET("a", "b")', "set('a','c')")):
                self.assertNotIn(member, why(*pair))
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


class TestTheValueRule(unittest.TestCase):

    """Once its type fits, a column is copied only when the copy changes
    none of the values its source declaration allows: sanitize_expr puts
    the type's zero in place of a NULL CARLOS cannot keep, and NULL in
    place of a zero date in a nullable date column."""

    def refusal(self, source_type, nullable, rule, carlos_type=None):
        return o19etl.adaptive_value_refusal(
            source_type, carlos_type or source_type, nullable, rule)

    def test_a_nullable_source_fills_a_nullable_column(self):
        self.assertIsNone(self.refusal("varchar(10)", True,
                                       {"nullable": True}))

    def test_a_null_carlos_declares_not_null_is_refused(self):
        self.assertEqual(
            self.refusal("varchar(10)", True, {"nullable": False}),
            "a nullable varchar(10) can hold NULL, and CARLOS's "
            "varchar(10) NOT NULL cannot")

    def test_a_null_carlos_reads_as_a_primitive_is_refused(self):
        self.assertEqual(
            self.refusal("int(11)", True,
                         {"nullable": True, "primitive": True}),
            "a nullable int(11) can hold NULL, and CARLOS reads its "
            "int(11) as a Java primitive, which cannot")

    def test_a_source_that_holds_no_null_fills_either(self):
        for rule in ({"nullable": False}, {"nullable": True,
                                           "primitive": True}, {}, None):
            self.assertIsNone(self.refusal("int(11)", False, rule), rule)

    def test_an_unreported_source_is_taken_to_hold_null(self):
        self.assertEqual(
            self.refusal("varchar(10)", None, {"nullable": False}),
            "the dump does not say whether its varchar(10) can hold NULL, "
            "and CARLOS's varchar(10) NOT NULL cannot")

    def test_a_ruling_that_does_not_say_is_read_the_way_that_refuses(self):
        expected = ("a nullable varchar(10) can hold NULL, and the manifest "
                    "does not say whether CARLOS's varchar(10) can")
        for rule in ({}, None, "update-x.sql", {"nullable": "YES"},
                     {"nullable": 1}):
            self.assertEqual(self.refusal("varchar(10)", True, rule),
                             expected, rule)

    def test_a_zero_date_would_become_null_in_a_nullable_date(self):
        for t in ("date", "datetime", "timestamp"):
            self.assertEqual(
                self.refusal(t, False, {"nullable": True}),
                "{0} can hold a zero date, which the copy stores as NULL "
                "in CARLOS's nullable {1}".format(o19etl._a(t), t))
        self.assertEqual(
            self.refusal("datetime", False, {}),
            "a datetime can hold a zero date, which the copy stores as "
            "NULL if CARLOS's datetime is nullable, and the manifest does "
            "not say")

    def test_a_date_carlos_requires_keeps_its_zero_date(self):
        # no NULLIF on a NOT NULL target: a zero date arrives as it was
        for t in ("date", "datetime", "timestamp"):
            self.assertIsNone(self.refusal(t, False, {"nullable": False}), t)
        # a time has no zero date to lose
        self.assertIsNone(self.refusal("time", True, {"nullable": True}))

    def test_a_null_is_named_before_a_zero_date(self):
        self.assertEqual(
            self.refusal("date", True, {"nullable": False}),
            "a nullable date can hold NULL, and CARLOS's date NOT NULL "
            "cannot")

    def test_a_declaration_is_shown_with_its_control_characters_escaped(
            self):
        self.assertEqual(
            self.refusal("varchar(10)\x1b[2J", True, {"nullable": False},
                         carlos_type="varchar(10)"),
            "a nullable varchar(10)\\x1b[2J can hold NULL, and CARLOS's "
            "varchar(10) NOT NULL cannot")

    def test_printable_escapes_only_what_a_terminal_would_act_on(self):
        self.assertEqual(o19etl.printable("caf\xe9 \u00b5g"), "caf\xe9 \u00b5g")
        self.assertEqual(o19etl.printable("a\x00b\nc\td\re\x7f"),
                         "a\\x00b\\nc\\td\\re\\x7f")
        self.assertEqual(o19etl.printable("x\u2028y\U000e0001"),
                         "x\\u2028y\\U000e0001")
        self.assertEqual(o19etl.printable(12), "12")

    def test_a_refused_column_is_archived_and_reported(self):
        entry = {"class": "copy", "cols": ["id"], "adaptive": {
            "flag": {"origin": "", "type": "tinyint(1)", "nullable": False},
            "seen": {"origin": "", "type": "date", "nullable": True}}}
        source = {"id": col("int(11)"), "flag": col("tinyint(1)"),
                  "seen": dict(col("date"), nullable=False)}
        self.assertEqual(o19etl.adaptive_columns(entry, source), [])
        self.assertEqual(o19etl.unknown_columns(entry, source),
                         ["flag", "seen"])
        self.assertEqual(o19etl.adaptive_report_lines("t", entry, source), [
            "t.flag: not to be filled from the dump's flag (a nullable "
            "tinyint(1) can hold NULL, and CARLOS's tinyint(1) NOT NULL "
            "cannot); to be archived as an unknown column instead",
            "t.seen: not to be filled from the dump's seen (a date can hold "
            "a zero date, which the copy stores as NULL in CARLOS's "
            "nullable date); to be archived as an unknown column instead"])
        required = dict(source, flag=dict(col("tinyint(1)"), nullable=False))
        self.assertEqual(o19etl.adaptive_columns(entry, required),
                         [("flag", "flag")])

    @staticmethod
    def planned(source_type, carlos_type, source_nullable=True,
                carlos_nullable=True, source_charset=None, primitive=False):
        """One column's record in effective_entry's ADAPTIVE_ENTRY_KEY map,
        as the rule leaves it for a column it fills."""
        return {"source_column": "c", "source_type": source_type,
                "source_charset": source_charset,
                "source_nullable": source_nullable,
                "carlos_type": carlos_type,
                "carlos_nullable": carlos_nullable,
                "carlos_primitive": primitive, "origin": ""}

    @staticmethod
    def target(column_type, nullable=True, charset="utf8mb4"):
        """A target column as introspect_columns reads it; text columns in
        CARLOS's own character set unless a test says otherwise."""
        live = dict(col(column_type), nullable=nullable)
        if column_type.split("(")[0].lower() in o19etl.ADAPTIVE_TEXT_TYPES:
            live["charset"] = charset
        return live

    def test_a_target_that_differs_but_keeps_every_value_is_named(self):
        planned, target = self.planned, self.target
        entry = {o19debug.ADAPTIVE_ENTRY_KEY: {
            "same": planned("varchar(20)", "varchar(20)"),
            "upper": planned("int(10) unsigned", "int(10) unsigned"),
            "wider": planned("int(11)", "int(11)", source_nullable=False,
                             carlos_nullable=None),
            "longer": planned("varchar(20)", "varchar(20)",
                              source_nullable=False, carlos_nullable=False),
            "kind": planned("enum('Yes','No')", "enum('Yes','No')"),
            # CARLOS reads it as a primitive, which is its code, not its
            # schema: from a source that holds no NULL, a target that
            # could hold one changes nothing
            "count": planned("int(11)", "int(11)", source_nullable=False,
                             carlos_nullable=False, primitive=True),
            "gone": planned("int(11)", "int(11)")}}
        live = {"same": target("varchar(20)"),
                "upper": target("INT(10)  UNSIGNED"),
                "wider": target("bigint(20)", nullable=False),
                "LONGER": target("varchar(30)"),
                "kind": target("ENUM('Yes','No')"),
                "count": target("int(11)")}
        self.assertEqual(o19etl.adaptive_drift_lines("t", entry, live), [
            "t.count: this target declares it int(11) NULL, not the "
            "manifest's int(11) NOT NULL, which the adaptive rule decided "
            "from; every value still arrives unchanged, and the copy "
            "writes it as this target declares it",
            "t.longer: this target declares it varchar(30) NULL, not the "
            "manifest's varchar(20) NOT NULL, which the adaptive rule "
            "decided from; every value still arrives unchanged, and the "
            "copy writes it as this target declares it",
            "t.wider: this target declares it bigint(20) NOT NULL, not the "
            "manifest's int(11), which the adaptive rule decided from; "
            "every value still arrives unchanged, and the copy writes it "
            "as this target declares it"])
        self.assertEqual(o19etl.adaptive_target_refusals("t", entry, live), [])
        self.assertEqual(o19etl.adaptive_drift_lines("t", {}, live), [])

    def test_a_target_that_would_change_a_value_is_refused_not_drift(self):
        planned, target = self.planned, self.target
        entry = {o19debug.ADAPTIVE_ENTRY_KEY: {
            "kind": planned("enum('Yes','No')", "enum('Yes','No')"),
            "loose": planned("date", "date", source_nullable=False,
                             carlos_nullable=False),
            "strict": planned("varchar(20)", "varchar(20)"),
            "narrow": planned("varchar(20)", "varchar(20)"),
            "latin": planned("varchar(20)", "varchar(20)",
                             source_charset="latin1"),
            "unsaid": planned("text", "text", source_charset="utf8mb4"),
            "untyped": planned("int(11)", "int(11)")}}
        live = {"kind": target("ENUM('yes','No')"),
                "loose": target("date"),
                "strict": target("varchar(20)", nullable=False),
                "narrow": target("varchar(10)"),
                "latin": target("varchar(20)", charset="latin1"),
                "unsaid": target("text", charset=None),
                "untyped": dict(target("int(11)"), column_type="")}
        where = ". Import into a CARLOS database at the schema the " \
                "installed manifest describes"
        self.assertEqual(o19etl.adaptive_target_refusals("t", entry, live), [
            "t.kind: the adaptive rule planned to fill it from the dump's c "
            "as the manifest declares it, enum (2 members) NULL, but this "
            "target declares it enum (2 members) NULL: an enum (2 members) "
            "is copied only into one that lists the same members in the "
            "same order, each spelled the same, and CARLOS's enum (2 "
            "members) does not" + where,
            "t.latin: the adaptive rule planned to fill it from the dump's c "
            "as the manifest declares it, varchar(20) NULL, but this target "
            "declares it varchar(20) CHARACTER SET latin1 NULL: the "
            "adaptive rule copies text only into utf8mb4, as CARLOS "
            "declares it, which stores any character as it was, and this "
            "target stores it in latin1" + where,
            "t.loose: the adaptive rule planned to fill it from the dump's c "
            "as the manifest declares it, date NOT NULL, but this target "
            "declares it date NULL: a date can hold a zero date, which the "
            "copy stores as NULL in CARLOS's nullable date" + where,
            "t.narrow: the adaptive rule planned to fill it from the dump's "
            "c as the manifest declares it, varchar(20) NULL, but this "
            "target declares it varchar(10) NULL: a varchar(20) can hold "
            "values CARLOS's varchar(10) cannot" + where,
            "t.strict: the adaptive rule planned to fill it from the dump's "
            "c as the manifest declares it, varchar(20) NULL, but this "
            "target declares it varchar(20) NOT NULL: a nullable "
            "varchar(20) can hold NULL, and CARLOS's varchar(20) NOT NULL "
            "cannot" + where,
            "t.unsaid: the adaptive rule planned to fill it from the dump's "
            "c as the manifest declares it, text NULL, but this target "
            "declares it text NULL: the adaptive rule copies text only into "
            "utf8mb4, as CARLOS declares it, which stores any character as "
            "it was, and this target does not report its character set"
            + where,
            "t.untyped: the adaptive rule planned to fill it from the "
            "dump's c as the manifest declares it, int(11) NULL, but this "
            "target declares it no type NULL: this target does not report "
            "its type" + where])
        # each is the precheck's to refuse, so none is drift as well
        self.assertEqual(o19etl.adaptive_drift_lines("t", entry, live), [])

    def test_a_generated_target_is_refused_whatever_it_declares(self):
        # the same declaration as the manifest's, so only the generation
        # tells the two apart: the server would keep computing `made`
        entry = {o19debug.ADAPTIVE_ENTRY_KEY: {
            "made": self.planned("varchar(100)", "varchar(100)"),
            "kept": self.planned("varchar(100)", "varchar(100)")}}
        live = {"made": dict(self.target("varchar(100)"), generated=True),
                "kept": dict(self.target("varchar(100)"), generated=False)}
        self.assertEqual(o19etl.adaptive_target_refusals("t", entry, live), [
            "t.made: the adaptive rule planned to fill it from the dump's c "
            "as the manifest declares it, varchar(100) NULL, but this "
            "target declares it varchar(100) NULL: this target computes it "
            "(a generated column), so no copy can write the dump's value, "
            "and the server would keep its own. Import into a CARLOS "
            "database at the schema the installed manifest describes"])
        self.assertEqual(o19etl.adaptive_drift_lines("t", entry, live), [])
        # an introspection without the flag (an older caller's) is writable
        del live["made"]["generated"]
        self.assertEqual(o19etl.adaptive_target_refusals("t", entry, live), [])

    def test_a_refusal_never_shows_an_enum_member(self):
        entry = {o19debug.ADAPTIVE_ENTRY_KEY: {"kind": self.planned(
            "enum('Private Note','No')", "enum('Private Note','No')")}}
        live = {"kind": self.target("enum('Private  Note','No')")}
        lines = o19etl.adaptive_target_refusals("t", entry, live)
        self.assertEqual(len(lines), 1)
        self.assertNotIn("Private", lines[0])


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
                         "source_nullable": True,
                         "carlos_type": "varchar(255)",
                         "carlos_nullable": True,
                         "carlos_primitive": False,
                         "origin": "update-2018-01-08.sql"}})
        self.assertNotIn(o19debug.ADAPTIVE_ENTRY_KEY, ENTRY)

    def test_the_report_says_what_was_filled_and_what_was_not(self):
        lines = o19etl.adaptive_report_lines("preventions", ENTRY,
                                             self.SOURCE)
        self.assertEqual(lines, [
            "preventions.snomedId: to be filled from the dump's SNOMEDID "
            "(varchar(255) into CARLOS's varchar(255)); CARLOS has it "
            "from update-2018-01-08.sql",
            "preventions.updated: not to be filled from the dump's updated "
            "(a timestamp value would be converted to fit CARLOS's "
            "datetime); to be archived as an unknown column instead"])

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
                           "type": "text", "nullable": True}}}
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
            return [["preventions", "snomedId", "varchar(255)", "utf8",
                     "YES"],
                    ["preventions", "id", "int(11)", "", "NO"],
                    ["preventions", "odd", "int(11)", "", ""],
                    ["a_view", "x", "int(11)", "", "YES"]]
        c = types.SimpleNamespace(
            schema_expr="'oscar'", live_names=["preventions"],
            query_errors={}, query=query)
        self.assertEqual(o19_preflight.live_column_inventory(c), {
            "preventions": {
                "snomedId": {"column_type": "varchar(255)",
                             "charset": "utf8", "nullable": True},
                "id": {"column_type": "int(11)", "charset": None,
                       "nullable": False},
                "odd": {"column_type": "int(11)", "charset": None,
                        "nullable": None}}})
        self.assertIn("CHARACTER_SET_NAME", asked[0])
        self.assertIn("IS_NULLABLE", asked[0])

    def test_an_older_inventory_row_says_nothing_of_nullability(self):
        # a four-column row (no IS_NULLABLE) leaves it unknown, which the
        # rule reads the way that refuses
        c = types.SimpleNamespace(
            schema_expr="'oscar'", live_names=["preventions"],
            query_errors={},
            query=lambda sql: [["preventions", "snomedId", "varchar(255)",
                                "utf8"]])
        self.assertEqual(o19_preflight.live_column_inventory(c), {
            "preventions": {"snomedId": {"column_type": "varchar(255)",
                                         "charset": "utf8",
                                         "nullable": None}}})

    def test_an_inventory_without_types_copies_nothing(self):
        c = types.SimpleNamespace(
            schema_expr="'oscar'", live_names=["preventions"],
            query_errors={},
            query=lambda sql: [["preventions", "snomedId"]])
        columns = o19_preflight.live_column_inventory(c)
        self.assertEqual(columns, {"preventions": {
            "snomedId": {"column_type": "", "charset": None,
                         "nullable": None}}})
        self.assertEqual(o19_preflight.adaptive_columns(
            ENTRY, columns["preventions"]), [])
        _copied, ruling = o19_preflight.adaptation_columns(
            ENTRY, columns["preventions"])
        self.assertEqual(ruling, {
            "snomedId": "the dump does not report its type"})

    def test_the_character_set_decides_a_text_column(self):
        entry = {"class": "copy", "cols": ["id"], "adaptive": {
            "xmlContent": {"origin": "update-2019-03-07.sql",
                           "type": "text", "nullable": True}}}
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
                         "source_nullable": True,
                         "carlos_type": "varchar(255)",
                         "carlos_nullable": True,
                         "carlos_primitive": False,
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
            "providerNo": {"origin": "", "type": "varchar(6)",
                           "nullable": True}}}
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

    def test_a_width_refusal_names_a_target_that_differs_from_the_manifest(self):
        # a --dev-target database can declare the column otherwise than the
        # manifest the rule decided from; the case of the type's words is
        # not a difference
        entry = {"class": "copy", "cols": ["id"], "adaptive": {
            "providerNo": {"origin": "", "type": "varchar(6)",
                           "nullable": True}}}
        source = {"id": col("int(11)"),
                  "providerNo": dict(col("varchar(6)"), char_len=6)}
        adjusted, _ = o19etl.effective_entry("t", entry, source)
        query = mock.Mock(return_value=[["2", "6"]])
        narrower = {"id": dict(col("int(11)"), nullable=False),
                    "providerNo": dict(col("varchar(5)"), char_len=5,
                                       charset="utf8mb4")}
        self.assertEqual(o19etl.width_problems(
            query, "t", adjusted, "o19_import", narrower, source), [
            "t.providerNo (not in the OSCAR 19 map: filled from the dump's "
            "providerNo, declared varchar(6), by the adaptive rule; this "
            "target declares it varchar(5), not the manifest's varchar(6), "
            "which the rule decided from): 2 value(s) exceed the target "
            "limit of 5 characters (longest 6 characters) — refusing to "
            "truncate"])
        shouted = {"id": dict(col("int(11)"), nullable=False),
                   "providerNo": dict(col("VARCHAR(6)"), char_len=5,
                                      charset="utf8mb4")}
        self.assertNotIn("this target declares it", o19etl.width_problems(
            query, "t", adjusted, "o19_import", shouted, source)[0])


class TestTheShippedManifest(unittest.TestCase):

    """The generated lists, read the way the CLI reads them."""

    def test_every_rule_names_a_type_and_an_origin(self):
        for table, entry in o19map_schema.TABLES.items():
            for col, rule in (entry.get("adaptive") or {}).items():
                self.assertEqual(entry["class"], "copy", table)
                self.assertTrue(rule.get("type"), "{0}.{1}".format(
                    table, col))
                self.assertIn("origin", rule)
                # CARLOS's nullability, null only where the server decides
                # it (a bare TIMESTAMP), and `primitive` only ever true
                self.assertIn(rule.get("nullable", "missing"),
                              (True, False, None), "{0}.{1}".format(
                                  table, col))
                self.assertIn(rule.get("primitive", True), (True,))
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

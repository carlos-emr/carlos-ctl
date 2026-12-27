# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Preservation checks for native OSCAR 19 Rourke, Invoice and BC antenatal records."""
import contextlib
import tempfile
import unittest
from unittest import mock

from carlos_ctl import o19etl, o19forms, o19import, o19manifest


ROURKE = ("formRourke2017", "form_boolean_value")
BCAR = ("formBCAR2020", "formBCAR2020Data", "formBCAR2020Text")
INVOICE = ("formInvoice",)
SUPPORTED = tuple((province, family) for province in ("on", "bc") for family in (ROURKE, BCAR, INVOICE))


# OSCAR Galaxy 19.5036 schema with repeated well-child visits factored out.
# Keep this fixture independent of the generated application manifest.
def rourke_types():
    fields = {"ID": "int(10)", "demographic_no": "int(10)", "provider_no": "varchar(6)",
              "formCreated": "date", "formEdited": "timestamp", "c_birthDate": "date",
              "start_of_gestation": "date", "c_male": "varchar(2)", "c_female": "varchar(2)",
              "c_fsa": "char(3)", "c_lastVisited": "char(3)", "c_pName": "varchar(60)",
              "c_birthWeight": "varchar(7)", "c_dischargeWeight": "varchar(7)",
              "c_headCirc": "varchar(6)", "c_length": "varchar(6)", "c_APGAR1min": "int(11)",
              "c_APGAR5min": "int(11)", "p4_bmi48m": "varchar(10)"}
    fields.update(c_birthRemarks="text", c_riskFactors="text", c_famHistory="text",
                  p2_immunization6m="text", p4_nippisingattained="text",
                  p4_development36m="text", p4_development60m="text", p4_bmi24m="varchar(5)")
    for page, ages in ((1, ("1w", "2w", "1m")), (2, ("2m", "4m", "6m")),
                       (3, ("9m", "12m", "15m")), (4, ("18m", "24m", "48m"))):
        visits = {"date": "date", "ht": "varchar(5)", "wt": "varchar(5)", "hc": "varchar(5)",
                  "signature": "varchar(250)", "pConcern": "text", "development": "text",
                  "problems": "text", "education": "text"}
        if page == 1:
            visits.update(pNutrition="text", pPhysical="text", immunization="text")
        else:
            visits.update(nutrition="text", physical="text")
        for age in ages:
            fields.update({f"p{page}_{name}{age}": kind for name, kind in visits.items()
                           if not (age == "48m" and name == "hc")})
    return fields


BC_CHILD = {"form_id": "int(10)", "provider_no": "varchar(6)", "page_no": "int(1)",
            "field": "varchar(255)", "field_edited": "timestamp"}
TYPES = {
    BCAR[0]: {"id": "int(10)", "demographic_no": "int(10)", "provider_no": "varchar(6)",
              "formCreated": "date", "formEdited": "timestamp"},
    BCAR[1]: {**BC_CHILD, "val": "varchar(255)"},
    BCAR[2]: {**BC_CHILD, "val": "text"},
    ROURKE[1]: {"form_name": "varchar(50)", "form_id": "int(10)",
                "field_name": "varchar(50)", "value": "tinyint(1)"},
    ROURKE[0]: rourke_types(),
    INVOICE[0]: {"ID": "int(10)", "demographic_no": "int(10)", "provider_no": "int(10)",
                 "formCreated": "date", "formEdited": "timestamp", "patientName": "varchar(80)",
                 "c_address": "varchar(80)", "c_address2": "varchar(80)", "c_phone": "varchar(60)",
                 "dateOfBirth": "varchar(10)", "patientSex": "varchar(6)", "c_phn": "varchar(20)",
                 "date_invoice": "date", "invoiceTo": "varchar(80)", "invoiceRef": "varchar(80)",
                 "date_service": "date", "serviceType": "varchar(80)", "amountBilled": "varchar(10)",
                 "comments": "text", "signature": "varchar(60)", "date_signature": "date"},
}
NULLABLE = {BCAR[0]: {"formCreated"}, ROURKE[1]: {"value"},
            INVOICE[0]: set(TYPES[INVOICE[0]]) - {"ID", "demographic_no", "formEdited"}}


def entries(family):
    return {table: {"class": "copy", "native_form": "verbatim-v1", "cols": list(TYPES[table])}
            for table in family}


def shape(table, column, charset):
    sql_type = TYPES[table][column]
    nullable = (column not in ("ID", "formEdited") if table == ROURKE[0]
                else column in NULLABLE.get(table, ()))
    kind = sql_type.split("(")[0]
    is_text = kind in ("char", "varchar", "text")
    return {"type": kind, "column_type": sql_type, "nullable": nullable,
            "charset": charset if is_text else None,
            "collation": charset + "_general_ci" if is_text else None}


def schema(family, charset):
    result = {table: {col: shape(table, col, charset) for col in TYPES[table]}
              for table in family}
    result["demographic"] = {"demographic_no": {"type": "int", "column_type": "int(10)",
                                               "nullable": False}}
    return result


def counts(*fragments):
    """Return one anomaly for the named check, independent of query order."""
    def answer(sql):
        return [["1" if all(part in sql for part in fragments) else "0"]]
    return mock.Mock(side_effect=answer)


class TestNativeFormManifest(unittest.TestCase):
    def test_packaged_profiles_copy_every_supported_column(self):
        manifest = o19manifest.load("o19map-schema", include_format=True)
        self.assertGreaterEqual(manifest["format"], 8)
        for province, family in SUPPORTED:
            with self.subTest(province=province, tables=family):
                profile = manifest if province == "on" else manifest["PROFILES"][province]
                tables = profile["TABLES"]
                self.assertEqual(o19forms.manifest_problems(tables, family, province), [])
                for table in family:
                    self.assertEqual(tables[table]["class"], "copy")
                    self.assertEqual(tables[table]["native_form"], "verbatim-v1")
                    self.assertCountEqual(tables[table]["cols"], TYPES[table])

    def test_unrelated_source_needs_no_native_form_mapping(self):
        tables = {"formRourke2009": {"class": "copy", "cols": ["ID"]}}
        query = mock.Mock(side_effect=AssertionError("No native forms to query"))
        for province in ("on", "bc"):
            with self.subTest(province=province):
                self.assertEqual(o19forms.manifest_problems(tables, list(tables), province), [])
                self.assertEqual(o19forms.precheck(query, "src", {}, {}, tables, province), [])
                self.assertEqual(o19forms.verify(query, "src", "dst", {}, {}, tables, province),
                                 ([], []))

    def test_each_supported_family_and_both_together(self):
        for province, family in (*SUPPORTED, ("bc", ROURKE + BCAR + INVOICE)):
            with self.subTest(province=province, tables=family):
                self.assertEqual(o19forms.manifest_problems(entries(family), family, province), [])

    def test_restored_table_case_cannot_hide_a_partial_family_before_normalization(self):
        for province, family in SUPPORTED:
            with self.subTest(province=province):
                restored = [name.upper() for name in family]
                self.assertEqual(o19forms.manifest_problems(entries(family), restored, province), [])
                if len(family) > 1:
                    self.assertTrue(o19forms.manifest_problems(entries(family), restored[:-1], province))
                else:
                    self.assertTrue(o19forms.manifest_problems({}, restored, province))

    def test_omission_duplicate_and_key_substitution_in_copy_columns_are_refused(self):
        for table, key in ((ROURKE[0], "ID"), (ROURKE[1], "form_name"), (BCAR[0], "id"),
                           (BCAR[1], "page_no"), (BCAR[2], "field")):
            family = ROURKE if table in ROURKE else BCAR
            rules = entries(family)
            rest = [name for name in TYPES[table] if name != key]
            for columns in (rest, rest + [rest[0]], rest + ["other_column"]):
                with self.subTest(table=table, key=key, last=columns[-1]):
                    rules[table]["cols"] = columns
                    self.assertTrue(o19forms.manifest_problems(rules, family, "bc"))

    def test_partial_source_or_incomplete_manifest_refuses_copy(self):
        for province, family in SUPPORTED:
            for missing in family:
                with self.subTest(province=province, missing=missing):
                    complete = entries(family)
                    incomplete = {t: e for t, e in complete.items() if t != missing}
                    if incomplete:
                        self.assertTrue(o19forms.manifest_problems(complete, list(incomplete), province))
                    self.assertTrue(o19forms.manifest_problems(incomplete, family, province))

    def test_ordinary_copy_rule_is_insufficient_for_native_forms(self):
        for province, family in SUPPORTED:
            for table in family:
                with self.subTest(province=province, table=table):
                    rules = entries(family)
                    del rules[table]["native_form"]
                    self.assertTrue(o19forms.manifest_problems(rules, family, province))

    def test_mapping_cannot_replace_or_transform_a_clinical_value(self):
        for province, family in SUPPORTED:
            for table in family:
                original = entries(family)
                field = original[table]["cols"][-1]
                for change in ({"class": "archive"}, {"native_form": "unknown"},
                               {"renames": {field: "other_column"}}, {"chunk_by": field},
                               {"value_exprs": {field: "NULL"}}):
                    with self.subTest(province=province, table=table, change=change):
                        altered = {**original, table: {**original[table], **change}}
                        self.assertTrue(o19forms.manifest_problems(altered, family, province))


class TestNativeFormPrecheck(unittest.TestCase):
    def test_legacy_and_target_character_sets_may_differ(self):
        for province, family in SUPPORTED:
            with self.subTest(province=province, tables=family):
                source = schema(family, "utf8mb3")
                target = schema(family, "utf8mb4")
                self.assertEqual(o19forms.precheck(mock.Mock(return_value=[["0"]]), "src",
                                                   source, target, entries(family), province), [])

    def test_display_width_is_compatible_but_signedness_is_significant(self):
        source = schema(BCAR, "utf8mb3")
        target = schema(BCAR, "utf8mb4")
        query = mock.Mock(return_value=[["0"]])
        for kind, blocked in (("int", False), ("int(11)", False), ("int(10) unsigned", True)):
            with self.subTest(kind=kind):
                target[BCAR[0]]["id"]["column_type"] = kind
                issues = o19forms.precheck(query, "src", source, target, entries(BCAR), "bc")
                self.assertEqual(bool(issues), blocked)

    def test_generated_target_or_unmapped_source_answer_blocks_before_row_queries(self):
        query = mock.Mock(side_effect=AssertionError("Incompatible schema must stop before reads"))
        for change in ("generated", "extra", "narrow_charset"):
            with self.subTest(change=change):
                source = schema(BCAR, "utf8mb3")
                target = schema(BCAR, "utf8mb4")
                if change == "generated":
                    target[BCAR[2]]["val"]["generated"] = True
                elif change == "extra":
                    source[BCAR[2]]["clinic_answer"] = source[BCAR[2]]["val"]
                else:
                    target[BCAR[2]]["val"]["charset"] = "latin1"
                self.assertTrue(o19forms.precheck(query, "src", source, target, entries(BCAR), "bc"))

    def test_mixed_rourke2009_layout_refuses_an_archive_only_answer(self):
        # The incompatible BC edition has hundreds of source-only fields.
        # Even a sparse record with every additional answer NULL is a record.
        table = "formRourke2009"
        src = {table: {"ID": {}, "source_only": {}}}
        dst = {table: {"ID": {}, "other": {}}}
        query = counts("SELECT COUNT(*)", table)
        issues = o19forms.precheck(query, "stage", src, dst, {}, "bc")
        self.assertTrue(any("1 saved record(s) of this form, and its table has 1 column(s)" in x for x in issues), issues)
        self.assertTrue(o19forms.verify(query, "stage", "live", src, dst, {}, "bc")[1])
        self.assertEqual(o19forms.precheck(counts("absent"), "stage", src, dst, {}, "bc"), [])
        self.assertEqual(o19forms.precheck(query, "stage", src, src, {}, "on"), [])

    def test_only_an_empty_bc_family_can_be_skipped_in_legacy_ontario(self):
        source = schema(BCAR, "utf8mb3")
        empty = mock.Mock(return_value=[["0"]])
        self.assertEqual(o19forms.precheck(empty, "src", source, {}, {}, "on"), [])
        for table in BCAR:
            with self.subTest(populated=table):
                query = counts(o19etl.ident(table))
                self.assertTrue(o19forms.precheck(query, "src", source, {}, {}, "on"))

    def test_column_loss_and_storage_changes_block_import(self):
        for table, column in ((ROURKE[0], "start_of_gestation"), (ROURKE[1], "value"),
                              (BCAR[0], "formCreated"), (BCAR[1], "page_no"), (BCAR[2], "val")):
            family = BCAR if table in BCAR else ROURKE
            for change in ("dropped", "changed_type", "changed_nullability"):
                with self.subTest(table=table, column=column, change=change):
                    source = schema(family, "utf8mb3")
                    target = schema(family, "utf8mb4")
                    info = target[table][column]
                    if change == "dropped":
                        del target[table][column]
                    elif change == "changed_type":
                        info.update(type="varchar", column_type="varchar(20)")
                    else:
                        info["nullable"] = not info["nullable"]
                    self.assertTrue(o19forms.precheck(mock.Mock(return_value=[["0"]]), "src",
                                                       source, target, entries(family), "bc"))


class TestNativeFormCopy(unittest.TestCase):
    def test_nullable_zero_dates_are_verbatim_in_copy_and_parity(self):
        """A zero date, an absent date and a real observation date remain distinct."""
        for family in (ROURKE, BCAR, INVOICE):
            table = family[0]
            entry = entries(family)[table]
            columns = schema(family, "utf8mb4")[table]
            sql = o19etl.copy_statement(table, entry, "src", "dst", columns)
            self.assertNotIn("NULLIF", sql)
            self.assertNotIn("0000-00-00", sql)
            dates = [name for name, info in columns.items() if info["type"] == "date"]
            self.assertIn("formCreated", dates)
            for name in dates:
                with self.subTest(table=table, column=name):
                    original = "s." + o19etl.ident(name)
                    self.assertIn(original, sql)
                    self.assertEqual(o19etl.written_expr(entry, name, columns), original)

    def test_ordinary_copy_keeps_existing_zero_date_policy(self):
        entry = {"class": "copy", "cols": ["formCreated"]}
        columns = {"formCreated": shape(BCAR[0], "formCreated", "utf8mb4")}
        sql = o19etl.copy_statement("other", entry, "src", "dst", columns)
        expected = o19etl.written_expr(entry, "formCreated", columns)
        self.assertIn("NULLIF", expected)
        self.assertIn(expected, sql)


class TestWideRourkeHistory(unittest.TestCase):
    """The two BC editions have different columns. Neither may supply defaults for the other."""

    def setUp(self):
        self.table = o19forms.R2009
        self.key = {"type": "int", "column_type": "int(10)", "nullable": False}
        self.flag = {"type": "tinyint", "column_type": "tinyint(1)", "nullable": True, "default": None}
        common = {"ID": self.key, "demographic_no": self.key, "formEdited": self.key,
                  "provider_no": self.key, "formCreated": self.key,
                  **{f"shared{i}": self.flag for i in range(520)}}
        self.narrow = {**common, **{f"older{i}": self.flag for i in range(288)}}
        self.later = {**common, **{f"later{i}": self.flag for i in range(702)}}
        self.all = {**self.narrow, **self.later}
        self.rule = {"class": "copy", "native_form": o19forms.RULE, "cols": list(self.all)}

    def info(self, fields):
        return {self.table: fields, "demographic": {"demographic_no": self.key}}

    def precheck(self, src, dst, rule):
        return o19forms.precheck(counts("never"), "stage", self.info(src),
                                 self.info(dst), {self.table: rule}, "bc")

    def test_source_intersection_keeps_each_original_column_and_zero_dates(self):
        for fields in (self.narrow, self.later, self.all):
            with self.subTest(size=len(fields)):
                self.assertEqual(self.precheck(fields, self.all, self.rule), [])
                effective, _ = o19etl.effective_entry(self.table, self.rule, fields)
                self.assertCountEqual(effective["cols"], fields)
                columns = {name: dict(info, primitive=True) for name, info in self.all.items()}
                self.assertEqual(o19etl.primitive_supplied_columns(effective, columns), [])
                self.assertEqual(o19etl.not_null_coercion_count_sql(self.table, effective, "stage", columns), [])
                dates = dict(self.all, formCreated=dict(type="date", nullable=True))
                self.assertEqual(o19etl.written_expr(effective, "formCreated", dates, None, None),
                                 "s.`formCreated`")

    def test_never_use_a_partial_mapping_or_old_archive_rule_on_the_new_target(self):
        for rule in (dict(self.rule, cols=list(self.later)), dict(self.rule, dropped={"older1": {}}),
                     dict(self.rule, native_form=None), dict(self.rule, value_exprs={"older1": "0"})):
            self.assertTrue(self.precheck(self.narrow, self.all, rule))
        self.assertTrue(self.precheck(self.narrow, self.later, self.rule))
        self.assertTrue(self.precheck(self.narrow, dict(self.all, older1=dict(self.flag, generated=True)),
                                      self.rule))
        self.assertTrue(self.precheck(self.narrow, dict(self.all, later1=dict(self.flag, default="0")),
                                      self.rule))
        self.assertTrue(self.precheck(self.narrow, dict(self.all, older1=dict(self.flag, nullable=False)),
                                      self.rule))

    def test_ontario_uses_only_the_original_1227_columns(self):
        entry = dict(self.rule, cols=list(self.later))
        for src, dst, ok in ((self.later, self.later, True), (self.narrow, self.later, False),
                             (self.later, self.all, False)):
            def query(sql):
                return [["1" if sql == "SELECT COUNT(*) FROM `stage`.`formRourke2009`" else "0"]]
            result = o19forms.precheck(query, "stage", self.info(src), self.info(dst),
                                       {self.table: entry}, "on")
            self.assertEqual(not result, ok, result)
        empty = o19forms.precheck(counts("never"), "stage", self.info(self.narrow),
                                  self.info(self.later), {self.table: entry}, "on")
        self.assertEqual(empty, [])
        self.assertEqual(o19forms.verify(counts("never"), "stage", "live", self.info(self.narrow),
                                         self.info(self.later), {self.table: entry}, "on"), ([], []))

    def test_preserve_latin1_in_a_wider_unicode_column_without_truncating(self):
        source = dict(type="varchar", charset="latin1", char_len=60, nullable=True)
        destination = dict(source, charset="utf8mb4", char_len=175)
        self.assertTrue(o19forms._wide_compatible(source, destination))
        self.assertFalse(o19forms._wide_compatible(source, dict(destination, char_len=59)))
        self.assertFalse(o19forms._wide_compatible(source, dict(destination, charset="ascii")))

    def test_verify_catches_both_lost_values_and_invented_negatives(self):
        def verify(query):
            return o19forms.verify(query, "stage", "live", self.info(self.narrow), self.info(self.all),
                                   {self.table: self.rule}, "bc")
        self.assertFalse(verify(counts("never"))[1])
        for sql in ("s.`older7` <=> d.`older7`", "`later1` IS NOT NULL", "p.demographic_no IS NULL"):
            self.assertTrue(verify(counts(sql))[1], sql)


class TestNativeFormHistory(unittest.TestCase):
    def setUp(self):
        self.family = ROURKE + BCAR + INVOICE
        self.source = schema(self.family, "utf8mb3")
        self.target = schema(self.family, "utf8mb4")
        self.rules = entries(self.family)

    def precheck(self, query):
        return o19forms.precheck(query, "src", self.source, self.target, self.rules, "bc")

    def verify(self, query):
        return o19forms.verify(query, "src", "dst", self.source, self.target, self.rules, "bc")

    def test_failed_query_cannot_be_mistaken_for_zero_differences(self):
        for operation in (self.precheck, self.verify):
            with self.subTest(operation=operation.__name__):
                with self.assertRaisesRegex(RuntimeError, "query failed"):
                    operation(mock.Mock(side_effect=RuntimeError("query failed")))

    def test_missing_and_unmatched_demographics_block_import(self):
        for parent in (ROURKE[0], BCAR[0], INVOICE[0]):
            with self.subTest(parent=parent):
                query = counts(o19etl.ident(parent), o19etl.ident("demographic"))
                self.assertTrue(self.precheck(query))
        del self.source["demographic"]
        self.assertTrue(self.precheck(counts("COUNT(*)", o19etl.ident(ROURKE[0]))))

    def test_orphaned_boolean_short_and_long_answers_block_import_and_verification(self):
        for child, parent in ((ROURKE[1], ROURKE[0]), (BCAR[1], BCAR[0]), (BCAR[2], BCAR[0])):
            with self.subTest(table=child):
                check = counts(o19etl.ident(child), o19etl.ident(parent), "form_id")
                # the shared answer table is sorted by the copy: what has no saved form is archived
                self.assertEqual(bool(self.precheck(check)), child != ROURKE[1])
                _, bad = self.verify(check)
                self.assertTrue(any(child in problem for problem in bad))

    def test_invalid_page_or_empty_field_name_is_an_invalid_answer_link(self):
        for table in BCAR[1:]:
            with self.subTest(table=table):
                query = counts(o19etl.ident(table), "page_no", "BETWEEN 0 AND 6", "TRIM")
                self.assertTrue(self.precheck(query))

    def test_different_text_key_collations_are_not_assumed_to_be_equivalent(self):
        for table, key in ((ROURKE[1], "field_name"), (BCAR[1], "field")):
            with self.subTest(table=table):
                info = self.source[table][key]
                original = info["collation"]
                info["collation"] = "utf8mb3_bin"
                self.assertTrue(self.precheck(mock.Mock(side_effect=AssertionError("unexpected query"))))
                info["collation"] = original

    def test_only_the_shared_answer_table_is_divided_between_copy_and_archive(self):
        self.assertEqual([table for table in self.family if o19forms.copied_rows(table, self.rules[table], "src")],
                         [ROURKE[1]])
        # An older map archives the whole table, so there is nothing to divide.
        self.assertIsNone(o19forms.copied_rows(ROURKE[1], {"class": "archive"}, "src"))
        self.assertEqual(o19forms.other_answers(mock.Mock(side_effect=AssertionError), "src", {}), [])
        owned = o19forms.copied_rows(ROURKE[1], self.rules[ROURKE[1]], "src")
        columns = self.target[ROURKE[1]]
        self.assertTrue(o19etl.copy_statement(ROURKE[1], self.rules[ROURKE[1]], "src", "dst", columns)
                        .endswith(" WHERE " + owned))
        self.assertIn(" AND " + owned, o19etl.copy_value_mismatch_sql(
            ROURKE[1], self.rules[ROURKE[1]], "src", "dst", columns, ["form_name", "form_id", "field_name"]))
        for sql in o19etl.preserve_statements(ROURKE[1], "src", "archive", "dst", "NOT " + owned):
            if sql.startswith("INSERT"):
                self.assertTrue(sql.endswith(" s WHERE NOT " + owned), sql)

    def test_other_answers_are_counted_by_form_name_and_never_shown(self):
        name = "FAKE Child, 2017-01-02"
        rows = [["formRourke2020".encode().hex(), "0", "2"], ["formRourke2020".encode().hex(), "1", "1"],
                ["formRourke2017".encode().hex(), "0", "4"], ["formRourke2017".encode().hex(), "1", "5"],
                [name.encode().hex(), "0", "6"], ["ff", "0", "7"], ["", "0", "8"]]
        found = o19forms.other_answers(mock.Mock(return_value=rows), "src", self.rules)
        self.assertEqual(found, [(5, "under formRourke2017 without the name of a question"),
                                 (4, "under formRourke2017 without their saved form"),
                                 (21, "under something that is not a form name"), (3, "under the form name formRourke2020")])

    def test_duplicate_revisions_and_answer_keys_block_import(self):
        for table in self.family:
            with self.subTest(table=table):
                self.assertTrue(self.precheck(counts(o19etl.ident(table), "GROUP BY")))

    def test_only_exact_matches_pass_for_all_revisions_and_children(self):
        query = mock.Mock(return_value=[["0"]])
        ok, bad = self.verify(query)
        self.assertEqual(bad, [])
        self.assertEqual(len(ok), len(self.family))
        comparisons = [call.args[0] for call in query.call_args_list
                       if o19etl.ident("src") in call.args[0] and o19etl.ident("dst") in call.args[0]]
        for table in self.family:
            with self.subTest(table=table):
                matches = [sql for sql in comparisons if o19etl.ident(table) + " s LEFT JOIN" in sql]
                self.assertEqual(len(matches), 1)
                sql = matches[0]
                self.assertIn("LEFT JOIN", sql)
                self.assertIn("IS NULL", sql)
                self.assertGreaterEqual(sql.count("<=>"), len(TYPES[table]))
                # Recheck both sides of every text comparison independently of key collation.
                text_columns = sum(bool(info["charset"]) for info in self.source[table].values())
                self.assertGreaterEqual(sql.count("BINARY"), 2 * text_columns)
                self.assertGreaterEqual(sql.count("utf8mb4"), 2 * text_columns)
                for column in self.source[table]:
                    self.assertGreaterEqual(sql.count(o19etl.ident(column)), 2)

    def test_single_missing_or_changed_row_fails_verification(self):
        for table in self.family:
            with self.subTest(table=table):
                query = counts(o19etl.ident("src"), o19etl.ident("dst"), o19etl.ident(table) + " s LEFT JOIN")
                ok, bad = self.verify(query)
                self.assertTrue(any(table in problem for problem in bad))
                self.assertEqual(len(ok), len(self.family) - 1)

    def test_content_acknowledgement_cannot_waive_a_changed_form_answer(self):
        """The P4 and P7 review gates must retain independent form verification failures."""
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            for function in ("row_parity", "preserved_parity", "preserved_content_parity",
                             "copy_content_parity", "merge_content_parity", "archived_column_parity"):
                stack.enter_context(mock.patch.object(o19etl, function,
                                                      side_effect=lambda *args, **kwargs: ([], [])))
            stack.enter_context(mock.patch.object(o19etl, "introspect_columns", return_value={}))
            mismatch = "formBCAR2020Text: 1 missing or changed native form rows"
            stack.enter_context(mock.patch.object(o19forms, "verify", return_value=([], [mismatch])))
            lost = "form_boolean_value: 1 answer(s) outside the copy, and no archive at o19_archive.form_boolean_value"
            stack.enter_context(mock.patch.object(o19etl, "other_answers_parity", return_value=([], [lost])))
            context = {"state_dir": directory, "query": mock.Mock(), "target_db": "dst",
                       "province": "bc", "archive_schema": "archive", "accepted": {"content-migration"}}
            for phase in ("P4", "P7"):
                with self.subTest(phase=phase):
                    _, bad = o19import._row_parity(context, phase=phase)
                    self.assertIn(mismatch, bad)
                    self.assertIn(lost, bad)
            with mock.patch.object(o19etl, "load_progress", return_value={}):
                self.assertIn(lost, o19import._cleanup_home_parity(context)[1])

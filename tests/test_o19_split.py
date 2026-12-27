# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""The OSCAR Pro Rourke 2009 view is a projection of five archived tables."""
import unittest
from unittest import mock

from carlos_ctl import o19etl, o19import, o19map_schema, o19split
from tests.forms_mariadb import Schema, needs_mariadb

LIVE = "formRourke2009"
BASE = LIVE + "_base"
PAGES = [LIVE + "_page" + str(i) for i in range(1, 5)]


def split_fields(names):
    result = {table: ["ID"] for table in [BASE] + PAGES}
    result[BASE].append("archived")
    for name in names:
        if name != "ID":
            page = next((i for i in range(4) if name.startswith(f"p{i + 1}_")), None)
            result[BASE if page is None else PAGES[page]].append(name)
    return result


class TestSplitProfile(unittest.TestCase):
    def setUp(self):
        self.addCleanup(o19map_schema.bind, o19map_schema.O19_PROFILE)
        o19map_schema.bind("on")
        names = o19map_schema.TABLES[LIVE]["cols"]
        fields = split_fields(names)
        self.assertEqual(list(map(len, fields.values())), [19, 258, 279, 313, 363])
        self.source = {"demographic": {"demographic_no": {}}}
        self.target = {**self.source, LIVE: {}}
        for name, columns in fields.items():
            self.source[name] = {}
            for column in columns:
                kind = "int" if column in ("ID", "demographic_no") else "tinyint"
                field = dict(type=kind, column_type=kind, nullable=column not in ("ID", "archived"))
                self.source[name][column] = field
                if column != "archived":
                    self.target[LIVE][column] = dict(field, auto_increment=column == "ID")
        self.no_sql = mock.Mock(side_effect=AssertionError("unexpected query"))

    def test_no_split_table_leaves_flat_history_to_normal_etl(self):
        args = self.no_sql, "src", "dst", self.target, self.target
        self.assertEqual(o19split.precheck(*args), [])
        self.assertEqual(o19split.verify(*args), [])
        o19split.copy(*args)

    def test_reject_mixed_partial_renamed_and_extended_sources_without_writing(self):
        self.assertFalse(o19split._profile(self.source, self.target))
        first = self.source[PAGES[0]]
        cases = [dict(self.source, **{LIVE: {}}), dict(self.source, **{BASE.lower(): {}}),
                 {k: v for k, v in self.source.items() if k != PAGES[1]},
                 dict(self.source, **{LIVE + "_page5": {}}),
                 dict(self.source, **{PAGES[0]: dict(first, another_answer={})}),
                 dict(self.source, **{BASE: dict(self.source[BASE], archived=dict(type="varchar"))})]
        for source in cases:
            args = self.no_sql, "src", "dst", source, self.target
            self.assertTrue(o19split.precheck(*args))
            self.assertTrue(o19split.verify(*args))
            with self.assertRaises(RuntimeError):
                o19split.copy(*args)

    def test_no_copy_into_staging_or_ambiguous_target(self):
        with self.assertRaisesRegex(RuntimeError, "distinct"):
            o19split.copy(self.no_sql, "stage", "stage", self.source, self.target)
        self.target[LIVE.lower()] = {}
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            o19split.copy(self.no_sql, "src", "dst", self.source, self.target)

    def test_bc_only_fields_require_nullable_null_defaults(self):
        o19map_schema.bind("bc")
        extra = set(o19map_schema.TABLES[LIVE]["cols"]) - self.target[LIVE].keys()
        self.assertEqual(len(extra), 288)
        self.target[LIVE].update({c: dict(nullable=True, default=None) for c in extra})
        self.assertFalse(o19split._profile(self.source, self.target))
        for change in (dict(nullable=False), dict(default="0"), dict(generated=True)):
            self.target[LIVE][min(extra)] = dict({"nullable": True, "default": None}, **change)
            self.assertTrue(o19split.precheck(self.no_sql, "src", "dst", self.source, self.target))


def ddl(table, columns):
    """Full width with representative answer types, including the widened notes."""
    kinds = {"ID": "INT NOT NULL PRIMARY KEY AUTO_INCREMENT", "demographic_no": "INT",
             "provider_no": "VARCHAR(6)", "formCreated": "DATE", "formEdited": "TIMESTAMP NOT NULL",
             "archived": "TINYINT(1) NOT NULL DEFAULT 0", "p2_date2m": "DATE", "p3_wt9m": "VARCHAR(5)",
             "p4_nippisingattained": "MEDIUMTEXT" if table == LIVE else "TEXT"}
    if table in PAGES:
        # Simulate a restore without constraints, including broken or duplicate links.
        kinds["ID"] = "INT NOT NULL"
    fields = ", ".join(f"`{name}` {kinds.get(name, 'TINYINT(1)')}" for name in columns)
    charset = "utf8mb4" if table == LIVE else "latin1"
    return f"CREATE TABLE {table} ({fields}) ENGINE=MyISAM DEFAULT CHARSET={charset}"


@needs_mariadb
class TestSplitMariaDB(unittest.TestCase):
    def setUp(self):
        self.addCleanup(o19map_schema.bind, o19map_schema.O19_PROFILE)
        self.src, self.dst = Schema(self), Schema(self)
        o19map_schema.bind("on")
        fields = split_fields(o19map_schema.TABLES[LIVE]["cols"])
        self.src.sql("; ".join(ddl(t, cols) for t, cols in fields.items()))
        self.writer = o19import.make_etl_query(self.src.client, statement_timeout=20)
        self.writer(f"""
            USE {self.src.name};
            INSERT INTO demographic VALUES (41),(42);
            INSERT INTO {BASE} (ID,demographic_no,provider_no,formCreated,formEdited,archived)
            VALUES (1,41,'000021','0000-00-00','2012-06-05 01:02:03',0),
                   (2,41,'000022',NULL,'2012-08-05 04:05:06',0),
                   (7,42,'000022',NULL,'2012-09-05 07:08:09',1);
            INSERT INTO {PAGES[0]} (ID,p1_alcohol) VALUES (1,0),(2,2),(7,1);
            INSERT INTO {PAGES[1]} (ID,p2_date2m) VALUES (1,'0000-00-00'),(7,NULL);
            INSERT INTO {PAGES[2]} (ID,p3_wt9m) VALUES (1,'001.0'),(7,'003.0');
            INSERT INTO {PAGES[3]} (ID,p4_nippisingattained) VALUES (1,'Résumé  '),(7,'Archived');
        """)
        self.dst.sql("INSERT INTO demographic VALUES (41),(42)")

    def prepare(self, province):
        o19map_schema.bind(province)
        self.names = o19map_schema.TABLES[LIVE]["cols"]
        self.dst.sql(ddl(LIVE, self.names))
        self.args = (self.src.name, self.dst.name, o19etl.introspect_columns(self.src.sql, self.src.name),
                     o19etl.introspect_columns(self.dst.sql, self.dst.name))

    def test_only_active_rows_missing_page_nulls_and_non_mutating_retry(self):
        self.prepare("bc")
        self.assertFalse(o19split.precheck(self.src.sql, *self.args))
        self.assertTrue(o19split.verify(self.src.sql, *self.args))
        writer = mock.Mock(wraps=self.writer)
        o19split.copy(writer, *self.args)
        self.assertEqual(sum(c.args[0].startswith("INSERT") for c in writer.call_args_list), 1)
        self.assertEqual(o19split.verify(self.src.sql, *self.args), [])
        self.assertEqual(self.dst.sql(f"SELECT ID,provider_no,formCreated,p1_alcohol,p2_date2m,p3_wt9m,"
                                      f"p4_nippisingattained,`{self.names[-1]}` FROM {LIVE} ORDER BY ID"),
                         [["1", "000021", "0000-00-00", "0", "0000-00-00", "001.0", "Résumé  ", "NULL"],
                          ["2", "000022", "NULL", "2", "NULL", "NULL", "NULL", "NULL"]])
        self.assertEqual(self.src.sql(f"SELECT p4_nippisingattained FROM {PAGES[-1]} WHERE ID=7"), [["Archived"]])
        writer.reset_mock()
        o19split.copy(writer, *self.args)
        self.assertTrue(all(c.args[0].startswith("SELECT") for c in writer.call_args_list))
        self.dst.sql(f"UPDATE {LIVE} SET `{self.names[-1]}`=0 WHERE ID=2")
        with self.assertRaisesRegex(RuntimeError, "conflicting"):
            o19split.copy(self.writer, *self.args)

    def test_identical_partial_copy_resumes_but_different_values_are_never_overwritten(self):
        self.prepare("on")
        self.dst.sql(f"INSERT INTO {LIVE} (ID,demographic_no,provider_no,formEdited,p1_alcohol) "
                     "VALUES (2,41,'000022','2012-08-05 04:05:06',2)")
        o19split.copy(self.writer, *self.args)
        self.assertEqual(self.dst.sql(f"SELECT COUNT(*) FROM {LIVE}"), [["2"]])
        for change in ("demographic_no=42", "p1_alcohol=NULL", "p4_nippisingattained='Résumé'"):
            self.dst.sql(f"UPDATE {LIVE} SET {change} WHERE ID=1")
            self.assertTrue(o19split.verify(self.src.sql, *self.args))
            self.dst.sql(f"UPDATE {LIVE} SET demographic_no=41, p1_alcohol=0, "
                         "p4_nippisingattained='Résumé  ' WHERE ID=1")
        self.dst.sql(f"UPDATE {LIVE} SET p4_nippisingattained='résumé  ' WHERE ID=1")
        self.assertTrue(o19split.verify(self.src.sql, *self.args))
        with self.assertRaisesRegex(RuntimeError, "conflicting"):
            o19split.copy(self.writer, *self.args)
        self.assertEqual(self.dst.sql(f"SELECT p4_nippisingattained FROM {LIVE} WHERE ID=1"), [["résumé  "]])

    def test_broken_links_and_archive_status_refused_before_insert(self):
        self.prepare("on")
        self.src.sql(f"INSERT INTO {PAGES[0]} (ID) VALUES (2),(99); "
                     f"UPDATE {BASE} SET archived=2 WHERE ID=1; UPDATE {BASE} SET demographic_no=99 WHERE ID=7")
        issues = o19split.precheck(self.src.sql, *self.args)
        for issue in ("duplicate", "without a base", "archive status", "source patient"):
            self.assertIn(issue, str(issues))
        with self.assertRaises(RuntimeError):
            o19split.copy(self.writer, *self.args)
        self.assertEqual(self.dst.sql(f"SELECT COUNT(*) FROM {LIVE}"), [["0"]])

    def test_archived_only_never_reuses_an_id_and_preserves_missing_owner_guard(self):
        self.prepare("on")
        self.src.sql(f"UPDATE {BASE} SET archived=1")
        self.dst.sql("UPDATE demographic SET demographic_no=55 WHERE demographic_no=42")
        with self.assertRaisesRegex(RuntimeError, "destination patient"):
            o19split.copy(self.writer, *self.args)
        self.dst.sql("INSERT INTO demographic VALUES (42)")
        o19split.copy(self.writer, *self.args)
        self.assertEqual(self.dst.sql(f"SELECT COUNT(*) FROM {LIVE}"), [["0"]])
        self.dst.sql(f"INSERT INTO {LIVE} (demographic_no,formEdited) VALUES (41,'2013-01-01 10:00:00')")
        self.assertEqual(self.dst.sql(f"SELECT ID FROM {LIVE}"), [["8"]])
        self.assertTrue(o19split.verify(self.src.sql, *self.args))

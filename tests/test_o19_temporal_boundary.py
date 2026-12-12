# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""OSCAR 19 temporal projection and verification contracts, without a live clinic.

SQLite exercises only the portable INSERT/SELECT over literal strings. MariaDB
temporal casts and session effects belong to the native integration suites.
"""

import io
import sqlite3
import unittest
from unittest import mock

from carlos_ctl import o19etl, o19import


class TestTemporalBoundary(unittest.TestCase):
    def test_client_sessions_override_a_non_utc_default_even_with_a_timeout(self):
        base = ["mariadb", "--init-command=SET time_zone='+05:30'"]
        # Capture the actual argv for every client, including the streaming archive.
        with mock.patch.object(o19import.HOST, "client_base_argv", return_value=base), \
                mock.patch.object(o19import, "run_sql_client") as buffered, \
                mock.patch.object(o19import.subprocess, "Popen") as streamed:
            buffered.return_value.returncode = 0
            buffered.return_value.stdout = ""
            streamed.return_value.stdout = io.BytesIO()
            streamed.return_value.stderr = io.BytesIO()
            streamed.return_value.wait.return_value = 0
            o19import.make_query(None, statement_timeout=10)("SELECT 1")
            o19import.make_etl_query(base, statement_timeout=10)("SELECT 1")
            list(o19import.make_row_stream(None, statement_timeout=10)("SELECT 1"))
        self.assertEqual(buffered.call_count, 2)
        self.assertEqual(streamed.call_count, 1)
        for call in buffered.call_args_list + streamed.call_args_list:
            init = [a for a in call.args[0] if a.startswith("--init-command=")][-1]
            self.assertIn("time_zone='+00:00'", init)
            self.assertIn("max_statement_time=10", init)

    def test_nullable_day_and_archived_day_remain_distinguishable_after_copy(self):
        entry = o19etl.with_archived_columns(
            {"class": "copy", "cols": ["day", "note", "observed"]},
            [("day", "import_archived_day", "date")])
        columns = {
            "day": {"type": "date", "nullable": True},
            "note": {"type": "varchar", "nullable": True},
            "observed": {"type": "datetime", "column_type": "datetime(6)", "nullable": True},
            "import_archived_day": {"type": "date", "nullable": True},
        }
        sql = o19etl.copy_statement("events", entry, "main", "dest", columns)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("ATTACH ':memory:' AS dest")
        db.execute("CREATE TABLE main.events(day TEXT, note TEXT, observed TEXT)")
        db.execute("CREATE TABLE dest.events(day TEXT, note TEXT, observed TEXT, "
                   "import_archived_day TEXT)")
        zero = "0000-00-00"
        leap = "2024-02-29"
        clock = "2024-02-29 23:59:59.123456"
        db.executemany("INSERT INTO main.events VALUES (?, ?, ?)", [
            (None, None, None),
            (zero, zero, zero + " 00:00:00"),
            (leap, "", clock),
        ])
        db.execute(sql)
        self.assertCountEqual(db.execute("SELECT * FROM dest.events").fetchall(), [
            (None, None, None, None),
            (None, zero, None, zero),
            (leap, "", clock, leap),
        ])

    def test_lossy_window_cannot_pass_by_hashing_two_narrowed_values(self):
        columns = {
            "n": {"type": "int", "nullable": False},
            "stamp": {"type": "timestamp", "column_type": "timestamp(3)", "nullable": True},
            "duration": {"type": "time", "column_type": "time(6)", "nullable": True},
        }
        entry = {"class": "copy", "cols": list(columns), "chunk_by": "n"}

        def check(query):
            return o19etl.copy_multiset_parity(
                query, "events", entry, "stage", "dest", columns, window=(20, 40))

        # A nonzero capacity count must short-circuit both digest queries.
        query = mock.Mock(side_effect=[[["1"]], [["0"]]])
        failures = check(query)
        self.assertEqual(len(failures), 1)
        self.assertIn("events.stamp", failures[0])
        stamp, duration = [call.args[0] for call in query.call_args_list]
        self.assertIn("AS datetime(3)", stamp)
        self.assertIn("IFNULL(UNIX_TIMESTAMP(", stamp)
        self.assertIn(", 0) = 0", stamp)
        self.assertNotIn("UNIX_TIMESTAMP(", duration)
        for sql in (stamp, duration):
            self.assertIn("s.`n` > 20 AND s.`n` <= 40", sql)

        # A passing capacity check still needs independent content comparison.
        query = mock.Mock(side_effect=[
            [["0"]], [["0"]], [["2", "81", "7", "0"]], [["2", "82", "7", "0"]]])
        self.assertIn("CONTENT differs", check(query)[0])
        source, target = [call.args[0] for call in query.call_args_list[2:]]
        for alias, sql in (("s", source), ("d", target)):
            self.assertIn(f"{alias}.`n` > 20 AND {alias}.`n` <= 40", sql)
            self.assertIn(f"CAST({alias}.`duration` AS TIME(6))", sql)
        self.assertIn("CAST(NULLIF(s.`stamp`, '0000-00-00 00:00:00') AS DATETIME(6))", source)
        self.assertIn("CAST(d.`stamp` AS DATETIME(6))", target)

# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""The run_docs driver against a fake database and a real tar.

`run_docs` was the other phase with no driver: its helpers
(`detect_context_dir`, `merge_move`, `hrm_rewrite_sql`,
`classify_document_files`) are each well covered by `test_docs.py`, but
nothing exercised the function that decides which of them run, in what
order, and what a --resume repeats. That ordering is load-bearing: the
HRM twins refusal has to fire before the tar is touched, the restore mark
has to land before the steps that follow it, and the reconciliation has
to re-run on every pass even when the tree was already restored.

The tar is real (built per test into a temp tree) because the extraction
path shells out to tar and the merge path moves actual files; faking that
would test the fake. The database is not.

Run (from the repository root):
    python3 -m unittest discover -v -s tests -t .
"""

import contextlib
import csv
import gzip
import io
import os
import re
import shutil
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from carlos_ctl import o19docs, o19import

DST = "carlos"
CTX = o19docs.TARGET_CTX


class FakeDb(object):
    """Answers the reads `run_docs` issues and records every write.

    Keyed by the distinctive part of each statement rather than by exact
    text: the SQL builders have their own tests, and pinning their output
    twice would make this file fail for a formatting change.
    """

    def __init__(self, **over):
        self.writes = []
        self.twins = over.pop("twins", [])
        self.documents = over.pop("documents", [])
        self.hrm = over.pop("hrm", [])
        self.eforms = over.pop("eforms", [])
        #: {table: (columns, rows)} for the archive CSV export. Empty by
        #: default, but a test that claims to cover the export must give
        #: it something to export -- see the note on
        #: test_the_archive_csv_export_writes_the_rows.
        self.archive = over.pop("archive", {})
        self.archive_tables = list(self.archive)
        if over:
            raise TypeError("unexpected FakeDb kwargs: {0}".format(
                sorted(over)))

    def __call__(self, sql, db=None):
        if not sql.lstrip().upper().startswith("SELECT"):
            self.writes.append(sql)
            return []
        # hrm_basename_twins_sql is the only statement with a HAVING
        # clause, and it must be matched BEFORE the generic
        # HRMDocument arm below or it falls through to the rewrite
        # select and silently answers "no twins".
        if "HAVING paths > 1" in sql:
            return self.twins
        if sql.startswith("SELECT DISTINCT BINARY CONVERT(docfilename"):
            return [[f] for _no, f in self.documents if f]
        if sql.startswith("SELECT document_no, docfilename"):
            return [list(r) for r in self.documents]
        if sql.startswith("SELECT fid, form_name, form_html"):
            return self.eforms
        if "information_schema.TABLES" in sql:
            return [[t] for t in self.archive_tables]
        if sql.startswith("SELECT CHARACTER_SET_NAME FROM"):
            return [["utf8mb4"]]
        if "information_schema.COLUMNS" in sql:
            table = re.search(r"TABLE_NAME = '([^']+)'", sql).group(1)
            return [[c] for c in self.archive.get(table, ([], []))[0]]
        for table, (cols, rows) in self.archive.items():
            if "`{0}`".format(table) in sql:
                # the export selects each column with a companion IS NULL
                # flag, so every value is followed by "0"/"1". A cell
                # given as None IS SQL NULL here: the client renders it
                # as the empty string and the flag is what tells NULL
                # from an empty value.
                return [[x for v in row
                         for x in (("", "1") if v is None else (v, "0"))]
                        for row in rows]
        if "HRMDocument" in sql or "report_file" in sql:
            return self.hrm
        return []


def make_tar(path, files, ctx="oscar"):
    """A documents tar shaped the way the documented export command makes
    one: a single top-level context directory holding the tree.

    Built from a real directory so the archive carries DIRECTORY entries
    exactly as `tar -C … -czf … <ctx>` writes them (`oscar`, no trailing
    slash once read back). The fixture used to add file members only,
    and so never produced the entry that made P5 refuse every real
    tar."""
    work = tempfile.mkdtemp(prefix="o19docs-maketar-")
    try:
        for name, body in files.items():
            full = os.path.join(work, ctx, name)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as fh:
                fh.write(body.encode("utf-8"))
        with tarfile.open(path, "w:gz") as tf:
            tf.add(os.path.join(work, ctx), arcname=ctx)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return path


class DocsDriverBase(unittest.TestCase):
    """A temp state dir, a temp documents root, and a real tar."""

    FILES = {"document/a.pdf": "PDF-a", "document/b.pdf": "PDF-b",
             "eform/images/logo.png": "PNG"}

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="o19docs-driver-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.state_dir = os.path.join(self.tmp, "state")
        os.makedirs(self.state_dir, mode=0o700)
        self.docs_root = os.path.join(self.tmp, "CarlosDocument")
        os.makedirs(os.path.join(self.docs_root, CTX), mode=0o750)
        self.tar = make_tar(os.path.join(self.tmp, "docs.tar.gz"),
                            dict(self.FILES))

    def ctx_root(self):
        return os.path.join(self.docs_root, CTX)

    def make_ctx(self, db, **over):
        ctx = {"state": {"phases": {}}, "state_dir": self.state_dir,
               "query": db, "documents": self.tar, "accepted": set(),
               "dev_target": True, "target_db": DST,
               "documents_root": self.docs_root,
               "archive_schema": "o19_archive"}
        ctx.update(over)
        return ctx

    def run_docs(self, db=None, **over):
        db = db or FakeDb(documents=[["1", "a.pdf"], ["2", "b.pdf"]])
        ctx = self.make_ctx(db, **over)
        o19docs.run_docs(ctx)
        return db, ctx

    def report(self):
        path = os.path.join(self.state_dir, "report.txt")
        if not os.path.exists(path):
            return ""
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def details(self):
        path = os.path.join(self.state_dir, "documents-details.txt")
        if not os.path.exists(path):
            return ""
        with open(path, encoding="utf-8") as fh:
            return fh.read()


class TestTheHappyPath(DocsDriverBase):
    """One clean pass over a tar whose files all have rows."""

    def test_the_tree_is_restored_under_the_carlos_context(self):
        self.run_docs()
        for rel in self.FILES:
            self.assertTrue(
                os.path.exists(os.path.join(self.ctx_root(), rel)),
                "{0} was not restored".format(rel))

    def test_the_phase_is_marked_done_with_the_tar_digest(self):
        _db, ctx = self.run_docs()
        phase = ctx["state"]["phases"]["documents"]
        self.assertEqual(phase["status"], "done")
        self.assertEqual(phase["tar_sha256"],
                         o19import.sha256_file(self.tar))
        self.assertTrue(phase["restored"])

    def test_the_hrm_basename_rewrite_runs(self):
        db, _ctx = self.run_docs()
        self.assertTrue([w for w in db.writes if w.startswith("UPDATE")],
                        db.writes)

    def test_a_null_cell_survives_the_whole_export_path(self):
        """SQL NULL, the empty string and the text "NULL" are three
        different values in a clinical record.

        `test_docs.TestArchiveCsvNulls` pins the row formatter; this pins
        that the NULL FLAG survives run_docs end to end, which is what
        `export_archive_csv` needs to tell them apart. On an interpreter
        with `csv.QUOTE_NOTNULL` (3.12+) a SQL NULL and a stored '' are
        distinguishable in the file; below that they both render empty,
        the documented degradation."""
        db = FakeDb(archive={"Eyeform": (["id", "notes"],
                                         [["7", None], ["8", ""],
                                          ["9", "NULL"]])})
        self.run_docs(db=db)
        path = os.path.join(self.state_dir, "o19-archive-export",
                            "Eyeform.csv")
        with open(path, newline="") as fh:
            raw = fh.read()
        # the four-character string 'NULL' is DATA and must never be
        # confused with the SQL NULL two rows above it -- but how it is
        # written depends on the quoting mode, so the parsed row is the
        # assertion that holds on both
        rows = list(csv.reader(io.StringIO(raw)))
        self.assertEqual(rows[0], ["id", "notes"])
        self.assertEqual(rows[3], ["9", "NULL"])
        if hasattr(csv, "QUOTE_NOTNULL"):
            # 3.12+: every non-None value is quoted, so a bare NULL in
            # the file is unambiguously SQL NULL
            self.assertIn('"9","NULL"', raw)
            self.assertIn('"8",""', raw)    # the stored empty string
            self.assertIn('"7",\r\n', raw)  # SQL NULL, written bare
        else:
            # the documented degradation: NULL and '' both render empty
            self.assertIn("9,NULL", raw)
            self.assertIn("7,\r\n", raw)

    def test_the_report_records_the_restore_and_the_reconciliation(self):
        self.run_docs()
        text = self.report()
        self.assertIn("== P5 documents restore ==", text)
        self.assertIn("== P5 reconciliation ==", text)
        self.assertIn("document row(s) reconciled", text)

    def test_the_archive_csv_export_writes_the_rows(self):
        # The CSV rendering of o19_archive is the clinic's only readable
        # copy of what became archive-only. Asserting on the report's
        # "archive CSV export:" header alone proves nothing -- run_docs
        # appends that literal even when the archive is empty, so the test
        # passed with the export entirely broken. Give it tables and check
        # the files.
        db = FakeDb(documents=[["1", "a.pdf"], ["2", "b.pdf"]],
                    archive={"Eyeform": (["id", "notes"],
                                         [["7", "left eye"]])})
        self.run_docs(db=db)
        out = os.path.join(self.state_dir, "o19-archive-export",
                           "Eyeform.csv")
        self.assertTrue(os.path.exists(out), os.listdir(self.state_dir))
        with open(out, encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("id", body)
        self.assertIn("left eye", body)
        self.assertIn("Eyeform.csv: 1 row(s)", self.report())

    def test_the_export_files_are_not_world_readable(self):
        # Archived clinical rows: 0640 under a directory no broader than 0750.
        # A restrictive host umask can remove the directory's group bits.
        db = FakeDb(documents=[["1", "a.pdf"], ["2", "b.pdf"]],
                    archive={"Eyeform": (["id"], [["7"]])})
        self.run_docs(db=db)
        out = os.path.join(self.state_dir, "o19-archive-export")
        directory_mode = os.stat(out).st_mode & 0o777
        self.assertEqual(directory_mode & 0o700, 0o700)
        self.assertEqual(directory_mode & ~0o750, 0)
        self.assertEqual(
            os.stat(os.path.join(out, "Eyeform.csv")).st_mode & 0o777, 0o640)


class TestTheSkipPath(DocsDriverBase):
    """--skip-documents, which is a sign-off rather than a default."""

    def test_no_tar_without_the_sign_off_is_refused(self):
        with self.assertRaises(SystemExit):
            self.run_docs(documents=None)

    def test_no_tar_with_the_sign_off_is_recorded_as_skipped(self):
        _db, ctx = self.run_docs(documents=None,
                                 accepted={"no-documents"})
        phase = ctx["state"]["phases"]["documents"]
        self.assertEqual(phase["status"], "done")
        self.assertEqual(phase["skipped"], "no-documents")
        self.assertIn("SKIPPED (no-documents acknowledged)", self.report())

    def test_skipping_after_a_restore_is_refused(self):
        _db, ctx = self.run_docs()
        with self.assertRaises(SystemExit):
            o19docs.run_docs(self.make_ctx(
                FakeDb(), documents=None, accepted={"no-documents"},
                state=ctx["state"]))

    def test_skipping_documents_still_exports_archive_only_records(self):
        db = FakeDb(archive={"legacy": (
            ["id", "value"], [["1", "synthetic record"]])})
        self.run_docs(db=db, documents=None, accepted={"no-documents"})
        path = os.path.join(self.state_dir, "o19-archive-export",
                            "legacy.csv")
        with open(path, encoding="utf-8", newline="") as fh:
            self.assertIn("synthetic record", fh.read())
        self.assertIn("legacy.csv: 1 row(s)", self.report())


class TestTheRefusals(DocsDriverBase):
    """Every refusal, and what it must not have touched first."""

    def test_hrm_basename_twins_refuse_before_the_tree_is_touched(self):
        db = FakeDb(twins=[["report.pdf", "2"]])
        with self.assertRaises(SystemExit):
            self.run_docs(db=db)
        self.assertEqual(os.listdir(self.ctx_root()), [],
                         "the tree was written before the twins refusal")
        self.assertIn("report.pdf", self.details())

    def test_a_missing_document_file_fails_reconciliation(self):
        db = FakeDb(documents=[["1", "a.pdf"], ["9", "gone.pdf"]])
        with self.assertRaises(SystemExit):
            self.run_docs(db=db)
        self.assertIn("P5 reconciliation FAILURES", self.report())
        self.assertIn("missing file for document 9: gone.pdf", self.details())

    def test_a_reconciliation_failure_names_no_file_in_the_report(self):
        # document names can carry a patient's name: itemised in the
        # root-only details file, counted in the shareable report
        db = FakeDb(documents=[["9", "SMITH-referral.pdf"]])
        with self.assertRaises(SystemExit):
            self.run_docs(db=db)
        self.assertNotIn("SMITH", self.report())
        self.assertIn("SMITH", self.details())

    def test_a_different_tar_after_a_restore_is_refused(self):
        _db, ctx = self.run_docs()
        other = make_tar(os.path.join(self.tmp, "other.tar.gz"),
                         {"document/c.pdf": "PDF-c"})
        with self.assertRaises(SystemExit):
            o19docs.run_docs(self.make_ctx(
                FakeDb(), documents=other, state=ctx["state"]))


class TestDocumentAssessment(DocsDriverBase):
    def assess(self, db, accepted=()):
        properties = Path(self.tmp, "target-access.properties")
        properties.write_text("program=off\nFILTER_ON_FACILITY=false\n", encoding="utf-8")
        ctx = self.make_ctx(db, dry_run=True, province="on", accepted=accepted,
                            deploy_properties=str(properties))
        with patch.object(o19import.o19_preflight, "run_checks",
                          return_value={"schema_map_version": "test", "findings": []}), \
                patch.object(o19import.o19etl, "schema_tables",
                             return_value={"Document", "HRMDocument", "eform"}), \
                patch.object(o19import, "preflight_width_problems", return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()):
            return o19import.run_p2(ctx)

    def test_dry_run_requires_signoff_for_each_missing_attachment_group(self):
        db = FakeDb(documents=[["1", "a.pdf"], ["9", "private-scan.tiff"]])
        flag = o19docs.MISSING_DOCUMENTS_ACCEPT
        report = self.assess(db)
        self.assertEqual((report["exit_code"], report["required_accepts"]), (1, [flag]))
        report = self.assess(db, accepted=[flag])
        self.assertEqual((report["exit_code"], report["acknowledged"]), (0, [flag]))

        details = Path(self.state_dir, o19docs.DOCUMENT_PREFLIGHT_DETAILS)
        self.assertEqual(details.stat().st_mode & 0o777, 0o600)
        self.assertIn("private-scan.tiff", details.read_text())
        self.assertNotIn("private-scan.tiff", Path(self.state_dir, "preflight.txt").read_text())
        self.assertEqual(list(Path(self.ctx_root()).iterdir()), [])
        self.assertEqual(db.writes, [])

    def test_missing_reports_and_unusable_paths_block_under_every_sign_off(self):
        self.tar = make_tar(
            os.path.join(self.tmp, "incomplete.tar.gz"),
            {"document/empty.pdf": "", "eform/images/logo.png": "image"})
        db = FakeDb(documents=[["1", "empty.pdf"], ["2", "../outside.pdf"]],
                    hrm=[["3", "/legacy/hrm/report.hl7"]],
                    eforms=[["4", "Source Form", '<img src="${oscar_image_path}/logo.png">'
                                                '<img src="${oscar_image_path}missing.png">'
                                                '<img src="${oscar_image_path}../escape.png">']])
        report = self.assess(db, [o19docs.MISSING_DOCUMENTS_ACCEPT,
                                  o19docs.MISSING_EFORM_ASSETS_ACCEPT])
        self.assertEqual(report["exit_code"], 2)
        hard = [f for f in report["findings"] if f["id"] == "source-document-problems"]
        # the empty file, the unsafe path, the HRM report and the escaping
        # reference: the signed-off missing.png is not counted among them
        self.assertTrue(hard[0]["title"].startswith("4 source document or asset problem(s)"),
                        hard[0]["title"])
        details = Path(self.state_dir, o19docs.DOCUMENT_PREFLIGHT_DETAILS).read_text()
        for name in ("empty.pdf", "outside.pdf", "report.hl7", "missing.png", "escape.png"):
            self.assertIn(name, details)
        self.assertNotIn("logo.png", details)

    def test_a_missing_eform_asset_needs_its_own_sign_off(self):
        db = FakeDb(documents=[["1", "a.pdf"]],
                    eforms=[["30", "FAKE Screening",
                             '<img src="${oscar_image_path}logo.png">'
                             '<script src="${oscar_image_path}fake-calc.js"></script>']])
        flag = o19docs.MISSING_EFORM_ASSETS_ACCEPT
        report = self.assess(db)
        self.assertEqual((report["exit_code"], report["required_accepts"]), (1, [flag]))
        # the sign-off for chart attachments is a different decision
        report = self.assess(db, accepted=[o19docs.MISSING_DOCUMENTS_ACCEPT])
        self.assertEqual((report["exit_code"], report["required_accepts"]), (1, [flag]))
        report = self.assess(db, accepted=[flag])
        self.assertEqual((report["exit_code"], report["acknowledged"]), (0, [flag]))

        details = Path(self.state_dir, o19docs.DOCUMENT_PREFLIGHT_DETAILS).read_text()
        self.assertIn("eForm FAKE Screening (fid 30): 'fake-calc.js' is missing", details)
        self.assertNotIn("logo.png", details)
        shareable = Path(self.state_dir, "preflight.txt").read_text()
        self.assertIn("1 eForm asset reference(s) absent from the OSCAR 19 backup", shareable)
        self.assertIn("cleared by: --accept " + flag, shareable)
        self.assertNotIn("fake-calc.js", shareable)
        self.assertNotIn("FAKE Screening", shareable)
        self.assertEqual(list(Path(self.ctx_root()).iterdir()), [])
        self.assertEqual(db.writes, [])

    def test_preflight_respects_chart_and_hrm_filename_ownership(self):
        self.tar = make_tar(os.path.join(self.tmp, "collisions.tar.gz"), {
            "document/shared.pdf": "private scan",
            "hrm/nested/claimed.hl7": "private report",
            "hrm/nested/o19-source-unavailable-4.pdf": "another report",
        })
        db = FakeDb(documents=[["1", "shared.pdf"], ["2", "claimed.hl7"], ["4", "absent.pdf"]],
                    hrm=[["3", "/legacy/shared.pdf"]])
        report = self.assess(db, [o19docs.MISSING_DOCUMENTS_ACCEPT])
        self.assertEqual(report["exit_code"], 2)
        details = Path(self.state_dir, o19docs.DOCUMENT_PREFLIGHT_DETAILS).read_text()
        self.assertIn("shared.pdf", details)
        self.assertIn("claimed.hl7", details)
        self.assertIn("already uses the placeholder's filename", details)
        self.assertNotIn("shared.pdf", Path(self.state_dir, "preflight.txt").read_text())
        self.assertEqual(db.writes, [])

    def test_preflight_accepts_an_unclaimed_report_in_either_supported_location(self):
        self.tar = make_tar(os.path.join(self.tmp, "unclaimed.tar.gz"), {
            "document/archived.hl7": "report one", "hrm/download/second.hl7": "report two"})
        db = FakeDb(hrm=[["1", "/legacy/archived.hl7"], ["2", "C:\\legacy\\second.hl7"]])
        with patch.object(o19docs.tarfile, "open", wraps=tarfile.open) as opened:
            self.assertEqual(self.assess(db)["exit_code"], 0)
        self.assertEqual([c.args[1] for c in opened.call_args_list if c.args[0] == self.tar], ["r:gz"])

    def test_preflight_reports_distinct_paths_which_would_become_one_filename(self):
        self.tar = make_tar(os.path.join(self.tmp, "repeated.tar.gz"),
                            {"hrm/first/report.hl7": "first", "hrm/second/report.hl7": "second"})
        db = FakeDb(hrm=[["1", "/first/report.hl7"], ["2", "/second/report.hl7"]], twins=[["report.hl7", "2"]])
        report = self.assess(db)
        self.assertEqual(report["exit_code"], 2)
        self.assertIn("2 distinct source paths", Path(self.state_dir, o19docs.DOCUMENT_PREFLIGHT_DETAILS).read_text())

    def test_preflight_compares_only_colliding_payloads_once_in_compressed_and_plain_archives(self):
        reports = {"hrm/day1/repeat.hl7": "ABCD", "hrm/day2/repeat.hl7": "ABCD",
                   "hrm/download/shared.hl7": "DATA", "document/shared.hl7": "DATE",
                   "hrm/unique.hl7": "ignored", "document/private.pdf": "ignored too"}
        compressed = make_tar(os.path.join(self.tmp, "repeat.tar.gz"), reports)
        plain = os.path.join(self.tmp, "repeat.tar")
        with gzip.open(compressed, "rb") as src, open(plain, "wb") as out:
            shutil.copyfileobj(src, out)
        multi = os.path.join(self.tmp, "repeat-multi.tar.gz")
        tar_bytes = Path(plain).read_bytes()
        Path(multi).write_bytes(gzip.compress(tar_bytes[:2048]) + gzip.compress(tar_bytes[2048:]))
        for archive in (compressed, plain, multi):
            with self.subTest(archive=archive):
                self.tar = archive
                with patch.object(o19docs.hashlib, "file_digest", wraps=o19docs.hashlib.file_digest) as digest:
                    self.assertEqual(self.assess(FakeDb())["exit_code"], 2)
                self.assertEqual(digest.call_count, 4)
                details = Path(self.state_dir, o19docs.DOCUMENT_PREFLIGHT_DETAILS).read_text()
                self.assertIn("shared.hl7", details)
                self.assertNotIn("repeat.hl7", details)
                self.assertNotIn("DATA", details)
        reports["document/shared.hl7"] = "DATA"
        self.tar = make_tar(compressed, reports)
        self.assertEqual(self.assess(FakeDb())["exit_code"], 0)


def add_loose_files(path, files):
    """Rewrite a `make_tar` archive with plain files added at its top
    level, beside the context directory (`tar -C … -czf … oscar 'file
    list.txt'`)."""
    with tarfile.open(path, "r:gz") as source:
        members = [(m, source.extractfile(m).read() if m.isfile() else None)
                   for m in source.getmembers()]
    with tarfile.open(path, "w:gz") as out:
        for member, body in members:
            out.addfile(member, io.BytesIO(body) if body is not None else None)
        for name, body in files.items():
            info = tarfile.TarInfo(name)
            data = body.encode("utf-8")
            info.size = len(data)
            out.addfile(info, io.BytesIO(data))
    return path


class TestLooseFilesBesideTheContext(DocsDriverBase):
    """P5 under --accept loose-document-files: named privately, warned
    about, never restored."""

    FLAG = o19docs.LOOSE_ARCHIVE_FILES_ACCEPT
    LOOSE = {"file list.txt": "FAKE listing", "./FAKE-SMITH-notes.txt": "x"}

    def setUp(self):
        super().setUp()
        add_loose_files(self.tar, self.LOOSE)

    def run_with(self, accepted, state=None):
        db = FakeDb(documents=[["1", "a.pdf"], ["2", "b.pdf"]])
        ctx = self.make_ctx(db, accepted=set(accepted),
                            **({"state": state} if state is not None else {}))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                o19docs.run_docs(ctx)
            except SystemExit:
                return ctx, err.getvalue(), False
        return ctx, err.getvalue(), True

    def test_without_the_sign_off_nothing_is_restored_and_the_flag_is_named(self):
        ctx, refused, done = self.run_with([])
        self.assertFalse(done)
        self.assertIn("--accept " + self.FLAG, refused)
        self.assertNotIn("SMITH", refused)
        self.assertIn("FAKE-SMITH-notes.txt", self.details())
        self.assertEqual(os.listdir(self.ctx_root()), [])
        self.assertNotIn("documents", ctx["state"]["phases"])

    def test_with_the_sign_off_the_tree_is_restored_without_them(self):
        ctx, warned, done = self.run_with([self.FLAG])
        self.assertTrue(done, warned)
        for rel in self.FILES:
            self.assertTrue(os.path.exists(os.path.join(self.ctx_root(), rel)))
        for name in ("file list.txt", "FAKE-SMITH-notes.txt"):
            self.assertFalse(os.path.lexists(os.path.join(self.ctx_root(), name)))
            self.assertFalse(os.path.lexists(os.path.join(self.docs_root, name)))
        self.assertFalse(os.path.lexists(os.path.join(self.docs_root, ".o19-incoming")))
        phase = ctx["state"]["phases"]["documents"]
        self.assertEqual((phase["status"], phase["loose_archive_files"]), ("done", 2))
        self.assertIn("2 file(s) at the top level of the documents tar", warned)
        self.assertNotIn("SMITH", warned)

    def test_the_report_counts_and_only_the_private_file_names(self):
        self.run_with([self.FLAG])
        self.assertIn("2 file(s) at the top level of the documents tar, outside the "
                      "context directory, left out under --accept " + self.FLAG, self.report())
        self.assertNotIn("SMITH", self.report())
        self.assertIn("file list.txt", self.details())
        self.assertIn("FAKE-SMITH-notes.txt", self.details())

    def test_a_refused_run_resumes_with_the_sign_off(self):
        ctx, _refused, done = self.run_with([])
        self.assertFalse(done)
        _ctx, _warned, done = self.run_with([self.FLAG], state=ctx["state"])
        self.assertTrue(done)

    def test_a_cached_assessment_inventory_does_not_skip_the_sign_off(self):
        # the assessment reads the archive with loose files tolerated and
        # leaves its inventory in the context for P5 to reuse
        db = FakeDb(documents=[["1", "a.pdf"], ["2", "b.pdf"]])
        ctx = self.make_ctx(db, document_archive=o19docs.read_documents_archive(
            self.tar, allow_loose=True))
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            o19docs.run_docs(ctx)
        self.assertEqual(os.listdir(self.ctx_root()), [])

    def test_the_final_report_carries_an_advisory(self):
        ctx, _warned, done = self.run_with([self.FLAG])
        self.assertTrue(done)
        arrived, _unchecked, findings = o19import.phase_report_rows(ctx["state"], None)
        self.assertTrue([row for row in arrived if row.startswith("documents (P5)")])
        self.assertIn("2 file(s) at the top level of the documents archive left out",
                      [finding["title"] for finding in findings])
        self.assertNotIn("SMITH", str(findings))


class TestLooseFilesAssessment(TestDocumentAssessment):
    """The dry run names the sign-off for loose top-level files and still
    assesses the rest of the archive."""

    def test_dry_run_requires_the_sign_off_and_names_the_files_privately(self):
        add_loose_files(self.tar, {"FAKE-SMITH list.txt": "x"})
        flag = o19docs.LOOSE_ARCHIVE_FILES_ACCEPT
        db = FakeDb(documents=[["1", "a.pdf"], ["2", "b.pdf"]])
        report = self.assess(db)
        self.assertEqual((report["exit_code"], report["required_accepts"]), (1, [flag]))
        report = self.assess(db, accepted=[flag])
        self.assertEqual((report["exit_code"], report["acknowledged"]), (0, [flag]))
        details = Path(self.state_dir, o19docs.DOCUMENT_PREFLIGHT_DETAILS).read_text()
        self.assertIn("FAKE-SMITH list.txt", details)
        self.assertNotIn("SMITH", Path(self.state_dir, "preflight.txt").read_text())

    def test_other_document_findings_are_still_reported(self):
        add_loose_files(self.tar, {"stray.txt": "x"})
        db = FakeDb(documents=[["1", "a.pdf"], ["9", "gone.pdf"]])
        report = self.assess(db)
        self.assertEqual(sorted(report["required_accepts"]),
                         sorted([o19docs.LOOSE_ARCHIVE_FILES_ACCEPT,
                                 o19docs.MISSING_DOCUMENTS_ACCEPT]))


class TestEformAssetsAbsentFromTheBackup(DocsDriverBase):
    """P5 under --accept missing-eform-assets: carried, counted, no file."""

    FLAG = o19docs.MISSING_EFORM_ASSETS_ACCEPT
    EFORMS = [["30", "FAKE Screening",
               '<img src="${oscar_image_path}logo.png">'
               '<script src="${oscar_image_path}fake-calc.js"></script>']]

    def run_with(self, accepted, state=None):
        db = FakeDb(documents=[["1", "a.pdf"], ["2", "b.pdf"]], eforms=self.EFORMS)
        ctx = self.make_ctx(db, accepted=set(accepted),
                            **({"state": state} if state is not None else {}))
        with patch.object(o19docs.o19etl, "schema_tables",
                          return_value={"document", "eform"}), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                o19docs.run_docs(ctx)
            except SystemExit:
                return ctx, err.getvalue(), False
        return ctx, err.getvalue(), True

    def test_the_forms_are_carried_and_the_checkpoint_records_what_was_signed_off(self):
        ctx, warned, done = self.run_with([self.FLAG])
        self.assertTrue(done, warned)
        phase = ctx["state"]["phases"]["documents"]
        self.assertEqual(phase["status"], "done")
        self.assertEqual(phase["missing_eform_assets"], 1)
        self.assertEqual(phase["missing_eform_assets_sha256"], o19docs.asset_gaps_digest(
            [("30", "FAKE Screening", "fake-calc.js")]))
        self.assertEqual((phase["placeholders"], phase["placeholders_sha256"]), (0, None))
        self.assertIn("1 eForm asset reference(s) absent", warned)

    def test_no_stand_in_file_is_created(self):
        self.run_with([self.FLAG])
        self.assertEqual(sorted(os.listdir(os.path.join(self.ctx_root(), "eform", "images"))),
                         ["logo.png"])

    def test_the_report_counts_and_only_the_private_file_names(self):
        self.run_with([self.FLAG])
        self.assertIn("1 eForm asset reference(s) absent from the OSCAR 19 backup, carried "
                      "without a file under --accept " + self.FLAG, self.report())
        self.assertNotIn("fake-calc.js", self.report())
        self.assertNotIn("FAKE Screening", self.report())
        self.assertIn("eForm 'FAKE Screening' (fid 30): fake-calc.js", self.details())

    def test_without_the_sign_off_the_phase_refuses_and_names_the_flag(self):
        ctx, refused, done = self.run_with([])
        self.assertFalse(done)
        self.assertNotEqual(ctx["state"]["phases"]["documents"].get("status"), "done")
        self.assertIn("references missing image asset: fake-calc.js", self.details())
        self.assertIn("--resume --accept " + self.FLAG, refused)
        self.assertNotIn("fake-calc.js", refused)

    def test_the_document_sign_off_does_not_carry_an_eform_asset(self):
        _ctx, _refused, done = self.run_with([o19docs.MISSING_DOCUMENTS_ACCEPT])
        self.assertFalse(done)

    def test_a_refused_run_resumes_with_the_sign_off(self):
        ctx, _refused, done = self.run_with([])
        self.assertFalse(done)
        ctx, _warned, done = self.run_with([self.FLAG], state=ctx["state"])
        self.assertTrue(done)
        self.assertEqual(ctx["state"]["phases"]["documents"]["missing_eform_assets"], 1)

    def test_a_run_with_nothing_missing_records_no_gap(self):
        self.EFORMS = [["30", "FAKE Screening", '<img src="${oscar_image_path}logo.png">']]
        ctx, _warned, done = self.run_with([self.FLAG])
        self.assertTrue(done)
        phase = ctx["state"]["phases"]["documents"]
        self.assertEqual((phase["missing_eform_assets"], phase["missing_eform_assets_sha256"]),
                         (0, None))
        self.assertNotIn(self.FLAG, self.report())


class TestTheResume(DocsDriverBase):
    """What a second pass over the same tar repeats, and what it skips."""

    def test_the_same_tar_is_not_re_extracted(self):
        _db, ctx = self.run_docs()
        marker = os.path.join(self.ctx_root(), "document", "operator.txt")
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write("added by the operator between passes")
        db = FakeDb(documents=[["1", "a.pdf"], ["2", "b.pdf"]])
        o19docs.run_docs(self.make_ctx(db, state=ctx["state"]))
        self.assertTrue(os.path.exists(marker),
                        "the resume re-extracted over the restored tree")

    def test_reconciliation_re_runs_on_every_pass(self):
        # an operator who fixed the tree by hand between passes must get
        # a fresh verdict, not the recorded one
        _db, ctx = self.run_docs()
        os.remove(os.path.join(self.state_dir, "report.txt"))
        db = FakeDb(documents=[["1", "a.pdf"], ["2", "b.pdf"]])
        o19docs.run_docs(self.make_ctx(db, state=ctx["state"]))
        self.assertIn("document row(s) reconciled", self.report())

    def test_the_details_file_is_truncated_per_pass(self):
        # every step re-itemises what it finds; appending across passes
        # would stack undelimited blocks in the file the refusals cite.
        # The two passes share one state so the second is a real resume:
        # given a FRESH state the merge collision scan refuses instead,
        # which is correct but is not what this test is about.
        db = FakeDb(documents=[["9", "gone.pdf"]])
        state = {"phases": {}}
        for _ in range(2):
            with self.assertRaises(SystemExit):
                o19docs.run_docs(self.make_ctx(db, state=state))
        self.assertTrue(state["phases"]["documents"].get("restored"),
                        "the second pass was not a resume")
        self.assertEqual(
            self.details().count("missing file for document 9: gone.pdf"),
            1, self.details())


class TestOrphansAndReporting(DocsDriverBase):
    """Files on disk that no row references are reported, not refused."""

    def test_an_orphan_file_is_counted_in_the_report(self):
        db = FakeDb(documents=[["1", "a.pdf"]])
        self.run_docs(db=db)
        self.assertIn("orphan file(s) on disk", self.report())

    def test_orphan_names_stay_out_of_the_shareable_report(self):
        db = FakeDb(documents=[["1", "a.pdf"]])
        self.run_docs(db=db)
        self.assertNotIn("b.pdf", self.report())
        self.assertIn("b.pdf", self.details())


if __name__ == "__main__":
    unittest.main()

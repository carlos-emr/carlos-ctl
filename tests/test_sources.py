# SPDX-License-Identifier: AGPL-3.0-only
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
import contextlib
from unittest import mock

from carlos_ctl import o19_preflight, o19bundle, o19debug, o19docs, o19import, o19sources

from .test_preflight import FakeDb, base_tables, clean_props


class TestCompleteBackupSet(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.work = str(self.root / "prepared")

    def dump(self, filename, table="a", value="plain ; text", engine="InnoDB"):
        path = self.root / filename
        content = ("SET NAMES utf8mb4;\n-- Table metadata\n"
                   "DROP TABLE IF EXISTS `{0}`;\n"
                   "CREATE TABLE `{0}` (id INT PRIMARY KEY, note TEXT) ENGINE={1} DEFAULT CHARSET=utf8 COLLATE=utf8_general_ci;\n"
                   "LOCK TABLES `{0}` WRITE;\nINSERT INTO `{0}` VALUES (1,'{2}');\nUNLOCK TABLES;\n"
                   "-- Dump completed on synthetic fixture\n").format(table, engine, value).encode()
        if filename.endswith(".gz"):
            with gzip.open(path, "wb") as output:
                output.write(content)
        else:
            path.write_bytes(content)
        return str(path)

    def test_precision_supplement_is_bound_to_the_table_inventory(self):
        name = Path(self.dump("medication.sql", table="drugs"))
        original = name.read_bytes()
        statement = b"UPDATE `drugs` SET `takemin`=0.3333333432674408, `takemax`=NULL, `lastUpdateDate`=`lastUpdateDate` WHERE `drugid`=1;\n"
        name.write_bytes(original.replace(b"-- Dump completed", statement + b"-- Dump completed"))
        measured = o19sources.inventory(str(name))
        name.write_bytes(original)
        self.assertNotEqual(measured["drugs"], o19sources.inventory(str(name))["drugs"])
        for edit in (statement.replace(b"`takemin`=", b"`quantity`="),
                     statement.replace(b"`drugid`=1", b"`provider_no`=1"),
                     statement.replace(b" WHERE `drugid`=1", b"")):
            name.write_bytes(original.replace(b"-- Dump completed", edit + b"-- Dump completed"))
            with self.assertRaisesRegex(ValueError, "unsupported UPDATE"):
                o19sources.inventory(str(name))

    def test_verified_snapshot_reuse_does_not_allocate_a_second_copy(self):
        source = Path(self.dump("source.sql"))
        destination = self.root / "private.sql"
        expected = hashlib.sha256(source.read_bytes()).hexdigest()
        self.assertEqual(o19sources.snapshot_file(str(source), str(destination), expected),
                         expected)
        inode = destination.stat().st_ino
        self.assertEqual(o19sources.snapshot_file(str(source), str(destination), expected),
                         expected)
        self.assertEqual(destination.stat().st_ino, inode)
        source.write_bytes(source.read_bytes() + b"changed")
        with self.assertRaisesRegex(ValueError, "input changed"):
            o19sources.snapshot_file(str(source), str(destination), expected)
        self.assertEqual(hashlib.sha256(destination.read_bytes()).hexdigest(), expected)

    def test_unchanged_symlinked_source_can_reuse_a_real_private_snapshot(self):
        source = Path(self.dump("source.sql"))
        link = self.root / "selected.sql"
        link.symlink_to(source)
        destination = self.root / "private.sql"
        expected = hashlib.sha256(source.read_bytes()).hexdigest()

        self.assertEqual(o19sources.snapshot_file(str(link), str(destination), expected),
                         expected)
        inode = destination.stat().st_ino
        self.assertEqual(o19sources.snapshot_file(str(link), str(destination), expected),
                         expected)
        self.assertEqual(destination.stat().st_ino, inode)
        self.assertFalse(destination.is_symlink())

        source.write_bytes(source.read_bytes() + b"changed")
        with self.assertRaisesRegex(ValueError, "input changed"):
            o19sources.snapshot_file(str(link), str(destination), expected)

    def test_complementary_main_and_myisam_parts(self):
        paths = [self.dump("OscarBackup.sql"), self.dump("MyISAMBackup.sql.gz", "b", engine="MyISAM")]
        result = o19sources.prepare_dump_set(paths, self.work)
        sql = Path(result["dump"]).read_bytes()
        self.assertEqual(sql.count(b"CREATE TABLE `a`"), 1)
        self.assertEqual(sql.count(b"CREATE TABLE `b`"), 1)
        self.assertIn(b"plain ; text", sql)
        self.assertEqual(result["duplicates"], [])
        self.assertEqual(len(result["parts"]), 2)

    def test_duplicate_full_dump_is_not_restored_twice(self):
        result = o19sources.prepare_dump_set([self.dump("main.sql"), self.dump("myisam.sql.gz")], self.work)
        sql = Path(result["dump"]).read_bytes()
        self.assertEqual(sql.count(b"INSERT INTO `a`"), 1)
        self.assertEqual(result["duplicates"], [{"table": "a", "part": 1, "owner": 0}])

    def test_differing_overlap_is_refused_before_output(self):
        with self.assertRaisesRegex(ValueError, "overlapping table"):
            o19sources.prepare_dump_set([self.dump("main.sql"), self.dump("old.sql", value="other")], self.work)
        self.assertFalse((Path(self.work) / "combined.sql").exists())

    def test_same_bytes_with_different_encoding_declarations_are_not_duplicates(self):
        first, second = self.dump("first.sql"), self.dump("second.sql")
        Path(second).write_bytes(Path(second).read_bytes().replace(b"NAMES utf8mb4", b"NAMES latin1"))
        with self.assertRaisesRegex(ValueError, "overlapping table"):
            o19sources.prepare_dump_set([first, second], self.work)

    def test_incomplete_part_is_refused(self):
        first, second = self.dump("main.sql"), self.dump("myisam.sql", "b")
        Path(second).write_bytes(Path(second).read_bytes().split(b"-- Dump completed")[0])
        with self.assertRaisesRegex(ValueError, "completion trailer"):
            o19sources.prepare_dump_set([first, second], self.work)

    def test_compressed_sql_capacity_is_checked_before_any_expanded_write(self):
        paths = [self.dump("main.sql.gz", value="A" * (2 << 20)),
                 self.dump("myisam.sql.gz", "b", value="B" * (2 << 20))]
        self.assertTrue(all(Path(path).stat().st_size < 65536 for path in paths))
        with mock.patch.object(o19sources.shutil, "disk_usage", return_value=mock.Mock(free=65536)), \
                mock.patch.object(o19sources, "inventory") as inventory:
            with self.assertRaisesRegex(ValueError, "expanded SQL dump set"):
                o19sources.prepare_dump_set(paths, self.work)
        inventory.assert_not_called()
        self.assertFalse((Path(self.work) / "combined.sql").exists())
        self.assertFalse((Path(self.work) / "combined.sql.incoming").exists())

    def test_preparation_budgets_disk_spool_in_addition_to_combined_sql(self):
        paths = [self.dump("main.sql.gz", value="A" * (2 << 20)),
                 self.dump("myisam.sql.gz", "b", value="B" * (2 << 20))]
        # The combined SQL fits in 5 MiB, but its 2 MiB INSERT spool does not.
        with mock.patch.object(o19sources.shutil, "disk_usage", return_value=mock.Mock(free=5 << 20)), \
                mock.patch.object(o19sources, "inventory") as inventory:
            with self.assertRaisesRegex(ValueError, "temporary statement spool"):
                o19sources.prepare_dump_set(paths, self.work)
        inventory.assert_not_called()

    def test_preparation_does_not_charge_snapshots_twice(self):
        paths = [self.dump("main.sql", value="A" * (2 << 20)),
                 self.dump("myisam.sql", "b", value="B" * (2 << 20))]
        capacity = 11 << 20

        def remaining_capacity(path):
            consumed = sum(part.stat().st_size for part in Path(path).glob("part-*.sql"))
            return mock.Mock(free=capacity - consumed)

        with mock.patch.object(o19sources.shutil, "disk_usage", side_effect=remaining_capacity):
            result = o19sources.prepare_dump_set(paths, self.work)
        # Snapshots consume 4 MiB and current free space is about 7 MiB;
        # 4 MiB combined SQL plus one 2 MiB spool still fit safely.
        self.assertGreater(Path(result["dump"]).stat().st_size, 4 << 20)
        self.assertEqual(len(result["parts"]), 2)
        self.assertEqual(Path(result["dump"]).read_bytes().count(b"INSERT INTO"), 2)

    def test_quoted_sql_and_multiline_values_remain_bytes(self):
        path = self.root / "statements.sql"
        original = b"/* comment ; */ CREATE TABLE a(x TEXT); INSERT INTO a VALUES ('a;\nCREATE TABLE fake(x int);');\n-- end\n"
        path.write_bytes(original)
        with path.open("rb") as source:
            pieces = [statement.read() for statement in o19sources.statements(source)]
        self.assertEqual(b"".join(pieces), original)
        self.assertEqual(len(pieces), 3)

    def test_dump_set_controls_cannot_disable_restore_uniqueness(self):
        source = b"/*!40014 SET @OLD_UNIQUE_CHECKS=@@UNIQUE_CHECKS, UNIQUE_CHECKS=0 */;\nINSERT INTO a VALUES ('UNIQUE_CHECKS=0');\n"
        restored = b"".join(o19sources.restore_chunks(io.BytesIO(source)))
        self.assertIn(b"*/;\nSET SESSION UNIQUE_CHECKS=1, SQL_NOTES=1, note_verbosity='all';", restored)
        self.assertIn(b"INSERT INTO a VALUES ('UNIQUE_CHECKS=0');", restored)

    def test_system_sql_mode_assignments_cannot_change_dump_quoting(self):
        for target in (b"sql_mode", b"@@sql_mode", b"@@SESSION.sql_mode", b"SESSION sql_mode",
                       b"@@`sql_mode`", b"@@SESSION.`sql_mode`"):
            for mode in (b"NO_BACKSLASH_ESCAPES", b"ANSI_QUOTES", b"ANSI", b"DB2", b"MAXDB",
                         b"MSSQL", b"ORACLE", b"POSTGRESQL", b"ansi", b"oracle"):
                for quote in (b"'", b""):
                    with self.subTest(target=target, mode=mode, quote=quote):
                        source = b"SET " + target + b"=" + quote + mode + quote + b"; SELECT 'ordinary text';"
                        with self.assertRaisesRegex(ValueError, "dump changes SQL quoting modes"):
                            b"".join(o19sources.restore_chunks(io.BytesIO(source)))
        # MariaDB decodes the otherwise unrecognized \S escape as S, so
        # the guard must inspect the decoded literal rather than its bytes.
        source = b"SET sql_mode='AN\\SI'; SELECT 'ordinary text';"
        with self.assertRaisesRegex(ValueError, "dump changes SQL quoting modes"):
            b"".join(o19sources.restore_chunks(io.BytesIO(source)))
        # Saving a value in a user variable does not change session quoting.
        for target in (b"@sql_mode", b"@session.sql_mode", b"@clinic.session.sql_mode", b"@`sql_mode`"):
            with self.subTest(user_variable=target):
                source = b"SET " + target + b"='ANSI_QUOTES'; SET @@sql_mode='NO_AUTO_VALUE_ON_ZERO';"
                self.assertIn(source.split(b";")[0] + b";",
                              b"".join(o19sources.restore_chunks(io.BytesIO(source))))

    def test_dump_set_controls_cannot_suppress_note_diagnostics(self):
        source = b"/*!40111 SET @OLD_SQL_NOTES=@@SQL_NOTES, SQL_NOTES=0 */;\nINSERT INTO a VALUES ('SQL_NOTES=0');\n"
        restored = b"".join(o19sources.restore_chunks(io.BytesIO(source)))
        self.assertIn(b"SQL_NOTES=0 */;\nSET SESSION UNIQUE_CHECKS=1, SQL_NOTES=1, note_verbosity='all';", restored)
        self.assertIn(b"INSERT INTO a VALUES ('SQL_NOTES=0');", restored)

    def test_every_set_reasserts_zero_key_protection_without_editing_dump_values(self):
        statements = (b"SET SQL_MODE='';\n",
                      b"INSERT INTO a VALUES (0,'SQL_MODE=empty');\n",
                      b"SET SQL_MODE='STRICT_TRANS_TABLES';\n")
        restored = b"".join(o19sources.restore_chunks(io.BytesIO(b"".join(statements))))
        control = (b"SET SESSION sql_mode=CONCAT_WS(',', NULLIF(@@SESSION.sql_mode,''), "
                   b"'NO_AUTO_VALUE_ON_ZERO');\n")
        self.assertEqual(restored.count(control), 2)
        for statement in statements:
            self.assertIn(statement, restored)
        self.assertLess(restored.index(control), restored.index(statements[1]))
        self.assertTrue(restored.rstrip().endswith(control.rstrip()))

    def test_standard_dump_mode_capture_and_footer_remain_supported(self):
        for capture in (b"@@SQL_MODE", b"@@SESSION.sql_mode", b"@@SESSION.`sql_mode`"):
            with self.subTest(capture=capture):
                source = (b"/*!40101 SET @OLD_SQL_MODE=" + capture
                          + b", SQL_MODE='NO_AUTO_VALUE_ON_ZERO' */;\n"
                          b"/*!40101 SET SQL_MODE=@OLD_SQL_MODE */;\n-- Dump completed\n")
                restored = b"".join(o19sources.restore_chunks(io.BytesIO(source)))
                self.assertIn(source.split(b"\n")[0], restored)
                self.assertIn(b"SET SQL_MODE=@OLD_SQL_MODE", restored)
                path = self.root / "mode-footer.sql"
                path.write_bytes(source)
                self.assertEqual(o19sources.inventory(str(path)), {})

    def test_dynamic_mode_values_and_unchecked_saved_modes_are_refused(self):
        sources = [b"SET SQL_MODE=" + expression + b";" for expression in (
            b"CONCAT('AN','SI')", b"CONCAT('', 'ORACLE')", b"@saved", b"@OLD_SQL_MODE",
            b"4", b"0x4", b"DEFAULT", b"@@GLOBAL.sql_mode")]
        sources.extend(b"SET @OLD_SQL_MODE=@@SQL_MODE; SET @" + name + operator + expression
                       + b"; SET SQL_MODE=@OLD_SQL_MODE;"
                       for name in (b"OLD_SQL_MODE", b"'old_sql_mode'", b'"Old_Sql_Mode"', b"`OLD_SQL_MODE`")
                       for operator in (b"=", b":=")
                       for expression in (b"'ANSI'", b"CONCAT('AN','SI')", b"@@GLOBAL.SQL_MODE"))
        for source in sources:
            with self.subTest(source=source):
                with self.assertRaisesRegex(ValueError, "SQL_MODE"):
                    b"".join(o19sources.restore_chunks(io.BytesIO(source)))
                path = self.root / "dynamic-mode.sql"
                path.write_bytes(source + b"\n-- Dump completed\n")
                with self.assertRaisesRegex(ValueError, "SQL_MODE"):
                    o19sources.inventory(str(path))

    def test_quoting_mode_assignments_after_large_set_prefix_are_refused(self):
        for padding in (33000, (1 << 20) - 20):
            for mode in (b"NO_BACKSLASH_ESCAPES", b"ANSI_QUOTES"):
                with self.subTest(padding=padding, mode=mode):
                    source = (b"SET @padding='" + b"x" * padding
                              + b"',@@SESSION.sql_mode='" + mode + b"';\n")
                    # Validation must finish before any bytes of this SET are
                    # sent to MariaDB, even when its tokens cross a read boundary.
                    with self.assertRaisesRegex(ValueError, "dump changes SQL quoting modes"):
                        next(o19sources.restore_chunks(io.BytesIO(source)))
                    path = self.root / "long-set.sql"
                    path.write_bytes(source + b"-- Dump completed\n")
                    with self.assertRaisesRegex(ValueError, "dump changes SQL quoting modes"):
                        o19sources.inventory(str(path))

    def test_large_safe_set_is_restored_without_changing_its_bytes(self):
        source = (b"SET @padding='" + b"x" * (1 << 20)
                  + b"',@@SESSION.sql_mode='NO_AUTO_VALUE_ON_ZERO';")
        restored = b"".join(o19sources.restore_chunks(io.BytesIO(source)))
        self.assertEqual(restored, source +
                         b"\nSET SESSION UNIQUE_CHECKS=1, SQL_NOTES=1, note_verbosity='all';\n"
                         b"SET SESSION sql_mode=CONCAT_WS(',', NULLIF(@@SESSION.sql_mode,''), "
                         b"'NO_AUTO_VALUE_ON_ZERO');\n")

    def test_oversized_system_mode_literal_cannot_hide_quoting_changes(self):
        for mode in (b"NO_BACKSLASH_ESCAPES", b"ANSI_QUOTES"):
            with self.subTest(mode=mode):
                source = b"SET @@sql_mode='" + b"NO_AUTO_VALUE_ON_ZERO," * 60 + mode + b"';"
                with self.assertRaisesRegex(ValueError, "SQL_MODE literal exceeds"):
                    next(o19sources.restore_chunks(io.BytesIO(source)))
                path = self.root / "long-mode.sql"
                path.write_bytes(source + b"\n-- Dump completed\n")
                with self.assertRaisesRegex(ValueError, "SQL_MODE literal exceeds"):
                    o19sources.inventory(str(path))

    def test_set_metadata_has_a_finite_token_budget(self):
        source = b"SET " + b",".join([b"@x=1"] * o19sources.SET_TOKEN_LIMIT) + b";"
        with self.assertRaisesRegex(ValueError, "too many metadata tokens"):
            next(o19sources.restore_chunks(io.BytesIO(source)))

    def test_late_set_assignment_is_part_of_table_fingerprint(self):
        paths = [self.dump("first.sql"), self.dump("second.sql")]
        for path, zone in zip(paths, (b"+00:00", b"-05:00")):
            original = Path(path).read_bytes()
            Path(path).write_bytes(b"SET @padding='" + b"x" * 33000
                                   + b"',TIME_ZONE='" + zone + b"';\n" + original)
        with self.assertRaisesRegex(ValueError, "overlapping table"):
            o19sources.prepare_dump_set(paths, self.work)

    def documents(self, filename, files):
        path = self.root / filename
        with tarfile.open(path, "w:gz") as archive:
            for name, content in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
        return str(path)

    def test_document_increment_overlays_only_its_paths(self):
        full = self.documents("full.tar.gz", {"oscar/document/a.pdf": b"old", "oscar/document/b.pdf": b"retained"})
        newer = self.documents("newer.tar.gz", {"oscar/document/a.pdf": b"new"})
        result = o19sources.prepare_documents([full, newer], self.work)
        with tarfile.open(result["documents"]) as archive:
            self.assertEqual(archive.extractfile("oscar/document/a.pdf").read(), b"new")
            self.assertEqual(archive.extractfile("oscar/document/b.pdf").read(), b"retained")
            self.assertEqual(len(archive.getnames()), 2)

    def test_native_incremental_document_paths_are_relative_to_context(self):
        full = self.documents("full.tar.gz", {"oscar/document/a.pdf": b"old"})
        newer = self.documents("incremental.tar.gz", {"./document/a.pdf": b"new"})
        result = o19sources.prepare_documents([full, newer], self.work)
        with tarfile.open(result["documents"]) as archive:
            self.assertEqual(archive.getnames(), ["oscar/document/a.pdf"])
            self.assertEqual(archive.extractfile("oscar/document/a.pdf").read(), b"new")

    def test_incremental_native_directories_share_case_insensitive_recognition(self):
        for index, directory in enumerate(("templates", "TEMPLATES", "measurementmap", "measurementMap")):
            with self.subTest(directory=directory):
                full = self.documents("full-{0}.tar.gz".format(index), {
                    "oscar/{0}/changed.html".format(directory): b"old",
                    "oscar/document/retained.pdf": b"retained"})
                newer = self.documents("incremental-{0}.tar.gz".format(index), {
                    "./{0}/changed.html".format(directory): b"replacement",
                    "./{0}/added.html".format(directory): b"new"})
                result = o19sources.prepare_documents([full, newer],
                    str(self.root / "prepared-{0}".format(index)))
                expected = {"oscar/{0}/changed.html".format(directory): b"replacement",
                            "oscar/{0}/added.html".format(directory): b"new",
                            "oscar/document/retained.pdf": b"retained"}
                with tarfile.open(result["documents"]) as archive:
                    self.assertCountEqual(archive.getnames(), expected)
                    for name, content in expected.items():
                        with archive.extractfile(name) as member:
                            self.assertEqual(member.read(), content)

    def test_loose_top_level_files_in_a_part_are_refused_without_the_sign_off(self):
        full = self.documents("full.tar.gz", {"oscar/document/a.pdf": b"old"})
        newer = self.documents("incremental.tar.gz", {"./document/a.pdf": b"new",
                                                      "./file list.txt": b"listing"})
        with self.assertRaisesRegex(ValueError, "loose-document-files"):
            o19sources.prepare_documents([full, newer], self.work)

    def test_loose_top_level_files_stay_outside_the_context_under_the_sign_off(self):
        full = self.documents("full.tar.gz", {"oscar/document/a.pdf": b"old",
                                              "SHA256SUMS": b"sums"})
        newer = self.documents("incremental.tar.gz", {"./document/a.pdf": b"new",
                                                      "./file list.txt": b"listing"})
        result = o19sources.prepare_documents([full, newer], self.work, allow_loose=True)
        with tarfile.open(result["documents"]) as archive:
            self.assertCountEqual(archive.getnames(),
                                  ["oscar/document/a.pdf", "SHA256SUMS", "file list.txt"])
            self.assertEqual(archive.extractfile("oscar/document/a.pdf").read(), b"new")
        # what P5 then reads: one context, the loose files tolerated and named
        entries, context = o19docs.read_documents_archive(result["documents"], allow_loose=True)
        self.assertEqual(context, "oscar")
        self.assertCountEqual(o19docs.loose_entry_files(entries), ["SHA256SUMS", "file list.txt"])

    def test_a_bare_file_named_like_a_document_directory_keeps_its_old_place(self):
        # an incremental the combiner recognized before loose files were
        # tolerated is combined exactly as before: its bare top-level file
        # named like a document directory goes into the context, whether or
        # not other payload sits beside it
        for index, extra in enumerate(({}, {"./eform/images/logo.png": b"png"})):
            with self.subTest(extra=sorted(extra)):
                full = self.documents("full-{0}.tar.gz".format(index), {"oscar/eform/x.html": b"x"})
                newer = self.documents("incremental-{0}.tar.gz".format(index),
                                       dict({"./templates": b"bare"}, **extra))
                expected = {"oscar/eform/x.html", "oscar/templates"} | {
                    "oscar/" + name[2:] for name in extra}
                for allow in (False, True):
                    result = o19sources.prepare_documents(
                        [full, newer], str(self.root / "p-{0}-{1}".format(index, allow)),
                        allow_loose=allow)
                    with tarfile.open(result["documents"]) as archive:
                        self.assertCountEqual(archive.getnames(), expected)

    def test_the_import_combines_parts_with_loose_files_without_the_sign_off(self):
        # the assessment, not the preparation, asks for the sign-off: a dry
        # run must get far enough to report the files, and a sign-off added
        # on --resume must not change the combined tar
        full = self.documents("full.tar.gz", {"oscar/document/a.pdf": b"old",
                                              "SHA256SUMS": b"sums"})
        newer = self.documents("incremental.tar.gz", {"./document/a.pdf": b"new"})
        state_dir = str(self.root / "state")
        os.makedirs(state_dir)
        properties = self.root / "oscar.properties"
        properties.write_text("x=1\n")
        inputs = o19import._prepare_input_sets(
            {"dump": self.dump("dump.sql"), "documents": None,
             "document_parts": [full, newer], "properties": str(properties),
             "digests": None, "bundle_sha256": None}, state_dir, "bundle")
        entries, context = o19docs.read_documents_archive(inputs["documents"], allow_loose=True)
        self.assertEqual(context, "oscar")
        self.assertEqual(o19docs.loose_entry_files(entries), ["SHA256SUMS"])
        with self.assertRaisesRegex(ValueError, "loose-document-files"):
            o19docs.read_documents_archive(inputs["documents"])

    def test_pax_incremental_document_names_keep_the_full_context(self):
        full = self.documents("full.tar.gz", {"oscar/document/santé.pdf": b"old"})
        newer = self.documents("incremental.tar.gz", {"./document/santé.pdf": b"new"})
        result = o19sources.prepare_documents([full, newer], self.work)
        with tarfile.open(result["documents"]) as archive:
            self.assertEqual(archive.getnames(), ["oscar/document/santé.pdf"])
            self.assertEqual(archive.extractfile("oscar/document/santé.pdf").read(), b"new")

    def test_document_set_capacity_includes_pax_headers_and_padding(self):
        paths = [self.documents("part-{0}.tar.gz".format(part),
                                {"oscar/document/santé-{0}-{1}.pdf".format(part, number): b"x"
                                 for number in range(30)}) for part in range(2)]
        baseline = o19sources.prepare_documents(paths, self.work)
        actual = Path(baseline["documents"]).stat().st_size
        self.assertGreater(actual, 60 * 1025 + 10240)
        refused = str(self.root / "refused")
        with mock.patch.object(o19sources.shutil, "disk_usage", return_value=mock.Mock(free=actual - 1)):
            with self.assertRaisesRegex(ValueError, "complete documents backup set"):
                o19sources.prepare_documents(paths, refused)
        self.assertFalse((Path(refused) / "documents.tar.incoming").exists())
        self.assertFalse((Path(refused) / "documents.tar").exists())
        with mock.patch.object(o19sources.shutil, "disk_usage", return_value=mock.Mock(free=actual)):
            accepted = o19sources.prepare_documents(paths, str(self.root / "accepted"))
        self.assertEqual(Path(accepted["documents"]).stat().st_size, actual)

    def test_native_full_backup_roles_include_documents_and_auxiliary_files(self):
        members = ["oscar/OscarBackup.sql", "oscar/MyISAMBackup.sql.gz", "oscar/drugref.sql",
                   "oscar/oscar.properties", "oscar/oscar.war", "oscar/oscar_backup.sh", "oscar/document/a.pdf"]
        roles = o19bundle.classify_members(members)
        self.assertEqual(roles["dumps"], members[:2])
        self.assertEqual(roles["embedded_documents"], ["oscar/document/a.pdf"])
        self.assertIn("oscar/drugref.sql", roles["extras"])

    def test_saved_document_sql_and_json_are_not_database_inputs(self):
        roles = o19bundle.classify_members(["oscar/OscarBackup.sql", "oscar/oscar.properties",
                                            "oscar/eform/report.sql", "oscar/eform/data.json"])
        self.assertEqual(roles["dumps"], ["oscar/OscarBackup.sql"])
        self.assertIsNone(roles["digests"])
        self.assertIn("oscar/eform/report.sql", roles["embedded_documents"])

    def test_repeated_flags_collect_all_parts(self):
        args = o19import._parser("test", True).parse_args([
            "--dump", "main.sql", "--dump", "myisam.sql", "--documents", "full.tar", "--documents", "increment.tar"])
        self.assertEqual(args.dump_parts, ["main.sql", "myisam.sql"])
        self.assertEqual(args.documents_parts, ["full.tar", "increment.tar"])

    def context(self, dump, state, *flags, assessment=False, accept_no_documents=True):
        properties = self.root / "oscar.properties"
        properties.write_text("billregion=ON\n")
        documents = ["--accept", "no-documents"] if accept_no_documents else []
        args = o19import._parser("test", True).parse_args([
            "--dump", dump, "--properties", str(properties), "--skip-documents",
            "--dev-target", "--mariadb-arg=--no-defaults", *documents, *flags])
        versions = {"carlos-ctl": "1.3.6", "carlos-emr": "2026.08.0-beta9"}
        with mock.patch.object(o19import.HOST, "is_packaged_host", return_value=False), \
                mock.patch.object(o19import, "take_workspace_lock"), \
                mock.patch.object(o19import, "package_version", side_effect=lambda p="carlos-emr": versions[p]):
            return o19import._make_ctx(args, not assessment, str(state))

    def test_preflight_trace_records_both_packages_and_retires_even_before_staging(self):
        state = self.root / "state"
        self.context(self.dump("clinic.sql"), state, "--debug", assessment=True)
        path = state / o19debug.FILENAME
        opened = json.loads(path.read_text())
        self.assertEqual((opened["mode"], opened["carlos_ctl_version"], opened["carlos_emr_version"]),
                         ("preflight", "1.3.6", "2026.08.0-beta9"))
        self.assertFalse((state / "state.json").exists())
        with mock.patch.object(o19import.time, "strftime", return_value="same-second"):
            self.assertIsNone(o19import.archive_state(str(state)))
            self.context(str(self.root / "clinic.sql"), state, "--debug", assessment=True)
            self.assertIsNone(o19import.archive_state(str(state)))
        self.assertFalse(path.exists())
        attempts = [json.loads(p.read_text())["attempt"] for p in state.glob(o19debug.FILENAME + ".completed-*")]
        self.assertEqual(len(set(attempts)), 2)

    def preflighted_dump(self, state, *flags):
        dump = self.dump("clinic.sql")
        ctx = self.context(dump, state, "--accept", "locked-notes", "--accept", "no-pre-backup",
                           *flags)
        o19import.mark_done(str(state), ctx["state"], "preflight", verdict="go",
                            acknowledged=["B4-encrypted-notes"])
        return dump

    def test_replacement_dump_requires_fresh_locked_notes_sign_off_before_etl(self):
        state = self.root / "state"
        self.preflighted_dump(state)
        dump = self.dump("clinic.sql", value="replacement")
        ctx = self.context(dump, state, "--resume", "--restage")
        db = FakeDb(base_tables(), where_counts={("casemgmt_note", "locked = '1'"): 11})
        report = o19_preflight.run_checks(db, properties=clean_props(), accepted=ctx["accepted"])
        self.assertEqual(report["verdict"], "go-with-acknowledgements")
        self.assertEqual(report["required_accepts"], ["locked-notes"])
        self.assertIn("no-pre-backup", ctx["accepted"])
        # A later resume reads the replacement's hash and sign-offs together.
        self.assertNotIn("locked-notes", o19import.load_state(str(state))["accepted"])

    def test_unchanged_resume_keeps_locked_notes_sign_off_even_when_restaging(self):
        state = self.root / "state"
        dump = self.preflighted_dump(state, "--accept", "carry-credentials",
                                     "--accept", "no-content-digests")
        original = o19import.load_state(str(state))["accepted"]
        for flags in (("--resume",), ("--resume", "--restage")):
            with self.subTest(flags=flags):
                ctx = self.context(dump, state, *flags, accept_no_documents=False)
                self.assertIn("locked-notes", ctx["accepted"])
                self.assertEqual(ctx["accepted"], original)

    def test_replacement_dump_can_be_explicitly_accepted_when_restaging(self):
        state = self.root / "state"
        self.preflighted_dump(state)
        dump = self.dump("clinic.sql", value="replacement")
        ctx = self.context(dump, state, "--resume", "--restage", "--accept", "locked-notes")
        self.assertIn("locked-notes", ctx["accepted"])
        self.assertIn("locked-notes", o19import.load_state(str(state))["accepted"])

    def test_accepting_replacement_notes_does_not_accept_credentials_or_transfer(self):
        state = self.root / "state"
        self.preflighted_dump(state, "--accept", "carry-credentials",
                              "--accept", "content-transfer", "--accept", "no-content-digests")
        dump = self.dump("clinic.sql", value="replacement")
        ctx = self.context(dump, state, "--resume", "--restage", "--accept", "locked-notes")
        db = FakeDb(base_tables(ServiceClient=1, ServiceAccessToken=2),
                    where_counts={("casemgmt_note", "locked = '1'"): 11})
        report = o19_preflight.run_checks(db, properties=clean_props(), accepted=ctx["accepted"])
        self.assertEqual(report["required_accepts"], ["carry-credentials"])
        self.assertIn("B4-encrypted-notes", report["acknowledged"])
        mismatch = {"status": "compared", "summary": "mismatch",
                    "failed": [["casemgmt_note", "different values"]]}
        self.assertIn("--accept content-transfer",
                      o19import.content_transfer_refusal(mismatch, ctx["accepted"]))
        self.assertIn("--accept no-content-digests",
                      o19import.content_transfer_refusal({"status": "absent"}, ctx["accepted"]))
        self.assertEqual(o19import.load_state(str(state))["accepted"],
                         ["locked-notes", "no-documents", "no-pre-backup"])

    def test_changing_only_the_digests_expires_only_transfer_sign_offs(self):
        state = self.root / "state"
        digests = self.root / "digests.json"
        digests.write_text("{}")
        dump = self.preflighted_dump(state, "--o19-digests", str(digests),
                                     "--accept", "content-transfer", "--accept", "no-content-digests")
        ctx = self.context(dump, state, "--resume", "--restage", accept_no_documents=False)
        self.assertEqual(ctx["accepted"], ["locked-notes", "no-documents", "no-pre-backup"])

    def test_refused_restage_keeps_original_sign_offs_and_digests(self):
        state = self.root / "state"
        digests = self.root / "digests.json"
        digests.write_text("{}")
        self.preflighted_dump(state, "--o19-digests", str(digests))
        original = o19import.load_state(str(state))
        dump = self.dump("clinic.sql", value="replacement")
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            self.context(dump, state, "--resume", "--restage", accept_no_documents=False)
        self.assertIn("--accept no-documents", err.getvalue())
        self.assertEqual(o19import.load_state(str(state)), original)
        self.assertEqual((state / o19import.DIGESTS_SNAPSHOT).read_bytes(), digests.read_bytes())

    def test_only_accepted_durable_source_sets_retire_older_siblings(self):
        state = self.root / "state"
        dump = self.dump("clinic.sql")
        first = self.context(dump, state)
        original = Path(first["properties"]).parent
        root = original.parent
        stale = root / ("0" * 64)
        stale.mkdir()
        (stale / "source.properties").write_text("obsolete source")
        evidence = root / "operator-evidence"
        evidence.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (root / ("f" * 64)).symlink_to(outside, target_is_directory=True)
        ledger = Path(o19import.state_path(str(state)))
        before = ledger.read_bytes()
        self.dump("clinic.sql", value="new snapshot")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.context(dump, state)
        self.assertEqual(ledger.read_bytes(), before)
        self.assertTrue(original.exists())
        self.assertTrue(stale.exists())
        candidate = next(path for path in root.iterdir()
                         if path.is_dir() and path not in (original, stale, evidence) and not path.is_symlink())

        save = o19import.save_state
        remove = o19import.shutil.rmtree
        events = []

        def durable_save(*args):
            save(*args)
            events.append("saved")

        def retire(path):
            self.assertIn("saved", events)
            self.assertNotEqual(ledger.read_bytes(), before)
            self.assertTrue(candidate.exists())
            events.append("retired")
            remove(path)

        with mock.patch.object(o19import, "save_state", side_effect=durable_save), \
                mock.patch.object(o19import.shutil, "rmtree", side_effect=retire):
            accepted = self.context(dump, state, "--restage")
        self.assertEqual(Path(accepted["properties"]).parent, candidate)
        self.assertFalse(original.exists())
        self.assertFalse(stale.exists())
        self.assertTrue(evidence.exists())
        self.assertTrue((root / ("f" * 64)).is_symlink())
        self.assertTrue(outside.exists())

        # If accepting the next set cannot persist its ledger, no earlier
        # snapshot may disappear, including the currently recorded candidate.
        self.dump("clinic.sql", value="third snapshot")
        with mock.patch.object(o19import, "save_state", side_effect=OSError("disk failure")), \
                mock.patch.object(o19import, "retire_input_snapshots") as cleanup, \
                self.assertRaises(OSError):
            self.context(dump, state, "--restage")
        cleanup.assert_not_called()
        self.assertTrue(candidate.exists())

    def test_assessment_snapshot_retirement_does_not_touch_real_inputs_or_ledger(self):
        state = self.root / "state"
        dump = self.dump("clinic.sql")
        first = self.context(dump, state)
        real_sources = Path(first["properties"]).parent
        ledger = Path(o19import.state_path(str(state)))
        before = ledger.read_bytes()
        old = self.context(dump, state, assessment=True)
        old_sources = Path(old["properties"]).parent
        self.dump("clinic.sql", value="new assessment")
        new = self.context(dump, state, assessment=True)
        self.assertFalse(old_sources.exists())
        self.assertTrue(Path(new["properties"]).parent.exists())
        self.assertTrue(real_sources.exists())
        self.assertEqual(ledger.read_bytes(), before)

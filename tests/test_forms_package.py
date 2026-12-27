# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""A form package is untrusted: what is refused before anything is installed."""

import io
import json
import os
import shutil
import stat
import struct
import tarfile
import tempfile
import unittest
import zipfile
from unittest import mock

from carlos_ctl import formsjson, formspackage
from carlos_ctl.formsjson import FormsError
from tests.carlos_src import carlos_path, requires_carlos_src
from tests.forms_support import FIXTURES, SPECIFICATION, aliases, digest_of, make_package


class PackageTestCase(unittest.TestCase):

    def setUp(self):
        self.temporary = tempfile.mkdtemp(prefix="forms-package-")
        self.addCleanup(shutil.rmtree, self.temporary, True)
        self.schemas = formsjson.Schemas(SPECIFICATION)

    def make(self, *arguments, **options):
        return make_package(self.temporary, *arguments, **options)

    def load(self, directory, expected=None):
        return formspackage.load(directory, self.schemas, expected)

    def refuse(self, directory, text):
        with self.assertRaisesRegex(FormsError, text):
            self.load(directory)


class DirectoryTest(PackageTestCase):

    def test_a_good_package_is_described(self):
        directory = self.make("2minwalk", "1.2.3", operations=["measurement.append@1"],
                              storage={"format": 1, "backend": "mapped", "source": "oldWalk"},
                              registration={"format": 1, "history": {"sources": ["oldWalk", "olderWalk"]}},
                              behaviour={"format": 1, "operations": {
                                  "earlier": {"operation": "form.earlier@1", "input": {"source": "other"}},
                                  "study": {"operation": "form.recorded@1", "input": {"source": "studies"}},
                                  "weight": {"operation": "measurement.latest@1", "input": {"source": "not-a-source"}}}})
        package = self.load(directory)
        self.assertEqual((package.id, package.release, package.digest), ("2minwalk", "1.2.3", digest_of(directory)))
        self.assertEqual(package.sources, ("oldWalk", "olderWalk", "other", "studies"))
        self.assertEqual((package.stores_in, package.backend), ("oldWalk", "mapped"))
        self.assertEqual(package.directory, f"packages/2minwalk/1.2.3-{package.digest[:12]}")

    def test_original_packages_use_the_v1_reader_and_explicit_unknown_readers_are_refused(self):
        self.assertEqual(self.load(self.make()).standard, "carlos-modular 1.0.0 (implicit)")
        for value in (None, {}, {"type": "other", "version": "1.0.0"},
                      {"type": "carlos-modular", "version": "2.0.0"}):
            with self.subTest(standard=value):
                self.refuse(self.make(name="unsupported", manifest={"formStandard": value}), "/formStandard")

    def test_extensions_are_bounded_opaque_strings(self):
        for value in ({"ftp://example.org/terms": "text"}, {"https://example.org/terms": {}},
                      {"https://example.org/terms": "x" * 65537}):
            self.refuse(self.make(name="unsupported", manifest={"extensions": value}), "/extensions")

    def test_the_sources_of_an_alternate_presentation_count(self):
        directory = self.make(extra={"assets/bc/storage.json": b'{"format":1,"backend":"continued","source":"bcHistory"}'})
        self.assertEqual(self.load(directory).sources, ("bcHistory",))

    def test_only_the_form_itself_claims_addresses(self):
        directory = self.make(registration=aliases("/form/b", "/form/a", "/form/b"),
                              extra={"assets/bc/registration.json": formsjson.dump(aliases("/form/c"))})
        self.assertEqual(self.load(directory).addresses, ("/form/a", "/form/b"))

    def test_nothing_in_a_package_can_hide_a_line_of_the_plan(self):
        package = self.load(self.make(title="FAKE\u00a0\u00e9valuation\x1b[2K\r\n  unchanged\u202e"))
        self.assertEqual(package.title, "FAKE\u00a0\u00e9valuation\ufffd[2K\ufffd\ufffd  unchanged\ufffd")
        self.assertEqual(formsjson.printable("\ud800"), "\ufffd")
        for path in ("/form/a\n", "/form/a\x1b[2K", "//evil.example/x?y", "/form/../login", "form/a", "/form/\u00e9"):
            with self.subTest(path):
                self.refuse(self.make(name="address", registration=aliases(path)), "does not match|must not match")
        self.refuse(self.make(name="alias", registration=aliases(names=["FAKE\x1b[2K"])), "cannot be shown")
        self.refuse(self.make(name="source", storage={"format": 1, "backend": "mapped", "source": "a\x1b[2K"}),
                    "does not match")

    def test_a_missing_extra_or_changed_file_is_refused(self):
        directory = self.make()
        path = os.path.join(directory, "assets", "storage.json")
        with open(path, "ab") as fh:
            fh.write(b" ")
        self.refuse(directory, "storage.json does not have the digest")
        os.rename(path, os.path.join(directory, "assets", "spare.json"))
        self.refuse(directory, "missing: assets/storage.json; not listed: assets/spare.json")

    def test_links_devices_and_shared_files_are_refused(self):
        for kind, make in (("symbolic", lambda target, path: os.symlink(target, path)),
                           ("hard", lambda target, path: os.link(target, path)),
                           ("fifo", lambda target, path: os.mkfifo(path))):
            with self.subTest(kind):
                directory = self.make(name=kind)
                path = os.path.join(directory, "assets", "storage.json")
                shutil.copy(path, self.temporary + "/outside")
                os.unlink(path)
                make(self.temporary + "/outside", path)
                self.refuse(directory, "regular file|hard link")
                os.unlink(path)

    def test_a_linked_directory_is_refused(self):
        directory = self.make()
        os.rename(os.path.join(directory, "assets"), self.temporary + "/elsewhere")
        os.symlink(self.temporary + "/elsewhere", os.path.join(directory, "assets"))
        self.refuse(directory, "not a regular file")
        os.symlink(self.make(name="real"), self.temporary + "/linked")
        self.refuse(self.temporary + "/linked", "is not a directory")

    def test_unsafe_modes_are_refused(self):
        for mode in (0o666, 0o4644, 0o2644):
            directory = self.make(name=f"mode{mode:o}")
            os.chmod(os.path.join(directory, "LICENSE.md"), mode)
            self.refuse(directory, "unsafe mode")

    def test_names_outside_the_specification_are_refused(self):
        for name in ("form.json", "assets/.hidden", "assets/a b", "assets/a/b/c/d/e.json", "scripts/run.sh", "README"):
            with self.subTest(name):
                directory = self.make(name="name")
                os.makedirs(os.path.dirname(os.path.join(directory, name)), exist_ok=True)
                with open(os.path.join(directory, name), "w"):
                    pass
                self.refuse(directory, "not a name that a package can contain|has no directory")
                shutil.rmtree(directory)

    def test_a_manifest_must_follow_the_schema(self):
        for change, text in (({"id": "../etc"}, "/id does not match"), ({"release": "1.0"}, "/release"),
                             ({"command": "x"}, "unknown member"), ({"format": 2}, "/format must be 1"),
                             ({"release": "1.0.0\n"}, "/release"),
                             ({"questionnaire": "assets/none.json"}, "does not list its questionnaire")):
            with self.subTest(str(change)):
                self.refuse(self.make(name="bad", manifest=change), text)

    def test_strict_json(self):
        directory = self.make()
        path = os.path.join(directory, "manifest.json")
        for data, text in ((b'{"a":1,"a":2}', "repeats a key"), (b'{"a":NaN}', "NaN"), (b"{} {}", "Extra data"),
                           (b"\xff", "UTF-8"), (b"[" * 5000 + b"]" * 5000, "nested too deeply"),
                           (b"[" * 100 + b"]" * 100, "nested too deeply")):
            with self.subTest(text), open(path, "wb") as fh:
                fh.write(data)
                fh.flush()
                self.refuse(directory, text)

    def test_limits(self):
        directory = self.make()
        with open(os.path.join(directory, "assets", "storage.json"), "wb") as fh:
            fh.truncate(formspackage.MAX_FILE + 1)
        self.refuse(directory, "larger than 16 MiB")
        with mock.patch.object(formspackage, "MAX_PACKAGE", 100):
            self.refuse(self.make(name="total"), "larger than")
        with mock.patch.object(formspackage, "MAX_FILES", 2):
            self.refuse(self.make(name="many"), "more than 2 files")

    def test_the_approved_digest_is_the_only_one(self):
        with self.assertRaisesRegex(FormsError, "not the approved one"):
            self.load(self.make(), "0" * 64)

    def test_a_file_that_changes_during_the_copy_is_noticed(self):
        package = self.load(self.make())
        with open(os.path.join(package.path, "LICENSE.md"), "ab") as fh:
            fh.write(b"later")
        with self.assertRaisesRegex(FormsError, "changed while it was copied"):
            formspackage.copy(package, "/unused", lambda path, blocks: b"".join(blocks))


class ArchiveTest(PackageTestCase):

    def unpack(self, archive):
        target = tempfile.mkdtemp(dir=self.temporary)
        self.addCleanup(self.assertNothingOutside)
        return self.load(formspackage.unpack(archive, target))

    def assertNothingOutside(self):
        self.assertFalse(os.path.exists("/tmp/forms-escaped"))

    def refuse_archive(self, archive, text):
        with self.assertRaisesRegex(FormsError, text):
            self.unpack(archive)

    def tar(self, entries, name="package.tar.gz", mode="w:gz"):
        """`entries` are (TarInfo or name, bytes)."""
        path = os.path.join(self.temporary, name)
        with tarfile.open(path, mode) as archive:
            for info, data in entries:
                if isinstance(info, str):
                    info = tarfile.TarInfo(info)
                info.size = len(data) if info.isreg() else 0
                archive.addfile(info, io.BytesIO(data))
        return path

    def files(self, prefix=""):
        directory = self.make(name="source")
        found = []
        for parent, _, files in os.walk(directory):
            for name in files:
                path = os.path.join(parent, name)
                with open(path, "rb") as fh:
                    found.append((prefix + os.path.relpath(path, directory), fh.read()))
        return found

    def test_every_supported_kind(self):
        digest = digest_of(self.make(name="source"))
        directory = tarfile.TarInfo("fake-visit")
        directory.type = tarfile.DIRTYPE
        for name, mode in (("a.tar", "w"), ("a.tar.gz", "w:gz"), ("a.tgz", "w:gz")):
            for prefix in ("", "./", "fake-visit/"):
                with self.subTest(name=name, prefix=prefix):
                    self.assertEqual(self.unpack(self.tar([(directory, b"")] + self.files(prefix), name, mode)).digest,
                                     digest)
        path = os.path.join(self.temporary, "a.zip")
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in self.files("fake-visit/"):
                archive.writestr(name, data)
        self.assertEqual(self.unpack(path).digest, digest)

    def test_names_that_leave_the_directory(self):
        for name in ("/tmp/forms-escaped", "../forms-escaped", "assets/../../forms-escaped", "fake/../../x",
                     "assets//x", "a/b/manifest.json", "manifest.json/../x", "assets\\..\\x", "assets/x\n"):
            with self.subTest(name):
                self.refuse_archive(self.tar([(name, b"x")]), "not a name that a package can contain")

    def test_links_and_devices(self):
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.BLKTYPE, tarfile.FIFOTYPE):
            info = tarfile.TarInfo("assets/storage.json")
            info.type, info.linkname = kind, "/etc/passwd"
            with self.subTest(kind):
                self.refuse_archive(self.tar([(info, b"")]), "not a regular file")
        path = os.path.join(self.temporary, "link.zip")
        with zipfile.ZipFile(path, "w") as archive:
            info = zipfile.ZipInfo("assets/storage.json")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, "/etc/passwd")
        self.refuse_archive(path, "not a regular file")

    def test_one_package_and_every_file_once(self):
        self.refuse_archive(self.tar([("a/manifest.json", b"{}"), ("b/manifest.json", b"{}")]), "more than one directory")
        self.refuse_archive(self.tar([("manifest.json", b"{}"), ("manifest.json", b"{}")]), "twice")
        self.refuse_archive(self.tar([]), "is empty")

    def test_an_archive_cannot_expand_without_end(self):
        bomb = self.tar([("assets/a.json", b"\0" * (formspackage.MAX_FILE + 1))])
        self.assertLess(os.path.getsize(bomb), 1 << 20)
        self.refuse_archive(bomb, "larger than 16 MiB")
        with mock.patch.object(formspackage, "MAX_PACKAGE", 1000):
            self.refuse_archive(self.tar([(f"assets/{n}.json", b"\0" * 400) for n in range(4)]), "more than 0 MiB")

    def test_headers_count_against_the_limit(self):
        # A huge comment in a header is content that no entry shows.
        info = tarfile.TarInfo("assets/a.json")
        info.pax_headers = {"comment": "x" * (1 << 20)}
        path = os.path.join(self.temporary, "header.tar.gz")
        with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT) as archive:
            archive.addfile(info, io.BytesIO(b""))
        with mock.patch.object(formspackage, "MAX_PACKAGE", 1000), mock.patch.object(formspackage, "ARCHIVE_OVERHEAD", 1000):
            self.refuse_archive(path, "is larger than|expands to more than")

    def test_a_zip_entry_that_lies_about_its_size(self):
        path = os.path.join(self.temporary, "lie.zip")
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("assets/a.json", b"\0" * (formspackage.MAX_FILE + 10))
        with open(path, "rb") as fh:
            data = fh.read()
        with open(path, "wb") as fh:
            fh.write(data.replace(struct.pack("<I", formspackage.MAX_FILE + 10), struct.pack("<I", 10)))
        self.refuse_archive(path, "larger than 16 MiB|not a readable package archive|does not have")

    def test_damaged_and_encrypted_archives(self):
        path = self.tar(self.files())
        with open(path, "r+b") as fh:
            fh.truncate(os.path.getsize(path) // 2)
        self.refuse_archive(path, "not a readable package archive")
        for name in ("x.tar.gz", "x.zip", "x.tar"):
            other = os.path.join(self.temporary, name)
            with open(other, "wb") as fh:
                fh.write(b"not an archive at all" * 100)
            self.refuse_archive(other, "not a readable package archive")


class SchemaTest(unittest.TestCase):

    def test_an_unknown_rule_is_never_passed_over(self):
        with tempfile.TemporaryDirectory() as directory:
            with open(os.path.join(directory, "policy.schema.json"), "w", encoding="utf-8") as fh:
                fh.write('{"type": "object", "dependentRequired": {}}')
            with self.assertRaisesRegex(FormsError, "dependentRequired.*upgrade carlos-ctl"):
                formsjson.Schemas(directory).check({}, "policy", "x")

    def test_every_rule_of_the_specification_is_known(self):
        def rules(schema):
            if isinstance(schema, dict):
                for keyword, value in schema.items():
                    yield keyword
                    named = keyword in ("properties", "$defs")
                    for child in value.values() if named else [value] if keyword != "$defs" else ():
                        yield from rules(child)

        schemas = formsjson.Schemas(SPECIFICATION)
        for name in ("policy", "inventory", "manifest"):
            for rule in rules(schemas._load(name + ".schema.json")):
                self.assertTrue(rule in formsjson._ANNOTATIONS or hasattr(schemas, "_" + rule.lstrip("$")), rule)

    def test_a_missing_specification_says_what_to_do(self):
        with self.assertRaisesRegex(FormsError, "install a carlos-emr with the native form engine"):
            formsjson.Schemas("/nonexistent").check({}, "policy", "x")

    def test_numbers_and_booleans_are_not_each_other(self):
        schemas = formsjson.Schemas(SPECIFICATION)
        for value in (True, 1.0):
            with self.assertRaisesRegex(FormsError, "/format must be 1"):
                schemas.check({"format": value, "sources": []}, "inventory", "x")

    def rules(self, schema):
        """A schema without its comments."""
        if isinstance(schema, list):
            return [self.rules(item) for item in schema]
        if isinstance(schema, dict):
            return {key: self.rules(value) for key, value in schema.items() if key != "$comment"}
        return schema

    @requires_carlos_src
    def test_the_fixture_is_the_specification_of_carlos(self):
        for name in os.listdir(os.path.join(FIXTURES, "spec", "v1")):
            with open(os.path.join(FIXTURES, "spec", "v1", name), "rb") as mine, \
                    open(carlos_path("src", "main", "resources", "native-forms", "spec", "v1", name), "rb") as theirs:
                self.assertEqual(self.rules(json.load(mine)), self.rules(json.load(theirs)), name)

    @requires_carlos_src
    def test_the_sample_packages_of_carlos_load(self):
        samples = carlos_path("src", "test", "resources", "native-forms", "samples", "packed")
        found = [formspackage.load(os.path.join(samples, name), formsjson.Schemas(SPECIFICATION))
                 for name in sorted(os.listdir(samples))]
        self.assertGreaterEqual(len(found), 2)


if __name__ == "__main__":
    unittest.main()

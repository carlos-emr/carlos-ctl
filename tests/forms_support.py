# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""FAKE form packages, a private forms root and a stand-in for the application's check."""

import contextlib
import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from carlos_ctl import dbops, forms, formsdb, formsjson, formsroot, formsverifier
from tests.carlos_src import CARLOS_SRC, carlos_path

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "native-forms")
SPECIFICATION = (carlos_path("src", "main", "resources", "native-forms", "spec", "v1") if CARLOS_SRC else "")
if not os.path.isdir(SPECIFICATION):
    SPECIFICATION = os.path.join(FIXTURES, "spec", "v1")


def make_package(parent, form="fake-visit", release="1.0.0", *, title="FAKE visit", storage=None, behaviour=None,
                 registration=None, operations=(), settings=(), extra=None, name=None, manifest=None):
    """Write a small package and return its directory. `manifest` replaces members of the manifest."""
    directory = os.path.join(parent, name or f"{form}-{release}")
    files = {"LICENSE.md": b"FAKE licence\n",
             "assets/questionnaire.json": formsjson.dump({"resourceType": "Questionnaire", "title": title}),
             "assets/storage.json": formsjson.dump(storage or {"format": 1, "backend": "generic"})}
    if behaviour is not None:
        files["assets/behaviour.json"] = formsjson.dump(behaviour)
    if registration is not None:
        files["assets/registration.json"] = formsjson.dump(registration)
    files.update(extra or {})
    content = {"format": 1, "specification": "1.0.0", "id": form, "edition": "2026", "release": release,
               "title": title, "language": "en", "region": "CA", "license": "FAKE",
               "questionnaire": "assets/questionnaire.json",
               "requires": {"operations": sorted(operations), **({"settings": sorted(settings)} if settings else {})},
               "sha256": {path: hashlib.sha256(data).hexdigest() for path, data in files.items()}}
    content.update(manifest or {})
    files["manifest.json"] = formsjson.dump(content)
    for path, data in files.items():
        os.makedirs(os.path.dirname(os.path.join(directory, path)), exist_ok=True)
        with open(os.path.join(directory, path), "wb") as fh:
            fh.write(data)
        os.chmod(os.path.join(directory, path), 0o644)
    return directory


def digest_of(directory):
    with open(os.path.join(directory, "manifest.json"), "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def aliases(*paths, **members):
    """A registration that claims these addresses, and names or classes."""
    return {"format": 1, "aliases": {"paths": [{"path": path} for path in paths], **members}}


def source(key="fakeHistory", table="formFakeHistory", **members):
    return {"key": key, "label": f"FAKE {key}", "names": [key], "write": "none",
            "relations": {"record": {"table": table, "id": "ID", "patient": "demographic_no"}}, **members}


_WRITE_MODES = {"generic": None, "mapped": "append", "continued": "frozen"}


class FakeApplication:
    """Answers like the application: every package is good unless `refuse` names it by id,
    or it claims something that the policy does not grant or the inventory does not describe."""

    def __init__(self):
        self.refuse, self.problems, self.asked, self.unavailable = {}, [], [], None

    def __call__(self, generation):
        if self.unavailable:
            raise formsverifier.VerifierUnavailable(self.unavailable)
        self.asked.append(generation)
        with open(os.path.join(generation, "policy.json"), "rb") as fh:
            policy = json.load(fh)
        assert policy["generation"] == os.path.basename(generation)
        with open(os.path.join(generation, "inventory.json"), "rb") as fh:
            described = {source["key"]: source.get("write", "none") for source in json.load(fh)["sources"]}
        verdict = formsverifier.Verdict(problems=list(self.problems))
        for item in policy["packages"]:
            assert os.path.isfile(os.path.join(generation, item["path"], "manifest.json"))
            if any(set(claimed) - set(item.get(member, ())) for member, claimed in self._claims(generation, item).items()):
                verdict.packages[item["manifest"]] = ("NOT_APPROVED", "The site has not granted something")
                continue
            if set(item.get("sources", ())) - described.keys():
                verdict.packages[item["manifest"]] = (formsverifier.MISMATCH, "inventory.json does not describe a source")
                continue
            with open(os.path.join(generation, item["path"], "assets", "storage.json"), "rb") as fh:
                storage = json.load(fh)
            if item["state"] == "active" and described.get(storage.get("source")) != _WRITE_MODES[storage["backend"]]:
                verdict.packages[item["manifest"]] = (formsverifier.MISMATCH, "inventory.json has another write mode")
                continue
            key = next((key for key in (item["manifest"], item["id"]) if key in self.refuse), None)
            verdict.packages[item["manifest"]] = self.refuse[key] if key else (
                "REVOKED" if item["state"] == "revoked" else formsverifier.GOOD, "")
            if key and self.refuse[key][0] in ("INVALID", "UNSUPPORTED"):
                verdict.refused.add(item["manifest"])
        return verdict

    @staticmethod
    def _claims(generation, item):
        if item["state"] == "revoked":
            return {}
        with open(os.path.join(generation, item["path"], "manifest.json"), "rb") as fh:
            claims = {"settings": json.load(fh)["requires"].get("settings", ())}
        registration = os.path.join(generation, item["path"], "assets", "registration.json")
        if item["state"] == "active" and os.path.exists(registration):
            with open(registration, "rb") as fh:
                found = json.load(fh).get("aliases", {})
            claims["addresses"] = [alias["path"] for alias in found.get("paths", ())]
            claims["names"] = [*found.get("names", ()), *found.get("classes", ())]
        return claims


class FakeDatabase:
    """A schema with the tables that a test names: empty, each with an identifier and a patient column."""

    def __init__(self, tables, schema="carlos"):
        self._tables, self.schema = tables, schema

    def tables(self):
        return {formsdb.SOURCE_TABLE: "InnoDB", **dict.fromkeys(self._tables, "InnoDB")}

    def read_columns(self, tables):
        pass

    def columns(self, table):
        return ({"ID": {"type": "int", "automatic": True}, "demographic_no": {"type": "int", "automatic": False}}
                if table in self._tables else {})

    def indexed(self):
        return {(table, "demographic_no") for table in self._tables}

    def rows(self, columns, rest):
        return [[0] * len(columns)]

    def value(self, expression, rest=""):
        return 0


class CommandTestCase(unittest.TestCase):

    def forms(self, *argv):
        """Run a command. Returns the exit status; the output is in self.output."""
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                return forms.cmd_forms([str(argument) for argument in argv])
        except SystemExit as exc:
            return exc.code
        finally:
            self.output = output.getvalue()

    def ok(self, *argv):
        status = self.forms(*argv)
        self.assertEqual(status, 0, self.output)
        return self.output

    def refused(self, *argv, says=""):
        status = self.forms(*argv)
        self.assertEqual(status, 1, self.output)
        self.assertIn(says, self.output)
        return self.output


class FormsTestCase(CommandTestCase):
    """Runs `carlos-ctl forms` on a private root as an ordinary user, without Java and without a database."""

    def setUp(self):
        self.temporary = tempfile.mkdtemp(prefix="forms-test-")
        self.addCleanup(shutil.rmtree, self.temporary, True)
        self.path = os.path.join(self.temporary, "native-forms")
        self.schemas = formsjson.Schemas(SPECIFICATION)
        self.application = FakeApplication()
        me = (os.geteuid(), os.getegid())
        for target, name, value in (
                (formsroot, "configured_root", lambda: self.path),
                (formsroot, "owner", lambda: me),
                (formsjson.Schemas, "__init__", _schemas_at(SPECIFICATION)),
                (formsverifier, "verify", self.application),
                (formsverifier, "available", lambda: True),
                (forms, "need_root", lambda verb: None), *self.database_patches()):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def database_patches(self):
        """Without MariaDB: a test sets what the database would answer. None means it does not answer."""
        self.references, self.sources, self.tables = {}, {}, ["formFakeHistory"]
        return [(dbops, "db_root_ok", lambda: self.references is not None),
                (formsdb, "Database", lambda *schema: FakeDatabase(self.tables, *schema)),
                (formsdb, "references", lambda database: self.references),
                (formsdb, "sources", lambda database: self.sources)]

    @property
    def root(self):
        return formsroot.Root()

    def package(self, *arguments, **options):
        return make_package(self.temporary, *arguments, **options)

    def install(self, *packages):
        return self.ok("install", *packages, "--yes")

    def saved(self, directory, records=1, form="fake-visit", release="1.0.0"):
        """Pretend that records were saved with this package."""
        digest = digest_of(directory)
        self.references[digest] = formsdb.Reference(digest, form, release, "FAKE", records)
        return digest

    def active(self):
        name = self.root.current()
        return {item["id"]: item["release"] for item in self.root.policy(name) if item["state"] == "active"}

    def states(self):
        return {(item["id"], item["release"]): item["state"] for item in self.root.policy(self.root.current())}

    def settle(self):
        """Pretend that the generation in use has been in use for a week."""
        patch = mock.patch.object(formsroot, "age", lambda name: 7 * 24 * 3600)
        patch.start()
        self.addCleanup(patch.stop)


def _schemas_at(directory):
    def initialise(schemas, _directory=None):
        schemas.directory, schemas._documents = directory, {}
    return initialise


def tree(directory):
    """Everything below a directory with content, mode and owner, for an exact comparison."""
    result = {}
    for parent, directories, files in os.walk(directory):
        for name in directories + files:
            path = os.path.join(parent, name)
            info = os.lstat(path)
            data = None
            if name in files and not os.path.islink(path):
                with open(path, "rb") as fh:
                    data = fh.read()
            result[os.path.relpath(path, directory)] = (oct(info.st_mode), info.st_uid, info.st_gid, data)
    return result


# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""`carlos-ctl forms` on a private root: what each command changes, keeps and refuses."""

import json
import os
import shlex
import shutil
import tarfile
import unittest
from unittest import mock

from carlos_ctl import forms, formsdb, formsroot, formsverifier, provision
from tests.forms_support import FormsTestCase, aliases, digest_of, source, tree


class InstallTest(FormsTestCase):

    def test_first_install(self):
        directory = self.package()
        output = self.install(directory)
        self.assertIn(f"sha256 {digest_of(directory)}", output)
        self.assertIn("no restart is needed", output)
        self.assertEqual(self.active(), {"fake-visit": "1.0.0"})
        name = self.root.current()
        self.assertEqual(self.application.asked, [self.root.generation(name)])
        self.assertEqual(self.root.inventory(name), {"format": 1, "sources": []})
        self.assertEqual(self.root.unprotected(name), [])
        for path, (mode, *_) in tree(self.path).items():
            self.assertIn(mode, ("0o40750", "0o100640"), path)
        self.assertEqual(sorted(os.listdir(self.path)), ["CURRENT", "HISTORY", "generations"])

    def test_unsigned_zip_carries_the_form_and_all_media_without_a_known_digest(self):
        declared = {"type": "carlos-modular", "version": "1.0.0"}
        files = {"assets/figure.png": b"FAKE image", "assets/print/sheet.pdf": b"FAKE report"}
        package = self.package("unseen", extra=files,
                               manifest={"formStandard": declared, "license": "FAKE licence",
                                         "extensions": {"https://example.org/metadata": "opaque"}})
        archive = shutil.make_archive(os.path.join(self.temporary, "portable"), "zip", package)
        digest = digest_of(package)
        shutil.rmtree(package)
        summary = "carlos-modular 1.0.0  images: 1  PDFs: 1  licence: FAKE licence"
        self.assertIn(summary, self.ok("verify", archive))
        self.assertIn(summary, self.install(archive))
        name = self.root.current()
        item, = self.root.policy(name)
        self.assertEqual(item["manifest"], digest)
        self.assertNotIn("extensions", item)
        directory = os.path.join(self.root.generation(name), item["path"])
        self.assertEqual(digest_of(directory), digest)
        for path, data in files.items():
            with open(os.path.join(directory, path), "rb") as fh:
                self.assertEqual(fh.read(), data)

    def test_an_extension_cannot_grant_permissions(self):
        package = self.package(registration=aliases("/form/a"), manifest={
            "extensions": {"https://example.org/permissions": '{"addresses":["/form/a"]}'}})
        self.refused("install", package, "--yes", says="--grant-address")
        self.assertIsNone(self.root.current())

    def test_an_archive_and_a_directory_together(self):
        archive = os.path.join(self.temporary, "second.tar.gz")
        with tarfile.open(archive, "w:gz") as bundle:
            bundle.add(self.package("fake-second"), "fake-second")
        self.install(self.package(), archive)
        self.assertEqual(set(self.active()), {"fake-visit", "fake-second"})

    def test_an_error_names_the_archive_and_not_a_temporary_place(self):
        archive = os.path.join(self.temporary, "bad.tar")
        with tarfile.open(archive, "w") as bundle:
            bundle.add(self.package(manifest={"format": 9}), "fake")
        output = self.refused("install", archive, "--yes", says=archive)
        self.assertNotIn("/var/tmp", output)
        self.assertEqual(self.root.names(), [])

    def test_an_update_keeps_the_release_of_open_editors_and_records(self):
        first = self.package()
        self.install(first)
        self.saved(first, records=12)
        output = self.install(self.package(release="1.10.0"))
        self.assertIn("fake-visit 1.0.0 -> 1.10.0", output)
        self.assertIn("12 saved records of 1.0.0 keep that release", output)
        self.assertEqual(self.states(), {("fake-visit", "1.0.0"): "history", ("fake-visit", "1.10.0"): "active"})
        self.settle()
        self.install(self.package(release="1.11.0"))
        # 1.10.0 was active until now, so an open editor can still save with it.
        self.assertEqual(self.states(), {("fake-visit", "1.0.0"): "history", ("fake-visit", "1.10.0"): "history",
                                         ("fake-visit", "1.11.0"): "active"})
        output = self.install(self.package(release="1.12.0"))
        self.assertIn("no saved record refers to it", output)
        self.assertEqual(set(self.states()), {("fake-visit", "1.0.0"), ("fake-visit", "1.11.0"),
                                              ("fake-visit", "1.12.0")})

    def test_an_unused_release_stays_for_a_day(self):
        for release in ("1.0.0", "1.1.0", "1.2.0"):
            self.install(self.package(release=release))
        self.assertEqual(len(self.states()), 3)

    def test_without_the_database_nothing_is_forgotten(self):
        self.install(self.package())
        self.install(self.package(release="1.1.0"))
        self.settle()
        self.references = None
        output = self.install(self.package(release="1.2.0"))
        self.assertIn("the database did not answer", output)
        self.assertEqual(len(self.states()), 3)

    def test_the_same_package_again_changes_nothing(self):
        directory = self.package()
        self.install(directory)
        before = tree(self.path)
        self.assertIn("nothing to change", self.install(directory))
        self.assertEqual(tree(self.path), before)

    def test_one_release_number_has_one_content(self):
        self.install(self.package())
        self.refused("install", self.package(title="FAKE other", name="other"), "--yes",
                     says="A changed form needs a new release number")

    def test_an_older_release_is_not_an_update(self):
        self.install(self.package(release="1.10.0"))
        older = self.package(release="1.9.0")
        self.refused("install", older, "--yes", says="is older than the active release 1.10.0")
        self.install_history(older)

    def install_history(self, older):
        self.ok("install", older, "--history", "--yes")
        self.assertEqual(self.states(), {("fake-visit", "1.9.0"): "history", ("fake-visit", "1.10.0"): "active"})

    def test_a_form_cannot_be_given_twice(self):
        self.refused("install", self.package(), self.package(release="1.1.0"), "--yes", says="is given twice")

    def test_operations_are_shown_and_new_ones_marked(self):
        self.assertIn("may use the operation measurement.latest@1\n",
                      self.install(self.package(operations=["measurement.latest@1"])))
        output = self.install(self.package(release="1.1.0", operations=["measurement.latest@1", "measurement.append@1"]))
        self.assertIn("may use the operation measurement.append@1 (NEW)", output)
        self.assertNotIn("measurement.latest@1 (NEW)", output)

    def test_dry_run_checks_everything_and_writes_nothing(self):
        output = self.ok("install", self.package(), "--dry-run")
        self.assertIn("nothing was changed", output)
        self.assertEqual(len(self.application.asked), 1)
        self.assertFalse(os.path.exists(self.path))
        self.assertFalse(os.path.exists(self.application.asked[0]))

    def test_a_file_that_was_changed_after_packing(self):
        """One other character in one file: the length and the manifest stay as they were."""
        good, changed = self.package("fake-good"), self.package("fake-changed", name="changed")
        path = os.path.join(changed, "assets", "questionnaire.json")
        with open(path, "r+b") as fh:
            data = fh.read()
            fh.seek(0)
            fh.write(data.replace(b"FAKE", b"FAKF", 1))
        self.assertEqual(os.path.getsize(path), len(data))
        archive = shutil.make_archive(os.path.join(self.temporary, "sent"), "zip", changed)
        says = ": assets/questionnaire.json does not have the digest that the manifest lists\n"
        for before in ("no form is installed", "a form is installed"):
            content = tree(self.path) if os.path.exists(self.path) else None
            asked = len(self.application.asked)
            for package in (changed, archive):
                with self.subTest(before, package=os.path.basename(package)):
                    self.refused("verify", package, says=says)
                    self.refused("install", package, "--dry-run", says=says)
                    # A good package of the same command is not installed either.
                    self.refused("install", good, package, "--yes", says=says)
                    self.assertEqual(tree(self.path) if os.path.exists(self.path) else None, content)
            self.assertEqual(len(self.application.asked), asked)
            self.install(good)

    def test_a_file_that_was_changed_after_the_installation(self):
        self.install(self.package())
        path = os.path.join(self.path, "generations", self.root.current(),
                            self.root.policy(self.root.current())[0]["path"], "assets", "questionnaire.json")
        with open(path, "ab") as fh:
            fh.write(b" ")
        says = "assets/questionnaire.json does not have the digest that the manifest lists"
        self.assertEqual(self.forms("status"), forms.PROBLEM)
        self.assertIn(says, self.output)
        self.assertIn(says, dict(forms.check_lines())["bad"])
        self.install(self.package(name="again"))
        self.ok("status")

    def test_nothing_happens_without_a_confirmation(self):
        with mock.patch.object(provision, "_interactive", lambda: False):
            self.assertEqual(self.forms("install", self.package()), forms.NOT_CONFIRMED)
        self.assertIn("Add --yes", self.output)
        for answer, status in ((False, forms.NOT_CONFIRMED), (True, 0)):
            self.assertIsNone(self.root.current())
            with mock.patch.object(provision, "_interactive", lambda: True), \
                    mock.patch.object(provision, "_confirm", lambda question, answer=answer: answer):
                self.assertEqual(self.forms("install", self.package(name="again")), status)
        self.assertEqual(self.active(), {"fake-visit": "1.0.0"})

    def test_required_stays_with_the_form(self):
        self.ok("install", self.package(), "--required", "--yes")
        self.install(self.package(release="1.1.0"))
        self.refused("remove", "fake-visit", "--yes", says="--allow-required")
        self.ok("remove", "fake-visit", "--allow-required", "--yes")

    def test_a_second_change_at_the_same_time_is_refused(self):
        with self.root.locked():
            self.refused("install", self.package(), "--yes", says="another 'carlos-ctl forms' change is running")

    def test_a_full_disk_is_noticed_first(self):
        usage = shutil.disk_usage("/")._replace(free=1 << 20)
        with mock.patch.object(formsroot.shutil, "disk_usage", lambda path: usage):
            self.refused("install", self.package(), "--yes", says="MiB free")
        self.assertEqual(self.root.names(), [])


class ApplicationCheckTest(FormsTestCase):

    def test_a_form_that_carlos_refuses_is_not_installed(self):
        self.install(self.package())
        before, current = tree(self.path), self.root.current()
        self.application.refuse = {"fake-second": ("UNSUPPORTED", "operation x@9 is not known")}
        self.refused("install", self.package("fake-second"), "--yes", says="fake-second 1.0.0: UNSUPPORTED: operation x@9")
        self.assertEqual(tree(self.path), before)
        self.assertEqual(self.root.current(), current)

    def test_a_problem_of_the_whole_generation_refuses_it(self):
        self.application.problems = ["policy.json: two forms use one address"]
        self.refused("install", self.package(), "--yes", says="two forms use one address")
        self.assertIsNone(self.root.current())

    def test_an_already_refused_form_does_not_stop_another(self):
        self.install(self.package("fake-old"))
        self.application.refuse = {"fake-old": ("INVALID", "not valid for this version of CARLOS")}
        output = self.install(self.package())
        self.assertIn("CARLOS cannot use fake-old 1.0.0: INVALID", output)
        self.assertEqual(set(self.active()), {"fake-old", "fake-visit"})

    def test_a_change_that_breaks_another_form_is_refused(self):
        old, new = self.package("fake-old"), self.package()
        self.install(old)
        application = self.application

        def conflict(generation):
            with open(os.path.join(generation, "policy.json"), encoding="utf-8") as fh:
                both = len(json.load(fh)["packages"]) == 2
            application.refuse = {"fake-old": ("INVALID", "shares an address")} if both else {}
            return application(generation)

        with mock.patch.object(forms.formsverifier, "verify", conflict):
            self.refused("install", new, "--yes", says="fake-old 1.0.0: INVALID: shares an address")
        self.assertEqual(set(self.active()), {"fake-old"})

    def test_an_update_of_carlos_can_refuse_what_is_installed(self):
        old = self.package()
        self.install(old, self.package("fake-idle"))
        digest = self.saved(old, 7)
        self.application.refuse = {digest: ("INVALID", "COVERAGE too old"), "fake-idle": ("UNSUPPORTED", "too old")}
        command = f"forms install PACKAGE --opens {digest}"
        for argv in (("status",), ("install", old, "--yes"), ("install", old, "--dry-run")):
            output = self.refused(*argv, says=command)
            self.assertIn("saved records need fake-visit 1.0.0, which this CARLOS refuses", output)
            self.assertIn("cannot be opened until a release that opens them is installed", output)
            self.assertIn("this CARLOS refuses fake-idle 1.0.0, so nobody can use the form. No saved record", output)
        self.assertIn(command, self.ok("install", self.package("fake-other"), "--yes"))
        new = self.package(release="1.1.0")
        self.assertIn(command, self.ok("verify", new))
        self.assertIn("Release 1.1.0 is active and does not open them", self.ok("install", new, "--dry-run"))
        # Without the decision about the earlier records the last line has the whole command.
        last = self.install(new).splitlines()[-1]
        self.assertIn("If it was reviewed for them: sudo carlos-ctl forms install ", last)
        self.assertIn(last.partition("WARNING")[2], self.refused("status"))
        argv = shlex.split(last.partition("sudo carlos-ctl forms ")[2])
        self.assertEqual(argv[2:], ["--opens", digest])
        output = self.ok(*argv, "--yes")
        self.assertNotIn("--opens", output.partition("is in use")[2])
        self.assertNotIn("cannot use fake-visit", output)
        # The refused release stays for its records, which another release opens now.
        output = self.refused("status", says="fake-idle 1.0.0: UNSUPPORTED")
        self.assertNotIn("WARNING: fake-visit", output)
        self.assertIn("this CARLOS refuses fake-visit 1.0.0, which was kept for saved records. None needs it", output)
        self.ok("remove", "fake-idle", "--yes")
        self.ok("status")

    def test_without_the_database_every_refused_release_could_be_needed(self):
        self.install(self.package())
        self.application.refuse = {"fake-visit": ("INVALID", "COVERAGE too old")}
        self.references = None
        self.assertIn("the database did not answer whether saved records need it", self.refused("status"))

    def test_a_conflict_of_the_policy_does_not_close_records(self):
        old = self.package()
        self.install(old)
        digest = self.saved(old, 7)
        verdict = formsverifier._read(json.dumps({"format": 1, "packages": [
            {"id": "fake-visit", "release": "1.0.0", "manifest": digest, "state": "INVALID", "detail": "two forms"}],
            "problems": [{"file": "policy.json", "pointer": "/packages/0", "rule": "INVALID", "message": "two forms",
                          "id": "fake-visit", "manifest": digest}]}))
        with mock.patch.object(formsverifier, "verify", lambda generation: verdict):
            self.assertNotIn("--opens", self.refused("status", says="two forms"))
        problem = {"file": "assets/storage.json", "pointer": "", "rule": "COVERAGE", "message": "x", "manifest": digest}
        self.assertEqual(formsverifier._read(json.dumps({"format": 1, "problems": [problem], "packages": [
            {"id": "fake-visit", "manifest": digest, "state": "INVALID", "detail": "x"}]})).refused, {digest})

    def test_without_the_check_nothing_is_installed(self):
        self.application.unavailable = "the installed carlos-emr has no native form engine"
        self.refused("install", self.package(), "--yes", says="has no native form engine")
        self.assertIsNone(self.root.current())


class SourceTest(FormsTestCase):

    def mapped(self, release="1.0.0", form="fake-visit", key="fakeHistory"):
        return self.package(form, release, storage={"format": 1, "backend": "mapped", "source": key})

    def known(self, **members):
        item = source(**members)
        self.sources[item["key"]] = formsdb.Source(
            item["key"], item["label"], item["relations"], item["write"], "listed", "revisions", "carlos", item["names"],
            high_water=0, next_id=1)

    def test_a_source_needs_a_grant(self):
        self.known(write="append")
        self.refused("install", self.mapped(), "--yes", says="--grant-source fakeHistory")
        output = self.ok("install", self.mapped(), "--grant-source", "fakeHistory", "--yes")
        self.assertIn("may read and use the source fakeHistory", output)
        name = self.root.current()
        self.assertEqual(self.root.policy(name)[0]["sources"], ["fakeHistory"])
        # The generation describes the source it grants, also if only the database knew it.
        self.assertEqual([item["key"] for item in self.root.inventory(name)["sources"]], ["fakeHistory"])
        self.install(self.mapped("1.1.0"))  # the grant stays with the form
        self.assertEqual(self.active(), {"fake-visit": "1.1.0"})

    def test_a_package_is_verified_by_itself(self):
        """CARLOS compares the source of a package last, so a package that does not fit has no fault of its own."""
        remark = "does not fit this site yet: inventory.json has another write mode"
        output = self.ok("verify", self.mapped())
        self.assertIn("fake-visit 1.0.0  AVAILABLE", output)
        self.assertIn("asks for the source fakeHistory, which this site does not know", output)
        self.assertNotIn("does not fit", output)
        self.known(write="none")
        output = self.ok("verify", self.mapped())
        self.assertIn("fake-visit 1.0.0  AVAILABLE", output)
        self.assertIn(remark, output)
        self.known(write="append")
        self.assertNotIn("does not fit", self.ok("verify", self.mapped()))

    def test_an_entry_without_a_write_mode_has_the_stored_one(self):
        self.known(write="append")
        self.ok("install", self.mapped(), "--grant-source", "fakeHistory", "--yes")
        path = os.path.join(self.path, "generations", self.root.current(), "inventory.json")
        with open(path, encoding="utf-8") as fh:
            document = json.load(fh)
        del document["sources"][0]["write"]
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(document, fh)
        self.assertNotIn("does not fit", self.ok("verify", self.mapped("1.1.0")))
        self.ok("install", self.mapped("1.1.0"), "--yes")
        self.assertEqual(self.root.inventory(self.root.current())["sources"][0]["write"], "append")

    def test_a_source_must_exist_and_be_asked_for(self):
        self.refused("install", self.mapped(), "--grant-source", "fakeHistory", "--yes", says="this site does not have")
        self.refused("install", self.package("fake-plain"), "--grant-source", "fakeHistory", "--yes",
                     says="no package of this command asks for")

    def test_the_write_mode_must_fit(self):
        self.known(write="none")
        self.refused("install", self.mapped(), "--grant-source", "fakeHistory", "--yes", says="write mode 'append'")
        continued = self.package("fake-continued", storage={"format": 1, "backend": "continued", "source": "fakeHistory"})
        self.refused("install", continued, "--grant-source", "fakeHistory", "--yes", says="write mode 'frozen'")
        self.known(write="frozen")
        self.ok("install", continued, "--grant-source", "fakeHistory", "--yes")

    def test_two_forms_cannot_write_to_one_source(self):
        self.known(write="append")
        self.ok("install", self.mapped(), "--grant-source", "fakeHistory", "--yes")
        self.refused("install", self.mapped(form="fake-second"), "--grant-source", "fakeHistory", "--yes",
                     says="both want to keep their records")


class InventoryPreflightTest(FormsTestCase):
    """CARLOS refuses an entry that contradicts the database, and the form then answers with an error."""

    def setUp(self):
        super().setUp()
        self.known("formFakeHistory")
        self.install(self.package("fake-first", storage=self.storage("formFakeHistory")), "formFakeHistory")

    def storage(self, key):
        return {"format": 1, "backend": "mapped", "source": key}

    def known(self, *keys, table="formFakeHistory"):
        self.sources.clear()
        for key in keys:
            item = source(key, table, write="append")
            self.sources[key] = formsdb.Source(key, item["label"], item["relations"], "append", "listed", "revisions",
                                               "carlos", item["names"])

    def install(self, package, *sources, options=("--yes",)):
        return self.ok("install", package, *(part for key in sources for part in ("--grant-source", key)), *options)

    def stopped(self, says):
        """The same preflight stops a dry run and an installation of any form, before anything is written."""
        before = tree(self.path)
        for option in ("--dry-run", "--yes"):
            self.refused("install", self.package("fake-second", name=option), option, says=says)
            self.assertNotIn("passed", self.output)
        self.assertEqual(tree(self.path), before)

    def test_the_key_of_the_database(self):
        self.assertIn("passed every check", self.install(self.package("fake-second"), options=("--dry-run",)))
        self.install(self.package("fake-second"))
        self.assertEqual(len(self.root.inventory(self.root.current())["sources"]), 1)

    def test_another_key_for_a_registered_table(self):
        self.known("formOther")
        self.stopped("formFakeHistory: the records in the table formFakeHistory are registered as formOther; "
                     "use the key formOther\n")
        self.assertIn("are registered as formOther", self.status_problems())

    def test_a_missing_table_or_column(self):
        self.tables.clear()
        self.stopped("formFakeHistory: the table formFakeHistory (record) does not exist\n")
        self.tables.append("formFakeHistory")
        self.sources["formFakeHistory"].relations["record"]["created"] = "formCreated"
        self.stopped("formFakeHistory: formFakeHistory has no column formCreated\n")

    def test_without_the_database_it_is_not_checked(self):
        self.references = None
        package = self.package("fake-second")
        self.assertEqual(self.forms("install", package, "--dry-run"), forms.INCOMPLETE)
        self.assertIn("not checked: whether the historical sources match the database", self.output)
        self.assertNotIn("passed", self.output)
        self.assertIn("not checked:", self.install(package))
        mapped = self.package("fake-third", storage=self.storage("unheard"))
        self.assertIn("asks for the source unheard, not checked, because the database did not answer",
                      self.ok("verify", mapped))

    def status_problems(self):
        self.assertEqual(self.forms("status"), 1, self.output)
        return self.output


    def test_a_source_that_only_the_database_knows(self):
        self.known("formFakeHistory", "formFakeOther")
        self.tables.append("formFakeOther")
        self.sources["formFakeOther"].relations["record"]["table"] = "formFakeOther"
        package = self.package("fake-second", storage=self.storage("formFakeOther"))
        self.assertIn("fake-second 1.0.0  AVAILABLE", self.ok("verify", package))
        self.install(package, "formFakeOther")
        self.assertEqual({item["key"] for item in self.root.inventory(self.root.current())["sources"]},
                         {"formFakeHistory", "formFakeOther"})

    def test_everything_that_is_missing_is_said_at_once(self):
        packages = [self.package(name, storage=self.storage(key))
                    for name, key in (("fake-a", "nowhere"), ("fake-b", "neither"))]
        self.refused("install", *packages, "--grant-source", "nowhere", "--grant-source", "neither", "--yes",
                     says="fit this site:\n  fake-a 1.0.0: this site does not have the source nowhere\n"
                          "  fake-b 1.0.0: this site does not have the source neither\n")
        self.known("nowhere", "neither")
        for item in self.sources.values():
            item.write = "none"
        self.assertIn("  fake-b 1.0.0: neither needs write mode 'append'; it is 'none'\n",
                      self.refused("install", *packages, "--grant-source", "nowhere", "--grant-source", "neither",
                                   "--yes", says="  fake-a 1.0.0: nowhere needs write mode 'append'; it is 'none'\n"))


class AddressTest(FormsTestCase):

    def form(self, *paths, release="1.0.0", form="fake-visit"):
        return self.package(form, release, registration=aliases(*paths))

    def granted(self):
        return {item["release"]: item.get("addresses") for item in self.root.policy(self.root.current())}

    def test_an_address_needs_a_grant(self):
        package = self.form("/form/formfake", "/form/formfakepg2", "/form/formfake")
        for argv in (("--yes",), ("--dry-run",), ("--grant-address", "/form/formfake", "--yes")):
            output = self.refused("install", package, *argv, says="fake-visit 1.0.0: address /form/formfakepg2\n")
            self.assertEqual("--grant-address /form/formfake " in output, len(argv) == 1, output)
        self.assertEqual((self.root.names(), self.application.asked), ([], []))
        output = self.ok("install", package, "--grant-address", "/form/formfake", "--grant-address",
                         "/form/formfakepg2", "--yes")
        self.assertIn("answers the address /form/formfakepg2\n", output)
        self.assertEqual(self.granted(), {"1.0.0": ["/form/formfake", "/form/formfakepg2"]})

    def test_an_update_keeps_the_grants_and_asks_for_a_new_address(self):
        self.ok("install", self.form("/form/a", "/form/b"), "--grant-address", "/form/a", "--grant-address", "/form/b",
                "--yes")
        self.install(self.form("/form/a", release="1.1.0"))
        update = self.form("/form/a", "/logout", release="1.2.0")
        self.refused("install", update, "--yes", says="with\n  --grant-address /logout\n")
        self.assertNotIn("address /form/a", self.output)
        output = self.ok("install", update, "--grant-address", "/logout", "--yes")
        self.assertIn("answers the address /logout (NEW)", output)
        self.assertIn("answers the address /form/a\n", output)
        self.assertEqual(self.granted(), {"1.0.0": ["/form/a", "/form/b"], "1.1.0": ["/form/a"],
                                          "1.2.0": ["/form/a", "/logout"]})
        # What only an earlier release had is not a permission any more.
        self.refused("install", self.form("/form/b", release="1.3.0"), "--yes", says="with\n  --grant-address /form/b\n")

    def test_a_grant_belongs_to_one_form(self):
        self.ok("install", self.form("/form/a"), "--grant-address", "/form/a", "--yes")
        self.refused("install", self.form("/form/a", form="fake-second"), "--yes", says="fake-second 1.0.0: address /form/a")
        self.refused("install", self.package("fake-plain"), "--grant-address", "/form/a", "--yes",
                     says="no package of this command asks for the address /form/a")

    def test_verify_shows_what_is_not_granted(self):
        package = self.form("/form/a", "/form/b")
        self.assertIn("asks for the address /form/a, not granted here yet (--grant-address /form/a)",
                      self.ok("verify", package))
        self.ok("install", self.form("/form/a", release="0.9.0"), "--grant-address", "/form/a", "--yes")
        output = self.ok("verify", package)
        self.assertIn("asks for the address /form/a\n", output)
        self.assertIn("asks for the address /form/b, not granted here yet", output)

    def test_a_release_that_a_rollback_fetches_brings_its_grants(self):
        self.install(self.package("fake-other"))
        earlier, needed = self.root.current(), self.form("/form/a", release="2.0.0")
        self.ok("install", needed, "--grant-address", "/form/a", "--yes")
        self.saved(needed)
        with open(os.path.join(self.path, "CURRENT"), "w", encoding="ascii") as fh:
            fh.write("damaged")  # nothing is known about the generation in use
        output = self.ok("rollback", earlier, "--yes")
        self.assertNotIn("cannot use", output)
        self.assertEqual(self.granted(), {"1.0.0": None, "2.0.0": ["/form/a"]})
        self.assertEqual(self.states()["fake-visit", "2.0.0"], "history")


    def test_a_release_for_saved_records_needs_no_address(self):
        self.ok("install", self.form("/form/a", release="2.0.0"), "--grant-address", "/form/a", "--yes")
        self.assertNotIn("address", self.ok("install", self.form("/form/b"), "--history", "--yes"))
        self.assertEqual(self.granted(), {"2.0.0": ["/form/a"], "1.0.0": None})


class NameAndSettingTest(FormsTestCase):

    def test_names_classes_and_settings_need_a_grant(self):
        package = self.package(registration=aliases(names=["FAKE walk's test"], classes=["FakeWalk"]),
                               settings=["site.setting.clinic_no", "user.setting.fake"])
        output = self.refused("install", package, "--yes", says="fake-visit 1.0.0: name FAKE walk's test\n")
        self.assertIn("fake-visit 1.0.0: setting site.setting.clinic_no\n", output)
        self.assertIn("not granted here yet (--grant-setting user.setting.fake)", self.ok("verify", package))
        # The last line of the refusal can be used in a shell as it is.
        options = shlex.split(output.splitlines()[-1])
        self.assertEqual(options, ["--grant-setting", "site.setting.clinic_no", "--grant-setting", "user.setting.fake",
                                   "--grant-name", "FAKE walk's test", "--grant-name", "FakeWalk"])
        output = self.ok("install", package, *options, "--yes")
        self.assertIn("may read the setting site.setting.clinic_no\n", output)
        self.assertIn("answers to the name FakeWalk\n", output)
        item, = self.root.policy(self.root.current())
        self.assertEqual((item["names"], item["settings"]),
                         (["FAKE walk's test", "FakeWalk"], ["site.setting.clinic_no", "user.setting.fake"]))

    def test_a_release_for_saved_records_still_reads_settings(self):
        self.install(self.package(release="2.0.0"))
        older = self.package(registration=aliases(names=["FAKE"]), settings=["site.setting.clinic_no"])
        self.refused("install", older, "--history", "--yes", says="with\n  --grant-setting site.setting.clinic_no\n")
        self.ok("install", older, "--history", "--grant-setting", "site.setting.clinic_no", "--yes")


class OpensTest(FormsTestCase):

    def test_reviewed_earlier_records(self):
        self.references["a" * 64] = formsdb.Reference("a" * 64, "fake-visit", "0.9.0", "FAKE", 3)
        self.refused("install", self.package(), self.package("fake-second"), "--opens", "a" * 64, "--yes",
                     says="install that package alone")
        self.assertIn("presents records of aaaaaaaaaaaa", self.ok("install", self.package(), "--opens", "a" * 64, "--yes"))
        # The next release must have been reviewed for them too.
        self.refused("install", self.package(release="1.1.0"), "--yes", says="repeat --opens")
        self.ok("install", self.package(release="1.1.0"), "--opens", "a" * 64, "--yes")


class PrintCorrectionTest(FormsTestCase):

    def setUp(self):
        super().setUp()
        self.first = self.package()
        self.install(self.first)
        self.digest = digest_of(self.first)
        self.next = self.package(release="1.0.1")

    def active_policy(self):
        return next(item for item in self.root.policy(self.root.current())
                    if item["state"] == "active" and item["id"] == "fake-visit")

    def test_explicit_grant_is_print_only_and_a_later_release_needs_a_new_decision(self):
        self.saved(self.first, records=2)
        before = self.root.current()
        command = ("install", self.next, "--print-correction", self.digest)
        output = self.ok(*command, "--dry-run")
        self.assertIn("print only", output)
        self.assertIn("1.0.0 via 1.0.1 (2 saved records)", output)
        self.assertEqual(self.root.current(), before)
        self.ok(*command, "--yes")
        self.assertEqual(self.active_policy()["printCorrections"], [self.digest])
        self.assertNotIn("opens", self.active_policy())
        self.assertIn("nothing to change", self.install(self.next))
        self.assertIn(f"corrected print for {self.digest}", self.ok("status"))
        self.assertIn("will no longer offer", self.install(self.package(release="1.0.2")))
        for item in self.root.policy(self.root.current()):
            self.assertNotIn("printCorrections", item)
        self.assertEqual(self.states()[("fake-visit", "1.0.0")], "history")

    def test_history_unknown_wrong_form_self_and_overlapping_grants_are_refused(self):
        other = self.package("fake-other")
        self.install(other)
        self.refused("install", self.next, "--print-correction", self.digest, "--history", "--yes",
                     says="--print-correction needs the package to be active")
        self.refused("install", self.next, other, "--print-correction", self.digest, "--yes",
                     says="decision about one package")
        self.refused("install", self.next, "--opens", self.digest, "--print-correction", self.digest, "--yes",
                     says="cannot target the same manifest")
        self.ok("remove", "fake-visit", "--revoke", "--yes")
        for value in (self.digest, digest_of(other), digest_of(self.next), "0" * 64):
            with self.subTest(digest=value):
                self.refused("install", self.next, "--print-correction", value, "--yes",
                             says="needs an earlier installed, non-revoked release")

    def test_a_revoke_also_clears_the_print_policy_across_rollback(self):
        self.install(self.next, "--print-correction", self.digest)
        with_grant = self.root.current()
        self.refused("install", self.next, "--opens", self.digest, "--yes",
                     says="cannot target the same manifest")
        self.ok("remove", "fake-visit", "--release", "1.0.0", "--revoke", "--yes")
        self.assertNotIn("printCorrections", self.active_policy())
        self.ok("rollback", with_grant, "--yes")
        self.assertNotIn("printCorrections", self.active_policy())
        self.assertEqual(self.states()[("fake-visit", "1.0.0")], "revoked")

    def test_a_reviewed_history_release_is_still_present_after_installation(self):
        self.install(self.next)
        self.settle()
        self.install(self.next, "--print-correction", self.digest)
        self.assertEqual(self.active_policy()["printCorrections"], [self.digest])
        self.assertEqual(self.states()[("fake-visit", "1.0.0")], "history")

    def test_pruning_an_unused_release_only_drops_its_own_mapping(self):
        self.install(self.next)
        second = self.saved(self.next, release="1.0.1")
        self.install(self.package(release="1.0.2"), "--print-correction", self.digest, "--print-correction", second)
        self.assertEqual(self.active_policy()["printCorrections"], sorted([self.digest, second]))
        self.settle()
        self.install(self.package("fake-other"))
        self.assertEqual(self.active_policy()["printCorrections"], [second])

    def test_carlos_can_reject_an_incompatible_report_without_changing_the_active_generation(self):
        self.application.problems.append("incompatible corrected print")
        before = self.root.current()
        self.refused("install", self.next, "--print-correction", self.digest, "--yes", says="incompatible")
        self.assertEqual(self.root.current(), before)


class RemoveTest(FormsTestCase):

    def test_records_stay_readable(self):
        directory = self.package()
        self.install(directory)
        self.saved(directory, 4)
        output = self.ok("remove", "fake-visit", "--yes")
        self.assertIn("4 records that were saved with it can still be opened", output)
        self.assertEqual(self.states(), {("fake-visit", "1.0.0"): "history"})
        self.refused("remove", "fake-visit", "--yes", says="is not an active form of this site")
        self.install(directory)
        self.assertEqual(self.active(), {"fake-visit": "1.0.0"})

    def test_a_revoked_release_comes_back_only_on_purpose(self):
        directory = self.package()
        self.install(directory)
        self.ok("remove", "fake-visit", "--revoke", "--yes")
        self.assertEqual(self.states(), {("fake-visit", "1.0.0"): "revoked"})
        self.refused("install", directory, "--yes", says="--unrevoke")
        self.ok("rollback", "--yes")
        self.assertEqual(self.states(), {("fake-visit", "1.0.0"): "revoked"})
        self.ok("install", directory, "--unrevoke", "--yes")
        self.assertEqual(self.active(), {"fake-visit": "1.0.0"})

    def test_an_unknown_form(self):
        self.refused("remove", "nothing", "--yes", says="nothing is not an active form")


class RollbackTest(FormsTestCase):

    def test_back_and_back_again(self):
        self.install(self.package())
        first = self.root.current()
        self.install(self.package(release="1.1.0"))
        second = self.root.current()
        self.install(self.package(release="1.2.0"))
        self.assertIn("fake-visit: 1.2.0 -> 1.1.0", self.ok("rollback", "--yes"))
        self.assertEqual(self.root.current(), second)
        self.ok("rollback", "--yes")
        self.assertEqual(self.root.current(), first)
        self.refused("rollback", "--yes", says="no earlier generation")

    def test_records_saved_in_the_meantime_stay_readable(self):
        self.install(self.package())
        newer = self.package(release="1.1.0")
        self.install(newer)
        self.saved(newer, 2, release="1.1.0")
        output = self.ok("rollback", "--yes")
        self.assertIn("2 saved records refer to it", output)
        self.assertEqual(self.states(), {("fake-visit", "1.0.0"): "active", ("fake-visit", "1.1.0"): "history"})
        self.assertEqual(len(self.root.names()), 3)
        self.refused("rollback", "--yes", says="no earlier generation")

    def test_without_the_database_every_release_comes_along(self):
        self.install(self.package())
        self.install(self.package(release="1.1.0"))
        self.references = None
        self.ok("rollback", "--yes")
        self.assertEqual(self.states(), {("fake-visit", "1.0.0"): "active", ("fake-visit", "1.1.0"): "history"})

    def test_a_named_generation(self):
        self.install(self.package())
        first = self.root.current()
        self.install(self.package(release="1.1.0"))
        self.install(self.package(release="1.2.0"))
        self.ok("rollback", first, "--yes")
        self.assertEqual(self.root.current(), first)
        self.refused("rollback", first, "--yes", says="already in use")
        self.refused("rollback", "20200101000000-" + "0" * 12, "--yes", says="there is no generation")
        self.refused("rollback", "../../etc", "--yes", says="there is no generation")

    def test_the_way_out_of_a_damaged_generation(self):
        self.install(self.package())
        first = self.root.current()
        self.install(self.package(release="1.1.0"))
        broken = self.root.current()
        with open(os.path.join(self.root.generation(broken), "policy.json"), "w", encoding="utf-8") as fh:
            fh.write("{")
        self.application.unavailable = "java is broken"
        self.ok("rollback", "--yes")
        self.assertEqual(self.root.current(), first)
        for content in ("", "nonsense\n"):
            with open(os.path.join(self.path, "CURRENT"), "w", encoding="utf-8") as fh:
                fh.write(content)
            self.ok("rollback", first, "--yes")
            self.assertEqual(self.root.current(), first)

    def test_dry_run(self):
        self.install(self.package())
        self.install(self.package(release="1.1.0"))
        before = tree(self.path)
        self.ok("rollback", "--dry-run")
        self.assertEqual(tree(self.path), before)


class DamageTest(FormsTestCase):

    def damage(self, name, form="fake-visit"):
        item = next(item for item in self.root.policy(name) if item["id"] == form)
        with open(os.path.join(self.root.generation(name), item["path"], "LICENSE.md"), "ab") as fh:
            fh.write(b"x")

    def test_a_damaged_package_is_replaced_by_the_same_package(self):
        directory = self.package()
        self.install(directory)
        self.damage(self.root.current())
        self.refused("install", self.package("fake-second"), "--yes", says="Install the same package again")
        self.assertIn("repair", self.install(directory))
        self.assertEqual(self.root.current(), self.root.names()[-1])
        self.install(self.package("fake-second"))

    def test_an_intact_copy_of_another_generation_is_used(self):
        self.install(self.package())
        self.install(self.package("fake-second"))
        self.damage(self.root.current())
        self.assertIn("from another generation", self.install(self.package("fake-third")))
        self.assertEqual(len(self.active()), 3)


class PruneTest(FormsTestCase):

    def test_needed_releases_stay(self):
        first = self.package()
        self.install(first)
        needed = self.root.current()
        self.install(self.package("fake-second"))
        self.settle()
        for release in ("1.1.0", "1.2.0", "1.3.0"):
            self.install(self.package(release=release))
        # Nothing referred to 1.0.0, so it was dropped. Now a restored database has a record of it.
        self.saved(first, 1)
        self.assertNotIn(("fake-visit", "1.0.0"), self.states())
        output = self.ok("prune", "--keep", "1", "--yes")
        self.assertIn("the only copy of 1 release", output)
        self.assertEqual(len(self.root.names()), 2)
        self.assertIsNotNone(self.root.find(digest_of(first)))
        self.assertNotEqual(self.root.names(), [needed])

    def test_only_a_confirmation_deletes(self):
        for release in ("1.0.0", "1.1.0", "1.2.0"):
            self.install(self.package(release=release))
        before = tree(self.path)
        self.ok("prune", "--keep", "1", "--dry-run")
        with mock.patch.object(provision, "_interactive", lambda: False):
            self.assertEqual(self.forms("prune", "--keep", "1"), forms.NOT_CONFIRMED)
        self.assertEqual(tree(self.path), before)
        self.assertIn("no generation to delete", self.ok("prune", "--yes"))
        self.ok("prune", "--keep", "1", "--yes")
        self.assertEqual(self.root.names(), [self.root.current()])

    def test_the_generation_in_use_is_never_deleted(self):
        self.install(self.package())
        first = self.root.current()
        self.install(self.package(release="1.1.0"))
        self.ok("rollback", "--yes")
        self.ok("prune", "--keep", "1", "--yes")
        self.assertIn(first, self.root.names())
        self.assertEqual(self.root.current(), first)


class ReportTest(FormsTestCase):

    def status(self, expected=0, *options):
        self.assertEqual(self.forms("status", "--json", *options), expected, self.output)
        return json.loads(self.output)

    def test_an_empty_installation_is_in_order(self):
        result = self.status()
        self.assertIsNone(result["generation"])
        self.assertEqual(result["problems"], [])

    def test_counts_and_a_missing_release(self):
        directory = self.package()
        self.install(directory)
        self.saved(directory, 7)
        result = self.status()
        self.assertEqual(result["records"], {"fake-visit": 7})
        self.assertEqual([entry["health"] for entry in result["packages"]], ["ok"])
        self.references["b" * 64] = formsdb.Reference("b" * 64, "fake-gone", "3.0.0", "FAKE", 2)
        result = self.status(1)
        self.assertEqual(result["missing"], [{"form": "fake-gone", "release": "3.0.0", "manifest": "b" * 64,
                                              "records": 2, "drafts": 0}])

    def test_an_unanswered_question_is_not_a_good_answer(self):
        self.install(self.package())
        self.references = None
        self.assertEqual(self.status(forms.INCOMPLETE)["problems"], [])
        self.references = {}
        self.application.unavailable = "no Java"
        self.assertEqual(self.status(forms.INCOMPLETE)["unknown"], ["no Java"])
        self.status(0, "--quick")

    def test_a_refused_and_an_unprotected_package_are_problems(self):
        self.install(self.package())
        self.application.refuse = {"fake-visit": ("INVALID", "too old")}
        self.assertEqual(self.status(1)["packages"][0]["health"], "INVALID")
        self.application.refuse = {}
        os.chmod(os.path.join(self.path, "CURRENT"), 0o666)
        self.assertIn("CURRENT", self.status(1)["problems"][0])

    def test_the_text_for_people(self):
        self.install(self.package())
        self.assertIn("fake-visit 1.0.0  0 records", self.ok("status"))
        output = self.ok("list-generations")
        self.assertIn(f"* {self.root.current()}  install", output)
        self.assertEqual(json.loads(self.ok("list-generations", "--json"))["generations"][0]["active"], 1)

    def test_verify_does_not_need_an_installation(self):
        output = self.ok("verify", self.package(operations=["measurement.latest@1"]))
        self.assertIn("fake-visit 1.0.0  AVAILABLE", output)
        self.assertIn("uses the operation measurement.latest@1", output)
        self.assertFalse(os.path.exists(self.path))
        self.application.refuse = {"fake-visit": ("INVALID", "question x is unknown")}
        self.assertEqual(self.forms("verify", self.package(name="again")), 1)
        self.assertIn("question x is unknown", self.output)


if __name__ == "__main__":
    unittest.main()

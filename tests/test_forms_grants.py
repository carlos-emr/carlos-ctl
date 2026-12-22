# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""`forms install --grants FILE`: permissions that somebody reviewed for exactly these packages."""

import hashlib
import json
import os
import unittest
from unittest import mock

from carlos_ctl import forms, formsdb, provision
from tests.forms_support import FormsTestCase, aliases, digest_of, source, tree


class GrantsFileTest(FormsTestCase):

    def setUp(self):
        super().setUp()
        self.first = self.package(registration=aliases("/form/formfake", names=["FAKE visit"], classes=["Fake"]),
                                  settings=["site.setting.clinic_no"])
        self.second = self.package("fake-second", storage={"backend": "mapped", "source": "fakeHistory"})
        self.known("fakeHistory")

    def known(self, key):
        self.sources[key] = formsdb.Source(key, f"FAKE {key}", source(key)["relations"], "append", "listed", "revisions",
                                           "carlos", [key])

    def entry(self, directory, **members):
        with open(os.path.join(directory, "manifest.json"), "rb") as fh:
            manifest = json.load(fh)
        return {"id": manifest["id"], "release": manifest["release"], "manifest": digest_of(directory), **members}

    def all_of_first(self, **members):
        return self.entry(self.first, **{"settings": ["site.setting.clinic_no"], "addresses": ["/form/formfake"],
                                         "names": ["FAKE visit", "Fake"], **members})

    def file(self, *entries, name="grants.json", **document):
        path = os.path.join(self.temporary, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"format": 1, "packages": list(entries), **document}, fh)
        return path

    def test_one_command_installs_reviewed_packages(self):
        path = self.file(self.all_of_first(), self.entry(self.second, sources=["fakeHistory"]),
                         self.entry(self.package("fake-third")))
        with open(path, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
        before = tree(self.path)
        shown = self.ok("install", "--grants", path, self.first, self.second, "--dry-run")
        self.assertEqual(tree(self.path), before)
        output = self.ok("install", self.first, self.second, "--grants", path, "--yes")
        for text in (shown, output):
            self.assertIn(f"{path} (sha256 {digest}) grants to 2 packages: 1 source, 1 setting, 1 address, 2 names. "
                          "Left out: 1 package that this command does not name\n", text)
            for line in ("may read and use the source fakeHistory", "may read the setting site.setting.clinic_no",
                         "answers the address /form/formfake", "answers to the name FAKE visit",
                         "answers to the name Fake"):
                self.assertIn(line + "\n", text)
        self.assertEqual({item["id"]: (item.get("sources"), item.get("addresses"))
                          for item in self.root.policy(self.root.current())},
                         {"fake-visit": (None, ["/form/formfake"]), "fake-second": (["fakeHistory"], None)})
        self.assertIn("nothing to change", self.ok("install", self.first, self.second, "--grants", path, "--yes"))

    def test_it_is_shown_before_the_question(self):
        path, current = self.file(self.all_of_first()), self.root.current()
        with mock.patch.object(provision, "_interactive", lambda: True), \
                mock.patch.object(provision, "_confirm", lambda question: print("QUESTION")):
            self.forms("install", self.first, "--grants", path)
        self.assertLess(self.output.index("answers the address /form/formfake"), self.output.index("QUESTION"))
        self.assertLess(self.output.index("grants to 1 package"), self.output.index("QUESTION"))
        self.assertEqual(self.root.current(), current)

    def test_a_grant_for_another_digest_is_refused(self):
        reviewed = self.entry(self.first)
        path, current = self.file(self.all_of_first()), self.root.current()
        changed = self.package(title="FAKE other", name="changed", settings=["site.setting.clinic_no"],
                               registration=aliases("/form/formfake", names=["FAKE visit"], classes=["Fake"]))
        newer = self.package(release="1.1.0")
        for package, release in ((changed, "1.0.0"), (newer, "1.1.0")):
            # Options for the same things do not make up for it: the file says that it was reviewed.
            output = self.refused("install", package, "--grants", path, "--yes",
                                  says=f"{path} was reviewed for fake-visit 1.0.0 with the sha256 {reviewed['manifest']}, "
                                       f"and this package is {release} with the sha256 {digest_of(package)}")
            self.assertNotIn("grants to", output)
        self.assertEqual(self.root.current(), current)

    def test_the_file_says_exactly_what_the_package_asks(self):
        path = self.file(self.all_of_first(addresses=["/form/formfake", "/logout"], names=["Fake", "FAKE visit", "x\u202ey"]))
        output = self.refused("install", self.first, "--grants", path, "--yes",
                              says="grants the address /logout to fake-visit, which does not ask for it")
        self.assertIn("grants the name x\ufffdy to fake-visit", output)
        path = self.file(self.all_of_first(names=["Fake"]))
        output = self.refused("install", self.first, "--grants", path, "--yes",
                              says="fake-visit 1.0.0: name FAKE visit\n")
        self.assertTrue(output.endswith("with\n  --grant-name 'FAKE visit'\n"), output)
        self.ok("install", self.first, "--grants", path, "--grant-name", "FAKE visit", "--yes")

    def test_a_file_for_something_else_is_refused(self):
        path = self.file(self.entry(self.second, sources=["fakeHistory"]))
        self.refused("install", self.first, "--grants", path, "--yes", says=f"{path} names no package of this command")
        wrong = {**self.all_of_first(), "release": "1.0.1"}
        self.refused("install", self.first, "--grants", self.file(wrong), "--yes",
                     says="calls fake-visit 1.0.0 the release 1.0.1")

    def test_several_files(self):
        one = self.file(self.all_of_first())
        two = self.file(self.entry(self.second, sources=["fakeHistory"]), name="two.json")
        both = self.file(self.all_of_first(), self.entry(self.second, sources=["fakeHistory"]), name="both.json")
        self.refused("install", self.first, self.second, "--grants", one, "--grants", both, "--yes",
                     says="fake-visit 1.0.0 is in more than one of these files")
        output = self.ok("install", self.first, self.second, "--grants", one, "--grants", two, "--yes")
        self.assertEqual(output.count(" grants to 1 package: "), 2)

    def test_an_update_needs_its_own_review(self):
        self.ok("install", self.first, "--grants", self.file(self.all_of_first()), "--yes")
        update = self.package(release="1.1.0", registration=aliases("/form/formfake", "/form/formfakenew"))
        addresses = ["/form/formfake", "/form/formfakenew"]
        output = self.ok("install", update, "--grants", self.file(self.entry(update, addresses=addresses)), "--yes")
        self.assertIn("answers the address /form/formfakenew (NEW)", output)
        self.assertNotIn("answers the address /form/formfake (NEW)", output)

    def test_a_release_for_saved_records_gets_no_address(self):
        self.install(self.package(release="2.0.0"))
        self.ok("install", self.first, "--history", "--grants", self.file(self.all_of_first()), "--yes")
        item, = [item for item in self.root.policy(self.root.current()) if item["state"] == "history"]
        self.assertEqual((item.get("settings"), item.get("addresses"), item.get("names")),
                         (["site.setting.clinic_no"], None, None))

    def test_verify_compares_a_file_with_the_packages(self):
        path = self.file(self.all_of_first())
        self.assertIn("asks for the address /form/formfake\n", self.ok("verify", self.first, "--grants", path))
        path = self.file(self.all_of_first(names=["Fake"]))
        self.assertEqual(self.forms("verify", self.first, "--grants", path), forms.PROBLEM)
        self.assertIn("asks for the name FAKE visit, which --grants does not give\n", self.output)
        path = self.file(self.all_of_first(sources=["fakeHistory"]))
        self.refused("verify", self.first, "--grants", path, says="grants the source fakeHistory to fake-visit")

    def test_packages_that_do_not_fit_this_site(self):
        """One repository can hold the forms of more than one province."""
        elsewhere = self.package("fake-west", storage={"backend": "mapped", "source": "fakeWest"})
        unknown = self.package("fake-gone", storage={"backend": "mapped", "source": "fakeGone"})
        self.known("fakeWest")
        path = self.file(self.all_of_first(), self.entry(elsewhere, sources=["fakeWest"]),
                         self.entry(unknown, sources=["fakeGone"]))
        item = formsdb.Source.item
        with mock.patch.object(formsdb.Source, "item", lambda entry: {
                **item(entry), **({"provinces": ["BC"]} if entry.key == "fakeWest" else {})}):
            packages = [self.first, elsewhere, unknown, "--grants", path]
            output = self.refused("install", *packages, "--yes", says="these packages do not fit this site")
            for reason in ("fake-west 1.0.0: its source fakeWest belongs to BC and not to this site\n",
                           "fake-gone 1.0.0: this site does not have the source fakeGone\n"):
                self.assertIn(reason, output)
                self.assertIn(reason, self.ok("install", *packages, "--fitting", "--dry-run"))
            self.assertIn("left out, because they do not fit this site: 2\n", self.output)
            self.assertIn("grants to 1 package: ", self.output)
            self.ok("install", *packages, "--fitting", "--yes")
            self.assertEqual(self.active(), {"fake-visit": "1.0.0"})
            self.refused("install", elsewhere, "--grants", path, "--fitting", "--yes", says="no package of this command fits")
        # A package that was changed after the review is refused even if it would be left out.
        changed = self.package("fake-gone", title="FAKE other", name="changed", storage={"backend": "mapped", "source": "fakeGone"})
        self.refused("install", self.first, changed, "--grants", path, "--fitting", "--yes", says="was reviewed for fake-gone")
        self.references = None
        self.refused("install", self.first, unknown, "--grants", path, "--fitting", "--yes", says="MariaDB did not answer")

    def test_a_malformed_file_is_refused(self):
        good = self.all_of_first()
        for entries, members, text in (
                ([], {}, "with at least one package"),
                ([good], {"note": "FAKE"}, "and no other"),
                ([good], {"format": 2}, "/format"),
                ([good], {"format": True}, "/format"),
                ([{**good, "opens": ["a" * 64]}], {}, "/packages/0 has the unknown member opens"),
                ([good, {**good, "x\u202ey": 1}], {}, "/packages/1 has the unknown member x\ufffdy"),
                ([{**good, "manifest": good["manifest"].upper()}], {}, "/packages/0/manifest"),
                ([{**good, "manifest": good["manifest"][:12]}], {}, "/packages/0/manifest"),
                ([{key: value for key, value in good.items() if key != "manifest"}], {}, "/packages/0"),
                ([{**good, "names": "Fake"}], {}, "/packages/0/names"),
                ([{**good, "names": ["Fake", "Fake"]}], {}, "/packages/0/names"),
                ([{**good, "addresses": ["https://example.org/"]}], {}, "/packages/0/addresses"),
                (["fake-visit"], {}, "/packages/0"),
                ([good, good], {}, "names a package twice")):
            with self.subTest(text, entries=entries):
                output = self.refused("install", self.first, "--grants", self.file(*entries, **members), "--yes", says=text)
                self.assertNotIn("\u202e", output)
        self.refused("install", self.first, "--grants", os.path.join(self.temporary, "none.json"), "--yes",
                     says="none.json: No such file")
        self.assertIsNone(self.root.current())


if __name__ == "__main__":
    unittest.main()

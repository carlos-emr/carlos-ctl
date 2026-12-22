# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""A change of the installed forms that stops at any step.

Every step of an install, rollback, inventory change and prune that changes the
disk is the last one once: a child process ends there, without any clean-up.
What it leaves behind must be a complete old or a complete new installation,
and the same command must then work.
"""

import os
import shutil
import unittest
from unittest import mock

from carlos_ctl import formsroot
from carlos_ctl.formsplan import Installed
from tests.forms_support import FormsTestCase, digest_of, tree

STOPPED = 77
_STEPS = frozenset({"mkdir", "chown", "chmod", "open", "fchown", "fchmod", "fsync", "rename", "unlink", "rmdir"})


class _Os:
    """The os module, ending the process instead of performing step number `last`."""

    def __init__(self, last):
        self.steps, self.last = 0, last

    def __getattr__(self, name):
        real = getattr(os, name)
        if name not in _STEPS:
            return real

        def step(*arguments, **options):
            self.steps += 1
            if self.steps == self.last:
                os._exit(STOPPED)
            return real(*arguments, **options)
        return step


class CrashTest(FormsTestCase):

    def run_until(self, last, *argv):
        """Run a command in a child process that ends at step `last`."""
        child = os.fork()
        if child == 0:
            status = 99
            try:
                proxy = _Os(last)
                with mock.patch.object(formsroot, "os", proxy), \
                        mock.patch.object(formsroot.shutil, "rmtree", lambda path, **_: _remove(proxy, path)):
                    status = self.forms(*argv)
                if status:
                    os.write(2, self.output.encode())
            finally:
                os._exit(status)
        return os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])

    def stop_everywhere(self, argv, check):
        """`check(finished)` runs after a stop at each step; the installation is reset in between."""
        saved = self.path + ".saved"
        if os.path.exists(self.path):
            shutil.copytree(self.path, saved)
        for last in range(1, 5000):
            status = self.run_until(last, *argv)
            self.assertIn(status, (0, STOPPED), f"step {last}")
            with self.subTest(step=last):
                check(status == 0)
            if status == 0:
                self.assertGreater(last, 10)
                return last - 1
            shutil.rmtree(self.path, ignore_errors=True)
            if os.path.exists(saved):
                shutil.copytree(saved, self.path)
        self.fail("the command never finished")

    def assertUsable(self, *allowed):
        """The generation in use is complete, undamaged and one of the expected ones."""
        installed = Installed.load(self.root)
        self.assertEqual(installed.damaged, {})
        self.assertIn({(item["id"], item["release"], item["state"]) for item in installed.items.values()}, allowed)
        if installed.name:
            self.assertEqual(self.root.unprotected(installed.name), [])
        return installed

    def test_first_install(self):
        directory = self.package()
        new = {("fake-visit", "1.0.0", "active")}

        def check(finished):
            if finished:
                self.assertUsable(new)
            else:
                self.assertUsable(set(), new)
                self.ok("install", directory, "--yes")
                self.assertUsable(new)
                self.assertNoLeftovers()

        self.stop_everywhere(["install", directory, "--yes"], check)

    def test_update(self):
        first, second = self.package(), self.package(release="1.1.0")
        self.install(first)
        old = {("fake-visit", "1.0.0", "active")}
        new = {("fake-visit", "1.0.0", "history"), ("fake-visit", "1.1.0", "active")}
        generation = self.root.current()
        before = tree(self.root.generation(generation))
        seen = set()

        def check(finished):
            installed = self.assertUsable(new) if finished else self.assertUsable(old, new)
            seen.add(installed.name == generation)
            # The generation that was in use is never touched, and nothing under a real name is incomplete.
            self.assertEqual(tree(self.root.generation(generation)), before)
            for name in self.root.names():
                self.assertEqual(Installed.load(self.root, name).damaged, {})
            self.ok("install", second, "--yes")
            self.assertUsable(new)
            self.assertNoLeftovers()
            self.assertEqual(self.root.before(self.root.current()), generation)

        self.stop_everywhere(["install", second, "--yes"], check)
        self.assertEqual(seen, {True, False})

    def test_plain_and_merged_rollback(self):
        first, second = self.package(), self.package(release="1.1.0")
        self.install(first)
        old = {("fake-visit", "1.0.0", "active")}
        self.install(second)
        new = {("fake-visit", "1.0.0", "history"), ("fake-visit", "1.1.0", "active")}

        def plain(finished):
            self.assertUsable(old) if finished else self.assertUsable(old, new)
            if Installed.load(self.root).active("fake-visit")["release"] == "1.1.0":
                self.ok("rollback", "--yes")
            self.assertUsable(old)

        self.stop_everywhere(["rollback", "--yes"], plain)
        shutil.rmtree(self.path)
        os.rename(self.path + ".saved", self.path)
        self.saved(second, release="1.1.0")
        merged = {("fake-visit", "1.0.0", "active"), ("fake-visit", "1.1.0", "history")}

        def with_records(finished):
            self.assertUsable(merged) if finished else self.assertUsable(new, merged)
            if Installed.load(self.root).active("fake-visit")["release"] == "1.1.0":
                self.ok("rollback", "--yes")
            self.assertUsable(merged)
            self.assertIsNotNone(self.root.find(digest_of(second)))

        self.stop_everywhere(["rollback", "--yes"], with_records)

    def test_prune(self):
        for release in ("1.0.0", "1.1.0", "1.2.0"):
            self.install(self.package(release=release))
        current = self.root.current()
        now = {(item["id"], item["release"], item["state"]) for item in self.root.policy(current)}

        def check(finished):
            self.assertEqual(self.root.current(), current)
            self.assertUsable(now)
            for name in self.root.names():
                self.assertEqual(Installed.load(self.root, name).damaged, {})
            self.ok("prune", "--keep", "1", "--yes")
            self.assertEqual(self.root.names(), [current])
            self.assertNoLeftovers()

        self.stop_everywhere(["prune", "--keep", "1", "--yes"], check)

    def assertNoLeftovers(self):
        self.assertEqual([name for name in os.listdir(os.path.join(self.path, "generations"))
                          if name.startswith(".")], [])
        self.assertEqual([name for name in os.listdir(self.path) if name.startswith(".")], [])


class DurabilityTest(FormsTestCase):
    """A power failure can lose what was not flushed, so the order of the flushes matters."""

    def test_everything_is_flushed_before_it_gets_its_name(self):
        flushed, events = set(), []

        def fsync(fd):
            path = os.readlink(f"/proc/self/fd/{fd}")
            flushed.add(path)
            events.append(("flush", path))
            os.fsync(fd)

        def rename(old, new):
            if os.path.isdir(old):
                expected = {old} | {os.path.join(parent, name) for parent, directories, files in os.walk(old)
                                    for name in directories + files}
            else:
                expected = {old}
            self.assertEqual(expected - flushed, set())
            events.append(("rename", new))
            os.rename(old, new)

        proxy = _Os(None)
        proxy.fsync, proxy.rename = fsync, rename
        with mock.patch.object(formsroot, "os", proxy):
            self.install(self.package())
        generation, current = self.root.generation(self.root.current()), os.path.join(self.path, "CURRENT")
        order = [events.index(event) for event in (
            ("rename", generation), ("flush", os.path.join(self.path, "generations")), ("rename", current))]
        self.assertLess(order[0], order[2])
        later = events[order[0]:]
        self.assertLess(later.index(("flush", os.path.join(self.path, "generations"))), later.index(("rename", current)))
        self.assertEqual(events[-1], ("flush", self.path))


def _remove(proxy, path):
    """shutil.rmtree with every removal as a step of its own."""
    for parent, directories, files in os.walk(path, topdown=False):
        for name in files:
            proxy.unlink(os.path.join(parent, name))
        for name in directories:
            proxy.rmdir(os.path.join(parent, name))
    proxy.rmdir(path)


if __name__ == "__main__":
    unittest.main()

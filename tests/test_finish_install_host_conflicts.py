# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""finish-install and the two things that kept a beta2 fresh install down.

A 2026.08.0-beta2 install on an Ubuntu 26.04 VM (carlos-emr/carlos#5439) met an
apache2 left over from an earlier web-stack setup on port 80, and a MariaDB whose
root@localhost had been given a password by that same setup, so root could not
reach it over the unix socket. The package configure now offers to stop the web
server and names the MariaDB cause; this is the repair the install points at, so
it does the same, at a terminal:

  * a root password with no socket login is put back to the distribution
    default (socket only, no MariaDB root password) after the operator confirms;
    the old password is typed to the mariadb client itself, never to this
    process, and is not kept;
  * another service on 80/443 is stopped after the operator confirms, through
    carlos-emr's shipped helper, which decides what may be stopped;
  * at boot, or with nobody at a terminal, nothing is changed: the cause is
    named and the install stays pending.

Run (from the repository root):
    python3 -m unittest discover -v -s tests -t .
"""

import contextlib
import io
import os
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from carlos_ctl import provision as p

ACCESS_DENIED = ("ERROR 1045 (28000): Access denied for user 'root'@'localhost' "
                 "(using password: NO)")
LOCKED = "ERROR 4151 (HY000): Access denied, this account is locked"


def completed(rc=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], rc, stdout, stderr)


class FinishInstallCase(unittest.TestCase):

    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.marker = os.path.join(self.tmp, "incomplete")
        with open(self.marker, "w") as fh:
            fh.write("reason=test\nreset_admin=false\ndemo_data=false\n")
        props = os.path.join(self.tmp, "properties")
        open(props, "w").close()
        for name, value in [("MARKER", self.marker),
                            ("SEED_SENTINEL", os.path.join(self.tmp, "seed")),
                            ("PROPERTIES", props),
                            ("LOCK", os.path.join(self.tmp, "lock")),
                            ("ROOT_MY_CNF", os.path.join(self.tmp, "my.cnf")),
                            ("START_VETO", p.Path(self.tmp, "veto"))]:
            self.stack.enter_context(mock.patch.object(p, name, value))
        self.addCleanup(self._release_lock)
        self.mocks = {}
        for owner, name, value in [
                (p, "need_root", None), (p, "_wait_for_db", True),
                (p.config, "load", types.SimpleNamespace(db_name="carlos", bind_ip="0.0.0.0")),
                (p.config, "cmd_init_config", 0), (p.config, "apply_nginx", 0),
                (p.dbops, "cmd_db_apply_settings", 0), (p.dbops, "cmd_db_users", 0),
                (p, "_table_count", 431), (p.dbops, "run_flyway", 0),
                (p.dbops, "cmd_db_migrate", 0), (p.dbops, "cmd_bootstrap_admin", 0),
                (p.dbops, "cmd_demo_data", 0), (p, "_report_drugref_seed", None),
                (p, "_o19_import_running", None), (p.util, "reset_emr_start_limit", None),
                (p.util, "which", "/usr/bin/logger"),
                (p, "run", completed()), (p, "_interactive", True),
                (p, "_host_conflicts", None),
                (p.dbops, "db_root", completed(1, stderr=ACCESS_DENIED)),
                (p.dbops, "db_root_ok", True)]:
            self.mocks[name] = self.stack.enter_context(
                mock.patch.object(owner, name, return_value=value))
        self.answers = []
        self.stack.enter_context(mock.patch("builtins.input", side_effect=self._input))

    def _input(self, prompt):
        self.prompts = getattr(self, "prompts", []) + [prompt]
        if not self.answers:
            raise AssertionError(f"unexpected prompt: {prompt}")
        return self.answers.pop(0)

    def _release_lock(self):
        if p._LOCK_HANDLE is not None:
            p._LOCK_HANDLE.close()
            p._LOCK_HANDLE = None

    def finish(self, argv=None):
        self._release_lock()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = p.cmd_finish_install(argv or [])
            except SystemExit as exc:
                rc = exc.code
        return rc, out.getvalue(), err.getvalue()

    def commands(self):
        return [c.args[0] for c in self.mocks["run"].call_args_list]

    def resets(self):
        return [c for c in self.commands() if c[:1] == ["mariadb"]]


class TestCdsRecovery(FinishInstallCase):

    def test_retries_after_config_under_the_lock_and_retains_marker_on_failure(self):
        helper = p.Path(self.tmp, "carlos-emr-cds-setup")
        helper.touch()

        def repair(cmd, **kwargs):
            if str(helper) in cmd:
                self.assertIsNotNone(p._LOCK_HANDLE)
                self.mocks["cmd_init_config"].assert_called_once()
                return completed(2)
            return completed()

        self.mocks["run"].side_effect = repair
        with mock.patch.object(p.util, "LIB", self.tmp):
            rc, out, err = self.finish(["--boot"])
            self.assertEqual(rc, 1, out + err)
            self.assertIn("CDS export setup failed", err)
            self.assertTrue(os.path.exists(self.marker))
            self.assertIn([str(helper), "repair-setup"], self.commands())
            self.mocks["cmd_db_apply_settings"].assert_not_called()
            self.mocks["run"].side_effect = None
            self.mocks["_table_count"].return_value = 0
            rc, out, err = self.finish(["--boot"])
            self.assertEqual(rc, 0, out + err)
            self.assertFalse(os.path.exists(self.marker))
            self.assertEqual(self.commands().count([str(helper), "repair-setup"]), 2)


class TestChartFilterDefaultsRecovery(FinishInstallCase):

    def test_does_not_clear_incomplete_state_when_the_shipped_migration_fails(self):
        helper = p.Path(self.tmp, "disable-chart-filters.py")
        helper.touch()
        self.mocks["run"].side_effect = lambda cmd, **kwargs: completed(1 if str(helper) in cmd else 0)

        with mock.patch.object(p, "CHART_FILTER_DEFAULTS", helper), mock.patch.object(p, "STATE", self.tmp):
            rc, out, err = self.finish()

        self.assertEqual(rc, 1, out + err)
        self.assertIn("chart filter defaults migration failed", err)
        self.assertTrue(os.path.exists(self.marker))
        self.mocks["cmd_init_config"].assert_called_once()
        self.mocks["cmd_db_apply_settings"].assert_not_called()
        matching = [cmd for cmd in self.commands() if str(helper) in cmd]
        self.assertEqual(matching, [[p.sys.executable, str(helper), p.PROPERTIES,
                                    os.path.join(self.tmp, ".legacy-chart-filters-disabled")]])


class TestRootPasswordFromAnEarlierSetup(FinishInstallCase):

    def setUp(self):
        super().setUp()
        self.mocks["_wait_for_db"].return_value = False

    def test_confirmed_reset_restores_socket_only_root_and_finishes(self):
        self.answers = ["y"]
        rc, out, err = self.finish()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.resets(), [["mariadb", "--protocol=socket", "--user=root",
                                          "--password", "-e", p._SOCKET_ONLY_ROOT]])
        self.assertFalse(os.path.exists(self.marker))
        self.assertIn("distribution default", out)
        # Recorded where the configure records its own changes to the host.
        self.assertTrue(any(c[:3] == ["logger", "-t", "carlos-emr"] for c in self.commands()))

    def test_the_password_goes_to_the_client_prompt_never_through_carlos_ctl(self):
        self.answers = ["y"]
        self.finish()
        reset = self.resets()[0]
        # --password with no value: the mariadb client asks on the terminal.
        self.assertIn("--password", reset)
        self.assertFalse(any(a.startswith(("--password=", "-p")) for a in reset))
        call = [c for c in self.mocks["run"].call_args_list if c.args[0][:1] == ["mariadb"]][0]
        self.assertNotIn("input", call.kwargs)
        self.assertNotIn("env", call.kwargs)
        self.assertNotIn("capture_output", call.kwargs)  # the client owns the terminal

    def test_the_reset_is_the_distribution_default_not_a_kept_password(self):
        self.assertEqual(p._SOCKET_ONLY_ROOT,
                         "ALTER USER root@localhost IDENTIFIED VIA unix_socket "
                         "OR mysql_native_password USING 'invalid'")

    def test_declined_reset_changes_nothing_and_stays_pending(self):
        self.answers = ["n"]
        rc, out, err = self.finish()
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.resets(), [])
        self.assertTrue(os.path.exists(self.marker))
        self.mocks["cmd_db_users"].assert_not_called()

    def test_an_accepted_reset_is_journaled_even_if_the_check_after_it_fails(self):
        self.answers = ["y"]
        self.mocks["db_root_ok"].return_value = False
        rc, out, err = self.finish()
        self.assertNotEqual(rc, 0)
        self.assertTrue(any(c[:3] == ["logger", "-t", "carlos-emr"] for c in self.commands()))

    def test_wrong_password_leaves_root_alone_and_fails(self):
        self.answers = ["y"]
        self.mocks["run"].side_effect = lambda cmd, **kw: completed(1 if cmd[:1] == ["mariadb"] else 0)
        rc, out, err = self.finish()
        self.assertNotEqual(rc, 0)
        self.assertIn("root was left as it is", err)
        self.mocks["cmd_db_users"].assert_not_called()

    def test_boot_never_asks_and_names_the_cause(self):
        self.mocks["_mariadb_cause"] = self.stack.enter_context(mock.patch.object(
            p, "_mariadb_cause", return_value="root@localhost was given a password"))
        rc, out, err = self.finish(["--boot"])
        self.assertNotEqual(rc, 0)
        self.assertFalse(getattr(self, "prompts", []))
        self.assertEqual(self.resets(), [])
        self.assertIn("root@localhost was given a password", err)

    def test_no_terminal_never_asks(self):
        self.mocks["_interactive"].return_value = False
        rc, out, err = self.finish()
        self.assertNotEqual(rc, 0)
        self.assertFalse(getattr(self, "prompts", []))
        self.assertEqual(self.resets(), [])

    def test_locked_root_is_not_offered_a_reset_it_cannot_take(self):
        self.mocks["db_root"].return_value = completed(1, stderr=LOCKED)
        rc, out, err = self.finish()
        self.assertNotEqual(rc, 0)
        self.assertFalse(getattr(self, "prompts", []))
        self.assertEqual(self.resets(), [])

    def test_a_password_still_stored_in_root_my_cnf_is_flagged(self):
        with open(p.ROOT_MY_CNF, "w") as fh:
            fh.write("[client]\nuser=root\npassword=old\n")
        self.answers = ["y"]
        rc, out, err = self.finish()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("still stores a MariaDB password", err)

    def test_without_a_known_cause_the_old_message_stands(self):
        self.mocks["_interactive"].return_value = False
        rc, out, err = self.finish()
        self.assertIn("Start it (systemctl status mariadb)", err)


class TestFrontDoorConflicts(FinishInstallCase):

    PLAN = ["will-stop: apache2.service (package apache2), on 0.0.0.0:80",
            "will-stop-unit: apache2.service",
            "blocked: docker-proxy (pid 4, docker.service) is listening on 0.0.0.0:443"]
    STOPPED = ["stopped: apache2.service (package apache2) was listening on 0.0.0.0:80, "
               "which the CARLOS front door needs; it is stopped and disabled"]

    def setUp(self):
        super().setUp()
        self.helper_calls = []

        def helper(*args):
            self.helper_calls.append(list(args))
            return list(self.PLAN if "--plan" in args else self.STOPPED)
        self.mocks["_host_conflicts"].side_effect = helper

    def test_terminal_confirmation_stops_the_service_before_nginx_is_applied(self):
        # init-config applies the front door itself, and with nginx running
        # and the site enabled it fails outright on a port it cannot bind; so
        # the conflict is offered before init-config, not just before the
        # final nginx step (review finding).
        order = []
        helper = self.mocks["_host_conflicts"].side_effect
        self.mocks["_host_conflicts"].side_effect = lambda *a: order.append(" ".join(a)) or helper(*a)
        self.mocks["cmd_init_config"].side_effect = lambda *a, **k: order.append("init-config") or 0
        self.mocks["apply_nginx"].side_effect = lambda *a, **k: order.append("nginx") or 0
        self.answers = ["y"]
        rc, out, err = self.finish()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.helper_calls, [["front-door", "--plan", "0.0.0.0"],
                                             ["front-door", "--approved", "apache2.service",
                                              "0.0.0.0"]])
        self.assertEqual(order, ["front-door --plan 0.0.0.0",
                                 "front-door --approved apache2.service 0.0.0.0",
                                 "init-config", "nginx"])
        self.assertIn("apache2.service (package apache2), on 0.0.0.0:80", out)
        self.assertIn("apache2.service (package apache2) was listening", out)
        self.assertTrue(any(c[:3] == ["logger", "-t", "carlos-emr"] for c in self.commands()))

    def _nginx_fails_while_the_port_is_held(self):
        # What the real nginx step does with apache2 still on port 80.
        self.mocks["apply_nginx"].side_effect = SystemExit(1)

    def test_declined_leaves_the_service_running_and_the_install_pending(self):
        self._nginx_fails_while_the_port_is_held()
        self.answers = ["n"]
        rc, out, err = self.finish()
        self.assertEqual(self.helper_calls, [["front-door", "--plan", "0.0.0.0"]])
        self.assertNotEqual(rc, 0)
        self.assertTrue(os.path.exists(self.marker))

    def test_boot_only_names_what_holds_the_ports_and_stays_pending(self):
        self._nginx_fails_while_the_port_is_held()
        rc, out, err = self.finish(["--boot"])
        self.assertFalse(getattr(self, "prompts", []))
        self.assertEqual(self.helper_calls, [["front-door", "--plan", "0.0.0.0"]])
        self.assertIn("apache2.service (package apache2)", err)
        self.assertIn("was not stopped", err)
        self.assertNotEqual(rc, 0)
        self.assertTrue(os.path.exists(self.marker))

    def test_a_blocker_it_will_not_stop_is_shown_before_the_question(self):
        seen_at_prompt = []
        self.mocks["_host_conflicts"].side_effect = None
        self.mocks["_host_conflicts"].return_value = list(self.PLAN)
        err = io.StringIO()

        def answer(prompt):
            seen_at_prompt.append(err.getvalue())
            return "n"
        with mock.patch("builtins.input", side_effect=answer), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            p._free_front_door("0.0.0.0", boot=False)
        self.assertIn("docker-proxy (pid 4, docker.service)", seen_at_prompt[0])

    def test_nothing_to_stop_asks_nothing(self):
        self.PLAN = ["blocked: docker-proxy (pid 4, docker.service) is listening on 0.0.0.0:443"]
        rc, out, err = self.finish()
        self.assertFalse(getattr(self, "prompts", []))
        self.assertEqual(len(self.helper_calls), 1)

    def test_the_stop_run_is_given_every_unit_the_question_listed(self):
        self.PLAN = ["will-stop: apache2.service (package apache2), on 0.0.0.0:80",
                     "will-stop-unit: apache2.service",
                     "will-stop: lighttpd.socket (package lighttpd) and the lighttpd.service "
                     "it starts, on [::]:443",
                     "will-stop-unit: lighttpd.socket",
                     "will-stop-unit: lighttpd.service"]
        self.answers = ["y"]
        self.finish()
        self.assertEqual(self.helper_calls[1],
                         ["front-door", "--approved",
                          "apache2.service lighttpd.socket lighttpd.service", "0.0.0.0"])

    def test_a_service_that_took_a_port_after_the_question_is_named_not_stopped(self):
        blocked = ("blocked: caddy (pid 5, caddy.service) is listening on 0.0.0.0:443, so nginx "
                   "cannot serve the CARLOS front door; it was not among the services approved "
                   "for stopping")
        self.STOPPED = self.STOPPED + [blocked]
        self.answers = ["y"]
        rc, out, err = self.finish()
        self.assertIn("caddy (pid 5, caddy.service)", err)
        self.assertNotIn("caddy", out)
        journal = [c for c in self.commands() if c[:3] == ["logger", "-t", "carlos-emr"]]
        self.assertTrue(any("front door: not stopped: caddy" in c[-1] for c in journal), journal)

    def test_a_helper_that_predates_approved_gets_the_run_it_supports(self):
        # carlos-emr before #6060 prints no will-stop-unit: lines and would
        # refuse --approved as a usage error, stopping nothing at all.
        self.PLAN = [line for line in self.PLAN if not line.startswith("will-stop-unit: ")]
        self.answers = ["y"]
        rc, out, err = self.finish()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.helper_calls, [["front-door", "--plan", "0.0.0.0"],
                                             ["front-door", "0.0.0.0"]])

    def test_an_older_carlos_emr_without_the_helper_behaves_as_before(self):
        self.mocks["_host_conflicts"].side_effect = None
        self.mocks["_host_conflicts"].return_value = None
        rc, out, err = self.finish()
        self.assertEqual(rc, 0, out + err)
        self.assertFalse(getattr(self, "prompts", []))
        self.mocks["apply_nginx"].assert_called_once()


class TestHelperAccess(unittest.TestCase):

    def test_missing_helper_is_none_not_an_error(self):
        with mock.patch.object(p, "HOST_CONFLICTS", "/nonexistent/carlos-emr-host-conflicts"):
            self.assertIsNone(p._host_conflicts("mariadb"))
            self.assertEqual(p._mariadb_cause(), "")

    def test_helper_lines_are_read_from_the_shipped_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = os.path.join(tmp, "carlos-emr-host-conflicts")
            with open(helper, "w") as fh:
                fh.write("#!/bin/sh\necho \"cause: because $1\"\n")
            os.chmod(helper, 0o755)
            with mock.patch.object(p, "HOST_CONFLICTS", helper):
                self.assertEqual(p._mariadb_cause(), "because mariadb")

    def _helper(self, tmp, body):
        helper = os.path.join(tmp, "carlos-emr-host-conflicts")
        with open(helper, "w") as fh:
            fh.write("#!/bin/sh\n" + body)
        os.chmod(helper, 0o755)
        return helper

    def test_a_helper_that_cannot_inspect_the_host_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = self._helper(tmp, "exit 2\n")
            err = io.StringIO()
            with mock.patch.object(p, "HOST_CONFLICTS", helper), contextlib.redirect_stderr(err):
                self.assertEqual(p._host_conflicts("front-door", "--plan", "0.0.0.0"), [])
            self.assertIn("could not inspect this host", err.getvalue())

    def test_a_helper_that_cannot_be_launched_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = self._helper(tmp, "")
            err = io.StringIO()
            with mock.patch.object(p, "HOST_CONFLICTS", helper), \
                    mock.patch.object(p, "run", side_effect=OSError(8, "Exec format error")), \
                    contextlib.redirect_stderr(err):
                self.assertIsNone(p._host_conflicts("front-door", "--plan", "0.0.0.0"))
                self.assertEqual(p._mariadb_cause(), "")
            self.assertIn("could not run", err.getvalue())

    def test_a_hung_helper_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = self._helper(tmp, "sleep 30\n")
            err = io.StringIO()
            with mock.patch.object(p, "HOST_CONFLICTS", helper), \
                    mock.patch.object(p, "HOST_CONFLICTS_TIMEOUT", 1), contextlib.redirect_stderr(err):
                self.assertIsNone(p._host_conflicts("mariadb"))
            self.assertIn("did not finish within 1 seconds", err.getvalue())

    def test_the_helper_path_is_carlos_emrs(self):
        self.assertEqual(p.HOST_CONFLICTS, "/usr/lib/carlos-emr/carlos-emr-host-conflicts")


if __name__ == "__main__":
    unittest.main()

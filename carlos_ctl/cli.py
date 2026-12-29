# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""carlos-ctl — administer a CARLOS EMR host installed from the carlos-emr
package.

The package's maintainer scripts call the same verbs an administrator does,
so provisioning logic exists in exactly one place: what dpkg-reconfigure runs
is what you can re-run by hand, and it behaves identically.

Verb names match carlos-podman's carlos-ctl wherever the two deployments
share a concept; see the package docstring in __init__.py.
"""

import os
import socket
import sys
from typing import List, Optional

from . import config, dbadopt, dbops, phones, provision, util, validate, waf
from .util import LIB, die, need_root, require_carlos_emr

_USAGE = """carlos-ctl — administration for a CARLOS EMR host

  carlos-ctl check                run the full deployment check (start here)
  carlos-ctl finish-install       finish an installation whose database
                                  provisioning did not run (idempotent; also
                                  runs itself at the next boot)
  carlos-ctl status               systemd status of the EMR and its timers
  carlos-ctl restart              restart the EMR (carlos-emr.service only;
                                  applies config changes, ~2 min to redeploy)
  carlos-ctl start / stop         start or stop the EMR (carlos-emr.service
                                  only; for other units use systemctl)

  carlos-ctl db [args]            SQL shell on the EMR database as root
                                  (interactive with no args; -e/redirects
                                  pass through, e.g. carlos-ctl db < f.sql)
  carlos-ctl db-info              show the schema migration state
  carlos-ctl db-validate          verify the schema matches the deployed WAR
  carlos-ctl db-migrate           apply pending migrations (BACK UP FIRST)
                                  Stop CARLOS first when phone conversion is
                                  enabled. --local-area-code NNN completes
                                  seven-digit phone numbers.
  carlos-ctl db-baseline          adopt an existing pre-Flyway (OSCAR 19 /
                                  OpenO) database: reconcile the live schema
                                  up to the genesis the stamp asserts, prepare
                                  the adopted data for the forward migrations,
                                  then stamp (--dry-run to see the plan;
                                  --stamp-only to run only Flyway baseline,
                                  skipping history repair, reconciliation,
                                  and seed/billing data preparation)
  carlos-ctl db-repair            fix flyway_schema_history after a failure
  carlos-ctl db-apply-settings    restart MariaDB if it is not running the
                                  settings in the CARLOS drop-in
  carlos-ctl db-dump              consistent dump to stdout
  carlos-ctl db-rename-schema     move every table of one schema into another
                                  and drop the emptied source (idempotent;
                                  the oscar -> carlos default-rename catch-up)
  carlos-ctl db-users             (re)create the databases and accounts
  carlos-ctl demo-data            load the fictitious demonstration dataset
                                  into an EMPTY, freshly migrated database
                                  (NEVER for production systems)
                                  Stop CARLOS first when phone conversion is
                                  enabled. Refuses a database with patients.
  carlos-ctl phone-convert        convert every stored phone and fax number to
                                  E.164 (BACK UP FIRST; stop CARLOS first;
                                  --dry-run to see the counts, changing
                                  nothing, and does not need CARLOS stopped;
                                  --local-area-code NNN completes
                                  seven-digit numbers)

  carlos-ctl forms                install and check native form packages:
                                  status, verify, install, remove, rollback,
                                  list-generations, prune, inventory apply
                                  and convert-engine. A change needs no
                                  restart; see carlos-ctl forms --help

  carlos-ctl cds-import           bulk OntarioMD CDS XML/ZIP/directory import
                                  with dry run, opt-in merge and durable
                                  status/resume/cancel/report operations
  carlos-ctl cds-export           durable OntarioMD CDS export jobs
                                  with foreground or detached submission,
                                  status/resume/cancel/report/download
  carlos-ctl cds-export setup-status   check the installed export folders, key and time zone
  carlos-ctl cds-export repair-setup   provision missing setup without replacing existing keys

  carlos-ctl cert status          what certificate is being served
  carlos-ctl cert selfsigned      (re)generate the self-signed certificate
  carlos-ctl cert acme <email>    switch to a Let's Encrypt certificate
  carlos-ctl cert manual          adopt a certificate you placed yourself
  carlos-ctl cert-renew           what the twice-daily timer runs

  carlos-ctl waf status           ModSecurity engine state and file locations
  carlos-ctl waf tail [lines]     show recent WAF blocks, readable
  carlos-ctl waf reload           apply edited exclusion/policy files
  carlos-ctl waf detect-only      stop blocking (triage only — see warning)
  carlos-ctl waf blocking         resume blocking

  carlos-ctl backup full          take a backup now
  carlos-ctl backup verify        restore the newest backup into a scratch db
  carlos-ctl backup status        when backups and drills last succeeded
  carlos-ctl backup snapshots     list what is in the repository
  carlos-ctl backup restic <args> raw restic against the configured repository

  carlos-ctl init-config          re-render + APPLY configuration from
                                  carlos-emr.env (nginx reload, cert refresh)
  carlos-ctl bootstrap-admin      reset the seeded administrator credential
  carlos-ctl rotate               rotate every generated database password
  carlos-ctl logs [args]          journalctl -u carlos-emr

Clinic migration from OSCAR 19 (experimental — review output before
clinical use):
  carlos-ctl import-o19 (experimental)
                                  import an OSCAR 19 clinic backup into a
                                  STOCK initial deploy: --bundle FILE (or
                                  --dump/--documents/--properties),
                                  --admin-user NAME; see --help for the
                                  --accept sign-off flags and --dry-run
                                  (--local-area-code NNN completes seven-digit
                                  phone numbers)
  carlos-ctl o19-preflight (experimental)
                                  stage a dump and run the go/no-go
                                  feasibility check only;
                                  --write-standalone FILE writes the
                                  standalone assessment script to copy to
                                  the OSCAR 19 server

Decommissioning:
  carlos-ctl destroy-data --confirm <server-name>
                                  DESTROY the clinical record on this host.
                                  Removing the package never does this; this
                                  is the only supported way, and it makes you
                                  type the host's own name back to it.

Configuration — the loop is: edit the file, then run the verb beside it:
  /etc/carlos-emr/carlos-emr.env       site settings -> carlos-ctl init-config
  /etc/carlos-emr/carlos.properties    app config    -> carlos-ctl restart
  /etc/carlos-emr/backup.env           backups       -> next timer run; prove
                                                        with carlos-ctl backup full
  /etc/carlos-emr/modsecurity/         WAF policy    -> carlos-ctl waf reload
  /etc/carlos-emr/tomcat/              Tomcat        -> carlos-ctl restart

Full documentation: man carlos-ctl, /usr/share/doc/carlos-emr/README.Debian
"""


def _cmd_status(argv) -> int:
    # Propagate systemctl's own verdict: an inactive service must not read as
    # exit 0 to a script wrapping this verb.
    rc = util.run(["systemctl", "--no-pager", "--lines=0", "status",
                   "carlos-emr.service", "nginx.service", "mariadb.service"]).returncode
    print("\ntimers:")
    util.run(["systemctl", "--no-pager", "list-timers", "carlos-emr*"])
    return rc


def _cmd_lifecycle(verb: str) -> int:
    # Thin passthroughs so day-two administration has one entry point.
    # `restart` is what applies carlos-emr.env and carlos.properties changes;
    # expect ~2 minutes for the webapp to redeploy. These verbs manage
    # carlos-emr.service only: silently discarding arguments once turned
    # 'carlos-ctl restart nginx' into a restart of the EMR — the opposite of
    # what was asked — which is why they sit in _NO_ARGUMENT_VERBS and the
    # dispatcher refuses anything after them before this runs.
    need_root(verb)
    if verb in ("start", "restart"):
        _refuse_start_during_o19_import(verb)
        # An operator asking for a restart is never a crash loop; clear the
        # start-rate counter so systemd cannot refuse it. See
        # util.reset_emr_start_limit for why this is needed and why it does not
        # weaken crash-loop protection.
        util.reset_emr_start_limit()
    # No shell is involved: a fixed program and an argv list, with verb already
    # limited by the dispatcher to the service verbs.
    os.execvp("systemctl", ["systemctl", verb, "carlos-emr.service"])  # nosec B606
    raise AssertionError("unreachable: execvp replaces the process")


O19_GUARD = os.path.join(LIB, "carlos-emr-o19-guard")


def _refuse_start_during_o19_import(verb: str) -> None:
    """Refuse `start`/`restart` while an OSCAR 19 import is in progress.

    carlos-emr.service already consults the same guard as ExecCondition=,
    so systemctl would not start the EMR either -- but it reports a
    condition failure as a clean exit 0 and a silent "condition failed"
    in the journal, which an operator at the terminal would read as
    "started". Run the shipped guard here first so the refusal, with its
    remedy, lands on the terminal. The guard is the single predicate; this
    function only relays its verdict. A host without the guard file (a
    build that predates it) falls through to systemctl unchanged.
    """
    if not os.path.exists(O19_GUARD):
        return
    verdict = util.run([O19_GUARD], capture_output=True)
    if verdict.returncode == 0:
        return
    detail = (verdict.stderr or "").strip()
    die(f"'{verb}' refused: an OSCAR 19 import is in progress and "
        f"carlos-emr must stay stopped until it finishes "
        f"(see: sudo carlos-ctl import-o19 --help, --resume / --cleanup)"
        + (f"\n{detail}" if detail else ""))


def _cmd_cert(argv) -> int:
    need_root("cert")
    # No shell is involved: the packaged helper by absolute path, and the
    # operator's own arguments passed through as an argv list.
    os.execv(os.path.join(LIB, "carlos-emr-cert"),  # nosec B606
             [os.path.join(LIB, "carlos-emr-cert")] + list(argv))
    raise AssertionError("unreachable: execv replaces the process")


def _cmd_cert_renew(argv) -> int:
    # Aligned with the podman verb name; the timer calls the helper directly.
    need_root("cert-renew")
    # No shell is involved: the packaged helper by absolute path, fixed argv.
    os.execv(os.path.join(LIB, "carlos-emr-cert"),  # nosec B606
             [os.path.join(LIB, "carlos-emr-cert"), "renew"])
    raise AssertionError("unreachable: execv replaces the process")


def _backed_up_files():
    """The paths in the newest snapshot of the files, or None."""
    cp = util.run(["runuser", "-u", "carlos-backup", "--", os.path.join(LIB, "carlos-emr-backup"), "restic", "ls",
                   "latest", "--tag", "files", "--host", socket.gethostname().split(".")[0] + "-carlos"],
                  capture_output=True)
    return cp.stdout if cp.returncode == 0 else None


def _cmd_backup(argv) -> int:
    """`full` is the podman-aligned name; `run` stays as a compat spelling.

    full and verify go THROUGH THE SYSTEMD UNITS, not runuser: the units
    carry CAP_DAC_READ_SEARCH (the application creates some document
    directories 0700, and without the capability a manual run silently
    skipped them — restic exit 3 — while the nightly timer succeeded, which
    is exactly the sort of "works at night, fails by hand" split that erodes
    trust in the tool). Driving the same unit also means a manual run and a
    timer run are byte-for-byte the same code path. The read-only verbs
    (status/snapshots/restic) run as the backup user directly — they only
    touch the repository carlos-backup owns."""
    need_root("backup")
    sub = list(argv) or ["status"]
    if sub[0] in ("full", "run"):
        util.log("running the nightly backup unit (journalctl -u carlos-emr-backup -f to watch)")
        rc = util.run(["systemctl", "start", "carlos-emr-backup.service"]).returncode
        if rc == 0:
            util.log("backup complete")
        else:
            util.warn("the backup FAILED — journalctl -u carlos-emr-backup -n 50")
        return rc
    if sub[0] == "verify":
        util.log("running the restore-drill unit "
                 "(journalctl -u carlos-emr-backup-verify -f to watch)")
        rc = util.run(["systemctl", "start", "carlos-emr-backup-verify.service"]).returncode
        if rc != 0:
            util.warn("the restore drill FAILED — journalctl -u carlos-emr-backup-verify -n 50")
            return rc
        # The records load; their forms are in the other snapshot. An older
        # carlos-emr does not put them there.
        from . import forms
        if not forms.check_drill(_backed_up_files):
            return 1
        util.log("restore drill passed")
        return 0
    # No shell is involved: runuser drops to the backup account and runs the
    # packaged helper, with the operator's own arguments passed through as an
    # argv list.
    os.execvp("runuser", ["runuser", "-u", "carlos-backup", "--",  # nosec B606
                          os.path.join(LIB, "carlos-emr-backup")] + sub)
    raise AssertionError("unreachable: execvp replaces the process")


def _cmd_logs(argv) -> int:
    # No shell is involved: the operator's own journalctl options, as an argv list.
    os.execvp("journalctl", ["journalctl", "-u", "carlos-emr.service"] + list(argv))  # nosec B606
    raise AssertionError("unreachable: execvp replaces the process")


def _o19import():
    """The importer, imported lazily: the o19 modules load the schema
    manifest carlos-emr ships (a megabyte of JSON) — that cost belongs to
    the two import verbs, not to every `carlos-ctl status`. A manifest
    that cannot be read (carlos-emr too old to ship one, or a format this
    CLI does not know) is one clear line here, not an ImportError
    traceback from inside the package."""
    from . import o19manifest
    try:
        from . import o19import
    except o19manifest.ManifestError as exc:
        die(str(exc))
    return o19import


def _cmd_import_o19(argv) -> int:
    return _o19import().cmd_import_o19(argv)


def _cmd_o19_preflight(argv) -> int:
    return _o19import().cmd_o19_preflight(argv)


def _cmd_cds_import(argv) -> int:
    # Keep CDS parser/probe setup out of unrelated administration commands.
    from . import cdsimport
    return cdsimport.cmd_cds_import(argv)


def _cmd_forms(argv) -> int:
    from . import forms
    return forms.cmd_forms(argv)


def _cmd_cds_export(argv) -> int:
    from . import cdsexport
    return cdsexport.cmd_cds_export(argv)


_VERBS = {
    "check": validate.cmd_check,
    "finish-install": provision.cmd_finish_install,
    "status": _cmd_status,
    "db": dbops.cmd_db,
    "db-dump": dbops.cmd_db_dump,
    "db-rename-schema": dbops.cmd_db_rename_schema,
    "db-users": dbops.cmd_db_users,
    "db-migrate": dbops.cmd_db_migrate,
    "db-info": dbops.make_flyway_cmd("info"),
    "db-validate": dbops.make_flyway_cmd("validate"),
    "db-baseline": dbadopt.cmd_db_baseline,
    "db-repair": dbops.make_flyway_cmd("repair"),
    "db-apply-settings": dbops.cmd_db_apply_settings,
    "demo-data": dbops.cmd_demo_data,
    "phone-convert": phones.cmd_phone_convert,
    "cds-import": _cmd_cds_import,
    "cds-export": _cmd_cds_export,
    "forms": _cmd_forms,
    "cert": _cmd_cert,
    "cert-renew": _cmd_cert_renew,
    "waf": waf.cmd_waf,
    "backup": _cmd_backup,
    "init-config": config.cmd_init_config,
    "bootstrap-admin": dbops.cmd_bootstrap_admin,
    "rotate": dbops.cmd_rotate,
    "destroy-data": dbops.cmd_destroy_data,
    "import-o19": _cmd_import_o19,
    "o19-preflight": _cmd_o19_preflight,
    "logs": _cmd_logs,
    "restart": lambda argv: _cmd_lifecycle("restart"),
    "start": lambda argv: _cmd_lifecycle("start"),
    "stop": lambda argv: _cmd_lifecycle("stop"),
}


# Verbs that take no arguments at all. Anything after one of these is a
# mistake — a typo, or `--help` asked of a verb that has no options — and
# running the verb anyway is the wrong answer: `carlos-ctl bootstrap-admin
# --help` reset a tester's freshly set administrator password because the
# flag was silently discarded. Verbs with their own option parsing (import-o19,
# destroy-data, backup, db, ...) answer for their arguments themselves.
_NO_ARGUMENT_VERBS = frozenset({
    "bootstrap-admin", "cert-renew", "check", "db-apply-settings",
    "db-dump", "db-info", "db-repair",
    "db-validate", "init-config", "restart", "rotate", "start", "status",
    "stop",
})


def _verb_usage(verb: str) -> str:
    """The lines of the usage text that describe one verb: its own line plus
    the indented continuation lines under it. A line that lists alternatives
    ("carlos-ctl start / stop") describes each of them."""
    lines = []
    for line in _USAGE.splitlines():
        # The verb column ends at the first double space before the description.
        head = line[len("  carlos-ctl "):].split("  ", 1)[0] if line.startswith("  carlos-ctl ") else ""
        # "start / stop" lists alternatives; "import-o19 (experimental)" and
        # "destroy-data --confirm <server-name>" carry a note or arguments
        # after the verb, so the first token is matched too
        names_verb = verb in [name.strip() for name in head.split(" / ")] \
            or head.split(" ", 1)[0] == verb
        if names_verb or (lines and line.startswith(" " * 34)):
            lines.append(line)
        elif lines:
            break
    return "\n".join(lines) or f"  carlos-ctl {verb}"


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if os.environ.get("CARLOS_CTL_INVOKED_AS") == "carlosctl":
        print("carlos-ctl: note: 'carlosctl' is the old name; use 'carlos-ctl' "
              "(matching the carlos-podman tool). This alias keeps working.",
              file=sys.stderr)
    if not args or args[0] in ("-h", "--help", "help"):
        print(_USAGE)
        return 0
    verb, rest = args[0], args[1:]
    handler = _VERBS.get(verb)
    if handler is None:
        die(f"unknown command: {verb} (try: carlos-ctl --help)")
    if verb in _NO_ARGUMENT_VERBS and rest:
        # Help only when it is the whole argument list: 'check --help extra'
        # is a mistake too, and a mistake is never run or waved through.
        if rest in (["-h"], ["--help"], ["help"]):
            print(f"usage:\n{_verb_usage(verb)}\n\n'{verb}' takes no arguments.")
            return 0
        die(f"'{verb}' takes no arguments (got: {' '.join(rest)})\n"
            f"usage:\n{_verb_usage(verb)}")
    # Every verb administers the carlos-emr package's files (its config,
    # helpers, state, webapp): on a host where that package is not
    # installed -- carlos-ctl is separate and outlives `apt remove
    # carlos-emr` -- say so in one line instead of failing on whichever
    # missing file the verb reaches first. After the argument gates, so a
    # mistyped command is still answered as a mistyped command, and never
    # for --help: a help request on a host without carlos-emr is answered
    # from this file's own usage table, because the verbs' fuller help
    # lives behind that package's files (import-o19 builds its parser
    # after loading the manifests carlos-emr ships, cert and backup are
    # the package's helper scripts) and would fail instead of helping.
    if verb in ("cds-import", "cds-export"):
        # This parser is shipped by the CLI, not the application. It answers
        # full help without an installed WAR, validates arguments first, and
        # maps missing/incompatible deployment to its documented runtime exit 2.
        pass
    elif rest in (["-h"], ["--help"], ["help"]):
        if not util.carlos_emr_installed():
            print(f"usage:\n{_verb_usage(verb)}\n\n"
                  f"(carlos-emr is not installed on this host; the full "
                  f"help for '{verb}' is available once it is)")
            return 0
    else:
        require_carlos_emr(verb)
    try:
        return int(handler(rest) or 0)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

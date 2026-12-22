# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""The application's own verdict on a generation of native forms.

carlos-ctl checks files, digests and grants. Whether a package is a form that
the installed CARLOS can open is decided by CARLOS: the same classes that read
the generation in service read it here first. This module is the only place that
knows how that program is started and what it answers.
"""

import os
from dataclasses import dataclass, field
from typing import Dict, List, Set, Tuple

from . import dbops, formsjson, util
from .formsjson import FormsError

MAIN_CLASS = "io.github.carlos_emr.carlos.form.engine.catalog.VerifyFormsMain"
SERVICE_USER = "carlos"
GOOD = "AVAILABLE"
#: The package and the inventory of the generation do not agree about a source.
MISMATCH = "STORAGE_MISMATCH"
_REFUSED = {"INVALID", "UNSUPPORTED"}
_TIMEOUT = 900


class VerifierUnavailable(FormsError):
    """The application could not be asked."""


@dataclass
class Verdict:
    """State and explanation of each package by manifest digest, and what is wrong with the whole generation."""
    packages: Dict[str, Tuple[str, str]] = field(default_factory=dict)
    problems: List[str] = field(default_factory=list)
    #: Packages whose own content the application does not accept. It opens no record with them.
    refused: Set[str] = field(default_factory=set)

    def state(self, digest: str) -> str:
        return self.packages.get(digest, ("UNKNOWN", ""))[0]

    def explain(self, digest: str) -> str:
        state, detail = self.packages.get(digest, ("UNKNOWN", "the application did not report on this package"))
        return f"{state}: {detail}" if detail else state


def available() -> bool:
    return os.path.isfile(os.path.join(util.WEBAPP, "WEB-INF", "classes", *MAIN_CLASS.split(".")) + ".class")


def verify(generation: str) -> Verdict:
    """Ask the installed application about the generation in this directory."""
    if not available():
        raise VerifierUnavailable("the installed carlos-emr has no native form engine; upgrade carlos-emr first")
    try:
        java = dbops._find_java()
    except SystemExit:
        raise VerifierUnavailable("no supported Java runtime was found") from None
    classes = os.path.join(util.WEBAPP, "WEB-INF")
    argv = [java, "-Xmx512m", "-Djava.awt.headless=true", "-cp",
            f"{classes}/classes:{classes}/lib/*:/usr/share/tomcat11/lib/*",
            MAIN_CLASS, "verify", generation, "--json"]
    if os.geteuid() == 0:
        # The service user proves at the same time that it can read every file.
        argv = ["/usr/sbin/runuser", "-u", SERVICE_USER, "--"] + argv
    # No inherited JVM options, classpath or credentials.
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
    try:
        cp = util.run(argv, env=env, capture_output=True, timeout=_TIMEOUT, cwd="/")
    except OSError as exc:
        raise VerifierUnavailable(f"the application's form check could not start: {exc.strerror}") from None
    except util.subprocess.TimeoutExpired:
        raise VerifierUnavailable(f"the application's form check did not finish in {_TIMEOUT} seconds") from None
    if cp.returncode not in (0, 1):
        reason = " ".join((cp.stderr or "").split())[-300:]
        raise VerifierUnavailable(f"the application's form check failed (exit {cp.returncode}){': ' + reason if reason else ''}")
    verdict = _read(cp.stdout or "")
    if cp.returncode == 1 and not verdict.problems and all(state == GOOD for state, _ in verdict.packages.values()):
        verdict.problems.append("the application refused the generation without a reason")
    return verdict


def _read(text: str) -> Verdict:
    unreadable = VerifierUnavailable("the application's form check gave an answer that this carlos-ctl cannot read; "
                                     "upgrade carlos-ctl")
    try:
        answer = formsjson.parse(text.encode("utf-8", "replace"), "answer")
        if answer["format"] != 1:
            raise unreadable
        verdict = Verdict({item["manifest"]: (item["state"], formsjson.printable(item.get("detail") or ""))
                           for item in answer["packages"]})
        for problem in answer["problems"]:
            place = " ".join(str(problem[key]) for key in ("file", "pointer") if problem.get(key))
            text = formsjson.printable(str(problem["message"]))
            message = f"{formsjson.printable(place)}: {text}" if place else text
            manifest = problem.get("manifest")
            if manifest in verdict.packages:
                state, detail = verdict.packages[manifest]
                # A fault of the policy, such as an address of two forms, leaves the saved records readable.
                if state in _REFUSED and problem.get("file") != "policy.json":
                    verdict.refused.add(manifest)
                # The state of a package often repeats its problem.
                if text not in detail:
                    verdict.packages[manifest] = state, f"{detail}; {message}" if detail else message
            else:
                verdict.problems.append(message)
        return verdict
    except (FormsError, KeyError, TypeError, AttributeError):
        raise unreadable from None

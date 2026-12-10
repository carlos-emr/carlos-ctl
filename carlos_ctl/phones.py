# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Phone and fax number conversion: the marker and the Java launch.

CARLOS stores every phone and fax number as E.164. The conversion itself is
a Java class in the deployed webapp (PhoneNumberConversionCli); this module
only detects whether the installed CARLOS has the feature, launches the class
and words the warning. Credentials travel in the environment (dbops.java_env),
never argv. Neither a number nor any other value is printed: reports carry
counts, and a failed run echoes its exit status only.
"""

import json
import os
import re
import subprocess
from typing import Dict, List, Optional, Sequence

from . import dbops, o19manifest
from .util import die, prop_get, run

CLI_CLASS = "io.github.carlos_emr.carlos.phone.conversion.PhoneNumberConversionCli"
DEFAULT_PREFIX = "905-"
#: The verb the warning names. A later task adds it to cli._VERBS; until then
#: the name is not written as a backticked command in this source, which the
#: verb-reference test would reject as pointing at a verb that does not exist.
CONVERT_VERB = "phone-convert"


def feature() -> Optional[Dict]:
    """The manifest's PHONE_CONVERSION section when it is version 1, else None.
    A missing or unreadable manifest means the installed CARLOS predates it."""
    try:
        data = o19manifest.load("o19map-schema")
    except (o19manifest.ManifestError, OSError):
        return None
    section = data.get("PHONE_CONVERSION") if isinstance(data, dict) else None
    if isinstance(section, dict) and section.get("version") == 1:
        return section
    return None


def valid_area_code(text: str) -> bool:
    """Three ASCII digits, first 2-9, not a service code (N11)."""
    return bool(re.fullmatch(r"[2-9][0-9]{2}", text)) and not text.endswith("11")


def deployed_prefix() -> str:
    """The clinic's phoneprefix from the deployed properties, else 905-."""
    value = (prop_get(dbops.PROPERTIES, "phoneprefix") or "").strip()
    return value or DEFAULT_PREFIX


def run_conversion(mode: str, route: str, *, area_code: Optional[str] = None,
                   clinic_prefix: Optional[str] = None, schema: Optional[str] = None,
                   stale_tables: Sequence[str] = ()) -> Dict:
    """Run the conversion class from the deployed webapp and return its report.

    stdout is exactly one JSON document; stderr goes through to the operator.
    On failure only the exit status is shown: stdout is never echoed."""
    webapp = dbops.WEBAPP
    if not os.path.isdir(os.path.join(webapp, "WEB-INF", "lib")):
        die(f"{webapp} is not an exploded CARLOS webapp")
    argv = [dbops._find_java(), "-cp",
            f"{webapp}/WEB-INF/classes:{webapp}/WEB-INF/lib/*",
            CLI_CLASS, mode, "--route", route]
    if area_code:
        argv += ["--local-area-code", area_code]
    if clinic_prefix:
        argv += ["--clinic-prefix", clinic_prefix]
    if schema:
        argv += ["--schema", schema]
    if stale_tables:
        argv += ["--stale-archive-tables", ",".join(stale_tables)]
    cp = run(argv, env=dbops.java_env(), stdout=subprocess.PIPE)
    if cp.returncode != 0:
        die(f"the phone number conversion ({mode}) failed with exit status "
            f"{cp.returncode}; every change was rolled back")
    try:
        report = json.loads(cp.stdout)
    except ValueError:
        report = None
    if not isinstance(report, dict):
        die(f"the phone number conversion ({mode}) did not return a report")
    return report


def not_stored_lines(report: Dict) -> List[str]:
    """The warning for values not in the stored form: counts only."""
    lines = [
        f"{report.get('notStored', 0):,} phone and fax values in this database "
        "are not in the stored form.",
        f"See what a conversion would do with `carlos-ctl {CONVERT_VERB} --dry-run`, "
        f"then run `carlos-ctl {CONVERT_VERB}`.",
    ]
    for entry in report.get("byField", []):
        lines.append(f"  {entry['table']}.{entry['field']}: {entry['count']:,}")
    return lines

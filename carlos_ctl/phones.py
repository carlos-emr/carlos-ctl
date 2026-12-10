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
from .o19host import Host
from .util import die, log, need_root, prop_get, run, warn

CLI_CLASS = "io.github.carlos_emr.carlos.phone.conversion.PhoneNumberConversionCli"
DEFAULT_PREFIX = "905-"
#: natural key of the tables the conversion adds rows to (phone_preference and
#: phoneComment in demographicExt), for counting rows with no staging twin
ADDED_ROW_KEYS = {"demographicExt": ["demographic_no", "key_val"]}


def feature() -> Optional[Dict]:
    """The manifest's PHONE_CONVERSION section when it is version 1, else None.
    A missing or unreadable manifest means the installed CARLOS predates it."""
    try:
        data = o19manifest.load("o19map-schema")
    except o19manifest.ManifestError:
        # No manifest directory at all is a CARLOS that predates the feature:
        # silent. A directory whose manifest cannot be used is worth one short
        # line (never its contents, which can name paths and values).
        if os.path.isdir(o19manifest.manifest_dir()):
            warn("the OSCAR 19 import manifest could not be used, so the "
                 "installed CARLOS is treated as having no phone conversion")
        return None
    except FileNotFoundError:
        return None
    except OSError:
        warn("the phone conversion marker could not be read, so the installed "
             "CARLOS is treated as having no phone conversion")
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


def bundle_prefix(properties: Optional[Dict]) -> str:
    """The clinic's phoneprefix from the import bundle's parsed
    oscar.properties, else 905-."""
    value = ((properties or {}).get("phoneprefix") or "").strip()
    return value or DEFAULT_PREFIX


def stale_tables(section: Dict, tables: Dict) -> List[str]:
    """The contact tables an import replaces with the clinic's copy.

    These are the tables of the marker's contact_columns, contact_keys and
    whole_columns whose manifest class is not `merge`: a merge-class table
    (property) keeps CARLOS's own rows, so archive rows of earlier runs for
    it are still true. A table the manifest does not know is never copied
    by an import and is left out. Order is first appearance, no repeats."""
    found: List[str] = []
    for name in ("contact_columns", "contact_keys", "whole_columns"):
        for table in section.get(name) or {}:
            entry = tables.get(table)
            if entry is None or entry.get("class") == "merge":
                continue
            if table not in found:
                found.append(table)
    return found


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
    count = report.get("notStored")
    if not isinstance(count, int) or isinstance(count, bool):
        die("the phone number conversion report is malformed (no notStored count)")
    lines = [
        f"{count:,} phone and fax values in this database "
        "are not in the stored form.",
        "See what a conversion would do with `carlos-ctl phone-convert --dry-run`, "
        "then run `carlos-ctl phone-convert`.",
    ]
    for entry in report.get("byField", []):
        try:
            lines.append(f"  {entry['table']}.{entry['field']}: {entry['count']:,}")
        except (KeyError, TypeError, ValueError):
            die("the phone number conversion report is malformed (a byField entry)")
    return lines


def cmd_phone_convert(argv) -> int:
    """Convert every stored phone and fax number to E.164 (or preview it)."""
    dry_run = False
    area_code: Optional[str] = None
    args = list(argv)
    while args:
        arg = args.pop(0)
        if arg in ("-h", "--help", "help"):
            from . import cli  # late: cli imports this module
            print(cli._verb_usage("phone-convert"))
            return 0
        elif arg == "--dry-run":
            dry_run = True
        elif arg == "--local-area-code":
            if not args:
                die("--local-area-code needs a three digit area code")
            area_code = args.pop(0)
        elif arg.startswith("--local-area-code="):
            area_code = arg.split("=", 1)[1]
        else:
            die(f"unknown option: {arg}")

    need_root("phone-convert")
    if feature() is None:
        die("the installed CARLOS has no phone conversion; upgrade CARLOS first")
    if area_code is not None and not valid_area_code(area_code):
        die("--local-area-code: not an area code (three digits, first 2-9, "
            "and not a service code such as 911)")
    if not dry_run:
        refusal = Host().app_running_refusal()
        if refusal:
            die(f"{refusal}; stop CARLOS before converting (carlos-ctl stop)")
    if dbops.run_flyway("validate") != 0:
        die("the schema is not fully migrated (flyway validate failed above); "
            "run `carlos-ctl db-migrate` first")

    mode = "dry-run" if dry_run else "convert"
    if not dry_run:
        warn("this rewrites every phone and fax number in the database. Take a "
             "database backup first (carlos-ctl backup full); the originals are "
             "also kept in the phone_number_original table.")
    report = run_conversion(mode, "operator-command", area_code=area_code,
                            clinic_prefix=deployed_prefix())
    print_summary(report, dry_run)
    return 0


def warn_not_stored(report: Dict) -> None:
    """One warning naming the values still not in the stored form."""
    warn("\n".join(not_stored_lines(report)))


def summary_lines(report: Dict, dry_run: bool) -> List[str]:
    """Counts, table and field names and reasons only: never a value or an
    identifier."""
    lines = [("would change" if dry_run else "changed")
             + f" {report.get('changed', 0):,} values"]
    for title, key in (("by kind", "byKind"), ("by fix", "byFix")):
        counts = report.get(key)
        if isinstance(counts, dict):
            for name, count in counts.items():
                lines.append(f"  {title} {name}: {count}")
    for title, key in (("emptied", "emptied"), ("added", "addedRows")):
        counts = report.get(key)
        if isinstance(counts, dict):
            for name, count in counts.items():
                lines.append(f"  {title} {name}: {count}")
    if "zerosOrX" in report:
        lines.append(f"  zeros or X: {report['zerosOrX']}")
    for entry in report.get("skipped") or []:
        try:
            lines.append(f"  skipped {entry['table']}.{entry['field']}: {entry['reason']}")
        except (KeyError, TypeError):
            die("the phone number conversion report is malformed (a skipped entry)")
    lines.append(f"  seven-digit phone numbers: {report.get('sevenDigit', 0)}")
    lines.append(f"  phoneprefix: {report.get('clinicPrefix', '')}")
    return lines


def print_summary(report: Dict, dry_run: bool) -> None:
    """Shared by phone-convert, the db-baseline dry-run report and the
    import step."""
    for line in summary_lines(report, dry_run):
        log(line)
    not_stored = report.get("notStored")
    if (not dry_run and isinstance(not_stored, int)
            and not isinstance(not_stored, bool) and not_stored > 0):
        warn_not_stored(report)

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
from contextlib import nullcontext
from typing import Dict, List, Optional, Sequence, Tuple

from . import dbops, o19manifest
from .o19host import Host
from .util import die, log, need_root, prop_get, run, warn

CLI_CLASS = "io.github.carlos_emr.carlos.phone.conversion.PhoneNumberConversionCli"
DEFAULT_PREFIX = "905-"
#: (key column, value column) of the key/value tables the marker names in
#: `contact_keys`, `notes_keys` and `added_row_keys`: the archive's
#: `field_name` is the key, and the value column is what the step changes
KEY_VALUE_COLUMNS = {"demographicExt": ("key_val", "value"),
                     "property": ("name", "value")}
#: archive kinds whose value was NOT changed (the spec's kinds table): the
#: stored value must still be the copy's own, whatever value_after holds
UNCHANGED_KINDS = ("left", "noted")
#: the name P7's row count gives the ledger of the rows the step added
STEP = "phone conversion"


def feature(*, for_write: bool = False) -> Optional[Dict]:
    """The manifest's PHONE_CONVERSION section when it is version 1, else None.
    A missing directory can predate conversion. A broken manifest cannot
    establish that a migration or data load will skip conversion."""
    try:
        data = o19manifest.load("o19map-schema")
    except (o19manifest.ManifestError, OSError) as exc:
        if isinstance(exc, (o19manifest.ManifestError, FileNotFoundError)):
            try:
                os.lstat(o19manifest.manifest_dir())
            except FileNotFoundError:
                return None
            except OSError:
                # Absence is unconfirmed. Handle it as an unreadable
                # manifest below, including the refusal on a write.
                pass
        if for_write:
            die("Cannot read the installed phone conversion manifest. Repair it before proceeding.")
        warn("the phone conversion marker could not be read, so the installed "
             "CARLOS is treated as having no phone conversion")
        return None
    section = data.get("PHONE_CONVERSION") if isinstance(data, dict) else None
    if isinstance(section, dict) and type(section.get("version")) is int and section["version"] == 1:
        return section
    if for_write and (not isinstance(data, dict) or "PHONE_CONVERSION" in data):
        die("Unsupported phone conversion marker. Check the installed CARLOS and carlos-ctl versions.")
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


def stale_tables(section: Dict, tables: Dict, staged: set) -> List[str]:
    """The contact tables an import replaces with the clinic's copy.

    P4 leaves the target's seed in place when a directory is absent from
    staging. Those originals and the ones for merged rows still apply.
    Use the canonical table names after P4's case normalization."""
    found: List[str] = []
    for name in ("contact_columns", "contact_keys", "whole_columns", "notes_columns", "notes_keys"):
        for table in section.get(name) or {}:
            if table not in staged or tables.get(table, {}).get("class") != "copy":
                continue
            if table not in found:
                found.append(table)
    return found


def run_conversion(mode: str, route: str, *, area_code: Optional[str] = None,
                   schema: Optional[str] = None,
                   staging_login: Optional[Tuple[str, str]] = None,
                   statement_timeout: int = 0, lock_fds: Sequence[int] = (),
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
    if schema:
        argv += ["--schema", schema]
    if stale_tables:
        argv += ["--stale-archive-tables", ",".join(stale_tables)]
    if staging_login is not None:
        if mode != "dry-run" or route != "import" or not schema:
            die("a staging login can only be used to preview an import")
        env = dbops.java_env(staging=(schema, *staging_login))
    else:
        env = dbops.java_env()
    if route == "import":
        # MariaDB Connector/J applies sessionVariables when opening the connection.
        env["FLYWAY_URL"] += f"&sessionVariables=max_statement_time%3D{int(statement_timeout)}"
    cp = run(argv, env=env, stdout=subprocess.PIPE, pass_fds=tuple(lock_fds))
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
    if type(count) is not int or count < 0:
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


def require_stopped() -> None:
    """The application must be stopped before a bulk phone rewrite."""
    refusal = Host().app_running_refusal()
    if refusal:
        die(f"{refusal} Stop CARLOS before converting (carlos-ctl stop).")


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
    with nullcontext() if dry_run else dbops.database_write("phone-convert"):
        if not dry_run:
            require_stopped()
        if dbops.run_flyway("validate") != 0:
            die("the schema is not fully migrated (flyway validate failed above); "
                "run `carlos-ctl db-migrate` first")

        mode = "dry-run" if dry_run else "convert"
        if not dry_run:
            warn("this rewrites every phone and fax number in the database. Take a "
                 "database backup first (carlos-ctl backup full); the originals are "
                 "also kept in the phone_number_original table.")
        report = run_conversion(mode, "operator-command", area_code=area_code)
    print_summary(report, dry_run)
    return 0


def warn_not_stored(report: Dict) -> None:
    """One warning naming the values still not in the stored form."""
    warn("\n".join(not_stored_lines(report)))


def summary_lines(report: Dict, dry_run: bool,
                  prefix: Optional[str] = None) -> List[str]:
    """Counts, table and field names and reasons only: never a value or an
    identifier. `prefix` is the clinic's phoneprefix as the caller knows it
    (the import passes its bundle's); by default the deployed one. The
    conversion no longer reports it."""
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
    lines.append(f"  phoneprefix: {deployed_prefix() if prefix is None else prefix}")
    return lines


def print_summary(report: Dict, dry_run: bool,
                  prefix: Optional[str] = None) -> None:
    """Shared by phone-convert, the db-baseline dry-run report and the
    import step."""
    for line in summary_lines(report, dry_run, prefix):
        log(line)
    not_stored = report.get("notStored")
    if (not dry_run and isinstance(not_stored, int)
            and not isinstance(not_stored, bool) and not_stored > 0):
        warn_not_stored(report)


# ---------------------------------------------------------------------------
# what the import's verification (o19import._row_parity, phase P7) is told
# ---------------------------------------------------------------------------
#
# The step rewrote contact values in the target after the copy and archived
# each original in the marker's archive table, one row per column value of
# the run. P7's value checks expect, for a value that has such a row, the
# row's "after"; a second check shows each row's "before" is the value the
# copy wrote. Together: what is stored is either what the copy wrote or the
# recorded conversion of exactly that. The SQL here names tables, columns
# and counts only: no value is ever read into Python or reported.

def _literal(text: str) -> str:
    from .util import sql_escape
    return "'{0}'".format(sql_escape(str(text)))


def _binary_text(expr: str) -> str:
    """`expr` as utf8mb4 bytes: equality with no collation, so case,
    accents and a trailing space all count."""
    return "BINARY CONVERT({0} USING utf8mb4)".format(expr)


def _exact_text(expr: str) -> str:
    """`expr` as a utf8mb4 string under an EXPLICIT binary collation, so a
    CASE mixing it with the copy's own expression (latin1 staging, another
    utf8mb4 collation) never raises an illegal mix of collations."""
    return "CONVERT({0} USING utf8mb4) COLLATE utf8mb4_bin".format(expr)


def table_fields(section: Dict) -> Dict[str, Dict[str, List[str]]]:
    """`{table: {"columns": [...], "keys": [...]}}` from the marker: the
    columns the step changes (contact, whole and notes columns) and, for a
    key/value table, the keys whose value it changes.

    A key/value table this module has no columns for is refused (ValueError)
    rather than left out: a marker naming one is a CARLOS this carlos-ctl
    cannot verify, and saying so beats a check that quietly does less."""
    out: Dict[str, Dict[str, List[str]]] = {}
    for name in ("contact_columns", "whole_columns", "notes_columns"):
        for table, columns in (section.get(name) or {}).items():
            spec = out.setdefault(table, {"columns": [], "keys": []})
            spec["columns"] += [c for c in columns if c not in spec["columns"]]
    for name in ("contact_keys", "notes_keys"):
        for table, keys in (section.get(name) or {}).items():
            if table not in KEY_VALUE_COLUMNS:
                raise ValueError("{0}: the phone conversion marker names keys of a "
                                 "table whose key and value columns carlos-ctl does "
                                 "not know".format(table))
            spec = out.setdefault(table, {"columns": [], "keys": []})
            spec["keys"] += [k for k in keys if k not in spec["keys"]]
    for table, spec in out.items():
        if spec["keys"] and KEY_VALUE_COLUMNS[table][1] in spec["columns"]:
            raise ValueError("{0}: the phone conversion marker names {1} both as "
                             "a column and as the value of its keys".format(
                                 table, KEY_VALUE_COLUMNS[table][1]))
    return out


def _archive_ref(dst_schema: str, arch_table: str) -> str:
    from .o19etl import ident
    return "{0}.{1}".format(ident(dst_schema), ident(arch_table))


def _run_rows(run_id: int, table: str) -> str:
    """The archive rows `a` of this run for `table`, by the leading columns
    of the archive's (run_id, table_name, field_name, row_key) index."""
    return ("a.run_id = {0} AND a.table_name = {1} AND BINARY a.table_name = {1}"
            .format(int(run_id), _literal(table)))


def _field_in(names: Sequence[str]) -> str:
    return "CAST(a.field_name AS BINARY) IN ({0})".format(
        ", ".join(_literal(n) for n in names))


def _copied_note_key(key_expr: str, key_info: dict, note_keys: Sequence[str]) -> str:
    """Java looks up existing notes with the native key column's collation
    and archives the marker spelling even when the stored key differs."""
    from .o19etl import target_key_expr
    return ("(BINARY a.kind = 'note-added' AND a.field_name IN ({0}) AND {1} "
            "AND {2} = {3})").format(", ".join(_literal(k) for k in note_keys),
                                     _field_in(note_keys), key_expr,
                                     target_key_expr("a.field_name", key_info))


def _copied_key_field(section: Dict, table: str, key_expr: str, key_info: dict,
                      archive_field_info: Optional[dict] = None) -> str:
    """Contact keys are byte-exact. An existing notes key follows the
    destination's native comparison, with its text checked by the caller."""
    from .o19etl import target_key_expr
    matches = []
    contacts = (section.get("contact_keys") or {}).get(table)
    if contacts:
        exact = "{0} = {1} AND {2}".format(
            _binary_text("a.field_name"), _binary_text(key_expr), _field_in(contacts))
        if archive_field_info is not None:
            exact = "a.field_name = {0} AND {1}".format(
                target_key_expr(key_expr, archive_field_info), exact)
        matches.append(exact)
    notes = (section.get("notes_keys") or {}).get(table)
    if notes:
        matches.append(_copied_note_key(key_expr, key_info, notes))
    return "(" + " OR ".join(matches) + ")"


def post_copy(section: Dict, run_id: int, arch_table: str, *,
              dst_schema: str, dst_keys: Dict[str, Sequence[str]],
              dst_info: Dict[str, Dict[str, dict]]) -> Dict[str, Tuple[str, Dict]]:
    """The value checks' `post_copy` for the import's run: per table,
    `("FALSE", {column: (condition, value)})`, each column a pair whose
    condition is "this run archived this column of this row" and whose
    value is that archive row's `value_after`.

    The archive row is read by `run_id`, `table_name`, `field_name` and
    `row_key` (the row's primary key as text) and is any kind but `run`
    and the kinds that leave the value unchanged (`left`, `noted`): for
    those the check keeps expecting the copy's own value. For a key/value
    table one pair, on the value column, reads the row whose `field_name`
    is the row's own key and one the marker names.

    The conditions read the LIVE row `d`, which is what the archive names:
    in the copy class `d` is the staging row's id-intact twin, and in the
    merge class (`property`) it is the only side that has the id the
    conversion saw -- the merge renumbered the clinic's rows, and the seed
    check has no staging row at all. Contact keys match byte for byte.
    Copied note keys follow the native lookup used by the conversion.

    `dst_keys` and `dst_info` are the target's introspection
    (`o19etl.primary_key_columns`, `o19etl.introspect_columns`). A table
    the target lacks is left out (the copy checks skip it too); a contact
    table without a one-column primary key raises ValueError, because its
    archive rows cannot name a row."""
    from .o19etl import ident, target_key_expr
    arch_cols = dst_info.get(arch_table)
    if not arch_cols or not {"row_key", "field_name"} <= set(arch_cols):
        raise ValueError("the target has no {0} table to verify the phone "
                         "conversion against".format(arch_table))
    arch = _archive_ref(dst_schema, arch_table)
    kinds = ", ".join(_literal(k) for k in ("run",) + UNCHANGED_KINDS)
    out: Dict[str, Tuple[str, Dict]] = {}
    for table, spec in sorted(table_fields(section).items()):
        cols = dst_info.get(table)
        if not cols:
            continue
        key = list(dst_keys.get(table) or ())
        if len(key) != 1:
            raise ValueError("{0}: the phone conversion's archive names a row by "
                             "a one-column primary key, which this table does "
                             "not have".format(table))
        row = "CAST(d.{0} AS CHAR)".format(ident(key[0]))
        row_match = ("a.row_key = {0} AND {1} = {2}".format(
            target_key_expr(row, arch_cols["row_key"]),
            _binary_text("a.row_key"), _binary_text(row)))

        def pair(field_match: str):
            where = "{0} AND {1} AND {2} AND a.kind NOT IN ({3})".format(
                _run_rows(run_id, table), field_match, row_match, kinds)
            return ("EXISTS (SELECT 1 FROM {0} a WHERE {1})".format(arch, where),
                    _exact_text("(SELECT a.value_after FROM {0} a WHERE {1})"
                                .format(arch, where)))

        replacements = {}
        for column in spec["columns"]:
            if column in cols:
                replacements[column] = pair(
                    "a.field_name = {0} AND BINARY a.field_name = {0}".format(
                        _literal(column)))
        if spec["keys"]:
            key_col, value_col = KEY_VALUE_COLUMNS[table]
            if key_col in cols and value_col in cols:
                live_key = "d.{0}".format(ident(key_col))
                replacements[value_col] = pair(_copied_key_field(
                    section, table, live_key, cols[key_col], arch_cols["field_name"]))
        if replacements:
            out[table] = ("FALSE", replacements)
    return out


def archived_original_mismatch_sql(table: str, entry: dict, src_schema: str,
                                   dst_schema: str, run_id: int, *,
                                   section: Dict, key: Sequence[str],
                                   src_cols: Dict[str, dict],
                                   dst_cols: Dict[str, dict],
                                   repaired: Optional[set] = None,
                                   archive_schema: Optional[str] = None) -> str:
    """Counts the run's archive rows for `table` whose `value_before` is not
    exactly (bytes, NULL-safe) the value the import wrote in that row's
    column before the conversion ran.

    `entry` is the value checks' entry (`o19etl.value_check_entry`), so the
    expected value is the copy's own expression (`o19etl.written_expr`)
    over the staged row with the archive row's key. For the merge class
    (`property`) a seed row's value is the pre-merge snapshot's and an
    appended row's is the merge's expression over the staging row the id
    map pairs it with. For a key/value table the staged row must also hold
    the archive row's key. A row with no staged counterpart expects NULL,
    which is what a note-added row of a comment the step created holds.

    Only the fields the marker names are read: a change to any other field
    is not expected by `post_copy`, so the copy check already fails it."""
    from .o19etl import (ident, idmap_table, preseed_table, required_fallback, target_key_expr,
                         written_expr)
    spec = table_fields(section).get(table)
    if spec is None:
        raise ValueError("{0}: not a table the phone conversion changes".format(table))
    key = list(key)
    if len(key) != 1:
        raise ValueError("{0}: the phone conversion's archive names a row by a "
                         "one-column primary key, which this table does not "
                         "have".format(table))
    pk = key[0]
    copied = set(entry.get("cols") or ())
    arch = _archive_ref(dst_schema, section.get("archive_table")
                        or "phone_number_original")
    kv = KEY_VALUE_COLUMNS.get(table) if spec["keys"] else None

    def same_key(alias_value: str, key_col: str) -> str:
        return " AND " + _copied_key_field(section, table, alias_value, dst_cols.get(key_col, {}))

    def by_row(alias: str, cols: Dict[str, dict]) -> str:
        return "{0}.{1} = {2} AND {3} = {4}".format(
            alias, ident(pk), target_key_expr("a.row_key", cols.get(pk, {})),
            _binary_text("CAST({0}.{1} AS CHAR)".format(alias, ident(pk))),
            _binary_text("a.row_key"))

    def written(col: str) -> Optional[str]:
        if col not in dst_cols:
            return None
        if col not in copied:
            # Keep this expression inside the staged-row lookup. A newly
            # inserted note has no source row and still has a NULL original.
            info = dst_cols[col]
            default = info.get("default")
            return _literal(default) if default is not None else (required_fallback(info) or "NULL")
        return written_expr(entry, col, dst_cols, repaired, archive_schema)

    if entry.get("class") == "merge":
        surrogate = entry.get("surrogate_pk")
        if surrogate != pk or not archive_schema:
            raise ValueError("{0}: a merged table's archived originals are paired "
                             "through its id map, which this table does not "
                             "have".format(table))
        seed = "{0}.{1} p".format(ident(archive_schema), ident(preseed_table(table)))
        staged = ("{0}.{1} s JOIN {2}.{3} m ON m.old_id <=> s.{4}".format(
            ident(src_schema), ident(table), ident(archive_schema),
            ident(idmap_table(table)), ident(pk)))
        appended_row = ("m.new_id = {0} AND {1} = {2}".format(
            target_key_expr("a.row_key", dst_cols.get(pk, {})),
            _binary_text("CAST(m.new_id AS CHAR)"), _binary_text("a.row_key")))

        def held(col: str, key_col: Optional[str] = None) -> str:
            seed_where = by_row("p", dst_cols) + (
                same_key("p." + ident(key_col), key_col) if key_col else "")
            value = written(col)
            key_value = written(key_col) if key_col else None
            if value is None or (key_col and key_value is None):
                clinic = "NULL"
            else:
                clinic = "(SELECT {0} FROM {1} WHERE {2}{3})".format(
                    value, staged, appended_row,
                    same_key(key_value, key_col) if key_col else "")
            return ("CASE WHEN EXISTS (SELECT 1 FROM {0} WHERE {1}) THEN {2} "
                    "ELSE {3} END".format(
                        seed, by_row("p", dst_cols),
                        _exact_text("(SELECT p.{0} FROM {1} WHERE {2})".format(
                            ident(col), seed, seed_where)),
                        _exact_text(clinic)))
    else:
        def held(col: str, key_col: Optional[str] = None) -> str:
            value = written(col)
            key_value = written(key_col) if key_col else None
            if value is None or (key_col and key_value is None):
                return _exact_text("NULL")
            return _exact_text("(SELECT {0} FROM {1}.{2} s WHERE {3}{4})".format(
                value, ident(src_schema), ident(table), by_row("s", src_cols),
                same_key(key_value, key_col) if key_col else ""))

    branches = ["WHEN BINARY a.field_name = {0} THEN {1}".format(
        _literal(col), held(col)) for col in spec["columns"]]
    if kv:
        otherwise = held(kv[1], kv[0])
    else:
        otherwise = "NULL"
    expected = ("CASE {0} ELSE {1} END".format(" ".join(branches), otherwise)
                if branches else otherwise)
    mismatch = "a.kind <> 'run' AND NOT ({0} <=> {1})".format(
        _binary_text("a.value_before"), _binary_text(expected))
    note_keys = (section.get("notes_keys") or {}).get(table)
    if note_keys:
        # A missing staged note legitimately yields NULL. It cannot excuse
        # an unrelated archive kind whose before-image also happens to be NULL.
        mismatch = "({0}) OR ({1} AND NOT (BINARY a.kind <=> 'note-added'))".format(
            mismatch, _field_in(note_keys))
    return "SELECT COUNT(*) FROM {0} a WHERE {1} AND {2} AND ({3})".format(
        arch, _run_rows(run_id, table), _field_in(spec["columns"] + spec["keys"]), mismatch)


def archived_original_parity(query, section: Dict, run_id: int,
                             src_schema: str, dst_schema: str,
                             archive_schema: str,
                             src_info: Dict[str, Dict[str, dict]],
                             dst_info: Dict[str, Dict[str, dict]],
                             repairs: Optional[Dict[str, Sequence[str]]] = None,
                             protect_charset_residuals: bool = True,
                             ) -> Tuple[List[str], List[str]]:
    """(ok_lines, mismatch_lines): every archived original of the run is the
    value the import wrote, and the run holds one row per column value.

    Counts and table names only. A table the run archived rows for but
    whose originals cannot be compared (not staged, not a copied or merged
    table) is a mismatch, never a pass: the archive is the only copy of
    those values once the import is cleaned up."""
    from . import o19etl, o19map_schema
    ok: List[str] = []
    bad: List[str] = []
    arch_table = section.get("archive_table") or "phone_number_original"
    arch = _archive_ref(dst_schema, arch_table)
    repairs = repairs or {}

    def count(table: str, sql: str) -> Optional[int]:
        try:
            return int(query(sql)[0][0])
        except Exception as exc:                      # noqa: BLE001
            bad.append("{0}: archived phone originals could not be checked "
                       "({1})".format(table, o19etl._query_reason(exc)))
            return None

    twice = count(arch_table, (
        "SELECT COUNT(*) FROM (SELECT 1 FROM {0} a WHERE a.run_id = {1} AND "
        "a.kind <> 'run' GROUP BY CAST(a.table_name AS BINARY), "
        "CAST(a.field_name AS BINARY), CAST(a.row_key AS BINARY) "
        "HAVING COUNT(*) > 1) t".format(arch, int(run_id))))
    if twice:
        bad.append("{0}: the phone conversion archived {1} column value(s) more "
                   "than once in one run".format(arch_table, twice))
    try:
        fields = table_fields(section)
    except ValueError as exc:
        return ok, bad + [str(exc)]
    src_tables = o19etl.schema_tables(query, src_schema)
    dst_keys = o19etl.primary_key_columns(query, dst_schema)
    for table in sorted(fields):
        entry = o19map_schema.TABLES.get(table)
        reason = None
        if entry is None or entry.get("class") not in ("copy", "merge"):
            reason = "not a table the import copies or merges"
        elif table not in src_tables or table not in src_info:
            reason = "not in the staged dump"
        elif table not in dst_info:
            reason = "not in the target"
        else:
            entry = o19etl.value_check_entry(table, entry, src_info, dst_info,
                                             src_tables, protect_charset_residuals)
            if entry is None:
                reason = "no column the import copies"
        if reason:
            # An absent demographicExt starts empty. Only fresh notes
            # can have an archive entry, paired by added_note_parity.
            extra = ""
            added = (section.get("added_row_keys") or {}).get(table, ())
            notes = (section.get("notes_keys") or {}).get(table, ())
            inserted = sorted(set(added).intersection(notes))
            if (table not in src_tables and table in dst_info and inserted
                    and entry and entry["class"] == "copy"):
                extra = (" AND NOT (BINARY a.kind = 'note-added' AND "
                         "a.value_before IS NULL AND {0})".format(_field_in(inserted)))
            n = count(table, "SELECT COUNT(*) FROM {0} a WHERE {1} AND "
                             "a.kind <> 'run'".format(arch, _run_rows(run_id, table)) + extra)
            if n:
                bad.append("{0}: {1} archived phone original(s) cannot be compared "
                           "with the staged dump ({2})".format(table, n, reason))
            continue
        try:
            sql = archived_original_mismatch_sql(
                table, entry, src_schema, dst_schema, run_id, section=section,
                key=dst_keys.get(table) or (), src_cols=src_info[table],
                dst_cols=dst_info[table], repaired=set(repairs.get(table) or ()),
                archive_schema=archive_schema)
        except ValueError as exc:
            bad.append(str(exc))
            continue
        n = count(table, sql)
        if n:
            bad.append("{0}: {1} archived phone original(s) are not the value the "
                       "import wrote".format(table, n))
        elif n == 0:
            ok.append("{0} (phone numbers): every archived original is the value "
                      "the import wrote".format(table))
    return ok, bad


def added_row_predicates(section: Dict) -> Dict[str, Tuple[str, str]]:
    """`row_parity`'s `appended_where`: per table the step adds rows to,
    (STEP, the predicate on `d` its added rows satisfy) -- a key the marker
    names under `added_row_keys`, byte for byte."""
    out: Dict[str, Tuple[str, str]] = {}
    for table, keys in sorted((section.get("added_row_keys") or {}).items()):
        if table not in KEY_VALUE_COLUMNS:
            raise ValueError("{0}: the phone conversion marker names keys of a "
                             "table whose key column carlos-ctl does not "
                             "know".format(table))
        column = "d.`{0}`".format(KEY_VALUE_COLUMNS[table][0])
        out[table] = (STEP, "{0} IS NOT NULL AND CAST({0} AS BINARY) IN ({1})".format(
            column, ", ".join(_literal(k) for k in keys)))
    return out


def added_row_digest(query, src_schema: str, dst_schema: str) -> List[int]:
    """Bind each new note or preference to its patient, row ID, key and value.

    The converter checks these four fields on insert. Take a digest of its
    committed rows while the import owns the database. The private ledger
    holds only aggregate hashes, never patient numbers or note text.
    """
    from . import o19digest, o19etl
    table = "demographicExt"
    staged = table in o19etl.schema_tables(query, src_schema)
    where = o19etl.appended_twinless_predicate(table, src_schema if staged else None)
    if not where:
        raise ValueError("no key to identify generated phone rows")
    types = {"id": "int", "demographic_no": "int", "key_val": "varchar", "value": "text"}
    sql = o19digest.digest_sql(dst_schema, table, list(types), types, where=where, alias="d")
    digest = o19digest.Digest.from_row(query(sql)[0])
    if digest.unhashed:
        raise ValueError("could not hash all generated phone rows")
    return list(digest)


def added_note_parity(query, section: Dict, run_id: int, src_schema: str,
                      dst_schema: str,
                      dst_info: Optional[Dict[str, Dict[str, dict]]] = None,
                      *, expected_digest: Optional[List[int]] = None,
                      ) -> Tuple[List[str], List[str]]:
    """(ok_lines, mismatch_lines): the notes rows the step added (a
    `phoneComment` for a patient who had none) pair one for one with the
    run's note-added entries for new physical rows. A copied SQL NULL note
    also has a NULL before image when conversion fills it.

    The row count already holds the step to the number it recorded; this
    checks each added note's row key and text against the archived after-image."""
    from . import o19etl
    ok: List[str] = []
    bad: List[str] = []
    if expected_digest is not None:
        try:
            if added_row_digest(query, src_schema, dst_schema) != expected_digest:
                bad.append("demographicExt: generated phone rows differ from the recorded "
                           "patient assignments or values")
        except (ValueError, o19etl.QueryError):
            bad.append("demographicExt: cannot verify generated phone rows against the conversion")
    arch_table = section.get("archive_table") or "phone_number_original"
    arch = _archive_ref(dst_schema, arch_table)
    notes = section.get("notes_keys") or {}
    added = section.get("added_row_keys") or {}
    pairs = [(t, k) for t in sorted(added) for k in added[t]
             if k in (notes.get(t) or ())]
    if not pairs:
        return ok, bad
    if dst_info is None:
        dst_info = o19etl.introspect_columns(query, dst_schema)
    dst_keys = o19etl.primary_key_columns(query, dst_schema)
    src_tables = o19etl.schema_tables(query, src_schema)
    arch_cols = dst_info.get(arch_table) or {}
    for table, note_key in pairs:
        key = list(dst_keys.get(table) or ())
        twinless = o19etl.appended_twinless_predicate(
            table, src_schema if table in src_tables else None, dst_info.get(table))
        if twinless is None or len(key) != 1 or table not in dst_info \
                or "row_key" not in arch_cols:
            bad.append("{0}: the {1} rows the phone conversion added cannot be "
                       "paired with its archive".format(table, note_key))
            continue
        row = "CAST(d.{0} AS CHAR)".format(o19etl.ident(key[0]))
        key_col, value_col = KEY_VALUE_COLUMNS[table]
        note_key_match = "{0} = {1}".format(
            _binary_text("d." + o19etl.ident(key_col)), _binary_text(_literal(note_key)))
        added_rows = ("FROM {0}.{1} d WHERE {2} AND {3}"
                      .format(o19etl.ident(dst_schema), o19etl.ident(table),
                              twinless, note_key_match))
        new_notes = ("{0} AND a.field_name = {1} AND BINARY a.field_name = {1} "
                     "AND BINARY a.kind = 'note-added' AND a.value_before IS NULL"
                     .format(_run_rows(run_id, table), _literal(note_key)))
        row_match = "a.row_key = {0} AND {1} = {2}".format(
            o19etl.target_key_expr(row, arch_cols["row_key"]),
            _binary_text("a.row_key"), _binary_text(row))
        value_match = "{0} <=> {1}".format(
            _binary_text("d." + o19etl.ident(value_col)), _binary_text("a.value_after"))
        unexplained = "NOT EXISTS (SELECT 1 FROM {0} a WHERE {1} AND {2} AND {3})".format(
            arch, new_notes, row_match, value_match)
        # A missing destination still counts as an archived addition and fails parity.
        # Only an existing destination with its staging twin can explain an update.
        copied_key = _copied_note_key("d." + o19etl.ident(key_col), dst_info[table].get(key_col, {}),
                                      [note_key])
        updated_existing = ("EXISTS (SELECT 1 FROM {0}.{1} d WHERE {2} AND {3} AND {4} "
                            "AND NOT ({5}))").format(
            o19etl.ident(dst_schema), o19etl.ident(table), row_match, copied_key, value_match, twinless)
        sql = ("SELECT (SELECT COUNT(*) {0}), (SELECT COUNT(*) FROM {1} a WHERE "
               "{2} AND NOT ({3})), (SELECT COUNT(*) {0} AND {4})".format(
                   added_rows, arch, new_notes, updated_existing, unexplained))
        try:
            rows, notes_archived, unpaired = (int(v) for v in query(sql)[0][:3])
        except Exception as exc:                      # noqa: BLE001
            bad.append("{0}: the {1} rows the phone conversion added could not be "
                       "checked ({2})".format(table, note_key, o19etl._query_reason(exc)))
            continue
        if rows != notes_archived or unpaired:
            bad.append("{0}: {1} added {2} row(s), but the conversion archived {3} "
                       "new note(s){4}".format(
                           table, rows, note_key, notes_archived,
                           "; {0} added row(s) have no matching archived note by row key and value".format(unpaired)
                           if unpaired else ""))
        else:
            # Compare new notes to this run's own count even on resume.
            try:
                detail = query("SELECT JSON_EXTRACT(detail, '$.addedRows') FROM {0} "
                               "WHERE id={1} AND route='import' AND kind='run'".format(arch, int(run_id)))
                reported = json.loads(detail[0][0]).get(table + "." + note_key, 0)
                if type(reported) is not int or rows != reported:
                    raise ValueError()
            except (ValueError, TypeError, KeyError, IndexError, AttributeError, o19etl.QueryError):
                bad.append("{0}: added {1} rows differ from the phone conversion run report".format(table, note_key))
                continue
            ok.append("{0}: {1} added {2} row(s), each with its new note in the "
                      "phone conversion's archive".format(table, rows, note_key))
    return ok, bad

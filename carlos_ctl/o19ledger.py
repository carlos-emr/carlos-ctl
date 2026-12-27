# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""The adaptation ledger of an OSCAR import (experimental).

One line for every table the staged dump carries and, for each table the
import copies or merges, for every column of it that is not a routine
copy, each with the decision the import takes and why, written at P2
(dry run and real run alike) as `adaptation-ledger.txt` and
`adaptation-ledger.json` in the import's state directory. A table kept
whole -- reference, archive, drop or one the manifest does not know --
is the one line: every column of it goes where the table goes, so no
column of it has a decision of its own.

It exists for the clinic whose database is not the OSCAR 19 commit the
manifest was generated from: an older OSCAR, or one that took scripts of
a later line. Such a dump differs table by table and column by column,
and the operator signing the import off needs to see every difference
and what becomes of it in one place, rather than piece it together from
the preflight, the ETL's report lines and the manifest.

Decisions, never data: the ledger names tables, columns, declared types
and dated OSCAR scripts, and reads no row. The text is the one to share
with whoever has to rule on a column: it shows every name through
o19etl.printable, since a dump's names can carry any character, and every
declared type through o19etl._shown_type, which gives an ENUM or SET by
its kind and member count, never its members -- a member can be a value.
The JSON records each adaptive and refused column's declarations as the
server reports them, members included, for diagnosis. Both are written
private to root, like every file of the import's state directory.

Everything here is computed by the functions the copy itself uses
(o19etl.effective_entry, adaptive_columns, unknown_columns), so the
ledger cannot describe a plan the ETL does not run.
"""

from typing import Dict, Iterable, List, Optional

from . import o19chart, o19debug, o19etl, o19map_schema

FORMAT = 1
KIND = "o19-adaptation-ledger"
TEXT_FILE = "adaptation-ledger.txt"
JSON_FILE = "adaptation-ledger.json"

#: column decisions, in the order the text lists them
COLUMN_DECISIONS = ("adaptive", "needs-ruling", "archived", "dropped",
                    "absent")


def _table_reason(table: str, entry: dict, archive: str) -> str:
    """What happens to a table of this manifest class, in one line."""
    cls = entry.get("class")
    twin = o19etl.archived_table(table)
    if cls == "copy":
        if entry.get("replace_seed"):
            return ("copied id for id; the clinic's rows replace CARLOS's "
                    "seed rows")
        return "copied id for id"
    if cls == "merge":
        keys = ", ".join(entry.get("merge_keys") or ()) or "its key"
        return ("matched against CARLOS's seed rows on {0}; the clinic's "
                "rows CARLOS lacks are added, and its whole table is kept "
                "at {1}.{2}".format(keys, archive, table))
    if cls == "reference":
        return ("CARLOS's own rows stand in the live table; the clinic's "
                "are kept at {0}.{1}".format(archive, table))
    if cls == "archive":
        return ("no CARLOS home: preserved whole at {0}.{1} and as the "
                "live table {2}".format(archive, table, twin))
    if cls == "drop":
        return ("removed-module infrastructure, not migrated: preserved "
                "at {0}.{1} and as the live table {2}"
                .format(archive, table, twin))
    return "class {0!r}: not one this import knows".format(cls)


def _preserved_as(table: str, entry: dict, col: str, shadow: str,
                  archive: str) -> str:
    """Where an unmapped column's values end up."""
    if entry.get("archive_twins") is False:
        return "{0}.{1}{2}".format(archive, table, shadow)
    return "the live column {0}".format(o19etl.archived_column(col))


def _typed(decision: dict, row: dict) -> dict:
    """An adaptive decision's two declarations on its ledger row -- each
    side's type, as the server reports it (an ENUM's or SET's members
    included, for the JSON alone: the text shows the row's reason), and
    nullability (None where it does not say), and whether CARLOS reads
    the column as a Java primitive -- and the source's character set
    where it has one (it decides a TEXT column)."""
    row.update(source_type=decision["source_type"],
               source_nullable=decision.get("source_nullable"),
               carlos_type=decision["carlos_type"],
               carlos_nullable=decision.get("carlos_nullable"),
               carlos_primitive=decision.get("carlos_primitive") is True)
    if decision.get("source_charset"):
        row["source_charset"] = decision["source_charset"]
    return row


def _table_columns(table: str, entry: dict, src_cols: Dict[str, dict],
                   src_tables: set, archive: str) -> Dict:
    """The non-routine columns of one copied or merged table, and the
    report lines effective_entry writes for it."""
    effective, notes = o19etl.effective_entry(table, entry, src_cols,
                                              src_tables)
    rows: List[dict] = []
    lower = {c.lower(): c for c in src_cols}
    ve = entry.get("value_exprs", {})
    kept = {c.lower() for c in effective.get("cols", [])}
    for col in entry.get("cols", []):
        if col in ve or col.lower() in kept:
            continue
        rows.append({"column": col, "decision": "absent",
                     "reason": "mapped, but not in this dump: the CARLOS "
                               "column takes its default"})
    decisions = o19etl.adaptive_decisions(entry, src_cols)
    for d in decisions:
        if d["refusal"] is not None:
            continue
        origin = d["origin"]
        rows.append(_typed(d, {
            "column": d["column"], "decision": "adaptive",
            "reason": "not in the OSCAR 19 map; the dump's {0} fills "
                      "CARLOS's own {1}{2}".format(
                          o19etl._shown_type(d["source_type"]),
                          o19etl._shown_type(d["carlos_type"]),
                          " (CARLOS has it from {0})".format(origin)
                          if origin else ""),
            "source_column": d["source_column"], "origin": origin}))
    taken = {d["source_column"].lower() for d in decisions
             if d["refusal"] is None}
    refused = {d["source_column"].lower(): d for d in decisions
               if d["refusal"] is not None}
    held = {c.lower(): r for c, r in (entry.get("held") or {}).items()}
    for col in o19etl.unknown_columns(entry, src_cols):
        if col in effective.get(o19chart.HISTORY, ()):
            rows.append({"column": col, "decision": "archived", "preserved_as": f"{archive}.{table}",
                         "reason": "full original chart history retained separately from active visits"})
            continue
        if col.lower() in taken:
            continue
        where = _preserved_as(table, entry, col, "__unknown_cols", archive)
        row = {"column": col, "preserved_as": where}
        if col.lower() in held:
            row.update(decision="needs-ruling", held_reason=held[col.lower()],
                       reason="CARLOS has a column of this name, held: {0}; "
                              "preserved as {1}".format(held[col.lower()],
                                                        where))
        elif col.lower() in refused:
            d = refused[col.lower()]
            row.update(decision="needs-ruling",
                       reason="CARLOS has a column of this name, but {0}; "
                              "preserved as {1}".format(d["refusal"], where))
            _typed(d, row)
        else:
            row.update(decision="archived",
                       reason="neither the manifest nor CARLOS knows it; "
                              "preserved as {0}".format(where))
        rows.append(row)
    for col in sorted(entry.get("dropped") or {}):
        real = lower.get(col.lower())
        if real is None:
            continue
        where = _preserved_as(table, entry, col, "__dropped", archive)
        rows.append({"column": col, "decision": "dropped",
                     "reason": "the manifest gives it no CARLOS column; "
                               "preserved as {0}".format(where),
                     "preserved_as": where})
    order = dict((d, i) for i, d in enumerate(COLUMN_DECISIONS))
    rows.sort(key=lambda r: (order.get(r["decision"], 99),
                             r["column"].lower()))
    return {"columns": rows, "notes": list(notes)}


def build(tables: Dict[str, dict], staged: Dict[str, Dict[str, dict]],
          province: str, schema_map_version: str,
          fingerprint: Optional[dict] = None,
          archive: str = "o19_archive",
          tolerated: Optional[Iterable[str]] = None) -> Dict:
    """The ledger for one staged dump.

    tables       the bound schema manifest's TABLES
    staged       {staged table: {column: info}}, as
                 o19etl.introspect_columns reads the staging schema
    fingerprint  the preflight's `source-fingerprint` data, if it ran
    tolerated    the manifest's PRISTINE_TOLERATED_TABLES (default: the
                 bound manifest's), whose rows P4 clears when the dump
                 lacks the table (o19etl.absent_table_disposition)"""
    if tolerated is None:
        tolerated = getattr(o19map_schema, "PRISTINE_TOLERATED_TABLES", ())
    tolerated = set(tolerated)
    by_lower = {t.lower(): t for t in tables}
    src_tables = {by_lower[t.lower()] for t in staged if t.lower() in by_lower}
    out_tables: List[dict] = []
    table_counts: Dict[str, int] = {}
    column_counts: Dict[str, int] = dict((d, 0) for d in COLUMN_DECISIONS)
    for live in sorted(staged, key=lambda t: (t.lower(), t)):
        name = by_lower.get(live.lower())
        if name is None:
            row = {"table": live, "decision": "unknown",
                   "reason": "not in the manifest: preserved whole at "
                             "{0}.{1} and as the live table {2}, once "
                             "--accept unknown-as-archive is given".format(
                                 archive, live, o19etl.archived_table(live))}
        else:
            entry = tables[name]
            row = {"table": name, "decision": entry.get("class", "copy"),
                   "reason": _table_reason(name, entry, archive)}
            if name != live:
                row["staged_as"] = live
            if entry.get("class") in ("copy", "merge"):
                row.update(_table_columns(name, entry, staged[live],
                                          src_tables, archive))
                for c in row["columns"]:
                    column_counts[c["decision"]] = (
                        column_counts.get(c["decision"], 0) + 1)
        table_counts[row["decision"]] = table_counts.get(row["decision"],
                                                         0) + 1
        out_tables.append(row)
    absent = sorted((t for t in tables if t not in src_tables),
                    key=lambda t: (t.lower(), t))
    # what P4 does with each: the same decision etl_absent_table executes,
    # taken for a target that has the table, as every CARLOS target does
    cleared = [t for t in absent if o19etl.absent_table_disposition(
        t, tables[t].get("class"), tolerated, True)[0]]
    return {
        "format": FORMAT,
        "kind": KIND,
        "schema_map_version": schema_map_version,
        "province": province,
        "source_fingerprint": fingerprint,
        "counts": {"tables": table_counts, "columns": column_counts,
                   "manifest_tables_absent": len(absent),
                   "manifest_tables_absent_cleared": len(cleared)},
        "tables": out_tables,
        "manifest_tables_absent": absent,
        "manifest_tables_absent_cleared": cleared,
    }


def summary(ledger: Dict) -> str:
    """One line for the log and the run report, counted in the ledger
    header's own words so the line and the file read side by side."""
    cols = ledger["counts"]["columns"]
    tabs = ledger["counts"]["tables"]
    line = "adaptation ledger: {0} table(s)".format(sum(tabs.values()))
    if tabs.get("unknown"):
        line += " ({0} unknown to the manifest)".format(tabs["unknown"])
    return line + "; columns: " + ", ".join(
        "{0} {1}".format(cols.get(d, 0), d) for d in COLUMN_DECISIONS)


def _named(ledger: Dict, decision: str) -> List[str]:
    """`table.column` for every column of one decision, in ledger order."""
    return [o19etl.printable("{0}.{1}".format(t["table"], c["column"]))
            for t in ledger["tables"] for c in t.get("columns", ())
            if c["decision"] == decision]


def report_lines(ledger: Dict) -> List[str]:
    """The run report's block: the summary line, the source the ledger
    read, and the columns adapted and awaiting a ruling, by name (the
    ledger file says why for each)."""
    lines = [summary(ledger), _fingerprint_line(ledger.get("source_fingerprint"))]
    for decision, label in (("adaptive", "filled from the dump by the "
                                         "adaptive rule"),
                            ("needs-ruling", "awaiting a manifest ruling, "
                                             "archived meanwhile")):
        names = _named(ledger, decision)
        if names:
            lines.append("{0} ({1}): {2}".format(label, len(names),
                                                 ", ".join(names)))
    return lines


def trace_fields(ledger: Dict) -> Dict:
    """The ledger's decisions as fields of the import trace's
    `adaptation_planned` record: the counts, every adaptive column with
    its two declarations, every column awaiting a ruling with the
    manifest's reason for holding it or the two declarations the adaptive
    rule refused, and the patch level the source fingerprint read.

    Held to the trace's own rule (o19debug.declared_type): an ENUM or SET
    is recorded by kind alone, since its members can be values, which is
    also why a refusal is given by its declarations, not its sentence."""
    adaptive: Dict[str, dict] = {}
    ruling: Dict[str, dict] = {}
    for t in ledger["tables"]:
        for c in t.get("columns", ()):
            key = "{0}.{1}".format(t["table"], c["column"])
            if c["decision"] == "adaptive":
                adaptive[key] = o19debug.adaptive_fields(c)
            elif c["decision"] == "needs-ruling":
                if "carlos_type" in c:
                    ruling[key] = dict(o19debug.adaptive_fields(c),
                                       source_column=c["column"])
                    ruling[key].pop("origin")
                else:
                    ruling[key] = {"held": c.get("held_reason")}
    fp = ledger.get("source_fingerprint") or {}
    return {
        "ledger_tables": dict(ledger["counts"]["tables"]),
        "ledger_columns": dict(ledger["counts"]["columns"]),
        "adaptive_by_column": adaptive,
        "needs_ruling_by_column": ruling,
        "source_patch_level": fp.get("patch_level"),
        "later_line_scripts_present": (fp.get("later_line_scripts")
                                       or {}).get("present"),
    }


def _fingerprint_line(fp: Optional[dict]) -> str:
    if not fp:
        return "source: not identified (the preflight's column inventory " \
               "was not available)"
    level = fp.get("patch_level") or "none"
    later = (fp.get("later_line_scripts") or {}).get("present", 0)
    if level == "none":
        line = "source: none of OSCAR's dated scripts found"
    elif fp.get("patch_level_estimated"):
        line = ("source: patch level estimated at {0} (no dated script up "
                "to it is wholly present)".format(level))
    else:
        line = "source: OSCAR dated scripts through {0}".format(level)
    if later:
        line += "; {0} script(s) only later lines (stable, Open-O) carry".format(
            later)
    return line


def render_text(ledger: Dict) -> str:
    """The text ledger: a header, then one line per table and one per
    non-routine column beneath it. Every name, type and reason is shown
    through o19etl.printable, so none starts a line of its own."""
    shown = o19etl.printable
    lines = [
        "OSCAR -> CARLOS import: adaptation ledger (experimental)",
        "manifest {0}, province {1}".format(ledger["schema_map_version"],
                                            ledger["province"]),
        _fingerprint_line(ledger.get("source_fingerprint")),
        "tables: " + (", ".join(
            "{0} {1}".format(n, d)
            for d, n in sorted(ledger["counts"]["tables"].items())) or "none"),
        "columns: " + ", ".join(
            "{0} {1}".format(ledger["counts"]["columns"].get(d, 0), d)
            for d in COLUMN_DECISIONS),
        "",
        "Decisions only: names, declared types and dated OSCAR scripts; no "
        "row is read.",
        "adaptive      copied into CARLOS's column of the same name",
        "needs-ruling  CARLOS has the name but the import does not fill it "
        "from this column",
        "archived      neither the manifest nor CARLOS knows it",
        "dropped       the manifest gives it no CARLOS column",
        "absent        mapped, but this dump does not carry it",
        "=" * 72,
    ]
    for t in ledger["tables"]:
        lines.append("{0:<40} {1:<10} {2}".format(
            shown(t["table"]), shown(t["decision"]), shown(t["reason"])))
        for c in t.get("columns", ()):
            lines.append("  {0:<38} {1:<12} {2}".format(
                shown("{0}.{1}".format(t["table"], c["column"])),
                shown(c["decision"]), shown(c["reason"])))
        for note in t.get("notes", ()):
            lines.append("  note: " + shown(note))
    absent = ledger.get("manifest_tables_absent") or []
    cleared = set(ledger.get("manifest_tables_absent_cleared") or ())
    if absent:
        lines.append("")
        lines.append("{0} table(s) of the manifest are not in this dump."
                     .format(len(absent)))
        for label, names in (
                ("CARLOS's own (empty or seeded) tables stand:",
                 [t for t in absent if t not in cleared]),
                ("emptied instead: P4 deletes the rows this CARLOS host "
                 "wrote there itself, so none stands in for the clinic's:",
                 [t for t in absent if t in cleared])):
            if not names:
                continue
            lines.append(label)
            row = " "
            for t in names:
                name = shown(t)
                if len(row) + len(name) + 1 > 78:
                    lines.append(row)
                    row = " "
                row += " " + name
            lines.append(row)
    return "\n".join(lines) + "\n"

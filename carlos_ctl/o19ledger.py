# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""The adaptation ledger of an OSCAR import (experimental).

One line for every table the staged dump carries and for every column of
it that is not a routine copy, each with the decision the import takes
and why, written at P2 (dry run and real run alike) as
`adaptation-ledger.txt` and `adaptation-ledger.json` in the import's
state directory.

It exists for the clinic whose database is not the OSCAR 19 commit the
manifest was generated from: an older OSCAR, or one that took scripts of
a later line. Such a dump differs table by table and column by column,
and the operator signing the import off needs to see every difference
and what becomes of it in one place, rather than piece it together from
the preflight, the ETL's report lines and the manifest.

Decisions, never data: the ledger names tables, columns, declared types
and dated OSCAR scripts. It reads no row and holds no value, so it can be
shared with whoever has to rule on a column.

Everything here is computed by the functions the copy itself uses
(o19etl.effective_entry, adaptive_columns, unknown_columns), so the
ledger cannot describe a plan the ETL does not run.
"""

from typing import Dict, List, Optional

from . import o19etl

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
    rules = entry.get("adaptive") or {}
    copied = o19etl.adaptive_columns(entry, src_cols)
    for real, col in copied:
        rule = rules.get(col) or {}
        origin = rule.get("origin") or ""
        rows.append({
            "column": col, "decision": "adaptive",
            "reason": "not in the OSCAR 19 map; filled into CARLOS's own "
                      "column{0}".format(
                          " (CARLOS has it from {0})".format(origin)
                          if origin else ""),
            "source_column": real,
            "source_type": src_cols[real].get("column_type", ""),
            "carlos_type": rule.get("type", ""),
            "origin": origin})
    taken = {real.lower() for real, _c in copied}
    held = {c.lower(): r for c, r in (entry.get("held") or {}).items()}
    misfit = {c.lower(): c for c in rules}
    for col in o19etl.unknown_columns(entry, src_cols):
        if col.lower() in taken:
            continue
        where = _preserved_as(table, entry, col, "__unknown_cols", archive)
        row = {"column": col, "preserved_as": where}
        if col.lower() in held:
            row.update(decision="needs-ruling",
                       reason="CARLOS has a column of this name, held: {0}; "
                              "preserved as {1}".format(held[col.lower()],
                                                        where))
        elif col.lower() in misfit:
            carlos = (rules.get(misfit[col.lower()]) or {}).get("type", "")
            source = src_cols[col].get("column_type", "")
            if entry.get("class", "copy") != "copy":
                why = "not a plainly copied table"
            else:
                why = "its type {0} cannot fill CARLOS's {1} unchanged".format(
                    source or "(not reported)", carlos or "(not recorded)")
            row.update(decision="needs-ruling",
                       reason="CARLOS has a column of this name, but {0}; "
                              "preserved as {1}".format(why, where),
                       source_type=source, carlos_type=carlos)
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
          archive: str = "o19_archive") -> Dict:
    """The ledger for one staged dump.

    tables       the bound schema manifest's TABLES
    staged       {staged table: {column: info}}, as
                 o19etl.introspect_columns reads the staging schema
    fingerprint  the preflight's `source-fingerprint` data, if it ran"""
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
    return {
        "format": FORMAT,
        "kind": KIND,
        "schema_map_version": schema_map_version,
        "province": province,
        "source_fingerprint": fingerprint,
        "counts": {"tables": table_counts, "columns": column_counts,
                   "manifest_tables_absent": len(absent)},
        "tables": out_tables,
        "manifest_tables_absent": absent,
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


def _fingerprint_line(fp: Optional[dict]) -> str:
    if not fp:
        return "source: not identified (the preflight's column inventory " \
               "was not available)"
    level = fp.get("patch_level") or "none"
    later = (fp.get("later_line_scripts") or {}).get("present", 0)
    if level == "none":
        line = "source: none of OSCAR's dated scripts found"
    else:
        line = "source: OSCAR dated scripts through {0}".format(level)
    if later:
        line += "; {0} script(s) only later lines (stable, Open-O) carry".format(
            later)
    return line


def render_text(ledger: Dict) -> str:
    """The text ledger: a header, then one line per table and one per
    non-routine column beneath it."""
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
        lines.append("{0:<40} {1:<10} {2}".format(t["table"], t["decision"],
                                                 t["reason"]))
        for c in t.get("columns", ()):
            lines.append("  {0:<38} {1:<12} {2}".format(
                "{0}.{1}".format(t["table"], c["column"]), c["decision"],
                c["reason"]))
        for note in t.get("notes", ()):
            lines.append("  note: " + note)
    absent = ledger.get("manifest_tables_absent") or []
    if absent:
        lines.append("")
        lines.append("{0} table(s) of the manifest are not in this dump; "
                     "CARLOS's own (empty or seeded) tables stand:"
                     .format(len(absent)))
        row = " "
        for t in absent:
            if len(row) + len(t) + 1 > 78:
                lines.append(row)
                row = " "
            row += " " + t
        lines.append(row)
    return "\n".join(lines) + "\n"

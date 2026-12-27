# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Original chart form tables, kept separate from the active clinical copy."""
import re
import uuid

from . import o19_preflight

HISTORY = "_chart_history"


def fit(table, entry, columns):
    """Apply the same routing rule to the copy, row counts and value checks."""
    if entry.get("class") == "copy":
        history = o19_preflight.chart_history_columns(table, columns)
        if history:
            return dict(entry, **{HISTORY: history})
    return entry


def active(entry, alias="s"):
    """Only recorded active, clinically representable visits belong on a chart."""
    terms = []
    for column in entry.get(HISTORY, ()):
        expected = "WHO" if column.lower() == "chart_type" else "0"
        terms.append(f"(BINARY {alias}.`{column}` <=> BINARY '{expected}')")
    return "(" + " AND ".join(terms) + ")" if terms else None


def _count(query, sql):
    return int(query(sql)[0][0])


def _archive_problem(query, src, arch, table, columns):
    """Compare every original field, independently of the clinical copy's transforms."""
    from . import o19etl
    original = f"`{src}`.`{table}`"
    preserved = f"`{arch}`.`{table}`"
    # The source and archive are in the same server. A copied projection,
    # even one returning similar text, is not a LIKE copy of the original.
    fields = ("BINARY COLUMN_NAME, ORDINAL_POSITION, BINARY COLUMN_TYPE, IS_NULLABLE, "
              "BINARY COLUMN_DEFAULT, EXTRA, CHARACTER_SET_NAME, COLLATION_NAME")
    if _count(query, "SELECT EXISTS(SELECT 1 FROM information_schema.COLUMNS "
              f"WHERE TABLE_SCHEMA IN ('{src}', '{arch}') AND BINARY TABLE_NAME = BINARY '{table}' "
              f"GROUP BY {fields} HAVING COUNT(*) <> 2)"):
        return "original column definitions differ"
    if _count(query, f"SELECT (SELECT COUNT(*) FROM {original}) <> (SELECT COUNT(*) FROM {preserved})"):
        return "original row count differs"
    same = " AND ".join(f"(BINARY s.{o19etl.ident(c)} <=> BINARY a.{o19etl.ident(c)})"
                        for c in columns)
    if _count(query, f"SELECT EXISTS(SELECT 1 FROM {original} s LEFT JOIN {preserved} a "
                     f"ON a.ID=s.ID WHERE a.ID IS NULL OR NOT ({same}))"):
        return "original values differ"
    return None


def _next_id(query, dst, table):
    return _count(query, "SELECT COALESCE(AUTO_INCREMENT,0) FROM information_schema.TABLES "
                         f"WHERE TABLE_SCHEMA='{dst}' AND BINARY TABLE_NAME=BINARY '{table}'")


def _live_problem(query, src, dst, table, entry):
    """Count and match the active IDs and patients, not just archived totals."""
    original = f"`{src}`.`{table}`"
    live = f"`{dst}`.`{table}`"
    selected = active(entry)
    if _next_id(query, dst, table) <= _count(query, f"SELECT COALESCE(MAX(ID),0) FROM {original}"):
        return "the next live form ID could reuse a historical ID"
    if _count(query, f"SELECT (SELECT COUNT(*) FROM {original} s WHERE {selected}) "
                     f"<> (SELECT COUNT(*) FROM {live})"):
        return "active row count differs"
    if _count(query, f"SELECT EXISTS(SELECT 1 FROM {live} d LEFT JOIN {original} s ON s.ID=d.ID "
                     f"WHERE s.ID IS NULL OR NOT {selected} OR NOT (d.demographic_no <=> s.demographic_no))"):
        return "an archived, unsupported or unmatched visit is present on the chart"
    return None


def verify(query, src, dst, arch, src_info, entries, *, live=True):
    """At cleanup the clinic can have new visits. Only recheck its immutable originals."""
    ok, bad = [], []
    for table, columns in src_info.items():
        entry = fit(table, entries.get(table, {}), columns)
        if HISTORY not in entry:
            continue
        problem = _archive_problem(query, src, arch, table, columns)
        if live and not problem:
            problem = _live_problem(query, src, dst, table, entry)
        if problem:
            bad.append(f"{table}: {problem}. Preserve the source and archive for reconciliation")
        else:
            ok.append(f"{table}: all original chart form rows and values preserved in {arch}.{table}")
    return ok, bad


def capture(run, table, entry, tstate, destination, repaired):
    """Capture the complete frozen source once, before any live visit is written.

    A private build name is checkpointed before the first DDL. Publish by
    rename to an unused name. Never replace an established archive or erase
    live rows when resuming after either side committed without its mark.
    """
    from . import o19etl
    src, dst, arch = run.src, run.dst, run.arch
    query = run.plain
    original = f"`{src}`.`{table}`"
    preserved = f"`{arch}`.`{table}`"
    live = f"`{dst}`.`{table}`"
    if not any(name.lower() == "id" and info.get("auto_increment") for name, info in destination.items()):
        raise o19etl.QueryError(f"{table}: chart history requires an auto-incrementing target ID")
    if _count(query, f"SELECT EXISTS(SELECT 1 FROM {original} GROUP BY ID "
                     "HAVING ID IS NULL OR ID <= 0 OR COUNT(*) <> 1)"):
        raise o19etl.QueryError(f"{table}: invalid or duplicate original form ID")
    present = _count(query, f"SELECT COUNT(*) FROM {live}")
    exists = _count(query, "SELECT EXISTS(SELECT 1 FROM information_schema.TABLES "
                    f"WHERE TABLE_SCHEMA='{arch}' AND BINARY TABLE_NAME=BINARY '{table}' "
                    "AND TABLE_TYPE='BASE TABLE')")
    build = tstate.get("chart_build")
    if not build:
        if exists or present or tstate.get("started") or tstate.get("done"):
            raise o19etl.QueryError(f"{table}: unconfirmed chart history, preserve both copies")
        build = tstate["chart_build"] = "__chart_" + uuid.uuid4().hex
        o19etl.save_progress(run.state_dir, run.progress)
    if not exists:
        if tstate.get("chart_saved") or present or tstate.get("started") or tstate.get("done"):
            raise o19etl.QueryError(f"{table}: original archive missing on resume")
        if not re.fullmatch(r"__chart_[0-9a-f]{32}", build) or build in run.src_info:
            raise o19etl.QueryError(f"{table}: unexpected archive build name")
        working = f"`{arch}`.{o19etl.ident(build)}"
        run.query(f"DROP TABLE IF EXISTS {working}")
        run.query(f"CREATE TABLE {working} LIKE {original}")
        run.query(f"INSERT INTO {working} SELECT * FROM {original}")
        run.query(f"RENAME TABLE {working} TO {preserved}")
    problem = _archive_problem(query, src, arch, table, run.src_info[table])
    if problem:
        raise o19etl.QueryError(f"{table}: {problem}. Refusing to overwrite the archive")
    if not tstate.get("chart_saved"):
        excluded = _count(query, f"SELECT COUNT(*) FROM {original} s WHERE NOT {active(entry)}")
        tstate.update(chart_saved=True, archived_rows=excluded)
        run.report(f"{table}: full original history in {arch}.{table}, {excluded} revision(s) outside live charts")
        o19etl.save_progress(run.state_dir, run.progress)
    if present or tstate.get("done"):
        if not tstate.get("started") or _live_problem(query, src, dst, table, entry) or _count(
                query, o19etl.copy_value_mismatch_sql(table, entry, src, dst, destination, ["ID"],
                                                       repaired, arch, include_missing=True)):
            raise o19etl.QueryError(f"{table}: unconfirmed active chart rows. Reconcile before resuming")
        return True
    # A future new visit must not acquire the record number of an archived
    # visit. Set the floor before the INSERT, even for an entirely archived source.
    floor = _count(query, f"SELECT COALESCE(MAX(ID),0)+1 FROM {original}")
    if floor > _next_id(query, dst, table):
        run.query(f"ALTER TABLE {live} AUTO_INCREMENT={floor}")
        if _next_id(query, dst, table) < floor:
            raise o19etl.QueryError(f"{table}: unable to reserve archived identifiers")
    return False

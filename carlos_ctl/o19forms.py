# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Guard OSCAR 19 native form imports, including their complete history.

The normal ETL allows column intersections, repairs and acknowledged
differences. Clinical form revisions require an exact, linked copy. All
queries here are read-only and return counts, never chart data. Only
`unlinked_records` returns keys, for a file that only root can read.
"""
import re

from . import o19_preflight, o19chart

RULE = "verbatim-v1"
ROURKE = ("formRourke2017", "form_boolean_value")
BCAR = ("formBCAR2020", "formBCAR2020Data", "formBCAR2020Text")
INVOICE = ("formInvoice",)
R2009 = "formRourke2009"
R2020 = "formRourke2020"
# The two BC layouts share 525 names. An unrecorded answer must stay NULL.
WIDE_COLUMNS = {"on": 1227, "bc": 1227 + 288}
#: names the saved forms and answers that stopped an import, with their patient numbers
UNLINKED = "form-links-details.txt"
KEYS = {R2009: ("ID",), INVOICE[0]: ("ID",), ROURKE[0]: ("ID",), ROURKE[1]: ("form_name", "form_id", "field_name"),
        BCAR[0]: ("id",), BCAR[1]: ("form_id", "page_no", "field"),
        BCAR[2]: ("form_id", "page_no", "field")}
SIZES = dict(zip(ROURKE + BCAR + INVOICE, (161, 4, 5, 6, 6, 21)))


def _ident(value):
    return "`" + value.replace("`", "``") + "`"


def _table(schema, name):
    return _ident(schema) + "." + _ident(name)


def with_parents(table, entry, source):
    """Bind each set of flags to its own parent, including the parent's visibility."""
    if table != ROURKE[1] or not source:
        return entry
    parents = tuple((t, "archived" in source[t]) for t in (ROURKE[0], R2020) if t in source)
    return dict(entry, _flag_parents=parents) if parents else entry


def copied_rows(table, entry, src):
    """Copy flags only for an active parent of exactly the right edition.

    The negation selects every other answer for preservation, including orphaned flags.
    """
    if o19chart.HISTORY in entry:
        return o19chart.active(entry)
    if table != ROURKE[1] or entry.get("native_form") != RULE:
        return None
    alternatives = []
    for name, archived in entry.get("_flag_parents", ((ROURKE[0], False),)):
        if name not in (ROURKE[0], R2020):
            raise ValueError("Unrecognized Rourke edition")
        active = " AND p.archived=0" if archived else ""
        alternatives.append(f"(BINARY s.form_name <=> BINARY '{name}' AND EXISTS "
                            f"(SELECT 1 FROM {_table(src, name)} p WHERE p.ID=s.form_id{active}))")
    return "(COALESCE(TRIM(s.field_name),'')<>'' AND (" + " OR ".join(alternatives) + "))"


def other_answers(query, src, entries, source=None):
    """[(count, description)] of the archived answers by edition."""
    entry = with_parents(ROURKE[1], entries.get(ROURKE[1], {}), source)
    copied = copied_rows(ROURKE[1], entry, src)
    if copied is None:
        return []
    counts = {}
    for name, unnamed, count in query(
            f"SELECT HEX(BINARY s.form_name), COALESCE(TRIM(s.field_name),'')='', COUNT(*) "
            f"FROM {_table(src, ROURKE[1])} s WHERE NOT {copied} GROUP BY 1, 2"):
        name = bytes.fromhex(name).decode("utf-8", "replace")
        if source and name in (ROURKE[0], R2020) and "archived" in source.get(name, {}):
            what = f"under {name} without an active linked visit or question"
        elif name == ROURKE[0]:
            what = f"under {name} without the name of a question" if int(unnamed) else (
                f"under {name} without their saved form")
        elif re.fullmatch(r"[A-Za-z0-9_]{1,50}", name):
            what = f"under the form name {name}"
        else:
            what = "under something that is not a form name"
        counts[what] = counts.get(what, 0) + int(count)
    return [(count, what) for what, count in sorted(counts.items())]


def _legacy_ontario(tables, province):
    """Older Ontario profiles have no clinical BC-AR destination."""
    return province == "on" and not any(table in tables for table in BCAR)


def manifest_problems(tables, source_tables, province):
    """P2 runs before the ETL normalizes restored table names."""
    names = {name.lower() for name in source_tables}
    problems = []
    for family in (ROURKE, BCAR, INVOICE):
        if family == BCAR and _legacy_ontario(tables, province):
            # P4 checks whether these installations actually contain answers.
            continue
        if not any(table.lower() in names for table in family):
            continue
        for table in family:
            if table.lower() not in names:
                if table == ROURKE[0] and R2020.lower() in names:
                    continue
                problems.append(table + ": missing table in the source form history")
                continue
            entry = tables.get(table, {})
            cols = entry.get("cols", [])
            if (entry.get("class") != "copy" or entry.get("native_form") != RULE
                    or set(entry) - {"class", "cols", "native_form", "charset_scan"}
                    or len(cols) != SIZES[table] or len(set(cols)) != len(cols)
                    or not set(KEYS[table]).issubset(cols)):
                problems.append(table + ": incomplete native form copy rule. "
                                "Install matching carlos-emr and carlos-ctl packages")
    return problems


def _compatible(left, right):
    """Integer display widths vary between MySQL and MariaDB."""
    def signature(info):
        kind = re.sub(r"^((?:tiny)?int)\(\d+\)", r"\1", info["column_type"].lower())
        return info["type"], kind, info["nullable"]

    src, dst = left.get("charset"), right.get("charset")
    return (signature(left) == signature(right) and not right.get("generated")
            and (src == dst or (src in ("utf8", "utf8mb3") and dst in ("utf8mb3", "utf8mb4"))))


def _key_collation(info):
    # Galaxy uses utf8mb3 and the target utf8mb4. Key equivalence must
    # survive the encoding upgrade before a case-sensitive dump is copied.
    return re.sub(r"^utf8(?:mb[34])?_", "utf8_", info.get("collation") or "")


def province_problems(query, src, source_tables, province, entries):
    """Never offer archive-only handling for populated antenatal records."""
    if not _legacy_ontario(entries, province):
        return []
    problems = []
    for name in source_tables:
        if name.lower() in {t.lower() for t in BCAR}:
            if int(query("SELECT EXISTS(SELECT 1 FROM " + _table(src, name) + ")")[0][0]):
                problems.append(name + ": populated antenatal records require a clinical destination. "
                                "Upgrade the package pair")
    return problems


def _wide_compatible(left, right):
    """CARLOS also stores widened names and multibyte copies of Latin-1 notes."""
    if right.get("generated") or (left["nullable"] and not right["nullable"]):
        return False
    if left["type"] in ("varchar", "char", "text", "mediumtext"):
        if left.get("charset") not in ("latin1", "utf8", "utf8mb3", "utf8mb4") or right.get("charset") != "utf8mb4":
            return False
        if left["type"] in ("varchar", "char"):
            return left["type"] == right["type"] and left["char_len"] <= right["char_len"]
        return right["type"] == "mediumtext"
    return _compatible(left, right)


def _wide_problems(entry, source, target, province):
    """Accept a subset of the union only when every absent column defaults to NULL."""
    size = WIDE_COLUMNS.get(province)
    cols = entry.get("cols", [])
    if (entry.get("class") != "copy" or entry.get("native_form") != RULE
            or set(entry) - {"class", "cols", "native_form", "charset_scan"}
            or len(cols) != size or len(set(cols)) != size
            or set(cols) != set(target) or not set(source).issubset(cols)
            or not {"ID", "demographic_no", "provider_no", "formCreated", "formEdited"} <= set(source)):
        return [R2009 + ": the history requires a matching native table and a complete, direct copy rule. "
                "Install matching carlos-emr and carlos-ctl packages"]
    if any(not _wide_compatible(source[col], target[col]) for col in source):
        return [R2009 + ": incompatible native form column types or nullability"]
    for col in set(target) - set(source):
        field = target[col]
        if (field.get("generated") or not field["nullable"] or field.get("default") is not None
                or field.get("auto_increment")):
            return [R2009 + ": a missing answer would receive a value in the destination"]
    return []


def _active(query, src, src_info, dst_info, entries, province):
    def count(table, where=None):
        sql = "SELECT EXISTS(SELECT 1 FROM " + _table(src, table)
        if where:
            sql += " WHERE " + where
        return int(query(sql + ")")[0][0])

    copied = (name for name, entry in entries.items() if entry.get("class") == "copy")
    problems = o19_preflight.unsupported_form_history(src_info, src_info, copied, count)
    problems.extend(manifest_problems(entries, src_info, province))
    problems.extend(province_problems(query, src, src_info, province, entries))
    # Never fall back to archive-only storage, even if every extra answer is blank.
    original = src_info.get(R2009, {})
    destination = dst_info.get(R2009, {})
    unmapped = set(original) - set(destination)
    rule = entries.get(R2009, {})
    # A new BC destination paired with an older mapping could archive
    # source columns even though the live table has space for them.
    wide = (rule.get("native_form") == RULE or
            (province == "bc" and WIDE_COLUMNS["bc"] in (len(destination), len(rule.get("cols", [])))))
    if unmapped:
        saved = int(query("SELECT COUNT(*) FROM " + _table(src, R2009))[0][0])
        if saved:
            problems.append(f"{R2009}: the source has {saved} saved record(s) of this form, and its table has "
                            f"{len(unmapped)} column(s) that CARLOS does not have. CARLOS could not show those answers, "
                            "so the import does not start. No --accept option changes this. Keep the complete OSCAR "
                            "database and install a matching package pair that supports the source layout")
        else:
            # Empty stock tables from another edition have no answers to lose.
            # Still require a matching destination and map for the shared fields.
            original = {c: info for c, info in original.items() if c in destination}
    active = []
    for name in src_info:
        table = next((t for t in KEYS if t.lower() == name.lower()), None)
        if table is None:
            continue
        if table == R2009:
            if wide:
                issues = _wide_problems(rule, original, destination, province)
                if name != table:
                    issues.append(R2009 + ": normalize the restored table name before import")
                problems.extend(issues)
                if not issues and not unmapped:
                    active.append(table)
            continue
        if table in BCAR and _legacy_ontario(entries, province):
            continue
        cols = entries.get(table, {}).get("cols", [])
        if table in ROURKE and ("archived" in src_info.get(ROURKE[0], {}) or R2020 in src_info):
            from . import o19editions
            status = {"archived"} if table == ROURKE[0] else set()
            retained = {"import_archived_archived"} if status else set()
            if (name != table or set(src_info[name]) - status != set(cols)
                    or set(dst_info.get(table, {})) - retained != set(cols)
                    or any(not o19editions.compatible(src_info[name][c], dst_info[table][c]) for c in cols)):
                problems.append(table + ": incompatible Rourke clinical history layout")
                continue
            if table == ROURKE[1]:
                # Two distinct legacy keys must never coalesce under the target collation.
                keys = ("form_name", "field_name")
                if any(dst_info[table][c].get("collation") != "utf8mb4_general_ci" for c in keys):
                    problems.append(table + ": unreviewed target key collation")
                else:
                    group = ", ".join("CONVERT(" + _ident(c) + " USING utf8mb4) COLLATE utf8mb4_general_ci"
                                      for c in keys)
                    if int(query(f"SELECT EXISTS(SELECT 1 FROM {_table(src, table)} "
                                 f"GROUP BY form_id, {group} HAVING COUNT(*)>1)")[0][0]):
                        problems.append(table + ": answer keys would collide in CARLOS")
            active.append(table)
            continue
        if (name != table or set(src_info[name]) != set(cols)
                or set(dst_info.get(table, {})) != set(cols)):
            problems.append(table + ": source, manifest and destination columns must match exactly")
            continue
        if any(not _compatible(src_info[table][c], dst_info[table][c]) for c in cols):
            problems.append(table + ": incompatible native form column types or nullability")
        if any(_key_collation(src_info[table][c]) != _key_collation(dst_info[table][c])
               for c in KEYS[table] if c in cols):
            problems.append(table + ": incompatible answer key collations")
        active.append(table)
    return active, problems


def _check_links(query, schema, info, active, *, source, records=None):
    """Validate all keys on their own side of the migration.

    `records` is a list that takes a line for each form or answer without its link."""
    problems = []
    for table in active:
        relation = _table(schema, table)
        key = ", ".join(_ident(c) for c in KEYS[table])
        if int(query(f"SELECT EXISTS(SELECT 1 FROM {relation} GROUP BY {key} HAVING COUNT(*) > 1)")[0][0]):
            problems.append(table + ": duplicate form revision or answer key")
        if table in (R2009, ROURKE[0], BCAR[0], INVOICE[0]):
            if "demographic_no" not in info.get("demographic", {}):
                rows, absent = f"{relation} s", "1"
            else:
                absent = "p.demographic_no IS NULL"
                patient = _table(schema, "demographic")
                rows = (f"{relation} s LEFT JOIN {patient} p "
                        f"ON s.demographic_no=p.demographic_no WHERE s.{key} IS NULL "
                        f"OR s.{key} <= 0 OR s.demographic_no <= 0 OR p.demographic_no IS NULL")
        else:
            absent = ""
            if table == ROURKE[1]:
                # Other editions can have the same numeric id. Only attach a flag
                # to the exact parent the source declared: copied_rows takes no
                # other row, and what it leaves is archived.
                if source:
                    continue
                owned = copied_rows(table, with_parents(table, {"native_form": RULE}, info), schema)
                rows = f"{relation} s WHERE NOT {owned}"
            else:
                parent = BCAR[0]
                criteria = ("p.id IS NULL OR s.page_no IS NULL OR s.page_no NOT BETWEEN 0 AND 6 "
                            "OR COALESCE(TRIM(s.field),'')=''")
                rows = (f"{relation} s LEFT JOIN {_table(schema, parent)} p "
                        f"ON s.form_id=p.id WHERE {criteria}")
        count = int(query(f"SELECT COUNT(*) FROM {rows}")[0][0])
        if count:
            problems.append(f"{table}: {count} invalid form, patient or answer links")
            if records is not None:
                records.extend(unlinked_records(query, table, rows, absent))
    return problems


def unlinked_records(query, table, rows, absent):
    """One line for each saved form in `rows`, or for each form number of the answers in it.

    `absent` is the SQL condition for a form whose patient is not in the database.
    The lines join a form to a patient number, so they go to UNLINKED and never to the
    report, the terminal or a log."""
    if "form_id" in KEYS[table]:
        return [f"{table}: {count} answer(s) with the form number {form}: the saved form is missing, "
                "or the page number or the name of the question is not valid"
                for form, count in query(f"SELECT IFNULL(s.form_id,'NULL'), COUNT(*) FROM {rows} "
                                         "GROUP BY s.form_id ORDER BY s.form_id")]
    key = "s." + KEYS[table][0]
    lines = []
    reasons = ("the form number is not valid", "the form names no patient", "this patient is not in the source")
    for form, patient, *found in query(
            f"SELECT IFNULL({key},'NULL'), IFNULL(s.demographic_no,'NULL'), NOT IFNULL({key} > 0,0), "
            f"NOT IFNULL(s.demographic_no > 0,0), IFNULL(s.demographic_no > 0,0) AND {absent} "
            f"FROM {rows} ORDER BY {key}"):
        lines.append(f"{table}: form {form}, patient number {patient}: "
                     + ", and ".join(why for why, yes in zip(reasons, found) if int(yes)))
    return lines


def precheck(query, src, src_info, dst_info, entries, province, records=None):
    """Refuse a partial or unowned form history before the first live write.

    `records` is a list that takes a line for each form or answer without its link."""
    active, problems = _active(query, src, src_info, dst_info, entries, province)
    return problems or _check_links(query, src, src_info, active, source=True, records=records)


def _equal(column, info):
    left, right = "s." + _ident(column), "d." + _ident(column)
    if info["type"] in ("varchar", "char", "text", "mediumtext"):
        left = f"BINARY CONVERT({left} USING utf8mb4)"
        right = f"BINARY CONVERT({right} USING utf8mb4)"
    return f"({left} <=> {right})"


def changed_rows(query, src, dst, table, columns, *, where=None, name=None):
    """Count missing or changed source rows with every key and value compared.

    `where` limits the source rows (alias s). `name` is the table on the other side, if it
    differs."""
    keys = KEYS[table]
    join = " AND ".join(f"s.{_ident(c)}=d.{_ident(c)}" for c in keys)
    same = " AND ".join(_equal(c, info) for c, info in columns.items())
    sql = (f"SELECT COUNT(*) FROM {_table(src, table)} s LEFT JOIN {_table(dst, name or table)} d "
           f"ON {join} WHERE (d.{_ident(keys[0])} IS NULL OR NOT ({same}))")
    if where:
        sql += " AND " + where
    return int(query(sql)[0][0])


def _invented_answers(query, dst, table, columns, destination):
    """Missing columns must stay NULL, even on a retry after an interrupted import."""
    if table != R2009:
        return False
    if not destination:
        raise ValueError(table + ": destination column metadata required to verify native history")
    absent = sorted(set(destination) - set(columns))
    if not absent:
        return False
    condition = " OR ".join(_ident(c) + " IS NOT NULL" for c in absent)
    return bool(int(query(f"SELECT EXISTS(SELECT 1 FROM {_table(dst, table)} WHERE {condition})")[0][0]))


def committed_copy(query, src, dst, table, columns, started, where=None, *, destination=None):
    """Recognize a single-statement copy committed before its checkpoint.

    The source is frozen and its clinical keys were checked by precheck.
    A destination with any other rows must never be cleared to retry.
    """
    present = int(query("SELECT COUNT(*) FROM " + _table(dst, table))[0][0])
    if not present:
        return False
    source = f"SELECT COUNT(*) FROM {_table(src, table)} s" + (f" WHERE {where}" if where else "")
    if started is True and present == int(query(source)[0][0]):
        if (not changed_rows(query, src, dst, table, columns, where=where)
                and not _invented_answers(query, dst, table, columns, destination)):
            return True
    raise ValueError(table + ": native destination contains unconfirmed or conflicting history. "
                     "Preserve both copies and reconcile before resuming")


def verify(query, src, dst, src_info, dst_info, entries, province):
    """P4 and P7 compare raw values independently of the copy expressions.

    The standard row parity check also forbids extra rows. Use destination
    indexes for the join and compare every textual key again in binary to
    detect differences masked by database collation.
    """
    active, bad = _active(query, src, src_info, dst_info, entries, province)
    ok = []
    if bad:
        return ok, bad
    bad.extend(_check_links(query, dst, dst_info, active, source=False))
    for table in active:
        columns = src_info[table]
        entry = with_parents(table, entries[table], src_info)
        if table == ROURKE[0] and "archived" in columns:
            entry = o19chart.fit(table, entry, columns)
            columns = {c: info for c, info in columns.items() if c != "archived"}
        count = changed_rows(query, src, dst, table, columns, where=copied_rows(table, entry, src))
        if _invented_answers(query, dst, table, src_info[table], dst_info[table]):
            bad.append(table + ": destination has answers to fields absent from the source")
            continue
        if count:
            bad.append(f"{table}: {count} missing or changed native form rows")
        else:
            ok.append(table + ": all native form values match")
    return ok, bad

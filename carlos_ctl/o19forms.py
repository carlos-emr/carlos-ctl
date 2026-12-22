# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Guard OSCAR 19 native form imports, including their complete history.

The normal ETL allows column intersections, repairs and acknowledged
differences. Clinical form revisions require an exact, linked copy. All
queries here are read-only and return counts, never chart data or keys.
"""
import re

RULE = "verbatim-v1"
ROURKE = ("formRourke2017", "form_boolean_value")
BCAR = ("formBCAR2020", "formBCAR2020Data", "formBCAR2020Text")
INVOICE = ("formInvoice",)
KEYS = {INVOICE[0]: ("ID",), ROURKE[0]: ("ID",), ROURKE[1]: ("form_name", "form_id", "field_name"),
        BCAR[0]: ("id",), BCAR[1]: ("form_id", "page_no", "field"),
        BCAR[2]: ("form_id", "page_no", "field")}
SIZES = dict(zip(ROURKE + BCAR + INVOICE, (161, 4, 5, 6, 6, 21)))


def _ident(value):
    return "`" + value.replace("`", "``") + "`"


def _table(schema, name):
    return _ident(schema) + "." + _ident(name)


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


def _active(query, src, src_info, dst_info, entries, province):
    problems = manifest_problems(entries, src_info, province)
    problems.extend(province_problems(query, src, src_info, province, entries))
    # Galaxy BC carries a different edition with 288 columns that do not
    # exist in CARLOS. An archive preserves bytes but cannot display them.
    # Test the actual profile and presence of revisions, never the truth
    # value of the responses. Empty stock tables need no conversion.
    legacy = "formRourke2009"
    unmapped = set(src_info.get(legacy, {})) - set(dst_info.get(legacy, {}))
    saved = int(query("SELECT COUNT(*) FROM " + _table(src, legacy))[0][0]) if unmapped else 0
    if saved:
        problems.append(f"{legacy}: the source has {saved} saved record(s) of this form, and its table has "
                        f"{len(unmapped)} column(s) that CARLOS does not have. CARLOS could not show those answers, "
                        "so the import does not start. No --accept option changes this. Keep the complete OSCAR "
                        "database, and ask the CARLOS maintainers for a mapping of this edition of the form before "
                        "you plan the change-over")
    active = []
    for name in src_info:
        table = next((t for t in KEYS if t.lower() == name.lower()), None)
        if table is None:
            continue
        if table in BCAR and _legacy_ontario(entries, province):
            continue
        cols = entries.get(table, {}).get("cols", [])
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


def _check_links(query, schema, info, active, *, source):
    """Validate all keys on their own side of the migration."""
    problems = []
    for table in active:
        relation = _table(schema, table)
        key = ", ".join(_ident(c) for c in KEYS[table])
        if int(query(f"SELECT EXISTS(SELECT 1 FROM {relation} GROUP BY {key} HAVING COUNT(*) > 1)")[0][0]):
            problems.append(table + ": duplicate form revision or answer key")
        if table in (ROURKE[0], BCAR[0], INVOICE[0]):
            if "demographic_no" not in info.get("demographic", {}):
                sql = f"SELECT COUNT(*) FROM {relation}"
            else:
                patient = _table(schema, "demographic")
                sql = (f"SELECT COUNT(*) FROM {relation} s LEFT JOIN {patient} p "
                       f"ON s.demographic_no=p.demographic_no WHERE s.{key} IS NULL "
                       f"OR s.{key} <= 0 OR s.demographic_no <= 0 OR p.demographic_no IS NULL")
        else:
            if table == ROURKE[1]:
                # Other editions can have the same numeric id. Only attach a flag
                # to the exact parent the source declared. Galaxy 19.5036 has
                # no 2020 parent and this map cannot transfer another edition.
                owner = "BINARY s.form_name <=> BINARY 'formRourke2017'"
                if source:
                    other = int(query(f"SELECT COUNT(*) FROM {relation} s WHERE NOT ({owner})")[0][0])
                    if other:
                        problems.append(f"{table}: {other} flags require a separate edition mapping. "
                                        "Only the exact formRourke2017 owner is supported")
                parent = ROURKE[0]
                criteria = f"({owner}) AND (p.ID IS NULL OR COALESCE(TRIM(s.field_name),'')='')"
            else:
                parent = BCAR[0]
                criteria = ("p.id IS NULL OR s.page_no IS NULL OR s.page_no NOT BETWEEN 0 AND 6 "
                            "OR COALESCE(TRIM(s.field),'')=''")
            sql = (f"SELECT COUNT(*) FROM {relation} s LEFT JOIN {_table(schema, parent)} p "
                   f"ON s.form_id=p.id WHERE {criteria}")
        count = int(query(sql)[0][0])
        if count:
            problems.append(f"{table}: {count} invalid form, patient or answer links")
    return problems


def precheck(query, src, src_info, dst_info, entries, province):
    """Refuse a partial or unowned form history before the first live write."""
    active, problems = _active(query, src, src_info, dst_info, entries, province)
    return problems or _check_links(query, src, src_info, active, source=True)


def _equal(column, info):
    left, right = "s." + _ident(column), "d." + _ident(column)
    if info["type"] in ("varchar", "char", "text"):
        left = f"BINARY CONVERT({left} USING utf8mb4)"
        right = f"BINARY CONVERT({right} USING utf8mb4)"
    return f"({left} <=> {right})"


def changed_rows(query, src, dst, table, columns):
    """Count missing or changed source rows with every key and value compared."""
    keys = KEYS[table]
    join = " AND ".join(f"s.{_ident(c)}=d.{_ident(c)}" for c in keys)
    same = " AND ".join(_equal(c, info) for c, info in columns.items())
    sql = (f"SELECT COUNT(*) FROM {_table(src, table)} s LEFT JOIN {_table(dst, table)} d "
           f"ON {join} WHERE d.{_ident(keys[0])} IS NULL OR NOT ({same})")
    return int(query(sql)[0][0])


def committed_copy(query, src, dst, table, columns, started):
    """Recognize a single-statement copy committed before its checkpoint.

    The source is frozen and its clinical keys were checked by precheck.
    A destination with any other rows must never be cleared to retry.
    """
    present = int(query("SELECT COUNT(*) FROM " + _table(dst, table))[0][0])
    if not present:
        return False
    if started is True and present == int(query("SELECT COUNT(*) FROM " + _table(src, table))[0][0]):
        if not changed_rows(query, src, dst, table, columns):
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
        count = changed_rows(query, src, dst, table, src_info[table])
        if count:
            bad.append(f"{table}: {count} missing or changed native form rows")
        else:
            ok.append(table + ": all native form values match")
    return ok, bad

# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Project active OSCAR Pro Rourke 2009 records after archiving all five original tables.

Use the physical tables, never an imported view. Pro's view joins pages by ID
with LEFT JOIN, so an absent page means NULL for every answer on that page.
"""
from . import o19forms, o19map_schema
from .o19forms import R2009, _ident, _table
from .util import sql_escape

BASE = R2009 + "_base"
PAGES = tuple(R2009 + "_page" + str(i) for i in range(1, 5))
PARTS = (BASE,) + PAGES


def _parts(source):
    # Reject alternate spellings, partial sets and additional numbered pages.
    return {name for name in source if name.lower() == BASE.lower()
            or name.lower().startswith(R2009.lower() + "_page")}


def _profile(source, destination):
    if _parts(source) != set(PARTS):
        return [R2009 + ": expected exactly the OSCAR Pro base and four page tables"]
    if any(name.lower() == R2009.lower() for name in source):
        return [R2009 + ": cannot combine flat and split source histories"]
    if {t for t in destination if t.lower() == R2009.lower()} != {R2009}:
        return [R2009 + ": missing or ambiguous destination table"]
    if any("demographic_no" not in info.get("demographic", {}) for info in (source, destination)):
        return [R2009 + ": missing demographic table or patient key"]

    # Both supported manifests start with the original 1,227 fields. BC
    # appends its own answers. Do not infer a layout from column counts.
    rule = o19map_schema.TABLES.get(R2009, {})
    original = set(rule.get("cols", [])[:o19forms.WIDE_COLUMNS["on"]])
    common = original.copy()
    for page, name in enumerate(PAGES, 1):
        expected = {c for c in original if c.startswith(f"p{page}_")}
        common -= expected
        if set(source[name]) != expected | {"ID"}:
            return [name + ": unexpected OSCAR Pro page columns"]
    if set(source[BASE]) != common | {"archived"}:
        return [BASE + ": unexpected OSCAR Pro base columns"]
    if not destination.get(R2009, {}).get("ID", {}).get("auto_increment"):
        return [R2009 + ": missing destination AUTO_INCREMENT key"]
    flag = source[BASE]["archived"]
    if flag["type"] != "tinyint" or flag["nullable"]:
        return [BASE + ": unexpected archive flag type"]
    for table in PARTS:
        fields = source[table]
        if (fields["ID"]["type"] != "int" or fields["ID"]["nullable"]
                or any(f.get("generated") for f in fields.values())
                or (table != BASE and any(not f["nullable"] for c, f in fields.items() if c != "ID"))):
            return [table + ": unexpected OSCAR Pro key or answer type"]
    columns = {c: f for t in PARTS for c, f in source[t].items() if c not in ("ID", "archived")}
    columns["ID"] = source[BASE]["ID"]
    return o19forms._wide_problems(rule, columns, destination.get(R2009, {}), o19map_schema.O19_PROFILE)


def _projection(src, source):
    columns = {}
    joins = _table(src, BASE) + " b"
    for i, name in enumerate(PARTS):
        alias = f"p{i}" if i else "b"
        if i:
            joins += f" LEFT JOIN {_table(src, name)} {alias} ON {alias}.ID=b.ID"
        for col in source[name]:
            if col != "archived" and (i == 0 or col != "ID"):
                columns[col] = alias + "." + _ident(col)
    return columns, joins


def _remaining(dst):
    return f" LEFT JOIN {_table(dst, R2009)} d ON d.ID=b.ID WHERE b.archived=0 AND d.ID IS NULL"


def _inspect(query, src, dst, src_info, dst_info, *, patients_copied):
    """Return problems, whether rows remain and any required AUTO_INCREMENT floor."""
    if not _parts(src_info):
        return [], False, 0
    if not src or not dst or src.lower() == dst.lower():
        return [R2009 + ": distinct source and destination databases are required"], False, 0
    bad = _profile(src_info, dst_info)
    if bad:
        return bad, False, 0
    base, live = _table(src, BASE), _table(dst, R2009)
    checks = []
    for table in PARTS + (R2009,):
        relation = live if table == R2009 else _table(src, table)
        checks.append((relation + " GROUP BY ID HAVING COUNT(*)>1", table + ": duplicate record ID"))
    checks.append((base + " WHERE ID<=0 OR archived NOT IN (0,1)", BASE + ": invalid record ID or archive status"))
    for name in PAGES:
        checks.append((f"{_table(src, name)} p LEFT JOIN {base} b ON b.ID=p.ID WHERE b.ID IS NULL",
                       name + ": page without a base record"))
    for schema in ((src, dst) if patients_copied else (src,)):
        side = "source" if schema == src else "destination"
        checks.append((f"{base} b WHERE b.demographic_no<=0 OR (SELECT COUNT(*) FROM "
                       f"{_table(schema, 'demographic')} p WHERE p.demographic_no=b.demographic_no)<>1",
                       BASE + ": missing or ambiguous " + side + " patient"))

    # One client round trip. Check for duplicate keys before the wide join.
    stats = [f"EXISTS(SELECT 1 FROM {rows})" for rows, _ in checks]
    stats.extend((f"EXISTS(SELECT 1 FROM {live})",
                  f"EXISTS(SELECT 1 FROM {base} b{_remaining(dst)})",
                  f"(SELECT IFNULL(MAX(ID),0) FROM {base})",
                  "IFNULL((SELECT AUTO_INCREMENT FROM information_schema.TABLES WHERE "
                  f"BINARY TABLE_SCHEMA='{sql_escape(dst)}' AND BINARY TABLE_NAME='{R2009}'),0)"))
    *flags, present, missing, highest, next_id = map(int, query("SELECT " + ", ".join(stats))[0])
    bad = [msg for (_, msg), hit in zip(checks, flags, strict=True) if hit]
    if next_id <= 0:
        bad.append(R2009 + ": cannot determine the next destination ID")
    reserve = highest + 1 if highest >= next_id else 0
    if bad or not present:
        return bad, bool(missing), reserve

    # A non-transactional target may contain an exact subset after an
    # interruption. Compare from the live side to reject extras, including
    # archived IDs, and use binary text equality despite the SQL collation.
    columns, joins = _projection(src, src_info)
    projected = f"SELECT {', '.join(columns.values())} FROM {joins} WHERE b.archived=0"
    same = " AND ".join(o19forms._equal(c, field) if c in columns else f"d.{_ident(c)} IS NULL"
                        for c, field in dst_info[R2009].items())
    changed = (f"SELECT EXISTS(SELECT 1 FROM {live} d LEFT JOIN ({projected}) s ON s.ID=d.ID "
               f"WHERE s.ID IS NULL OR NOT ({same}))")
    if int(query(changed)[0][0]):
        bad.append(R2009 + ": conflicting live history. Preserve both copies and reconcile before retrying")
    return bad, bool(missing), reserve


def precheck(query, src, dst, src_info, dst_info):
    """Refuse ambiguous IDs, unowned records and conflicts before live writes."""
    return _inspect(query, src, dst, src_info, dst_info, patients_copied=False)[0]


def verify(query, src, dst, src_info, dst_info):
    """Check both directions, every value and the live patient links."""
    bad, missing, reserve = _inspect(query, src, dst, src_info, dst_info, patients_copied=True)
    if missing:
        bad.append(R2009 + ": missing active split records")
    if reserve:
        bad.append(R2009 + ": destination could reuse a source ID")
    return bad


def copy(query, src, dst, src_info, dst_info):
    """Append missing active rows once and never issue an archived ID."""
    bad, missing, reserve = _inspect(query, src, dst, src_info, dst_info, patients_copied=True)
    if bad:
        raise RuntimeError("; ".join(bad))
    if missing:
        columns, joins = _projection(src, src_info)
        query(f"INSERT INTO {_table(dst, R2009)} ({', '.join(map(_ident, columns))}) "
              f"SELECT {', '.join(columns.values())} FROM {joins}{_remaining(dst)}")
    if reserve:
        query(f"ALTER TABLE {_table(dst, R2009)} AUTO_INCREMENT = {reserve}")
    if missing or reserve:
        bad = verify(query, src, dst, src_info, dst_info)
        if bad:
            raise RuntimeError("; ".join(bad))
